import io
from datetime import datetime, timedelta, timezone
from PIL import Image
import pytest
from fastapi.testclient import TestClient

from app.deps import get_auth, get_db
from app.main import app
from app.util import agora_iso
from tests.fakes import FakeAuth, FakeFirestore


@pytest.fixture(autouse=True)
def _isolar(tmp_path, monkeypatch):
    """Cada teste usa uma pasta de uploads própria e zera o limitador de requisições."""
    from app import storage
    from app.deps import Limitador, LimitadorFalhas
    monkeypatch.setattr(storage, "RAIZ", tmp_path / "uploads")
    Limitador._hits.clear()
    LimitadorFalhas._falhas.clear()


@pytest.fixture()
def ctx():
    db, fb = FakeFirestore(), FakeAuth()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_auth] = lambda: fb
    yield TestClient(app), db, fb
    app.dependency_overrides.clear()


def H(uid="u1", verificado=1):
    return {"Authorization": f"Bearer tok:{uid}:{uid}@exemplo.com:{verificado}"}


def _png():
    b = io.BytesIO()
    Image.new("RGB", (300, 300), color=(100, 150, 200)).save(b, format="PNG")
    return b.getvalue()


def _wav():
    return b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + b"\x00" * 32


def test_auth_exige_token_valido_e_email_verificado(ctx):
    c, *_ = ctx
    assert c.get("/me").status_code == 401
    assert c.get("/me", headers={"Authorization": "Bearer lixo"}).json()["codigo"] == "token_invalido"
    r = c.get("/me", headers=H(verificado=0))
    assert r.status_code == 403 and r.json()["codigo"] == "email_nao_verificado"
    assert c.get("/me", headers=H()).status_code == 200


def test_perfil_criado_no_primeiro_acesso_e_preferencias(ctx):
    c, db, _ = ctx
    p = c.get("/me", headers=H()).json()
    assert p["uid"] == "u1" and p["email"] == "u1@exemplo.com" and p["tamanho_fonte"] == 10
    r = c.patch("/me", json={"nome": "Zeus Alves", "modo_escuro": True, "tamanho_fonte": 14}, headers=H()).json()
    assert r["nome"] == "Zeus Alves" and r["modo_escuro"] is True and r["tamanho_fonte"] == 14
    assert c.patch("/me", json={"tamanho_fonte": 99}, headers=H()).status_code == 422


def test_categorias_e_botoes_com_limites_e_isolamento(ctx):
    c, *_ = ctx
    ids = [c.post("/categorias", json={"nome": n}, headers=H()).json()["id"] for n in ("Escola", "Casa", "Objetos")]
    assert c.post("/categorias", json={"nome": "Quarta"}, headers=H()).json()["codigo"] == "limite_categorias"
    for i in range(5):
        assert c.post(f"/categorias/{ids[0]}/botoes", json={"rotulo": f"B{i}", "audio_nome": "a.mp3"}, headers=H()).status_code == 201
    assert c.post(f"/categorias/{ids[0]}/botoes", json={"rotulo": "x"}, headers=H()).json()["codigo"] == "limite_botoes"
    cats = c.get("/categorias?busca=esc", headers=H()).json()
    assert len(cats) == 1 and len(cats[0]["botoes"]) == 5 and cats[0]["slug"] == "escola"
    bid = cats[0]["botoes"][0]["id"]
    assert c.patch(f"/categorias/{ids[0]}/botoes/{bid}", json={"rotulo": "Novo"}, headers=H()).json()["rotulo"] == "Novo"
    assert c.delete(f"/categorias/{ids[0]}/botoes/{bid}", headers=H()).status_code == 204
    # outro usuário não enxerga nada
    assert c.get("/categorias", headers=H("u2")).json() == []
    assert c.delete(f"/categorias/{ids[0]}", headers=H("u2")).status_code == 404


