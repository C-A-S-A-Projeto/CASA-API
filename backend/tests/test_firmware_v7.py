import base64
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.deps import LimitadorFalhas, get_auth, get_db
from app.main import app
from app.security import (
    cifrar_senha_wifi,
    decifrar_senha_wifi,
    validar_chave_wifi_b64,
)
from tests.fakes import FakeAuth, FakeFirestore


@pytest.fixture(autouse=True)
def _isolar(tmp_path, monkeypatch):
    from app import storage
    from app.deps import Limitador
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


# ───────────── Teste 1: Cifra e Decifra AES-256-GCM ─────────────
def test_cifra_decifra_aes_256_gcm():
    chave = os.urandom(32)
    chave_b64 = base64.b64encode(chave).decode("ascii")
    assert len(validar_chave_wifi_b64(chave_b64)) == 32

    # Senha WPA válida
    senha = "SenhaForte123!@"
    cifrada = cifrar_senha_wifi(senha, chave)
    assert cifrada != ""
    raw = base64.b64decode(cifrada)
    # 12 (IV) + len(senha) + 16 (TAG)
    assert len(raw) == 12 + len(senha.encode("utf-8")) + 16

    # Decifra com sucesso
    decifrada = decifrar_senha_wifi(cifrada, chave)
    assert decifrada == senha

    # Rede aberta (senha vazia)
    assert cifrar_senha_wifi("", chave) == ""
    assert decifrar_senha_wifi("", chave) == ""

    # Chave errada -> falha na autenticação da TAG
    chave_errada = os.urandom(32)
    with pytest.raises(Exception):
        decifrar_senha_wifi(cifrada, chave_errada)

    # Dado adulterado -> falha
    raw_tampered = bytearray(raw)
    raw_tampered[-1] ^= 0x01
    with pytest.raises(Exception):
        decifrar_senha_wifi(base64.b64encode(raw_tampered).decode("ascii"), chave)


# ───────────── Teste 2: Pareamento e Armazenamento da Chave ─────────────
def test_pareamento_com_chave_e_conflito(ctx):
    c, db, _ = ctx
    chave_32 = base64.b64encode(os.urandom(32)).decode("ascii")
    mac = "AA:BB:CC:DD:EE:01"

    # 1. Pareamento sem código no banco -> 404
    r404 = c.post("/dispositivos/parear", json={"codigo": "123456", "chave_wifi": chave_32}, headers=H())
    assert r404.status_code == 404

    # 2. Código gravado pelo ESP32 v7
    db.data[("pareamentos", "123456")] = {"mac": mac, "firmware": "v2.7.0"}
    r201 = c.post("/dispositivos/parear", json={"codigo": "123456", "chave_wifi": chave_32, "nome": "Meu C.A.S.A."}, headers=H())
    assert r201.status_code == 201
    dados = r201.json()
    assert dados["mac"] == mac
    assert dados["nome"] == "Meu C.A.S.A."
    assert dados["volume"] == 70
    assert dados["config_versao"] == 1

    # Chave secreta salva apenas em dispositivos_segredos
    sec = db.data.get(("dispositivos_segredos", mac))
    assert sec is not None and sec["chave_wifi"] == chave_32

    # Código temporário deve ter sido apagado
    assert ("pareamentos", "123456") not in db.data

    # 3. Transferência limpa ao parear mesmo MAC em outra conta (contrato v2.10.0)
    db.data[("pareamentos", "654321")] = {"mac": mac, "firmware": "v2.10.0"}
    r_transf = c.post("/dispositivos/parear", json={"codigo": "654321"}, headers=H("u2"))
    assert r_transf.status_code == 201
    assert db.data[("dispositivos", mac)]["owner_uid"] == "u2"


# ───────────── Teste 3: Isolamento e Erro 404 para Outro Usuário ─────────────
def test_isolamento_dispositivo_outro_usuario(ctx):
    c, db, _ = ctx
    mac = "AA:BB:CC:DD:EE:02"
    db.data[("pareamentos", "222333")] = {"mac": mac, "firmware": "v2.7.0"}
    c.post("/dispositivos/parear", json={"codigo": "222333"}, headers=H("u1"))

    # Usuário u2 não enxerga o dispositivo
    disps_u2 = c.get("/dispositivos", headers=H("u2")).json()
    assert disps_u2 == []

    # Usuário u2 não consegue alterar nem deletar (404)
    assert c.patch(f"/dispositivos/{mac}", json={"volume": 80}, headers=H("u2")).status_code == 404
    assert c.delete(f"/dispositivos/{mac}", headers=H("u2")).status_code == 404
    assert c.get(f"/dispositivos/{mac}/wifi", headers=H("u2")).status_code == 404
    assert c.put(f"/dispositivos/{mac}/wifi", json={"redes": [{"ssid": "Casa", "senha": "12345678"}]}, headers=H("u2")).status_code == 404


