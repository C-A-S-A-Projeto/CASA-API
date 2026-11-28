"""Armazenamento e validação de mídia para o ESP32 (ST7789 240x240, áudios MP3/WAV).
Persiste os blocos binários no próprio Firestore em:
  arquivos_midia/{arquivo}/blocos/{NNNN} (196608 bytes raw por bloco, Base64 padrão)
com cache local em disco (./uploads).
"""
import base64
import hashlib
import io
import shutil
import subprocess
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

from .config import settings
from .deps import erro

RAIZ = Path(settings.upload_dir)
# Bloco raw de exatamente 196608 bytes (192 KB, múltiplo de 3 para Base64 exato sem padding no meio)
TAMANHO_BLOCO = 196608
MAX_AUDIO_BYTES = 500 * 1024  # 500 KB limite do ESP32


def garantir_pasta() -> None:
    RAIZ.mkdir(parents=True, exist_ok=True)


def caminho(arquivo: str) -> Path:
    p = (RAIZ / arquivo).resolve()
    if RAIZ.resolve() not in p.parents:  # defesa contra path traversal
        raise erro(400, "arquivo_invalido", "Caminho de arquivo inválido.")
    return p


def detectar_audio(dados: bytes) -> tuple[str, str] | None:
    """Valida pelos bytes mágicos."""
    if len(dados) >= 12 and dados[:4] == b"RIFF" and dados[8:12] == b"WAVE":
        return "audio/wav", ".wav"
    if len(dados) >= 3 and (dados[:3] == b"ID3" or (dados[0] == 0xFF and (dados[1] & 0xE0) == 0xE0)):
        return "audio/mpeg", ".mp3"
    if len(dados) >= 4 and dados[:4] == b"OggS":
        return "audio/ogg", ".ogg"
    if len(dados) >= 4 and dados[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm", ".webm"
    if len(dados) >= 12 and dados[4:8] == b"ftyp":
        return "audio/mp4", ".m4a"
    return None


def converter_audio_se_necessario(dados: bytes, ext_original: str) -> tuple[bytes, str, str]:
    """Converte webm/ogg/m4a para MP3 com ganho DSP leve, ou comprime se exceder 500 KB."""
    precisa_converter = ext_original in (".ogg", ".webm", ".m4a") or len(dados) > MAX_AUDIO_BYTES

    if not precisa_converter:
        mime = "audio/wav" if ext_original == ".wav" else "audio/mpeg"
        return dados, mime, ext_original

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        try:
            cmd = [
                ffmpeg_bin,
                "-y",
                "-i", "pipe:0",
                "-af", "volume=1.8,acompressor=threshold=-12dB:ratio=3:attack=10:release=120:makeup=2dB,alimiter=limit=0.95",
                "-ac", "1",             # mono
                "-ar", "22050",         # 22.05 kHz
                "-b:a", "64k",          # 64 kbps MP3
                "-f", "mp3",
                "pipe:1"
            ]
            proc = subprocess.run(cmd, input=dados, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
            saida = proc.stdout
            if saida and len(saida) <= MAX_AUDIO_BYTES:
                return saida, "audio/mpeg", ".mp3"
        except Exception:
            pass

    if ext_original in (".ogg", ".webm", ".m4a"):
        raise erro(415, "formato_audio", "O áudio enviado precisa de conversão para MP3 ou WAV. Certifique-se de que o ffmpeg está instalado no servidor.")
    raise erro(413, "audio_muito_grande", f"O arquivo de áudio excede o limite de 500 KB do ESP32 ({len(dados)} bytes).")


def processar_imagem(dados: bytes) -> bytes:
    """Processa imagem e salva como JPEG Baseline 240x240 sem progressive e 4:2:0."""
    try:
        with Image.open(io.BytesIO(dados)) as im:
            if im.format not in {"PNG", "JPEG", "WEBP", "BMP"}:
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
            im = ImageOps.fit(im, (lado, lado), Image.Resampling.LANCZOS)
            saida = io.BytesIO()
            im.save(
                saida,
                format="JPEG",
                quality=78,
                optimize=False,
                progressive=False,
                subsampling="4:2:0",
            )
            return saida.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise erro(415, "imagem_invalida", "O arquivo enviado não é uma imagem válida.")


def gerar_imagem_padrao(texto: str, cor_hex: str | None = None) -> bytes:
    """Gera uma imagem de fallback JPEG Baseline 240x240 sólida com texto centralizado."""
    lado = settings.imagem_lado_px
    hex_limpo = (cor_hex or "#5F7DE3").lstrip("#")
    if len(hex_limpo) != 6:
        hex_limpo = "5F7DE3"
    try:
        cor_rgb = tuple(int(hex_limpo[i:i+2], 16) for i in (0, 2, 4))
    except ValueError:
        cor_rgb = (95, 125, 227)

    img = Image.new("RGB", (lado, lado), color=cor_rgb)
    draw = ImageDraw.Draw(img)

    # Tenta usar fonte padrão
    try:
        font = ImageFont.load_default()
    except Exception:
        font = None

    # Desenha borda interna sutil
    draw.rectangle([6, 6, lado - 7, lado - 7], outline=(255, 255, 255), width=2)

    # Texto centralizado (limita caracteres)
    rotulo = texto[:18]
    if font and hasattr(draw, "textbbox"):
        bbox = draw.textbbox((0, 0), rotulo, font=font)
        w = bbox[2] - bbox[0]
        h = bbox[3] - bbox[1]
    else:
        w, h = len(rotulo) * 6, 10

    x = max(10, (lado - w) // 2)
    y = (lado - h) // 2
    draw.text((x, y), rotulo, fill=(255, 255, 255), font=font)

    saida = io.BytesIO()
    img.save(
        saida,
        format="JPEG",
        quality=78,
        optimize=False,
        progressive=False,
        subsampling="4:2:0",
    )
    return saida.getvalue()


def calcular_total_blocos(tamanho: int) -> int:
    return max(1, (tamanho + TAMANHO_BLOCO - 1) // TAMANHO_BLOCO)


def salvar(dados: bytes, extensao: str, db=None) -> tuple[str, str]:
    """Salva os bytes em disco e no Firestore em blocos de 196608 bytes (blocos ANTES dos metadados)."""
    garantir_pasta()
    if not extensao.startswith("."):
        extensao = f".{extensao}"
    nome = f"{uuid.uuid4().hex}{extensao}"
    sha = hashlib.sha256(dados).hexdigest()
    caminho(nome).write_bytes(dados)

    if db is not None:
        doc_ref = db.collection("arquivos_midia").document(nome)
        total_blocos = calcular_total_blocos(len(dados))
        col_blocos = doc_ref.collection("blocos")
        for idx in range(total_blocos):
            fatia = dados[idx * TAMANHO_BLOCO : (idx + 1) * TAMANHO_BLOCO]
            col_blocos.document(f"{idx:04d}").set({
                "ordem": idx,
                "dados_b64": base64.b64encode(fatia).decode("ascii"),
            })
        doc_ref.set({
            "arquivo": nome,
            "tamanho": len(dados),
            "sha256": sha,
            "total_blocos": total_blocos,
        })

    return nome, sha


def garantir_arquivo(arquivo: str, db=None) -> Path:
    """Retorna o caminho em disco; se não existir no cache local, remonta a partir dos blocos no Firestore."""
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