def test_pareamento_codigo_6_digitos_e_expiracao(ctx):
    c, db, _ = ctx
    # ESP32 grava código de pareamento em pareamentos/654321
    db.data[("pareamentos", "654321")] = {
        "mac": "24:62:AB:E4:C1:0C",
        "criado_em": agora_iso(),
    }
    # Código inexistente -> 404
    assert c.post("/dispositivos/parear", json={"codigo": "000000"}, headers=H()).status_code == 404

    # Código válido -> 201
    res = c.post("/dispositivos/parear", json={"codigo": "654321", "nome": "Meu Aparelho"}, headers=H())
    assert res.status_code == 201
    d = res.json()
    assert d["mac"] == "24:62:AB:E4:C1:0C"
    assert d["nome"] == "Meu Aparelho"
    assert d["config_versao"] == 1
    assert d["volume"] == 70
    assert d["modo"] == "casa"
    assert ("pareamentos", "654321") not in db.data

    # Código expirado (>10 min) -> 404 (genérico para não distinguir de inexistente)
    db.data[("pareamentos", "111222")] = {
        "mac": "AA:BB:CC:DD:EE:FF",
        "_create_time": datetime.now(timezone.utc) - timedelta(minutes=15),
    }
    assert c.post("/dispositivos/parear", json={"codigo": "111222"}, headers=H()).status_code == 404


def test_rate_limit_pareamento(ctx):
    c, db, _ = ctx
    # Tenta 5 vezes com código errado
    for _ in range(5):
        assert c.post("/dispositivos/parear", json={"codigo": "999999"}, headers=H()).status_code == 404
    # A 6ª tentativa deve ser bloqueada por rate limit (429)
    assert c.post("/dispositivos/parear", json={"codigo": "999999"}, headers=H()).status_code == 429


def test_rotas_legadas_device_retornam_410_gone(ctx):
    c, *_ = ctx
    assert c.get("/device/config").status_code == 410
    assert c.post("/device/telemetria", json={}).status_code == 410
    assert c.get("/device/midias/abc").status_code == 410


def test_telemetria_esp32_e_calculo_online(ctx):
    c, db, _ = ctx
    # Pareia dispositivo
    db.data[("pareamentos", "123456")] = {"mac": "24:62:AB:E4:C1:0C", "criado_em": agora_iso()}
    c.post("/dispositivos/parear", json={"codigo": "123456"}, headers=H())

    # ESP32 grava telemetria diretamente no Firestore
    disp_path = ("dispositivos", "24:62:AB:E4:C1:0C")
    db.data[disp_path].update({
        "bateria_pct": 85,
        "ip": "192.168.1.50",
        "firmware": "v6.0.0",
        "ssid": "MinhaRede",
        "sinal_wifi": 90,
        "statusOnline": True,
        "ultima_sincronizacao": agora_iso(),
    })

    disps = c.get("/dispositivos", headers=H()).json()
    assert len(disps) == 1
    d = disps[0]
    assert d["online"] is True
    assert d["bateria_pct"] == 85
    assert d["ip"] == "192.168.1.50"
    assert d["codigo"] == "ESP32-C10C"

    # Se a última sincronização for antiga (>10 min), online deve ser False
    db.data[disp_path]["ultima_sincronizacao"] = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    d_antigo = c.get("/dispositivos", headers=H()).json()[0]
    assert d_antigo["online"] is False


def test_ajuste_volume_e_modo_nao_altera_config_versao(ctx):
    c, db, _ = ctx
    db.data[("pareamentos", "123456")] = {"mac": "24:62:AB:E4:C1:0C", "criado_em": agora_iso()}
    c.post("/dispositivos/parear", json={"codigo": "123456"}, headers=H())

    v_antes = c.get("/dispositivos", headers=H()).json()[0]["config_versao"]
    c.patch("/dispositivos/24:62:AB:E4:C1:0C", json={"volume": 35, "modo": "escola"}, headers=H())
    d_depois = c.get("/dispositivos", headers=H()).json()[0]
    assert d_depois["volume"] == 35
    assert d_depois["modo"] == "escola"
    assert d_depois["config_versao"] == v_antes  # versão inalterada para ajustes de som/modo


def test_categoria_sem_imagem_gera_fallback_automatico(ctx):
    c, db, _ = ctx
    res = c.post("/categorias", json={"nome": "Necessidades", "cor": "#FF5733"}, headers=H())
    assert res.status_code == 201
    cat = res.json()
    assert cat["imagem_id"] is not None  # NUNCA nulo
    assert cat["imagem"].startswith("padrao_necessidades")

    # Verifica que foi salvo em midias e em arquivos_midia
    mid_doc = db.data.get(("usuarios", "u1", "midias", cat["imagem_id"]))
    assert mid_doc is not None
    assert mid_doc["tipo"] == "imagem"
    arq_nome = mid_doc["arquivo"]
    assert ("arquivos_midia", arq_nome) in db.data