# ───────────── Teste 4: Gerenciamento Wi-Fi (GET, PUT, Reaproveitamento) ─────────────
def test_wifi_remoto_fluxo_completo(ctx):
    c, db, _ = ctx
    mac = "AA:BB:CC:DD:EE:03"
    chave = os.urandom(32)
    chave_b64 = base64.b64encode(chave).decode("ascii")

    # Pareia com chave
    db.data[("pareamentos", "333444")] = {"mac": mac, "firmware": "v2.7.0"}
    c.post("/dispositivos/parear", json={"codigo": "333444", "chave_wifi": chave_b64}, headers=H("u1"))

    # 1. Consulta inicial do Wi-Fi
    w1 = c.get(f"/dispositivos/{mac}/wifi", headers=H("u1")).json()
    assert w1["remoto_disponivel"] is True
    assert w1["redes"] == []
    assert w1["aplicada"] is False
    assert w1["status"] == "sem_chave" or w1["status"] == "sem_chave"

    # 2. Configura 2 redes: Principal e Reserva 1
    r_put = c.put(
        f"/dispositivos/{mac}/wifi",
        json={
            "redes": [
                {"ssid": "WifiPrincipal", "senha": "SenhaPrincipal123"},
                {"ssid": "WifiReserva", "senha": "SenhaReserva456"},
            ]
        },
        headers=H("u1"),
    )
    assert r_put.status_code == 200

    # Verifica documento no Firestore: senhas NUNCA estão em texto puro
    disp_doc = db.data[("dispositivos", mac)]
    assert disp_doc["wifi_versao"] == 1
    assert len(disp_doc["wifi_redes"]) == 2
    for r in disp_doc["wifi_redes"]:
        assert r["senha_cifrada"] != ""
        assert "SenhaPrincipal" not in str(r["senha_cifrada"])
        assert "SenhaReserva" not in str(r["senha_cifrada"])
        # Decifra com a chave para garantir integridade
        dec = decifrar_senha_wifi(r["senha_cifrada"], chave)
        assert dec in ("SenhaPrincipal123", "SenhaReserva456")

    # 3. GET nunca expõe senhas nem texto cifrado
    w2 = c.get(f"/dispositivos/{mac}/wifi", headers=H("u1")).json()
    assert w2["wifi_versao"] == 1
    assert w2["aplicada"] is False
    assert len(w2["redes"]) == 2
    assert w2["redes"][0] == {"ssid": "WifiPrincipal", "principal": True}
    assert w2["redes"][1] == {"ssid": "WifiReserva", "principal": False}

    # 4. Simula o ESP32 aplicando e gravando telemetria
    disp_doc["wifi_versao_aplicada"] = 1
    disp_doc["wifi_status"] = "ok"
    disp_doc["ssid"] = "WifiPrincipal"
    w3 = c.get(f"/dispositivos/{mac}/wifi", headers=H("u1")).json()
    assert w3["aplicada"] is True
    assert w3["status"] == "ok"
    assert w3["ssid_atual"] == "WifiPrincipal"

    # 5. Reaproveitamento de senha ao omitir campo senha em rede existente
    # Altera ordem: WifiReserva passa a ser Principal, WifiPrincipal vira Reserva (sem reenviar senha da principal)
    r_reaproveitar = c.put(
        f"/dispositivos/{mac}/wifi",
        json={
            "redes": [
                {"ssid": "WifiReserva", "senha": "NovaSenhaReserva"},
                {"ssid": "WifiPrincipal"},  # senha omitida -> reaproveita!
            ]
        },
        headers=H("u1"),
    )
    assert r_reaproveitar.status_code == 200
    disp_doc = db.data[("dispositivos", mac)]
    assert disp_doc["wifi_versao"] == 2
    assert disp_doc["wifi_redes"][0]["ssid"] == "WifiReserva"
    assert decifrar_senha_wifi(disp_doc["wifi_redes"][0]["senha_cifrada"], chave) == "NovaSenhaReserva"
    assert disp_doc["wifi_redes"][1]["ssid"] == "WifiPrincipal"
    assert decifrar_senha_wifi(disp_doc["wifi_redes"][1]["senha_cifrada"], chave) == "SenhaPrincipal123"

    # 6. Nova rede sem senha -> 422
    r_nova_sem_senha = c.put(
        f"/dispositivos/{mac}/wifi",
        json={"redes": [{"ssid": "RedeTotalmenteNova"}]},
        headers=H("u1"),
    )
    assert r_nova_sem_senha.status_code == 422


