"""Pareamento e gerenciamento de dispositivos ESP32 com o firmware v7.
O ESP32 v7 sincroniza diretamente com o Cloud Firestore via REST (login anônimo).
A API gerencia vínculo (owner_uid), versionamento de prancha e credenciais Wi-Fi cifradas com AES-256-GCM.
"""
import base64
from datetime import datetime, timedelta, timezone
import json
import time
import urllib.error
import urllib.request

from fastapi import APIRouter, Depends
from google.cloud.firestore import Increment
from pydantic import BaseModel, Field

from .. import storage
from ..config import settings
from ..deps import LimitadorFalhas, erro, get_db, usuario_atual
from ..schemas import (
    DispositivoParearIn,
    DispositivoUpdate,
    WifiChaveIn,
    WifiConfigIn,
    WifiStatusOut,
)
from ..security import (
    cifrar_senha_wifi,
    validar_chave_wifi_b64,
)
from ..util import agora_iso, bump_dispositivos, filtro, notificar

router = APIRouter(tags=["Dispositivos e histórico"])

PUBLICO = (
    "mac", "nome", "ssid", "sinal_wifi", "modo", "ip", "firmware",
    "bateria_pct", "nivelBateria", "statusOnline", "ultima_sincronizacao",
    "volume", "config_versao", "wifi_versao", "wifi_versao_aplicada",
    "wifi_status", "criado_em"
)


def _online(d: dict) -> bool:
    """Status online calculado: última sincronização dentro dos últimos 12 minutos (TTL com tolerância)."""
    ult = d.get("ultima_sincronizacao")
    if not ult:
        return False
    try:
        if isinstance(ult, (int, float)) or (isinstance(ult, str) and ult.strip().isdigit()):
            val = float(ult)
            ts = val if val > 10_000_000_000 else val * 1000.0
            dt = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
        else:
            iso_str = str(ult).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_str)
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        diff_segundos = (datetime.now(timezone.utc) - dt).total_seconds()
        return -120 <= diff_segundos <= (settings.device_offline_minutos * 60)
    except Exception:
        return False


def _publico(d: dict) -> dict:
    base = {k: d.get(k) for k in PUBLICO}
    mac = d.get("mac") or d.get("id") or ""
    sufixo = mac.replace(":", "").replace("-", "")[-4:] if len(mac) >= 4 else "0000"
    base["mac"] = mac
    base["online"] = _online(d)
    base["codigo"] = f"ESP32-{sufixo}"
    return base


def _meu(db, uid: str, mac: str):
    mac_formatado = mac.replace("-", ":").upper()
    ref = db.collection("dispositivos").document(mac_formatado)
    snap = ref.get()
    if not snap.exists:
        ref_alt = db.collection("dispositivos").document(mac)
        snap_alt = ref_alt.get()
        if snap_alt.exists:
            ref = ref_alt
            snap = snap_alt
        else:
            raise erro(404, "nao_encontrado", "Dispositivo não encontrado.")
    dados = snap.to_dict() or {}
    if dados.get("owner_uid") != uid:
        raise erro(404, "nao_encontrado", "Dispositivo não encontrado.")
    return ref, dados


def _sincronizar_vinculos_usuario(db, uid: str):
    ref_u = db.collection("usuarios").document(uid)
    macs = [
        d.to_dict().get("mac")
        for d in db.collection("dispositivos").where(filter=filtro("owner_uid", uid)).stream()
    ]
    ref_u.set({"dispositivosVinculados": [m for m in macs if m]}, merge=True)


def _limpar_pareamentos_antigos(db):
    """Limpa pareamentos órfãos com create_time superior a 15 minutos."""
    agora = datetime.now(timezone.utc)
    for p in db.collection("pareamentos").stream():
        ct = p.create_time
        if ct and (agora - ct) > timedelta(minutes=15):
            try:
                p.reference.delete()
            except Exception:
                pass


