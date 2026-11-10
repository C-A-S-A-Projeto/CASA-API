"""Única parte que fala com o Firebase (Auth + Firestore)."""
import json
from pathlib import Path

import firebase_admin
from firebase_admin import auth, credentials, firestore

from .config import settings

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_REPO_DIR = _BACKEND_DIR.parent


def _resolver_credencial():
    raw = (settings.firebase_credentials or "").strip()
    if raw.startswith("{"):
        return credentials.Certificate(json.loads(raw))
    if raw:
        p = Path(raw)
        if p.exists():
            return credentials.Certificate(str(p))
        for base in (_BACKEND_DIR, _REPO_DIR):
            cand = base / raw
            if cand.exists():
                return credentials.Certificate(str(cand))
        return credentials.Certificate(raw)
    for padrao in (_BACKEND_DIR / "firebase-credentials.json", _REPO_DIR / "firebase-credentials.json"):
        if padrao.exists():
            return credentials.Certificate(str(padrao))
    return credentials.ApplicationDefault()


def _init() -> None:
    if firebase_admin._apps:
        return
    firebase_admin.initialize_app(_resolver_credencial())


class EmailJaExiste(Exception):
    pass


class FirebaseAuth:
    """Valida o ID token enviado pelo frontend (gerado por signInWithEmailAndPassword)."""

    def verify(self, token: str) -> dict:
        _init()
        return auth.verify_id_token(token)

    def email_existe(self, email: str) -> bool:
        _init()
        try:
            auth.get_user_by_email(email)
            return True
        except auth.UserNotFoundError:
            return False

    def create_user(self, email: str, senha: str, nome: str) -> str:
        """Cria a conta JÁ com e-mail verificado (a verificação foi feita pelo código)."""
        _init()
        try:
            return auth.create_user(email=email, password=senha, display_name=nome, email_verified=True).uid
        except auth.EmailAlreadyExistsError:
            raise EmailJaExiste()

    def delete_user(self, uid: str) -> None:
        _init()
        auth.delete_user(uid)

    def marcar_email_verificado(self, uid: str) -> None:
        _init()
        try:
            auth.update_user(uid, email_verified=True)
        except Exception:
            pass


def firestore_client():
    _init()
    return firestore.client()