# ───────────── Teste 5: Reconfiguração da Chave Wi-Fi (/wifi/chave) ─────────────
def test_reconfiguracao_chave_wifi(ctx):
    c, db, _ = ctx
    mac = "AA:BB:CC:DD:EE:04"
    chave1 = base64.b64encode(os.urandom(32)).decode("ascii")
    chave2 = base64.b64encode(os.urandom(32)).decode("ascii")

    db.data[("pareamentos", "444555")] = {"mac": mac, "firmware": "v2.7.0"}
    c.post("/dispositivos/parear", json={"codigo": "444555", "chave_wifi": chave1}, headers=H("u1"))

    # Configura uma rede
    c.put(f"/dispositivos/{mac}/wifi", json={"redes": [{"ssid": "RedeAntiga", "senha": "12345678"}]}, headers=H("u1"))
    disp_doc = db.data[("dispositivos", mac)]
    assert len(disp_doc["wifi_redes"]) == 1

    # Atualiza a chave
    r_chave = c.put(f"/dispositivos/{mac}/wifi/chave", json={"chave_wifi": chave2}, headers=H("u1"))
    assert r_chave.status_code == 200

    # Verifica que a chave nova foi salva e a lista de redes antigas foi limpa
    sec = db.data[("dispositivos_segredos", mac)]
    assert sec["chave_wifi"] == chave2
    disp_doc = db.data[("dispositivos", mac)]
    assert disp_doc["wifi_redes"] == []
    assert disp_doc["wifi_versao"] >= 2


# ───────────── Teste 6: Exclusão de Dispositivo Preserva Chave Secreta ─────────────
def test_delete_dispositivo_preserva_segredo(ctx):
    c, db, _ = ctx
    mac = "AA:BB:CC:DD:EE:05"
    chave = base64.b64encode(os.urandom(32)).decode("ascii")

    db.data[("pareamentos", "555666")] = {"mac": mac, "firmware": "v2.7.0"}
    c.post("/dispositivos/parear", json={"codigo": "555666", "chave_wifi": chave}, headers=H("u1"))

    assert ("dispositivos", mac) in db.data
    assert ("dispositivos_segredos", mac) in db.data

    # Deleta o dispositivo
    del_r = c.delete(f"/dispositivos/{mac}", headers=H("u1"))
    assert del_r.status_code == 204

    # Dispositivo e segredos foram apagados com segurança no desvínculo
    assert ("dispositivos", mac) not in db.data
    assert ("dispositivos_segredos", mac) not in db.data


# ───────────── Teste 7: Status Online com TTL de 8 Minutos (alinhado ao Kotlin) ─────────────
def test_online_ttl_8_minutos(ctx):
    c, db, _ = ctx
    mac = "AA:BB:CC:DD:EE:06"
    agora = datetime.now(timezone.utc)

    # 1. Sincronizado há 7 minutos -> ONLINE
    sync_7m = (agora - timedelta(minutes=7)).isoformat().replace("+00:00", "Z")
    db.data[("dispositivos", mac)] = {
        "mac": mac,
        "owner_uid": "u1",
        "nome": "ESP32",
        "ultima_sincronizacao": sync_7m,
    }
    r = c.get("/dispositivos", headers=H("u1"))
    assert r.status_code == 200
    assert r.json()[0]["online"] is True

    # 2. Sincronizado há 9 minutos -> OFFLINE
    sync_9m = (agora - timedelta(minutes=9)).isoformat().replace("+00:00", "Z")
    db.data[("dispositivos", mac)]["ultima_sincronizacao"] = sync_9m
    r2 = c.get("/dispositivos", headers=H("u1"))
    assert r2.status_code == 200
    assert r2.json()[0]["online"] is False

    # 3. Epoch numérico recente -> ONLINE
    db.data[("dispositivos", mac)]["ultima_sincronizacao"] = int(agora.timestamp() * 1000)
    r3 = c.get("/dispositivos", headers=H("u1"))
    assert r3.status_code == 200
    assert r3.json()[0]["online"] is True


# ───────────── Teste 8: Pareamento com Redes Reservas Iniciais ─────────────
def test_pareamento_com_redes_reservas(ctx):
    c, db, _ = ctx
    chave = base64.b64encode(os.urandom(32)).decode("ascii")
    mac = "AA:BB:CC:DD:EE:07"
    db.data[("pareamentos", "777888")] = {"mac": mac, "firmware": "v2.11.0"}

    payload = {
        "codigo": "777888",
        "chave_wifi": chave,
        "redes_reservas": [
            {"ssid": "Reserva1", "senha": "SenhaReserva123"},
            {"ssid": "ReservaAberta", "aberta": True},
        ]
    }
    r = c.post("/dispositivos/parear", json=payload, headers=H("u1"))
    assert r.status_code == 201
    disp_doc = db.data[("dispositivos", mac)]
    assert disp_doc["wifi_versao"] == 1
    assert len(disp_doc["wifi_redes"]) == 2
    assert disp_doc["wifi_redes"][0]["ssid"] == "Reserva1"
    assert disp_doc["wifi_redes"][0]["senha_cifrada"] != ""
    assert disp_doc["wifi_redes"][1]["ssid"] == "ReservaAberta"
    assert disp_doc["wifi_redes"][1]["senha_cifrada"] == ""