def test_upload_midia_blocos_196608_e_reconstituicao(ctx):
    c, db, _ = ctx
    from app import storage
    # Cria dado maior que 196608 bytes (~250 KB)
    tamanho_dados = 250000
    dados_grandes = b"X" * tamanho_dados
    nome, sha = storage.salvar(dados_grandes, ".bin", db=db)

    # Documento de metadados
    meta = db.data.get(("arquivos_midia", nome))
    assert meta is not None
    assert meta["tamanho"] == tamanho_dados
    assert meta["total_blocos"] == 2  # 250000 // 196608 + 1 = 2 blocos

    # Verifica blocos subcoleção
    b0 = db.data.get(("arquivos_midia", nome, "blocos", "0000"))
    b1 = db.data.get(("arquivos_midia", nome, "blocos", "0001"))
    assert b0 is not None and b1 is not None
    assert b0["ordem"] == 0 and b1["ordem"] == 1

    # Remove do disco e garante reconstituição dos blocos no Firestore
    storage.caminho(nome).unlink(missing_ok=True)
    p = storage.garantir_arquivo(nome, db=db)
    assert p.exists() and p.read_bytes() == dados_grandes


def test_acionamentos_esp32_e_historico(ctx):
    c, db, _ = ctx
    cid = c.post("/categorias", json={"nome": "Casa"}, headers=H()).json()["id"]
    agua = c.post(f"/categorias/{cid}/botoes", json={"rotulo": "Água"}, headers=H()).json()["id"]
    tv = c.post(f"/categorias/{cid}/botoes", json={"rotulo": "TV"}, headers=H()).json()["id"]

    # Simula ESP32 gravando acionamentos diretamente no Firestore conforme firmware v6
    agora = agora_iso()
    db.data[("usuarios", "u1", "acionamentos", "2462ABE4C10C_1_1")] = {
        "botao_id": agua,
        "botao_nome": "Água",
        "categoria_nome": "Casa",
        "dispositivo": "24:62:AB:E4:C1:0C",
        "origem": "dispositivo",
        "acionado_em": agora,
        "tempo_aproximado": False,
    }
    db.data[("usuarios", "u1", "acionamentos", "2462ABE4C10C_1_2")] = {
        "botao_id": agua,
        "botao_nome": "Água",
        "categoria_nome": "Casa",
        "dispositivo": "24:62:AB:E4:C1:0C",
        "origem": "dispositivo",
        "acionado_em": agora,
        "tempo_aproximado": False,
    }
    db.data[("usuarios", "u1", "acionamentos", "2462ABE4C10C_1_3")] = {
        "botao_id": tv,
        "botao_nome": "TV",
        "categoria_nome": "Casa",
        "dispositivo": "24:62:AB:E4:C1:0C",
        "origem": "dispositivo",
        "acionado_em": agora,
        "tempo_aproximado": False,
    }

    h = c.get("/historico", headers=H()).json()
    assert h["total_acionamentos"] == 3
    assert h["mais_acionados"][0]["nome"] == "Água" and h["mais_acionados"][0]["total"] == 2
    assert h["menos_acionados"][0]["nome"] == "TV" and h["menos_acionados"][0]["total"] == 1

    # Outro usuário não enxerga histórico
    assert c.get("/historico", headers=H("u2")).json()["total_acionamentos"] == 0


def test_excluir_conta_apaga_tudo(ctx):
    c, db, fb = ctx
    c.post("/categorias", json={"nome": "Casa"}, headers=H())
    db.data[("pareamentos", "123456")] = {"mac": "AA:BB:CC:DD:EE:FF", "criado_em": agora_iso()}
    c.post("/dispositivos/parear", json={"codigo": "123456"}, headers=H())
    c.get("/me", headers=H())
    assert c.delete("/me", headers=H()).status_code == 204
    assert fb.apagados == ["u1"] and db.data == {}


