# CASA-API — Backend Compartilhado (FastAPI + Firebase)

API REST compartilhada do **Projeto C.A.S.A.**, integrada ao **Cloud Firestore**, atendendo simultaneamente o **Frontend Web (`ProjetoCasa`)**, o **App Mobile Android (`FRONT-MOBILE`)** e o dispositivo físico **ESP32 (Firmware v7)**.

---

## 1. Arquitetura do Sistema

```text
ESP32 (v7)  <──REST (Login Anônimo Firebase)──>  Cloud Firestore  <──Admin SDK──>  API FastAPI  <──>  Front Next.js
```

- **ESP32:** O microcontrolador **não** se comunica diretamente com a API FastAPI. Ele lê e grava diretamente no Cloud Firestore por chamadas REST autenticadas via **Firebase Auth Anônimo**.
- **API FastAPI:** Utiliza o Firebase Admin SDK (que bypassa as regras públicas do Firestore) para gerenciar contas de usuário, pareamentos, versionamento de pranchas (`config_versao`), mídias em blocos (`arquivos_midia`), métricas de uso e credenciais Wi-Fi cifradas com **AES-256-GCM**.
- **Frontend Web:** Comunica-se exclusivamente com a API FastAPI autenticado por Token Bearer do Firebase Auth.

---

## 2. Configurações Manuais no Console do Firebase (Obrigatório)

Para que o protótipo funcione de ponta a ponta com o ESP32 real:

1. **Authentication → Sign-in method:**
   - Habilite o provedor **Anônimo (Anonymous)**.
2. **Configurações do Projeto → Geral:**
   - Copie a **Chave de API da Web** do projeto Firebase e configure na constante `FIREBASE_API_KEY` do firmware ESP32 (`casa_firmware_v7.ino`).
3. **Firestore Database → Regras:**
   - Publique o conteúdo do arquivo [`backend/firestore.rules`](file:///E:/CASA/CASA-API/backend/firestore.rules).
   - *Nota:* A coleção `dispositivos_segredos` não possui regras públicas, sendo inacessível ao ESP32 e a clientes anônimos, acessível unicamente pelo Admin SDK.

---

## 3. Como Iniciar a `CASA-API`

### Pré-requisitos
- Python 3.11 a 3.13
- Dependências instaladas (`pip install -r requirements.txt`)
- Arquivo `firebase-credentials.json` na raiz da pasta `backend/`

### Execução
```powershell
cd CASA-API/backend
.\venv\Scripts\activate
python -m uvicorn app.main:app --reload --port 8000
```

- **URL da API:** `http://localhost:8000`
- **Swagger / Docs:** `http://localhost:8000/docs`
- **Healthcheck:** `http://localhost:8000/saude`

---

## 4. Testes Automatizados

Dentro de `CASA-API/backend` (com o ambiente virtual ativo):

```powershell
python -m pytest -q
python -m tests.e2e_servidor_real
```

---

## 5. Roteiro de Teste Manual de Ponta a Ponta com o ESP32 Real

1. **Primeira Inicialização:**
   - Ligue o aparelho virgem ou segure os 3 botões de categoria por 2 segundos.
   - O visor OLED exibirá: `MODO CONFIGURACAO`.
2. **Configuração do Wi-Fi via Web Bluetooth:**
   - No Dashboard da Web (`/dashboard`), clique em **"Adicionar Dispositivo"**.
   - No Passo 2, informe o SSID e senha de uma rede de 2,4 GHz e clique em **"Conectar via Bluetooth"**.
   - O navegador gera a chave AES-256 e envia `{"ssid","pass","key"}` ao ESP32 via BLE em chunks de até 180 bytes.
   - O aparelho reinicia sozinho e conecta ao Wi-Fi.
3. **Pareamento com o Código de 6 Dígitos:**
   - O visor OLED exibirá `Codigo: XXXXXX` (expira em 9–10 min).
   - Digite o código de 6 dígitos no Passo 3 do assistente no site e clique em **"Vincular"**.
   - A API valida o código, cria o documento `dispositivos/{MAC}`, armazena a chave AES em `dispositivos_segredos/{MAC}` e deleta o código.
   - Em ≤ 30 s o aparelho vibra e sai da tela de código, exibindo a tela principal. O Dashboard reflete o status **Online**.
4. **Sincronização de Prancha e Mídias:**
   - Crie ou edite uma categoria com imagem (ou gere a padrão) e áudio (MP3/WAV até 500 KB).
   - Em até 1–2 minutos o ESP32 compara `config_versao`, baixa os blocos e atualiza os displays TFT e o áudio.
5. **Histórico e Acionamentos:**
   - Ao pressionar botões no aparelho, os registros aparecem no histórico em até 1–2 minutos agrupados por `botao_id`.
6. **Wi-Fi Remoto (Múltiplas Redes com Senha Cifrada):**
   - No site, abra os detalhes do aparelho → seção **"Redes Wi-Fi"**.
   - Cadastre uma rede reserva com senha e salve. O status passará de "Aguardando o aparelho" para **"Aplicado no aparelho"** (`status == 'ok'`).
7. **Desvinculação / Exclusão:**
   - Clique em **"Desconectar"** no site. Em ≤ 30 segundos o aparelho esquece o vínculo, limpa a prancha anterior e volta a exibir um novo código no visor OLED.

---

## 6. Documentação Acadêmica (TCC) — Decisões e Limitações do Protótipo

Nas seções do TCC (3.3.3, 3.4.1, 3.4.3, 3.4.4 e 5.4), substitua qualquer menção a `X-Device-Token` pela arquitetura **ESP32 ↔ Firestore ↔ API**, com autenticação anônima do Firebase e regras de segurança.

### Limitações do Protótipo a Registrar no TCC:
1. **Autorização no Firestore:** Como as regras de segurança do Firestore no plano Spark não identificam a qual conta de usuário o aparelho anônimo pertence sem claims customizadas, qualquer token anônimo com acesso ao `uid` consegue listar as categorias daquela conta. Em produção comercial, deve-se utilizar backend emitindo *Custom Tokens* com claim `owner` validada nas regras.
2. **Reivindicação de Pareamento:** Quem conhecer o endereço MAC de um aparelho não pareado enquanto ele estiver emitindo o código poderia tentar forjar o código. O código temporário de 6 dígitos no OLED e a expiração de 10 min mitigam substancialmente o risco no protótipo.
3. **Validação TLS:** A conexão HTTPS no firmware ESP32 utiliza `setInsecure()` para economia de memória RAM e agilidade no protótipo. Para produção comercial, é necessário embutir o pacote de certificados raiz (CA bundle).
4. **Criptografia do BLE:** O envio inicial do Wi-Fi e da chave AES-256 no modo de configuração BLE ocorre em texto aberto no canal Bluetooth básico (sem bonding/PIN BLE). Em ambiente hostil, um sniffer BLE no alcance físico poderia capturar a chave. Em produção, deve-se adotar BLE Secure Connections (LE Secure Connections com PIN/Passkey).
