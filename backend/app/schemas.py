import re
from pydantic import BaseModel, EmailStr, Field, field_validator


_MAC = re.compile(r"^([0-9A-Fa-f]{2}[:\-]?){5}[0-9A-Fa-f]{2}$")


class PerfilIn(BaseModel):
    nome: str | None = Field(default=None, min_length=2, max_length=120)
    notificacoes_ativas: bool | None = None
    modo_escuro: bool | None = None
    tamanho_fonte: int | None = Field(default=None, ge=8, le=20)
    alto_contraste: bool | None = None
    feedback_sonoro: bool | None = None
    audio_cues: bool | None = None
    fotoUrl: str | None = Field(default=None, max_length=1000)
    avatarUrl: str | None = Field(default=None, max_length=1000)
    foto_id: str | None = Field(default=None, max_length=120)


class BotaoIn(BaseModel):
    rotulo: str = Field(min_length=1, max_length=60)
    significado: str | None = Field(default=None, max_length=200)
    ordem: int | None = Field(default=None, ge=0, le=4)
    imagem_id: str | None = None   # id retornado por POST /midias
    imagem: str | None = None
    audio_id: str | None = None
    audio: str | None = None
    tipo_audio: str | None = None
    isPredefined: bool | None = None
    isCustom: bool | None = None


class BotaoUpdate(BaseModel):
    rotulo: str | None = Field(default=None, min_length=1, max_length=60)
    significado: str | None = None
    ordem: int | None = Field(default=None, ge=0, le=4)
    imagem_id: str | None = None   # envie null para remover
    imagem: str | None = None
    audio_id: str | None = None
    audio: str | None = None
    tipo_audio: str | None = None
    isPredefined: bool | None = None
    isCustom: bool | None = None


class CategoriaIn(BaseModel):
    nome: str = Field(min_length=1, max_length=60)
    cor: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    ordem: int | None = Field(default=None, ge=0, le=2)
    imagem_id: str | None = None
    imagem: str | None = None
    audio_id: str | None = None
    audio: str | None = None
    tipo_audio: str | None = None
    emoji: str | None = None


class WifiRedeItemIn(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    senha: str | None = Field(default=None, max_length=63)
    aberta: bool = False


class DispositivoParearIn(BaseModel):
    codigo: str = Field(min_length=6, max_length=6, pattern=r"^[0-9]{6}$")
    nome: str | None = Field(default=None, max_length=80)
    chave_wifi: str | None = Field(default=None, max_length=100)
    redes_reservas: list[WifiRedeItemIn] | None = None


class DispositivoIn(BaseModel):
    mac: str
    nome: str | None = Field(default=None, max_length=80)

    @field_validator("mac")
    @classmethod
    def _mac(cls, v: str) -> str:
        if not _MAC.match(v.strip()):
            raise ValueError("Endereço MAC inválido. Use AA:BB:CC:DD:EE:FF.")
        h = re.sub(r"[^0-9A-Fa-f]", "", v).upper()
        return ":".join(h[i:i + 2] for i in range(0, 12, 2))


class DispositivoUpdate(BaseModel):
    nome: str | None = Field(default=None, min_length=1, max_length=80)
    modo: str | None = Field(default=None, max_length=20)
    volume: int | None = Field(default=None, ge=0, le=100)


class WifiConfigIn(BaseModel):
    redes: list[WifiRedeItemIn] = Field(min_length=1, max_length=4)


class WifiChaveIn(BaseModel):
    chave_wifi: str = Field(min_length=16, max_length=100)


class WifiRedeItemOut(BaseModel):
    ssid: str
    principal: bool


class WifiStatusOut(BaseModel):
    redes: list[WifiRedeItemOut]
    wifi_versao: int
    aplicada: bool
    status: str
    ssid_atual: str | None = None
    remoto_disponivel: bool


class AcionamentoDispositivo(BaseModel):
    botao_id: str
    uid_local: str = Field(min_length=1, max_length=64)
    ha_segundos: int = Field(default=0, ge=0, le=60 * 60 * 24 * 30)


class Telemetria(BaseModel):
    bateria_pct: int | None = Field(default=None, ge=0, le=100)
    nivelBateria: int | None = Field(default=None)
    ip: str | None = Field(default=None, max_length=45)
    firmware: str | None = Field(default=None, max_length=30)
    ssid: str | None = Field(default=None, max_length=32)
    wifi_versao_aplicada: int | None = None
    wifi_status: str | None = None
    sinal_wifi: int | None = Field(default=None, ge=0, le=100)
    statusOnline: bool | None = None
    ultima_sincronizacao: str | None = None


class OrdemIn(BaseModel):
    ids: list[str] = Field(min_length=1)


class AcionamentoApp(BaseModel):
    botao_id: str


_REGRA_SENHA = "A senha deve ter no mínimo 8 caracteres, uma letra maiúscula e um número ou caractere especial."


def validar_senha(v: str) -> str:
    """Mesma regra do formulário de cadastro."""
    if len(v) < 8 or not re.search(r"[A-Z]", v) or not re.search(r'[0-9!@#$%^&*(),.?":{}|<>]', v):
        raise ValueError(_REGRA_SENHA)
    if len(v) > 128:
        raise ValueError("A senha deve ter no máximo 128 caracteres.")
    return v


class CadastroIn(BaseModel):
    nome: str = Field(min_length=2, max_length=120)
    email: EmailStr
    senha: str

    @field_validator("nome")
    @classmethod
    def _nome(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) < 2:
            raise ValueError("Informe um nome válido.")
        return v

    _senha = field_validator("senha")(validar_senha)


class ConfirmarIn(BaseModel):
    email: EmailStr
    codigo: str = Field(pattern=r"^\d{6}$")
    senha: str

    _senha = field_validator("senha")(validar_senha)


class ReenviarIn(BaseModel):
    email: EmailStr