def _semear(db, uid, itens):
    """itens: (botão, categoria, dias_atrás, uid_doc)"""
    for nome, cat, dias, did in itens:
        db.data[("usuarios", uid, "acionamentos", did)] = {
            "botao_id": f"btn_{nome}",
            "botao_nome": nome,
            "categoria_nome": cat,
            "dispositivo": None,
            "origem": "app",
            "acionado_em": (datetime.now(timezone.utc) - timedelta(days=dias, minutes=1)).isoformat(),
            "tempo_aproximado": False,
        }


def test_historico_periodo_busca_e_remocao(ctx):
    c, db, _ = ctx
    _semear(db, "u1", [("Água", "Casa", 0, "a1"), ("Água", "Casa", 0, "a2"), ("Água", "Casa", 3, "a3"),
                       ("TV", "Casa", 0, "t1"), ("Escola", "Rotina", 20, "e1")])
    todos = c.get("/historico", headers=H()).json()
    assert todos["total_acionamentos"] == 5 and todos["mais_acionados"][0]["nome"] == "Água"
    assert todos["mais_acionados"][0]["total"] == 3 and todos["mais_acionados"][0]["data"] in ("Hoje", "Ontem")
    assert c.get("/historico?periodo=dia", headers=H()).json()["total_acionamentos"] == 3
    assert c.get("/historico?periodo=semana", headers=H()).json()["total_acionamentos"] == 4
    assert c.get("/historico?periodo=mes", headers=H()).json()["total_acionamentos"] == 5


def test_desempenho_series_e_pdf(ctx):
    c, db, _ = ctx
    _semear(db, "u1", [("Água", "Casa", 0, "a1"), ("Água", "Casa", 1, "a2")])
    assert len(c.get("/desempenho?periodo=semana", headers=H()).json()["serie"]) == 7
    assert len(c.get("/desempenho?periodo=dia", headers=H()).json()["serie"]) == 24
    assert len(c.get("/desempenho?periodo=mes", headers=H()).json()["serie"]) == 30
    pdf = c.get("/desempenho/relatorio?periodo=semana", headers=H())
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf" and pdf.content.startswith(b"%PDF")
    vazio = c.get("/desempenho/relatorio?periodo=dia", headers=H("u2"))
    assert vazio.status_code == 200 and vazio.content.startswith(b"%PDF")


def test_notificacoes_pareamento_e_preferencia(ctx):
    c, db, _ = ctx
    db.data[("pareamentos", "123456")] = {"mac": "11:22:33:44:55:66", "criado_em": agora_iso()}
    c.post("/dispositivos/parear", json={"codigo": "123456", "nome": "Meu ESP"}, headers=H())
    n = c.get("/notificacoes", headers=H()).json()
    titulos = [item["titulo"] for item in n["itens"]]
    assert n["nao_lidas"] == 1
    assert "Dispositivo Conectado" in titulos
    assert n["tem_alerta_hardware"] is True
    assert c.post("/notificacoes/lidas", headers=H()).status_code == 200
    assert c.get("/notificacoes", headers=H()).json()["nao_lidas"] == 0
    # Exclusão individual de notificação salva
    salva = next(item for item in n["itens"] if not item.get("persistente"))
    assert c.delete(f"/notificacoes/{salva['id']}", headers=H()).status_code == 204


def test_online_ordenacao_url_e_exportacao(ctx):
    c, db, _ = ctx
    db.data[("pareamentos", "123456")] = {"mac": "AA:AA:AA:AA:AA:01", "criado_em": agora_iso()}
    c.post("/dispositivos/parear", json={"codigo": "123456"}, headers=H())
    d = c.get("/dispositivos", headers=H()).json()[0]
    assert d["online"] is False

    ids = [c.post("/categorias", json={"nome": n}, headers=H()).json()["id"] for n in ("A", "B", "C")]
    r = c.put("/categorias/ordem", json={"ids": ids[::-1]}, headers=H())
    assert [x["id"] for x in r.json()] == ids[::-1]
    assert c.put("/categorias/ordem", json={"ids": ids[:2]}, headers=H()).status_code == 422
    bs = [c.post(f"/categorias/{ids[0]}/botoes", json={"rotulo": f"B{i}"}, headers=H()).json()["id"] for i in range(3)]
    r = c.put(f"/categorias/{ids[0]}/botoes/ordem", json={"ids": bs[::-1]}, headers=H())
    assert [b["id"] for b in r.json()] == bs[::-1]

    assert c.patch(f"/categorias/{ids[0]}/botoes/{bs[0]}", json={"rotulo": None}, headers=H()).status_code == 422
    assert c.post(f"/categorias/{ids[0]}/botoes", json={"rotulo": "X", "imagem_id": "naoexiste"}, headers=H()).status_code == 422

    exp = c.get("/me/exportar", headers=H()).json()
    assert len(exp["categorias"]) == 3 and exp["dispositivos"][0]["mac"] == "AA:AA:AA:AA:AA:01"


