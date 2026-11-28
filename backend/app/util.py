import re
import unicodedata
from datetime import datetime, timezone
import uuid

from google.cloud.firestore import Increment
from google.cloud.firestore_v1.base_query import FieldFilter


def agora_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(t: str) -> str:
    s = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "categoria"


def filtro(campo: str, valor):
    return FieldFilter(campo, "==", valor)


def bump_dispositivos(db, uid: str) -> None:
    """Avisa os aparelhos do usuário que há conteúdo novo (config_versao + gatilho RTDB por MAC)."""
    from .firebase import rtdb_disparar_flag
    for d in db.collection("dispositivos").where(filter=filtro("owner_uid", uid)).stream():
        d.reference.update({"config_versao": Increment(1)})
        dados = d.to_dict() or {}
        mac = (dados.get("mac") or d.id or "").strip().upper()
        if mac and mac != "DEV-MODE":
            rtdb_disparar_flag(mac)


def notificar(db, uid: str, tipo: str, titulo: str, mensagem: str, dispositivo_id: str | None = None) -> None:
    """Cria uma notificação (respeitando a preferência 'notificacoes_ativas' do usuário)."""
    user = db.collection("usuarios").document(uid)
    snap = user.get()
    if snap.exists and not snap.to_dict().get("notificacoes_ativas", True):
        return
    doc = {
        "tipo": tipo,
        "titulo": titulo,
        "mensagem": mensagem,
        "lida": False,
        "criada_em": agora_iso(),
        "data": int(datetime.now(timezone.utc).timestamp() * 1000),
    }
    if dispositivo_id:
        doc["dispositivoId"] = dispositivo_id
    user.collection("notificacoes").document(uuid.uuid4().hex[:12]).set(doc)


def liberar_midias(db, uid: str, candidatas: set[str]) -> None:
    """Apaga (documento + arquivo em disco e Firestore) as mídias candidatas que nenhum botão usa mais."""
    if not candidatas:
        return
    from . import storage
    usadas = set()
    for c in db.collection("usuarios").document(uid).collection("categorias").stream():
        c_dict = c.to_dict()
        if c_dict.get("imagem_id"):
            usadas.add(c_dict["imagem_id"])
        if c_dict.get("audio_id"):
            usadas.add(c_dict["audio_id"])
        for b in c_dict.get("botoes", []):
            usadas.update(x for x in (b.get("imagem_id"), b.get("audio_id")) if x)
    col = db.collection("usuarios").document(uid).collection("midias")
    for mid in candidatas - usadas:
        snap = col.document(mid).get()
        if snap.exists:
            storage.remover(snap.to_dict().get("arquivo"), db=db)
            col.document(mid).delete()
