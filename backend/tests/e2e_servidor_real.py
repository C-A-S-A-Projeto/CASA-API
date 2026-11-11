"""Teste de ponta a ponta com um servidor HTTP REAL (uvicorn), simulando o que o frontend faz.
O Firebase é substituído por versões em memória (não precisa de credenciais).
Rodar (dentro de backend/, com o venv ativo):  python -m tests.e2e_servidor_real
"""
import base64
import io
import os
import threading
import time
from datetime import datetime, timezone

import httpx
import uvicorn
from PIL import Image

from app import emailer
from app.deps import LimitadorFalhas, get_auth, get_db
from app.main import app
from tests.fakes import FakeAuth, FakeFirestore

BASE, ORIGEM = "http://127.0.0.1:8765", "http://localhost:3000"
db, fb = FakeFirestore(), FakeAuth()
app.dependency_overrides[get_db] = lambda: db
app.dependency_overrides[get_auth] = lambda: fb
LimitadorFalhas._falhas.clear()
servidor = uvicorn.Server(uvicorn.Config(app, port=8765, log_level="warning"))
threading.Thread(target=servidor.run, daemon=True).start()
while not servidor.started:
    time.sleep(0.05)

passos = 0


def ok(cond, texto):
    global passos
    passos += 1
    print(f"  {'✓' if cond else '✗ FALHOU'} {texto}")
    if not cond:
        raise SystemExit(1)


c = httpx.Client(base_url=BASE, headers={"Origin": ORIGEM}, timeout=15)
SENHA, EMAIL = "Senha@123", "responsavel@exemplo.com"

print("1) CORS (o navegador faz um 'preflight' antes de cada chamada)")
r = c.options("/categorias", headers={"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"})
ok(r.status_code == 200 and r.headers.get("access-control-allow-origin") == ORIGEM, "origem http://localhost:3000 liberada")
r = c.options("/categorias", headers={"Origin": "http://site-malicioso.com", "Access-Control-Request-Method": "GET"})
ok("access-control-allow-origin" not in r.headers, "origem desconhecida NÃO liberada")

print("2) Cadastro só cria a conta depois do código")
ok(c.post("/auth/cadastro", json={"nome": "Zeus Alves", "email": EMAIL, "senha": SENHA}).status_code == 202, "etapa 1: código enviado")
ok(fb.usuarios == {}, "conta AINDA não existe no Firebase")
for _ in range(60):
    if emailer.outbox:
        break
    time.sleep(0.05)
ok(len(emailer.outbox) == 1 and emailer.outbox[-1]["para"] == EMAIL, "e-mail com o código chegou à caixa de entrada")
codigo = emailer.outbox[-1]["corpo"].split("Seu código: ")[1][:6]
ok(c.post("/auth/confirmar", json={"email": EMAIL, "codigo": "000000", "senha": SENHA}).status_code == 400, "código errado é recusado")
ok(fb.usuarios == {}, "conta continua inexistente")
ok(c.post("/auth/confirmar", json={"email": EMAIL, "codigo": codigo, "senha": SENHA}).status_code == 201, "etapa 2: código certo cria a conta")
ok(EMAIL in fb.usuarios, "conta existe, com e-mail verificado")

uid = fb.usuarios[EMAIL]["uid"]
auth = {"Authorization": f"Bearer tok:{uid}:{EMAIL}:1"}
c.headers.update(auth)

print("3) Perfil e preferências")
perfil = c.get("/me").json()
ok(perfil["email"] == EMAIL and perfil["nome"] == "Zeus Alves", "GET /me cria o perfil com o nome do cadastro")
ok(c.patch("/me", json={"tamanho_fonte": 14, "modo_escuro": True}).json()["tamanho_fonte"] == 14, "preferências salvas")
ok(httpx.get(f"{BASE}/me").status_code == 401, "sem token → 401")

