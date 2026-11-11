import base64
import hashlib
import os
import secrets
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def gerar_codigo() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_codigo(email: str, codigo: str) -> str:
    """HMAC com segredo do servidor: o código nunca fica gravado em texto puro."""
    import hmac
    from .config import settings
    return hmac.new(settings.secret_key.encode(), f"{email}:{codigo}".encode(), hashlib.sha256).hexdigest()


def codigo_confere(email: str, codigo: str, codigo_hash: str) -> bool:
    import hmac
    return hmac.compare_digest(hash_codigo(email, codigo), codigo_hash)


def validar_chave_wifi_b64(chave_b64: str) -> bytes:
    """Valida se a chave é Base64 válida de exatamente 32 bytes (AES-256)."""
    try:
        dados = base64.b64decode(chave_b64, validate=True)
        if len(dados) != 32:
            raise ValueError("A chave deve ter exatamente 32 bytes.")
        return dados
    except Exception as e:
        raise ValueError(f"Chave Wi-Fi inválida: {e}") from e


def cifrar_senha_wifi(senha: str, chave_bytes: bytes) -> str:
    """Cifra a senha usando AES-256-GCM com IV aleatório de 12 bytes (retorna Base64 de IV + CT + TAG).
    Se senha for vazia (rede aberta), retorna string vazia.
    """
    if not senha:
        return ""
    if len(chave_bytes) != 32:
        raise ValueError("Chave AES deve ter 32 bytes.")
    nonce = os.urandom(12)
    aesgcm = AESGCM(chave_bytes)
    ct = aesgcm.encrypt(nonce, senha.encode("utf-8"), None)
    return base64.b64encode(nonce + ct).decode("ascii")


def decifrar_senha_wifi(senha_cifrada: str, chave_bytes: bytes) -> str:
    """Decifra string Base64 no formato IV(12 bytes) + CT + TAG(16 bytes)."""
    if not senha_cifrada:
        return ""
    if len(chave_bytes) != 32:
        raise ValueError("Chave AES deve ter 32 bytes.")
    raw = base64.b64decode(senha_cifrada)
    if len(raw) < 28:
        raise ValueError("Dados cifrados menores que o tamanho mínimo de IV + TAG.")
    nonce = raw[:12]
    ct_tag = raw[12:]
    aesgcm = AESGCM(chave_bytes)
    return aesgcm.decrypt(nonce, ct_tag, None).decode("utf-8")
