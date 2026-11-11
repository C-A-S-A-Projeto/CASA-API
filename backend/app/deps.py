import time
from collections import defaultdict, deque

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.cloud.firestore_v1.base_query import FieldFilter

from . import firebase
from .config import settings

_bearer = HTTPBearer(auto_error=False)
_auth = firebase.FirebaseAuth()


def get_db():
    return firebase.firestore_client()


def get_auth():
    return _auth


def erro(status: int, codigo: str, mensagem: str):
    return HTTPException(status, {"codigo": codigo, "mensagem": mensagem})


def usuario_atual(
    cred: HTTPAuthorizationCredentials | None = Depends(_bearer),
    fb=Depends(get_auth),
    db=Depends(get_db),
) -> dict:
    """Retorna {uid, email, email_verified} a partir do ID token do Firebase."""
    if not cred:
        raise erro(401, "nao_autenticado", "Faça login para continuar.")
    try:
        c = fb.verify(cred.credentials)
    except Exception:
        raise erro(401, "token_invalido", "Sessão inválida ou expirada. Faça login novamente.")
    if settings.require_email_verified and not c.get("email_verified"):
        if db.collection("usuarios").document(c["uid"]).get().exists:
            if hasattr(fb, "marcar_email_verificado"):
                fb.marcar_email_verificado(c["uid"])
            c["email_verified"] = True
        else:
            raise erro(403, "email_nao_verificado", "Confirme seu e-mail para continuar.")
    return {
        "uid": c["uid"],
        "email": c.get("email"),
        "email_verified": c.get("email_verified", False),
        "nome": c.get("name"),
    }


class Limitador:
    """Limite simples em memória por IP+rota (com vários workers, use Redis ou o proxy)."""
    _hits: dict = defaultdict(deque)

    def __init__(self, maximo: int, janela_s: int = 60):
        self.maximo, self.janela = maximo, janela_s

    def __call__(self, request: Request):
        chave = f"{request.client.host if request.client else '?'}:{request.url.path}"
        agora, fila = time.monotonic(), self._hits[chave]
        while fila and agora - fila[0] > self.janela:
            fila.popleft()
        if len(fila) >= self.maximo:
            raise erro(429, "muitas_requisicoes", "Muitas tentativas. Aguarde um instante e tente de novo.")
        fila.append(agora)


class LimitadorFalhas:
    """Contador de falhas por chave (ex: uid ou ip). Se exceder 'max_falhas' em 'janela_s', lança 429."""
    _falhas: dict = defaultdict(deque)

    @classmethod
    def verificar(cls, chave: str, max_falhas: int = 5, janela_s: int = 600):
        agora, fila = time.monotonic(), cls._falhas[chave]
        while fila and agora - fila[0] > janela_s:
            fila.popleft()
        if len(fila) >= max_falhas:
            raise erro(429, "muitas_tentativas", "Muitas tentativas com erro. Aguarde 10 minutos antes de tentar novamente.")

    @classmethod
    def registrar_falha(cls, chave: str):
        cls._falhas[chave].append(time.monotonic())

    @classmethod
    def resetar(cls, chave: str):
        if chave in cls._falhas:
            cls._falhas[chave].clear()
