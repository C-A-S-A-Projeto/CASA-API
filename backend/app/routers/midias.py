"""Imagens (pictogramas) e áudios dos botões.
Metadados em usuarios/{uid}/midias e binários em arquivos_midia no Firestore (em blocos de 192 KB).
"""
import hashlib
import uuid

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse

from .. import storage
from ..config import settings
from ..deps import Limitador, erro, get_db, usuario_atual
from ..util import agora_iso, bump_dispositivos, filtro

router = APIRouter(prefix="/midias", tags=["Mídias (imagens e áudios)"])


def _col(db, uid):
    return db.collection("usuarios").document(uid).collection("midias")


def _inferir_mime(m: dict) -> str:
    if m.get("mime"):
        return m["mime"]
    arq = (m.get("arquivo") or "").lower()
    if arq.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if arq.endswith(".png"):
        return "image/png"
    if arq.endswith(".webp"):
        return "image/webp"
    if arq.endswith(".wav"):
        return "audio/wav"
    if arq.endswith(".mp3"):
        return "audio/mpeg"
    return "image/jpeg" if m.get("tipo") == "imagem" else "audio/mpeg"


@router.post("", status_code=201, dependencies=[Depends(Limitador(30, 60))],
             summary="Envia imagem (PNG/JPEG/WEBP) ou áudio (MP3/WAV <= 500 KB mono). O tipo é detectado pelo CONTEÚDO")
def enviar(arquivo: UploadFile = File(...), tipo: str | None = Form(default=None),
           u=Depends(usuario_atual), db=Depends(get_db)):
    if tipo not in (None, "imagem", "audio"):
        raise erro(422, "validacao", "O tipo deve ser 'imagem' ou 'audio'.")
    if len(list(_col(db, u["uid"]).stream())) >= settings.max_midias_por_usuario:
        raise erro(409, "limite_midias", f"Limite de {settings.max_midias_por_usuario} arquivos atingido.")

    limite = max(settings.max_imagem_mb, settings.max_audio_mb) * 1024 * 1024
    dados = arquivo.file.read(limite + 1)
    if not dados:
        raise erro(422, "arquivo_vazio", "O arquivo enviado está vazio.")
    if len(dados) > limite:
        raise erro(413, "arquivo_grande", "Arquivo muito grande.")

    audio = storage.detectar_audio(dados)
    if audio and tipo != "imagem":
        # Valida e comprime se necessário (limite ESP32: 500 KB)
        dados, mime, ext = storage.converter_audio_se_necessario(dados, audio[1])
        tipo_final = "audio"
    else:
        if tipo == "audio":
            raise erro(415, "audio_invalido", "Envie um áudio MP3 ou WAV válido.")
        if len(dados) > settings.max_imagem_mb * 1024 * 1024:
            raise erro(413, "arquivo_grande", f"A imagem excede {settings.max_imagem_mb} MB.")
        dados, mime, ext, tipo_final = storage.processar_imagem(dados), "image/jpeg", ".jpg", "imagem"

    # Deduplicação por SHA-256 (consulta single-field sem exigir índice composto)
    sha = hashlib.sha256(dados).hexdigest()
    total_blocos = storage.calcular_total_blocos(len(dados))
    try:
        for snap_ex in _col(db, u["uid"]).where(filter=filtro("sha256", sha)).stream():
            m_ex = snap_ex.to_dict() or {}
            if m_ex.get("tipo") == tipo_final and m_ex.get("arquivo"):
                return {
                    "id": snap_ex.id,
                    "tipo": tipo_final,
                    "nome_original": m_ex.get("nome_original") or m_ex["arquivo"],
                    "mime": _inferir_mime(m_ex),
                    "tamanho": m_ex.get("tamanho", len(dados)),
                    "sha256": sha,
                    "total_blocos": m_ex.get("total_blocos") or total_blocos,
                    "criado_em": m_ex.get("criado_em") or agora_iso(),
                }
    except Exception:
        pass

    nome_disco, sha = storage.salvar(dados, ext, db=db)
    nome = (arquivo.filename or f"arquivo{ext}").replace("\\", "/").split("/")[-1][:255]
    prefixo = "img_" if tipo_final == "imagem" else "aud_"
    mid = prefixo + uuid.uuid4().hex[:16]
    meta = {
        "tipo": tipo_final,
        "nome_original": nome,
        "arquivo": nome_disco,
        "mime": mime,
        "tamanho": len(dados),
        "sha256": sha,
        "total_blocos": total_blocos,
        "criado_em": agora_iso(),
    }
    _col(db, u["uid"]).document(mid).set(meta)
    return {"id": mid, **{k: v for k, v in meta.items() if k != "arquivo"}}


@router.get("")
def listar(tipo: str | None = None, u=Depends(usuario_atual), db=Depends(get_db)):
    itens = [{"id": s.id, **{k: v for k, v in (s.to_dict() or {}).items() if k != "arquivo"}} for s in _col(db, u["uid"]).stream()]
    return [i for i in itens if tipo not in ("imagem", "audio") or i.get("tipo") == tipo]


@router.get("/{mid}/arquivo", summary="Baixa o arquivo (exige o token; no frontend use responseType blob)")
def baixar(mid: str, u=Depends(usuario_atual), db=Depends(get_db)):
    snap = _col(db, u["uid"]).document(mid).get()
    if not snap.exists:
        raise erro(404, "nao_encontrado", "Arquivo não encontrado.")
    m = snap.to_dict() or {}
    arquivo_nome = m.get("arquivo")
    if not arquivo_nome:
        raise erro(404, "nao_encontrado", "Arquivo de mídia sem referência em disco.")
    mime = _inferir_mime(m)
    nome_original = m.get("nome_original") or arquivo_nome
    return FileResponse(storage.garantir_arquivo(arquivo_nome, db=db), media_type=mime, filename=nome_original,
                        content_disposition_type="inline", headers={"X-Content-Type-Options": "nosniff"})


@router.delete("/{mid}", status_code=204, summary="Exclui o arquivo e o remove dos botões que o usavam")
def excluir(mid: str, u=Depends(usuario_atual), db=Depends(get_db)):
    ref = _col(db, u["uid"]).document(mid)
    snap = ref.get()
    if not snap.exists:
        raise erro(404, "nao_encontrado", "Arquivo não encontrado.")
    for s in db.collection("usuarios").document(u["uid"]).collection("categorias").stream():
        cat = s.to_dict() or {}
        botoes, mudou = cat.get("botoes", []), False
        updates = {}
        if cat.get("imagem_id") == mid:
            updates.update({"imagem_id": None, "imagem": None, "imagem_sha": "", "imagem_arquivo": "", "imagem_blocos": 0})
            mudou = True
        if cat.get("audio_id") == mid:
            updates.update({"audio_id": None, "audio": None, "audio_sha": "", "audio_arquivo": "", "audio_blocos": 0})
            mudou = True
        for b in botoes:
            if b.get("imagem_id") == mid:
                b["imagem_id"], b["imagem"] = None, None
                b["imagem_sha"], b["imagem_arquivo"], b["imagem_blocos"] = "", "", 0
                mudou = True
            if b.get("audio_id") == mid:
                b["audio_id"], b["audio"] = None, None
                b["audio_sha"], b["audio_arquivo"], b["audio_blocos"] = "", "", 0
                mudou = True
        if mudou:
            updates["botoes"] = botoes
            s.reference.update(updates)
    storage.remover((snap.to_dict() or {}).get("arquivo", ""), db=db)
    ref.delete()
    bump_dispositivos(db, u["uid"])