# ───────────── Pareamento Firmware v7 (código de 6 dígitos) ─────────────
@router.post(
    "/dispositivos/parear",
    status_code=201,
    summary="Pareia um ESP32 através do código temporário de 6 dígitos exibido no visor OLED",
)
def parear_por_codigo(dados: DispositivoParearIn, u=Depends(usuario_atual), db=Depends(get_db)):
    # 1. Limite de tentativas com erro por usuário (5 falhas em 10 minutos -> 429)
    LimitadorFalhas.verificar(u["uid"], max_falhas=5, janela_s=600)

    # 2. Busca e validação do código temporário gravado pelo ESP32
    ref_codigo = db.collection("pareamentos").document(dados.codigo)
    snap_codigo = ref_codigo.get()
    if not snap_codigo.exists:
        LimitadorFalhas.registrar_falha(u["uid"])
        raise erro(404, "codigo_invalido", "Código de pareamento inválido ou expirado.")

    ct = snap_codigo.create_time
    if ct and (datetime.now(timezone.utc) - ct) > timedelta(minutes=10):
        try:
            ref_codigo.delete()
        except Exception:
            pass
        LimitadorFalhas.registrar_falha(u["uid"])
        raise erro(404, "codigo_invalido", "Código de pareamento inválido ou expirado.")

    info = snap_codigo.to_dict() or {}
    mac = (info.get("mac") or "").strip().upper()
    if len(mac) != 17:
        try:
            ref_codigo.delete()
        except Exception:
            pass
        LimitadorFalhas.registrar_falha(u["uid"])
        raise erro(400, "codigo_sem_mac", "Registro de pareamento corrompido.")

    # 3. Conflito: não permite transferir aparelho já vinculado a qualquer conta
    ref_disp = db.collection("dispositivos").document(mac)
    snap_disp = ref_disp.get()
    if snap_disp.exists:
        LimitadorFalhas.registrar_falha(u["uid"])
        raise erro(409, "dispositivo_ja_vinculado", "Este dispositivo já está vinculado a uma conta.")

    # 3b. Se recebida chave_wifi (Base64 de 32 bytes), valida e armazena em dispositivos_segredos
    chave_bytes = None
    if dados.chave_wifi:
        try:
            chave_bytes = validar_chave_wifi_b64(dados.chave_wifi)
        except ValueError as ve:
            LimitadorFalhas.registrar_falha(u["uid"])
            raise erro(422, "chave_wifi_invalida", str(ve))
        db.collection("dispositivos_segredos").document(mac).set({
            "chave_wifi": dados.chave_wifi,
            "atualizada_em": agora_iso(),
        })

    # Sucesso na validação: limpa contador de falhas
    LimitadorFalhas.resetar(u["uid"])

    # 4. Criação do documento do dispositivo vinculado à conta
    nome_disp = dados.nome or "ESP32 - C.A.S.A."

    redes_salvas = []
    wifi_versao = 0
    if dados.redes_reservas and chave_bytes:
        for item in dados.redes_reservas:
            ssid_limpo = item.ssid.strip()
            if not ssid_limpo:
                continue
            if item.aberta or not item.senha:
                cifrada = ""
            else:
                cifrada = cifrar_senha_wifi(item.senha, chave_bytes)
            redes_salvas.append({
                "ssid": ssid_limpo,
                "senha_cifrada": cifrada,
            })
        if redes_salvas:
            wifi_versao = 1

    doc_disp = {
        "mac": mac,
        "owner_uid": u["uid"],
        "config_versao": 1,
        "modo": "casa",
        "volume": 70,
        "nome": nome_disp,
        "criado_em": agora_iso(),
        "wifi_versao": wifi_versao,
        "wifi_redes": redes_salvas,
    }
    ref_disp.set(doc_disp)

    # 5. Apaga o código de pareamento já utilizado
    try:
        ref_codigo.delete()
    except Exception:
        pass

    _sincronizar_vinculos_usuario(db, u["uid"])
    notificar(db, u["uid"], "pareamento", "Dispositivo Conectado", f"{nome_disp} pareado com sucesso.")

    # Limpeza em segundo plano de códigos expirados
    _limpar_pareamentos_antigos(db)

    return _publico(ref_disp.get().to_dict())


# ───────────── Gerenciamento de dispositivos ─────────────
@router.get("/dispositivos", summary="Lista os dispositivos do responsável autenticado")
def listar(u=Depends(usuario_atual), db=Depends(get_db)):
    itens = []
    for d in db.collection("dispositivos").where(filter=filtro("owner_uid", u["uid"])).stream():
        if d.id == "DEV-MODE":
            continue
        dados = d.to_dict() or {}
        if dados.get("modo_desenvolvedor") or dados.get("mac") == "DEV-MODE":
            continue
        itens.append(_publico({**dados, "id": d.id}))
    return itens


