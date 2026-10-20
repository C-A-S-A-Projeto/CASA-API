# CASA-API — Backend Compartilhado (FastAPI + Firebase)

API REST compartilhada do **Projeto C.A.S.A.**, responsável por atender simultaneamente o **Frontend Web (`ProjetoCasa`)**, o **App Mobile Android (`FRONT-MOBILE`)** e o dispositivo físico **ESP32**.

---

## 1. Estrutura de Pastas (Repositórios Lado a Lado)

Os 3 repositórios devem ser clonados **lado a lado** dentro de uma mesma pasta raiz (ex.: `CASA/`):

```text
CASA/
├── CASA-API/        # Backend compartilhado (FastAPI)
├── ProjetoCasa/     # Frontend Web (Next.js)
└── FRONT-MOBILE/    # App Mobile Android (Kotlin)
```

### Como clonar os repositórios
Abra o terminal na pasta onde deseja guardar o projeto e execute:

```bash
git clone https://github.com/Projeto-C-A-S-A/CASA-API.git
git clone https://github.com/luanafontenele/ProjetoCasa.git
git clone https://github.com/Projeto-C-A-S-A/FRONT-MOBILE.git
```

---

## 2. Como Configurar e Iniciar a `CASA-API`

### Pré-requisitos
- **Python 3.11 a 3.13** instalado
- Arquivo de chave de serviço do Firebase Admin (`firebase-credentials.json`) gerado no Console do Firebase (*Configurações do Projeto → Contas de serviço → Gerar nova chave privada*).

### Passo a passo
1. Entre na pasta `CASA-API/backend`:
   ```powershell
   cd CASA-API/backend
   ```
2. Crie e ative o ambiente virtual:
   ```powershell
   python -m venv venv
   venv\Scripts\activate
   ```
3. Instale as dependências:
   ```powershell
   python -m pip install -r requirements.txt
   ```
4. Coloque o arquivo `firebase-credentials.json` dentro de `CASA-API/backend/` (ou na raiz `CASA-API/`) e crie o arquivo `.env` a partir do exemplo:
   ```powershell
   copy .env.example .env
   ```
5. Inicie o servidor na porta `8000`:
   ```powershell
   python -m uvicorn main:app --reload --port 8000
   ```
   *(Você também pode rodar esse mesmo comando diretamente da raiz `CASA-API/`).*

- **URL da API:** `http://localhost:8000`
- **Documentação interativa (Swagger):** `http://localhost:8000/docs`
- **Healthcheck:** `http://localhost:8000/saude`

> **Nota sobre o código de 6 dígitos do cadastro:** Sem `SMTP_HOST` configurado no `.env`, o código de confirmação de cadastro é exibido **diretamente no terminal onde o `uvicorn` está rodando**.

> **Nota sobre armazenamento de arquivos (Imagens e Áudios):** As mídias enviadas pelos botões são convertidas (JPEG 240×240 e MP3/WAV) e salvas em blocos **diretamente no Cloud Firestore** (`arquivos_midia`) com cache local em `./uploads`. Não é necessário ativar o Firebase Cloud Storage (plano pago Blaze).

---

## 3. Rodando os Testes Automatizados

Dentro de `CASA-API/backend` (com a `venv` ativa):

```powershell
python -m pytest -q
python -m tests.e2e_servidor_real
```