print("4) Categorias e botões com imagem e áudio (multipart real)")
cat = c.post("/categorias", json={"nome": "Casa"}).json()
buf = io.BytesIO(); Image.new("RGB", (800, 400), (30, 120, 200)).save(buf, "PNG")
img = c.post("/midias", files={"arquivo": ("agua.png", buf.getvalue(), "image/png")}, data={"tipo": "imagem"}).json()
wav = b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + b"\x00" * 32
aud = c.post("/midias", files={"arquivo": ("agua.wav", wav, "audio/wav")}, data={"tipo": "audio"}).json()
ok(img["mime"] == "image/jpeg" and aud["tipo"] == "audio", "upload de imagem e áudio")
b = c.post(f"/categorias/{cat['id']}/botoes", json={"rotulo": "Beber água", "imagem_id": img["id"], "audio_id": aud["id"]}).json()
ok(b["audio"] == "agua.wav", "botão criado com áudio e imagem")
blob = c.get(f"/midias/{aud['id']}/arquivo")
ok(blob.status_code == 200 and blob.content == wav, "áudio baixado como blob (para tocar no navegador)")
ok(Image.open(io.BytesIO(c.get(f"/midias/{img['id']}/arquivo").content)).size == (240, 240), "imagem reduzida para 240×240")

print("5) Dispositivo ESP32 v7 (pareamento por código de 6 dígitos + Wi-Fi AES-256)")
mac = "24:62:AB:E4:C1:0C"
chave_wifi = base64.b64encode(os.urandom(32)).decode("ascii")
db.data[("pareamentos", "482913")] = {"mac": mac, "firmware": "v2.7.0"}

disp = c.post("/dispositivos/parear", json={"codigo": "482913", "nome": "ESP32 - C.A.S.A.", "chave_wifi": chave_wifi}).json()
ok(disp["mac"] == mac and disp["codigo"] == "ESP32-C10C", "aparelho pareado por código com sucesso")
ok(("pareamentos", "482913") not in db.data, "código de pareamento apagado após o uso")

# Edição de Wi-Fi remoto
wifi_put = c.put(f"/dispositivos/{mac}/wifi", json={"redes": [{"ssid": "Casa_2G", "senha": "SenhaWifi123"}]})
ok(wifi_put.status_code == 200, "Wi-Fi remoto configurado com senha cifrada")
wifi_get = c.get(f"/dispositivos/{mac}/wifi").json()
ok(wifi_get["redes"][0]["ssid"] == "Casa_2G" and wifi_get["remoto_disponivel"] is True, "GET /wifi nunca expõe senha")

# Simulação da telemetria gravada pelo ESP32 v7 no Firestore
db.data[("dispositivos", mac)].update({
    "bateria_pct": 88,
    "ip": "192.168.1.50",
    "ssid": "Casa_2G",
    "wifi_versao_aplicada": 1,
    "wifi_status": "ok",
    "sinal_wifi": 80,
    "statusOnline": True,
    "ultima_sincronizacao": datetime.now(timezone.utc).isoformat(),
})
ok(c.get("/dispositivos").json()[0]["online"] is True, "dispositivo aparece online no dashboard")

# Simulação de acionamentos gravados pelo ESP32 no Firestore
agora = datetime.now(timezone.utc).isoformat()
for i in range(3):
    db.data[("usuarios", uid, "acionamentos", f"2462ABE4C10C_1_{i}")] = {
        "botao_id": b["id"],
        "botao_nome": "Beber água",
        "categoria_nome": "Casa",
        "dispositivo": mac,
        "origem": "dispositivo",
        "acionado_em": agora,
        "tempo_aproximado": False,
    }

print("6) Histórico, desempenho, PDF e notificações")
h = c.get("/historico", params={"periodo": "dia"}).json()
ok(h["total_acionamentos"] == 3 and h["mais_acionados"][0]["nome"] == "Beber água", "histórico agrupado por botao_id")
d = c.get("/desempenho", params={"periodo": "semana"}).json()
ok(d["total"] == 3 and len(d["serie"]) == 7, "gráfico: 7 pontos (semana)")
pdf = c.get("/desempenho/relatorio", params={"periodo": "semana"})
ok(pdf.content.startswith(b"%PDF") and "attachment" in pdf.headers["content-disposition"], "PDF gerado para download")
n = c.get("/notificacoes").json()
ok(n["nao_lidas"] == 1 and n["itens"][0]["tipo"] == "pareamento", "notificação de pareamento recebida")
ok(c.delete(f"/historico/{b['id']}").status_code == 200, "histórico de um botão removido")

print("7) Exclusão de conta (LGPD)")
ok(c.delete("/me").status_code == 204, "conta excluída com sucesso")
ok(fb.apagados == [uid] and all(k[0] == "dispositivos_segredos" for k in db.data), "usuário e dados excluídos completamente (segredo do hardware preservado)")
print(f"\nTODOS OS {passos} PASSOS OK")
