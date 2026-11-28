"""Central de notificações com avaliação em tempo real de saúde dos dispositivos (alinhada ao NotificacaoMonitor.kt)."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query

from .. import metricas
from ..deps import erro, get_db, usuario_atual
from ..util import agora_iso, filtro
from .dispositivos import _online

router = APIRouter(prefix="/notificacoes", tags=["Notificações"])

TIPOS_LEGADOS_IGNORADOS = {"clique", "interacao", "acionamento"}


def _col(db, uid):
    return db.collection("usuarios").document(uid).collection("notificacoes")


def _categoria_filtro(tipo: str) -> str:
    t = (tipo or "").lower()
    if t in ("bateria_critica", "bateria_baixa", "desconectado", "wifi_erro", "wifi_fraco", "alerta"):
        return "alertas"
    if t in ("dispositivo", "sem_dispositivo", "pareamento", "desvinculacao", "wifi_pendente", "sincronizacao"):
        return "dispositivo"
    return "sistema"


def _severidade(tipo: str) -> str:
    t = (tipo or "").lower()
    if t in ("bateria_critica", "desconectado", "wifi_erro"):
        return "critico"
    if t in ("bateria_baixa", "wifi_fraco", "desvinculacao"):
        return "aviso"
    if t in ("dispositivo", "pareamento", "sincronizacao"):
        return "sucesso"
    return "info"


def _avaliar_dispositivos(db, uid: str) -> tuple[list[dict], dict, bool]:
    """Sintetiza alertas persistentes de saúde dos dispositivos (espelho de NotificacaoMonitor.kt)."""
    agora = agora_iso()
    disps = []
    for d in db.collection("dispositivos").where(filter=filtro("owner_uid", uid)).stream():
        if d.id == "DEV-MODE":
            continue
        dados = d.to_dict() or {}
        if dados.get("modo_desenvolvedor") or dados.get("mac") == "DEV-MODE":
            continue
        disps.append({**dados, "mac": (dados.get("mac") or d.id).upper()})

    if not disps:
        sem_disp = [{
            "id": "hw_sem_dispositivo",
            "tipo": "sem_dispositivo",
            "titulo": "Nenhum dispositivo vinculado",
            "mensagem": "Pareie seu aparelho C.A.S.A. na aba Início para acompanhar bateria e conexão.",
            "lida": True,
            "persistente": True,
            "severidade": "info",
            "categoria_filtro": "dispositivo",
            "criada_em": agora,
        }]
        resumo = {"total": 0, "online": 0, "offline": 0, "menor_bateria": None}
        return sem_disp, resumo, False

    alertas: list[dict] = []
    online_count = 0
    menor_bat: int | None = None
    tem_alerta_hw = False

    for disp in disps:
        mac = disp["mac"]
        nome = disp.get("nome") or f"ESP32 ({mac[-5:]})"
        online = _online(disp)
        if online:
            online_count += 1
        bat = disp.get("bateria_pct")
        if bat is None:
            bat = disp.get("nivelBateria")
        if isinstance(bat, (int, float)):
            bat_int = int(bat)
            if menor_bat is None or bat_int < menor_bat:
                menor_bat = bat_int
        else:
            bat_int = None

        wifi_status = (disp.get("wifi_status") or "").strip().lower()
        wifi_erro = (disp.get("wifi_erro") or "").strip()
        wifi_versao = int(disp.get("wifi_versao") or 0)
        wifi_aplicada = int(disp.get("wifi_versao_aplicada") if disp.get("wifi_versao_aplicada") is not None else -1)
        sinal = disp.get("sinal_wifi")

        # 1. Bateria crítica / baixa
        if bat_int is not None and bat_int <= 15:
            tem_alerta_hw = True
            alertas.append({
                "id": f"hw_bat_crit_{mac}",
                "tipo": "bateria_critica",
                "titulo": f"Bateria crítica em {nome}",
                "mensagem": f"Nível em {bat_int}%. Conecte o carregador imediatamente.",
                "lida": False,
                "persistente": True,
                "severidade": "critico",
                "categoria_filtro": "alertas",
                "nivel_bateria": bat_int,
                "status_online": online,
                "dispositivo_id": mac,
                "criada_em": agora,
            })
        elif bat_int is not None and bat_int <= 25:
            tem_alerta_hw = True
            alertas.append({
                "id": f"hw_bat_baixa_{mac}",
                "tipo": "bateria_baixa",
                "titulo": f"Bateria baixa em {nome}",
                "mensagem": f"Nível em {bat_int}%. Recomendado recarregar em breve.",
                "lida": False,
                "persistente": True,
                "severidade": "aviso",
                "categoria_filtro": "alertas",
                "nivel_bateria": bat_int,
                "status_online": online,
                "dispositivo_id": mac,
                "criada_em": agora,
            })

        # 2. Desconectado (> 8 min)
        if not online:
            tem_alerta_hw = True
            alertas.append({
                "id": f"hw_off_{mac}",
                "tipo": "desconectado",
                "titulo": f"{nome} desconectado",
                "mensagem": "Sem comunicação há mais de 8 minutos. Verifique bateria e sinal Wi-Fi.",
                "lida": False,
                "persistente": True,
                "severidade": "critico",
                "categoria_filtro": "alertas",
                "nivel_bateria": bat_int,
                "status_online": False,
                "dispositivo_id": mac,
                "criada_em": agora,
            })

        # 3. Erro Wi-Fi / Sinal fraco / Wi-Fi pendente
        tem_erro_wifi = (wifi_status == "erro" or wifi_status == "erro_decifrar" or bool(wifi_erro))
        if tem_erro_wifi:
            tem_alerta_hw = True
            alertas.append({
                "id": f"hw_wifi_err_{mac}",
                "tipo": "wifi_erro",
                "titulo": f"Erro de Wi-Fi em {nome}",
                "mensagem": wifi_erro or "Falha ao aplicar credenciais de rede. Reconfigure o Wi-Fi.",
                "lida": False,
                "persistente": True,
                "severidade": "critico",
                "categoria_filtro": "alertas",
                "nivel_bateria": bat_int,
                "status_online": online,
                "dispositivo_id": mac,
                "criada_em": agora,
            })
        elif online and isinstance(sinal, (int, float)) and sinal < 0 and sinal < -80:
            tem_alerta_hw = True
            alertas.append({
                "id": f"hw_wifi_fraco_{mac}",
                "tipo": "wifi_fraco",
                "titulo": f"Sinal Wi-Fi fraco em {nome}",
                "mensagem": f"Sinal em {int(sinal)} dBm. Aproxime o aparelho do roteador.",
                "lida": False,
                "persistente": True,
                "severidade": "aviso",
                "categoria_filtro": "alertas",
                "nivel_bateria": bat_int,
                "status_online": online,
                "dispositivo_id": mac,
                "criada_em": agora,
            })
        elif wifi_versao > 0 and wifi_aplicada != wifi_versao:
            alertas.append({
                "id": f"hw_wifi_pend_{mac}",
                "tipo": "wifi_pendente",
                "titulo": f"Wi-Fi pendente em {nome}",
                "mensagem": "Novas redes salvas aguardando sincronização do aparelho.",
                "lida": True,
                "persistente": True,
                "severidade": "info",
                "categoria_filtro": "dispositivo",
                "nivel_bateria": bat_int,
                "status_online": online,
                "dispositivo_id": mac,
                "criada_em": agora,
            })

        # 4. Dispositivo saudável
        if online and not tem_erro_wifi and (bat_int is None or bat_int > 25):
            alertas.append({
                "id": f"hw_ok_{mac}",
                "tipo": "dispositivo",
                "titulo": f"{nome} online",
                "mensagem": "Conectado e sincronizado" + (f" • Bateria {bat_int}%." if bat_int is not None else "."),
                "lida": True,
                "persistente": True,
                "severidade": "sucesso",
                "categoria_filtro": "dispositivo",
                "nivel_bateria": bat_int,
                "status_online": True,
                "dispositivo_id": mac,
                "criada_em": agora,
            })

    resumo = {
        "total": len(disps),
        "online": online_count,
        "offline": len(disps) - online_count,
        "menor_bateria": menor_bat,
    }
    return alertas, resumo, tem_alerta_hw


def _resumo_atividade_hoje(db, uid: str) -> dict | None:
    try:
        regs_hoje = metricas.carregar(db, uid, "dia")
    except Exception:
        return None
    if not regs_hoje:
        return None
    ultimo = max(regs_hoje, key=lambda r: r["_dt"].timestamp())
    return {
        "id": "resumo_atividade_hoje",
        "tipo": "resumo_atividade",
        "titulo": f"Atividade hoje: {len(regs_hoje)} acionamento{'s' if len(regs_hoje) != 1 else ''}",
        "mensagem": f"Último: {ultimo.get('botao_nome') or 'Ação'} ({ultimo.get('categoria_nome') or 'Geral'}) às {ultimo['_dt'].astimezone(metricas.TZ).strftime('%H:%M')}. Toque para ver o histórico.",
        "lida": True,
        "persistente": True,
        "severidade": "info",
        "categoria_filtro": "sistema",
        "criada_em": ultimo["_dt"].isoformat(),
    }


@router.get("")
def listar(
    apenas_nao_lidas: bool = False,
    incluir_hardware: bool = True,
    limite: int = Query(50, ge=1, le=100),
    u=Depends(usuario_atual),
    db=Depends(get_db),
):
    def _obter_doc(s):
        d = s.to_dict() or {}
        tipo = (d.get("tipo") or "sistema").strip().lower()
        criada = d.get("criada_em")
        if not criada:
            if isinstance(d.get("data"), (int, float)):
                criada = datetime.fromtimestamp(d["data"] / 1000.0, tz=timezone.utc).isoformat()
            else:
                criada = s.create_time.isoformat() if s.create_time else agora_iso()
            d["criada_em"] = criada
        return {
            "id": s.id,
            **d,
            "tipo": tipo,
            "persistente": bool(d.get("persistente", False)),
            "severidade": d.get("severidade") or _severidade(tipo),
            "categoria_filtro": d.get("categoria_filtro") or _categoria_filtro(tipo),
        }

    salvas = [
        _obter_doc(s)
        for s in _col(db, u["uid"]).stream()
        if ((s.to_dict() or {}).get("tipo") or "").strip().lower() not in TIPOS_LEGADOS_IGNORADOS
    ]

    alertas_hw: list[dict] = []
    resumo_disp = {"total": 0, "online": 0, "offline": 0, "menor_bateria": None}
    tem_alerta_hw = False
    resumo_hoje = None

    if incluir_hardware:
        alertas_hw, resumo_disp, tem_alerta_hw = _avaliar_dispositivos(db, u["uid"])
        resumo_hoje = _resumo_atividade_hoje(db, u["uid"])

    combinadas = alertas_hw + ([resumo_hoje] if resumo_hoje else []) + salvas

    def _chave_ordem(n: dict):
        critico = 1 if n.get("severidade") == "critico" else 0
        aviso = 1 if n.get("severidade") == "aviso" else 0
        return (critico, aviso, n.get("criada_em") or "")

    combinadas.sort(key=_chave_ordem, reverse=True)
    itens = [n for n in combinadas if not (apenas_nao_lidas and n.get("lida"))][:limite]
    nao_lidas_salvas = sum(1 for n in salvas if not n.get("lida"))

    return {
        "nao_lidas": nao_lidas_salvas,
        "tem_alerta_hardware": tem_alerta_hw,
        "resumo_dispositivos": resumo_disp,
        "itens": itens,
    }


@router.post("/lidas", summary="Marca todas como lidas")
def marcar_todas(u=Depends(usuario_atual), db=Depends(get_db)):
    for s in _col(db, u["uid"]).stream():
        s.reference.update({"lida": True})
    return {"mensagem": "Notificações marcadas como lidas."}


@router.post("/{nid}/lida")
def marcar_lida(nid: str, u=Depends(usuario_atual), db=Depends(get_db)):
    ref = _col(db, u["uid"]).document(nid)
    if not ref.get().exists:
        raise erro(404, "nao_encontrado", "Notificação não encontrada.")
    ref.update({"lida": True})
    return {"id": nid, **ref.get().to_dict()}


@router.delete("/{nid}", status_code=204, summary="Remove uma notificação individual")
def remover_uma(nid: str, u=Depends(usuario_atual), db=Depends(get_db)):
    ref = _col(db, u["uid"]).document(nid)
    if not ref.get().exists:
        raise erro(404, "nao_encontrado", "Notificação não encontrada.")
    ref.delete()


@router.delete("", summary="Limpa todas as notificações")
def limpar(u=Depends(usuario_atual), db=Depends(get_db)):
    for s in list(_col(db, u["uid"]).stream()):
        s.reference.delete()
    return {"mensagem": "Notificações removidas."}