def test_midia_botao_e_download(ctx):
    c, db, _ = ctx
    cid = c.post("/categorias", json={"nome": "Casa"}, headers=H()).json()["id"]
    img = c.post("/midias", files={"arquivo": ("foto.png", _png(), "image/png")}, headers=H())
    aud = c.post("/midias", files={"arquivo": ("agua.wav", _wav(), "audio/wav")}, headers=H())
    assert img.status_code == 201 and img.json()["tipo"] == "imagem" and img.json()["mime"] == "image/jpeg"
    assert aud.status_code == 201 and aud.json()["tipo"] == "audio"

    baixada = c.get(f"/midias/{img.json()['id']}/arquivo", headers=H())
    assert baixada.status_code == 200 and Image.open(io.BytesIO(baixada.content)).size == (240, 240)
    assert c.get(f"/midias/{img.json()['id']}/arquivo").status_code == 401
    assert c.get(f"/midias/{img.json()['id']}/arquivo", headers=H("u2")).status_code == 404

    b = c.post(f"/categorias/{cid}/botoes", json={"rotulo": "Água", "imagem_id": img.json()["id"], "audio_id": aud.json()["id"]}, headers=H())
    assert b.status_code == 201 and b.json()["audio"] == "agua.wav" and b.json()["imagem"] == "foto.png"

    from app import storage
    antes = len(list(storage.RAIZ.iterdir()))
    assert c.delete(f"/midias/{aud.json()['id']}", headers=H()).status_code == 204
    assert len(list(storage.RAIZ.iterdir())) == antes - 1


def test_excluir_conta_apaga_arquivos_do_disco(ctx):
    c, db, fb = ctx
    from app import storage
    c.post("/midias", files={"arquivo": ("agua.wav", _wav(), "audio/wav")}, headers=H())
    assert len(list(storage.RAIZ.iterdir())) == 1
    assert c.delete("/me", headers=H()).status_code == 204
    assert list(storage.RAIZ.iterdir()) == [] and db.data == {}


def test_excluir_botao_e_categoria_libera_arquivos(ctx):
    c, db, _ = ctx
    from app import storage
    cid = c.post("/categorias", json={"nome": "Casa"}, headers=H()).json()["id"]
    # Como a categoria não tinha imagem, uma imagem padrão 240x240 foi gerada (1 arquivo)
    assert len(list(storage.RAIZ.iterdir())) == 1

    def novo(rotulo, seed):
        wav = _wav() + bytes([seed])
        a = c.post("/midias", files={"arquivo": ("a.wav", wav, "audio/wav")}, headers=H()).json()["id"]
        return c.post(f"/categorias/{cid}/botoes", json={"rotulo": rotulo, "audio_id": a}, headers=H()).json()
    b1, b2 = novo("Água", 1), novo("TV", 2)
    assert len(list(storage.RAIZ.iterdir())) == 5  # 1 imagem da categoria + 2 áudios distintos + 2 imagens padrão dos botões

    assert c.delete(f"/categorias/{cid}/botoes/{b1['id']}", headers=H()).status_code == 204
    assert len(list(storage.RAIZ.iterdir())) == 3  # áudio e imagem padrão do botão 1 apagados
    mids = [m["id"] for m in c.get("/midias", headers=H()).json()]
    assert b2["audio_id"] in mids

    assert c.delete(f"/categorias/{cid}", headers=H()).status_code == 204
    assert list(storage.RAIZ.iterdir()) == [] and c.get("/midias", headers=H()).json() == []


