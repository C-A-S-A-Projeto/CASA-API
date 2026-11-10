"""Armazenamento e validação de mídia: imagens viram JPEG 240x240 (telas do ESP32); áudio MP3/WAV.
Persiste os bytes no próprio Firestore (em blocos de 600 KB dentro de arquivos_midia/{nome}/blocos)
com cache local em disco (./uploads), evitando depender do Firebase Storage (que exige plano pago Blaze)
ou de outro banco externo."""
import base64
import hashlib
import io
import uuid
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from .config import settings
from .deps import erro

RAIZ = Path(settings.upload_dir)
TAMANHO_BLOCO = 600 * 1024  # 600 KB (~800 KB em base64, abaixo do limite de 1 MiB por doc do Firestore)


def garantir_pasta() -> None:
    RAIZ.mkdir(parents=True, exist_ok=True)


def caminho(arquivo: str) -> Path:
    p = (RAIZ / arquivo).resolve()
    if RAIZ.resolve() not in p.parents:  # defesa contra path traversal
        raise erro(400, "arquivo_invalido", "Caminho de arquivo inválido.")
    return p


def detectar_audio(dados: bytes) -> tuple[str, str] | None:
    """Valida pelos bytes (não pelo nome/Content-Type enviados pelo cliente)."""
    if dados[:4] == b"RIFF" and dados[8:12] == b"WAVE":
        return "audio/wav", ".wav"
    if dados[:3] == b"ID3" or (len(dados) > 2 and dados[0] == 0xFF and (dados[1] & 0xE0) == 0xE0):
        return "audio/mpeg", ".mp3"
    return None


def processar_imagem(dados: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(dados)) as im:
            if im.format not in {"PNG", "JPEG", "WEBP"}:
                raise erro(415, "formato_nao_suportado", "Use imagens PNG, JPEG ou WEBP.")
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                fundo = Image.new("RGB", im.size, (255, 255, 255))
                fundo.paste(im, mask=im.split()[-1])
                im = fundo
            else:
                im = im.convert("RGB")
            lado = settings.imagem_lado_px
            im = ImageOps.fit(im, (lado, lado), Image.LANCZOS)
            saida = io.BytesIO()
            # Salva forçando Baseline (progressive=False), subsampling 4:2:0 (padrão TJpg_Decoder ESP32) e sem optimize
            im.save(
                saida,
                format="JPEG",
                quality=85,
                optimize=False,
                progressive=False,
                subsampling="4:2:0",
            )
            return saida.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise erro(415, "imagem_invalida", "O arquivo enviado não é uma imagem válida.")


def salvar(dados: bytes, extensao: str, db=None) -> tuple[str, str]:
    garantir_pasta()
    nome = f"{uuid.uuid4().hex}{extensao}"
    sha = hashlib.sha256(dados).hexdigest()
    caminho(nome).write_bytes(dados)

    if db is not None:
        doc_ref = db.collection("arquivos_midia").document(nome)
        total_blocos = (len(dados) + TAMANHO_BLOCO - 1) // TAMANHO_BLOCO
        doc_ref.set({"arquivo": nome, "tamanho": len(dados), "sha256": sha, "total_blocos": total_blocos})
        col_blocos = doc_ref.collection("blocos")
        for idx in range(total_blocos):
            fatia = dados[idx * TAMANHO_BLOCO:(idx + 1) * TAMANHO_BLOCO]
            col_blocos.document(f"{idx:04d}").set({
                "ordem": idx,
                "dados_b64": base64.b64encode(fatia).decode("ascii"),
            })

    return nome, sha


def garantir_arquivo(arquivo: str, db=None) -> Path:
    """Retorna o caminho em disco; se o arquivo não estiver no cache local, restaura do Firestore."""
    p = caminho(arquivo)
    if p.exists():
        return p
    if db is not None:
        doc_ref = db.collection("arquivos_midia").document(arquivo)
        if doc_ref.get().exists:
            blocos = sorted(
                (s.to_dict() for s in doc_ref.collection("blocos").stream()),
                key=lambda b: b.get("ordem", 0),
            )
            if blocos:
                dados = b"".join(base64.b64decode(b["dados_b64"]) for b in blocos)
                garantir_pasta()
                p.write_bytes(dados)
                return p
    raise erro(404, "nao_encontrado", "Arquivo não encontrado.")


def remover(arquivo: str, db=None) -> None:
    try:
        caminho(arquivo).unlink(missing_ok=True)
    except Exception:
        pass
    if db is not None:
        try:
            doc_ref = db.collection("arquivos_midia").document(arquivo)
            for b in doc_ref.collection("blocos").stream():
                b.reference.delete()
            doc_ref.delete()
        except Exception:
            pass
