"""Geração de áudios com vozes neurais humanizadas (Microsoft Edge Neural TTS pt-BR)."""
import io
import uuid
import edge_tts
from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from .. import storage
from ..config import settings
from ..deps import Limitador, erro, get_db, usuario_atual
from ..util import agora_iso

router = APIRouter(prefix="/tts", tags=["TTS (Vozes Humanizadas)"])

VOZES_HUMANIZADAS = [
    {
        "id": "pt-BR-FranciscaNeural",
        "nome": "Francisca",
        "descricao": "Voz feminina natural, suave e acolhedora",
        "genero": "feminino",
        "recomendado": True,
    },
    {
        "id": "pt-BR-AntonioNeural",
        "nome": "Antônio",
        "descricao": "Voz masculina natural, clara e amigável",
        "genero": "masculino",
        "recomendado": True,
    },
]

VOZES_VALIDAS = {v["id"] for v in VOZES_HUMANIZADAS}


class TTSPreviewIn(BaseModel):
    texto: str = Field(min_length=1, max_length=300)
    voz: str = Field(default="pt-BR-FranciscaNeural")


class TTSGerarIn(BaseModel):
    texto: str = Field(min_length=1, max_length=300)
    voz: str = Field(default="pt-BR-FranciscaNeural")
    nome: str | None = Field(default=None, max_length=100)


def _col_midias(db, uid: str):
    return db.collection("usuarios").document(uid).collection("midias")


async def _sintetizar_audio(texto: str, voz: str) -> bytes:
    voz_escolhida = voz if voz in VOZES_VALIDAS else "pt-BR-FranciscaNeural"
    comm = edge_tts.Communicate(texto.strip(), voz_escolhida)
    buffer = io.BytesIO()
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            buffer.write(chunk["data"])
    dados = buffer.getvalue()
    if not dados:
        raise erro(500, "tts_falha", "Não foi possível gerar o áudio sintetizado.")
    return dados


@router.get("/vozes", summary="Lista vozes neurais humanizadas disponíveis")
def listar_vozes():
    return VOZES_HUMANIZADAS


@router.post("/preview", dependencies=[Depends(Limitador(30, 60))], summary="Gera áudio MP3 para prévia em tempo real")
async def preview_audio(dados: TTSPreviewIn):
    audio_bytes = await _sintetizar_audio(dados.texto, dados.voz)
    return Response(
        content=audio_bytes,
        media_type="audio/mpeg",
        headers={
            "Content-Disposition": 'inline; filename="preview_tts.mp3"',
            "Cache-Control": "public, max-age=3600",
        },
    )


@router.post("/gerar", status_code=201, dependencies=[Depends(Limitador(20, 60))], summary="Gera áudio MP3 humanizado e salva como mídia do usuário")
async def gerar_e_salvar_audio(dados: TTSGerarIn, u=Depends(usuario_atual), db=Depends(get_db)):
    import hashlib
    from ..util import filtro

    if len(list(_col_midias(db, u["uid"]).stream())) >= settings.max_midias_por_usuario:
        raise erro(409, "limite_midias", f"Limite de {settings.max_midias_por_usuario} arquivos atingido.")

    audio_bytes = await _sintetizar_audio(dados.texto, dados.voz)
    sha_calc = hashlib.sha256(audio_bytes).hexdigest()
    total_blocos = storage.calcular_total_blocos(len(audio_bytes))

    # Deduplicação por SHA-256 (evita blocos duplicados no Firestore)
    try:
        for snap_ex in _col_midias(db, u["uid"]).where(filter=filtro("sha256", sha_calc)).stream():
            m_ex = snap_ex.to_dict() or {}
            if m_ex.get("tipo") == "audio" and m_ex.get("arquivo"):
                return {"id": snap_ex.id, **{k: v for k, v in m_ex.items() if k != "arquivo"}}
    except Exception:
        pass

    nome_disco, sha = storage.salvar(audio_bytes, ".mp3", db=db)
    nome_limpo = (dados.nome or dados.texto[:30]).strip().replace("/", "_").replace("\\", "_")
    nome_original = f"{nome_limpo}_tts.mp3"

    mid = "aud_" + uuid.uuid4().hex[:16]
    meta = {
        "tipo": "audio",
        "nome_original": nome_original,
        "arquivo": nome_disco,
        "mime": "audio/mpeg",
        "tamanho": len(audio_bytes),
        "sha256": sha,
        "total_blocos": total_blocos,
        "criado_em": agora_iso(),
        "origem": "tts_neural",
        "voz": dados.voz,
        "texto_sintetizado": dados.texto.strip(),
    }
    _col_midias(db, u["uid"]).document(mid).set(meta)

    return {"id": mid, **{k: v for k, v in meta.items() if k != "arquivo"}}