def test_renomear_categoria_preserva_a_cor(ctx):
    c, *_ = ctx
    cid = c.post("/categorias", json={"nome": "Casa", "cor": "#112233"}, headers=H()).json()["id"]
    r = c.patch(f"/categorias/{cid}", json={"nome": "Minha Casa"}, headers=H()).json()
    assert r["nome"] == "Minha Casa" and r["slug"] == "minha-casa" and r["cor"] == "#112233"


def test_perfil_usa_o_nome_informado_no_cadastro(ctx, monkeypatch):
    c, db, fb = ctx
    monkeypatch.setattr("app.config.settings.codigo_reenvio_segundos", 0)
    fb.usuarios["zeus@exemplo.com"] = {"uid": "u9", "nome": "Zeus Silva", "senha": "x", "email_verified": True}
    p = c.get("/me", headers={"Authorization": "Bearer tok:u9:zeus@exemplo.com:1"}).json()
    assert p["nome"] == "Zeus Silva"


def test_sincronizar_firebase_modo_desenvolvedor(ctx, monkeypatch):
    c, db, _ = ctx
    from app.routers import dispositivos
    monkeypatch.setattr(dispositivos, "bump_dispositivos", lambda db_arg, uid: None)

    payload = {
        "modo_desenvolvedor": True,
        "arquivos": {
            "foto1": "ZXhhbXBsZQ==",
            "som1": "c29tX2V4YW1wbGU="
        },
        "controle": {
            "atualizar": True,
            "timestamp": 1700000000
        }
    }
    res = c.post("/dispositivos/sincronizar-firebase", json=payload, headers=H())
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert "foto1" in data["arquivos_sincronizados"]
    assert "som1" in data["arquivos_sincronizados"]
    assert data["modo_desenvolvedor"] is True


def test_alinhamento_kotlin_perfil_unicidade_global_e_analytics_v2(ctx):
    c, db, _ = ctx

    # 1. Perfil persiste alto_contraste, feedback_sonoro, audio_cues e fotoUrl
    p = c.patch(
        "/me",
        json={
            "alto_contraste": True,
            "feedback_sonoro": False,
            "audio_cues": False,
            "fotoUrl": "data:image/jpeg;base64,/9j/4AAQ",
        },
        headers=H(),
    )
    assert p.status_code == 200
    body_p = p.json()
    assert body_p["alto_contraste"] is True
    assert body_p["feedback_sonoro"] is False
    assert body_p["fotoUrl"].startswith("data:image/jpeg")

    # 2. Unicidade global de botões entre categorias
    c1 = c.post("/categorias", json={"nome": "Casa", "ordem": 0}, headers=H()).json()["id"]
    c2 = c.post("/categorias", json={"nome": "Desejos", "ordem": 1}, headers=H()).json()["id"]
    b1 = c.post(f"/categorias/{c1}/botoes", json={"rotulo": "Banheiro", "isPredefined": True}, headers=H())
    assert b1.status_code == 201
    dup_global = c.post(f"/categorias/{c2}/botoes", json={"rotulo": "banheiro"}, headers=H())
    assert dup_global.status_code == 409
    assert dup_global.json()["codigo"] == "botao_duplicado"

    # 3. Analytics v2 (urgência >= 3 em <= 120s, turnos, hardware vs app) + eventos individuais em /historico
    bid = b1.json()["id"]
    for _ in range(3):
        assert c.post("/historico/acionamentos", json={"botao_id": bid}, headers=H()).status_code == 201

    hist = c.get("/historico?periodo=todos", headers=H()).json()
    assert len(hist["eventos"]) == 3
    assert hist["eventos"][0]["origem"] == "app"

    des = c.get("/desempenho?periodo=dia", headers=H()).json()
    assert des["total"] == 3
    assert des["alerta_urgencia"] is not None
    assert des["alerta_urgencia"]["quantidade_seguida"] == 3
    assert des["diversidade_vocabulario"] == 1
    assert len(des["por_turno"]) == 4
    assert des["uso_hardware"]["app"] == 3
    assert des["uso_hardware"]["dispositivo"] == 0