@router.patch("/dispositivos/{mac}", summary="Ajustes de nome e volume (0-100)")
def configurar(mac: str, dados: DispositivoUpdate, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, _ = _meu(db, u["uid"], mac)
    campos = dados.model_dump(exclude_none=True)

    # O firmware v7 não exibe o modo; aceita por compatibilidade sem alterar config_versao
    if "modo" in campos and campos["modo"] not in ("casa", "escola"):
        raise erro(422, "modo_invalido", "O modo deve ser 'casa' ou 'escola'.")

    if campos:
        # volume e nome não exigem bump de config_versao
        ref.update(campos)
    return _publico(ref.get().to_dict())


@router.delete("/dispositivos/{mac}", status_code=204, summary="Desconecta/exclui um dispositivo")
def remover(mac: str, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, _ = _meu(db, u["uid"], mac)
    # Deleta o documento dispositivos/{mac}. A chave em dispositivos_segredos/{mac} é preservada.
    ref.delete()
    _sincronizar_vinculos_usuario(db, u["uid"])


# ───────────── Wi-Fi Remoto (Múltiplas Redes com AES-256-GCM) ─────────────
@router.get(
    "/dispositivos/{mac}/wifi",
    response_model=WifiStatusOut,
    summary="Consulta o status e lista pública das redes Wi-Fi configuradas no dispositivo",
)
def obter_wifi(mac: str, u=Depends(usuario_atual), db=Depends(get_db)):
    mac_formatado = mac.replace("-", ":").upper()
    _, disp = _meu(db, u["uid"], mac_formatado)

    sec_snap = db.collection("dispositivos_segredos").document(mac_formatado).get()
    remoto_disponivel = sec_snap.exists and bool((sec_snap.to_dict() or {}).get("chave_wifi"))

    wifi_versao = int(disp.get("wifi_versao") or 0)
    wifi_versao_aplicada = int(disp.get("wifi_versao_aplicada") if disp.get("wifi_versao_aplicada") is not None else -1)
    status = disp.get("wifi_status") or "sem_chave"
    ssid_atual = disp.get("ssid")
    aplicada = (wifi_versao > 0) and (wifi_versao_aplicada == wifi_versao)

    wifi_redes = disp.get("wifi_redes") or []
    redes_out = [
        {"ssid": r.get("ssid", ""), "principal": (idx == 0)}
        for idx, r in enumerate(wifi_redes)
        if r.get("ssid")
    ]

    return {
        "redes": redes_out,
        "wifi_versao": wifi_versao,
        "aplicada": aplicada,
        "status": status,
        "ssid_atual": ssid_atual,
        "remoto_disponivel": remoto_disponivel,
    }


@router.put(
    "/dispositivos/{mac}/wifi",
    summary="Atualiza a lista ordenada de redes Wi-Fi (posição 0 = principal; senhas cifradas com AES-256-GCM)",
)
def atualizar_wifi(mac: str, dados: WifiConfigIn, u=Depends(usuario_atual), db=Depends(get_db)):
    mac_formatado = mac.replace("-", ":").upper()
    ref, disp = _meu(db, u["uid"], mac_formatado)

    # 1. Validação de quantidade (1 a 4 redes) e unicidade de SSID
    if not (1 <= len(dados.redes) <= 4):
        raise erro(422, "quantidade_redes", "A lista deve conter entre 1 e 4 redes Wi-Fi.")

    ssids_vistos = set()
    for item in dados.redes:
        ssid_limpo = item.ssid.strip()
        if not (1 <= len(ssid_limpo.encode("utf-8")) <= 32):
            raise erro(422, "ssid_invalido", f"O SSID '{ssid_limpo}' deve ter entre 1 e 32 bytes UTF-8.")
        if ssid_limpo in ssids_vistos:
            raise erro(422, "ssid_repetido", f"O SSID '{ssid_limpo}' aparece mais de uma vez na lista.")
        ssids_vistos.add(ssid_limpo)

    # 2. Verificação de chave de criptografia salva no servidor
    sec_snap = db.collection("dispositivos_segredos").document(mac_formatado).get()
    if not sec_snap.exists or not (sec_snap.to_dict() or {}).get("chave_wifi"):
        raise erro(409, "sem_chave_wifi", "Reconfigure o Wi-Fi pelo Bluetooth para habilitar a edição remota.")

    try:
        chave_bytes = validar_chave_wifi_b64(sec_snap.to_dict()["chave_wifi"])
    except ValueError as ve:
        raise erro(409, "chave_wifi_corrompida", f"Chave de criptografia inválida: {ve}")

    # 3. Processamento das senhas cifradas
    mapa_atual = {r.get("ssid"): r.get("senha_cifrada", "") for r in (disp.get("wifi_redes") or [])}
    novas_redes = []

    for item in dados.redes:
        ssid_limpo = item.ssid.strip()
        if item.senha is not None:
            if not item.senha:
                if not item.aberta:
                    raise erro(422, "senha_invalida", f"A rede '{ssid_limpo}' precisa de senha (8 a 63 caracteres) ou declare como rede aberta.")
                cifrada = ""
            else:
                if not (8 <= len(item.senha) <= 63):
                    raise erro(422, "senha_invalida", f"A senha da rede '{ssid_limpo}' deve ter entre 8 e 63 caracteres.")
                cifrada = cifrar_senha_wifi(item.senha, chave_bytes)
        else:
            # Senha omitida: se já existir na lista atual, reaproveita o texto cifrado
            if ssid_limpo in mapa_atual:
                cifrada = mapa_atual[ssid_limpo]
            else:
                raise erro(422, "senha_obrigatoria", f"A rede '{ssid_limpo}' é nova e requer o envio da senha.")

        novas_redes.append({
            "ssid": ssid_limpo,
            "senha_cifrada": cifrada,
        })

    # 4. Atualização atômica do documento no Firestore sem tocar na telemetria
    ref.update({
        "wifi_redes": novas_redes,
        "wifi_versao": Increment(1),
    })

    return {"mensagem": "Redes Wi-Fi gravadas com sucesso. Aguardando o aparelho aplicar as credenciais."}


@router.put(
    "/dispositivos/{mac}/wifi/chave",
    summary="Atualiza a chave AES-256 após reconfiguração BLE, limpando a lista antiga",
)
def atualizar_chave_wifi(mac: str, dados: WifiChaveIn, u=Depends(usuario_atual), db=Depends(get_db)):
    mac_formatado = mac.replace("-", ":").upper()
    ref, _ = _meu(db, u["uid"], mac_formatado)

    try:
        validar_chave_wifi_b64(dados.chave_wifi)
    except ValueError as ve:
        raise erro(422, "chave_invalida", str(ve))

    # Atualiza a chave secreta
    db.collection("dispositivos_segredos").document(mac_formatado).set({
        "chave_wifi": dados.chave_wifi,
        "atualizada_em": agora_iso(),
    })

    # Limpa as redes antigas e incrementa a versão
    ref.update({
        "wifi_redes": [],
        "wifi_versao": Increment(1),
    })

    return {"mensagem": "Chave Wi-Fi atualizada. Cadastre novamente as redes reservas desejadas."}


# ───────────── Rotas legadas (410 Gone) ─────────────
@router.get("/device/config", tags=["API legada do aparelho"], include_in_schema=False)
@router.post("/device/telemetria", tags=["API legada do aparelho"], include_in_schema=False)
@router.get("/device/midias/{mid}", tags=["API legada do aparelho"], include_in_schema=False)
def rota_legada_descontinuada():
    raise erro(
        410,
        "rota_descontinuada",
        "Esta rota foi descontinuada. O firmware v7 sincroniza diretamente com o Cloud Firestore via REST."
    )


@router.post("/dispositivos", status_code=410, summary="Legado: pareamento direto por MAC (descontinuado)")
def parear_por_mac_legado():
    raise erro(410, "rota_descontinuada", "Pareamento por MAC direto foi descontinuado. Use POST /dispositivos/parear com o código de 6 dígitos exibido no visor.")


class SincronizacaoFirebaseIn(BaseModel):
    modo_desenvolvedor: bool = False
    arquivos: dict[str, str] = Field(default_factory=dict)
    controle: dict = Field(default_factory=dict)


RTDB_CONTROLE_URL = "https://projeto-casa-f4a05-default-rtdb.firebaseio.com/dispositivo/controle.json"


def notificar_realtime_db(ts: int | None = None) -> int:
    if ts is None:
        ts = int(time.time())
    payload = json.dumps({"atualizar": True, "timestamp": ts}).encode("utf-8")
    req = urllib.request.Request(RTDB_CONTROLE_URL, data=payload, method="PUT")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except Exception as exc:
        print(f"[RTDB] Aviso ao notificar Realtime Database: {exc}")
        return 500


@router.post("/dispositivos/sincronizar-firebase", summary="Sincroniza arquivos em Base64 no Firestore e aciona gatilho no Realtime Database")
@router.post("/dispositivo/sincronizar-firebase", include_in_schema=False)
def sincronizar_firebase(
    dados: SincronizacaoFirebaseIn | None = None,
    usuario: dict = Depends(usuario_atual),
    db=Depends(get_db),
):
    """Grava as mídias em Base64 no Cloud Firestore (coleção 'arquivos_esp') e aciona a flag
    'atualizar = true' no Firebase Realtime Database.
    Suporta o modo desenvolvedor para teste físico do hardware sem necessidade de pareamento ativo.
    """
    if dados is None:
        dados = SincronizacaoFirebaseIn()

    uid = usuario["uid"]
    arquivos_para_salvar: dict[str, str] = dict(dados.arquivos)
    salvos = []

    # 1. Se arquivos foram passados diretamente no payload, salvá-los no Firestore
    for doc_id, b64_str in arquivos_para_salvar.items():
        if not doc_id or not b64_str:
            continue
        try:
            db.collection("arquivos_esp").document(doc_id).set({"b64": b64_str})
            salvos.append(doc_id)
        except Exception as e:
            print(f"[Firestore] Erro ao gravar doc '{doc_id}' em arquivos_esp: {e}")

    # 2. Se nenhum arquivo foi enviado pelo payload, extrair das categorias cadastradas do usuário
    if not salvos:
        cats = [
            c.to_dict()
            for c in db.collection("categorias").where("owner_uid", "==", uid).stream()
        ]
        cats.sort(key=lambda x: x.get("ordem", 0))

        for c_idx, cat in enumerate(cats[:3]):
            cat_id = cat.get("id") or cat.get("uid")
            cat_num = c_idx + 1

            cat_img_id = cat.get("imagem_id")
            if cat_img_id:
                try:
                    caminho_img = storage.caminho_midia(cat_img_id, uid)
                    if caminho_img.exists():
                        b64_img = base64.b64encode(caminho_img.read_bytes()).decode("utf-8")
                        db.collection("arquivos_esp").document(f"cat{cat_num}_foto").set({"b64": b64_img})
                        salvos.append(f"cat{cat_num}_foto")
                except Exception:
                    pass

            cat_aud_id = cat.get("audio_id")
            if cat_aud_id:
                try:
                    caminho_aud = storage.caminho_midia(cat_aud_id, uid)
                    if caminho_aud.exists():
                        b64_aud = base64.b64encode(caminho_aud.read_bytes()).decode("utf-8")
                        db.collection("arquivos_esp").document(f"cat{cat_num}_som").set({"b64": b64_aud})
                        salvos.append(f"cat{cat_num}_som")
                except Exception:
                    pass

            if cat_id:
                botoes = [
                    b.to_dict()
                    for b in db.collection("categorias").document(cat_id).collection("botoes").stream()
                ]
                botoes.sort(key=lambda x: x.get("ordem", 0))
                for b_idx, btn in enumerate(botoes[:5]):
                    btn_num = b_idx + 1
                    b_img_id = btn.get("imagem_id")
                    if b_img_id:
                        try:
                            caminho_img = storage.caminho_midia(b_img_id, uid)
                            if caminho_img.exists():
                                b64_img = base64.b64encode(caminho_img.read_bytes()).decode("utf-8")
                                db.collection("arquivos_esp").document(f"cat{cat_num}_foto{btn_num}").set({"b64": b64_img})
                                salvos.append(f"cat{cat_num}_foto{btn_num}")
                                if cat_num == 1:
                                    db.collection("arquivos_esp").document(f"foto{btn_num}").set({"b64": b64_img})
                                    salvos.append(f"foto{btn_num}")
                        except Exception:
                            pass

                    b_aud_id = btn.get("audio_id")
                    if b_aud_id:
                        try:
                            caminho_aud = storage.caminho_midia(b_aud_id, uid)
                            if caminho_aud.exists():
                                b64_aud = base64.b64encode(caminho_aud.read_bytes()).decode("utf-8")
                                db.collection("arquivos_esp").document(f"cat{cat_num}_som{btn_num}").set({"b64": b64_aud})
                                salvos.append(f"cat{cat_num}_som{btn_num}")
                                if cat_num == 1:
                                    db.collection("arquivos_esp").document(f"som{btn_num}").set({"b64": b64_aud})
                                    salvos.append(f"som{btn_num}")
                        except Exception:
                            pass

    # 3. Disparar gatilho no Realtime Database (https://.../dispositivo/controle.json)
    ts = dados.controle.get("timestamp") if dados.controle else int(time.time())
    rtdb_status = notificar_realtime_db(ts)

    # 4. Atualizar registro de dispositivos do usuário
    try:
        bump_dispositivos(uid, db)
    except Exception:
        pass

    return {
        "ok": True,
        "mensagem": "Sincronização enviada para o Firebase e Realtime Database notificado.",
        "arquivos_sincronizados": salvos,
        "total_arquivos": len(salvos),
        "rtdb_status": rtdb_status,
        "modo_desenvolvedor": dados.modo_desenvolvedor,
        "timestamp": ts,
    }
