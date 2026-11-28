"""Categorias (limite 3) com seus botões (limite 5).
Persistência e versionamento sincronizados com o firmware v7 do ESP32.
Garante que categorias e botões sempre possuam imagem (240x240 JPEG baseline)
para evitar tela preta nos displays TFT do aparelho.
"""
import hashlib
import uuid

from fastapi import APIRouter, Depends

from .. import storage
from ..config import settings
from ..deps import erro, get_db, usuario_atual
from ..schemas import BotaoIn, BotaoUpdate, CategoriaIn, OrdemIn
from ..util import agora_iso, bump_dispositivos, filtro, liberar_midias, slugify

router = APIRouter(tags=["Categorias e botões"])


def _col(db, uid):
    return db.collection("usuarios").document(uid).collection("categorias")


def _carregar(db, uid, cid):
    ref = _col(db, uid).document(cid)
    snap = ref.get()
    if not snap.exists:
        raise erro(404, "nao_encontrado", "Categoria não encontrada.")
    return ref, {"id": cid, **snap.to_dict()}


def _todas(db, uid):
    itens = [{"id": s.id, **s.to_dict()} for s in _col(db, uid).stream()]
    return sorted(itens, key=lambda c: c.get("ordem", 0))


def _fastpath_midia(db, m: dict | None) -> tuple[str, str, int]:
    """Retorna (sha256, arquivo, total_blocos) para fast-path do firmware ESP32 v2.10.0."""
    if not m:
        return "", "", 0
    sha = m.get("sha256") or ""
    arq = m.get("arquivo") or ""
    blocos = int(m.get("total_blocos") or 0)
    if blocos <= 0 and arq:
        try:
            arq_snap = db.collection("arquivos_midia").document(arq).get()
            if arq_snap.exists:
                blocos = int((arq_snap.to_dict() or {}).get("total_blocos") or 0)
        except Exception:
            pass
    if blocos <= 0 and m.get("tamanho"):
        blocos = storage.calcular_total_blocos(int(m["tamanho"]))
    return sha, arq, blocos


def _garantir_imagem(db, uid: str, texto: str, cor: str | None, imagem_id: str | None) -> tuple[str, str, str, str, int]:
    """Retorna (imagem_id, nome_original, sha256, arquivo, total_blocos).
    Se a imagem não for informada, gera JPEG Baseline 240x240 com deduplicação por SHA-256."""
    if imagem_id:
        img_meta = _midia(db, uid, imagem_id, "imagem")
        sha, arq, blocos = _fastpath_midia(db, img_meta)
        nome = (img_meta.get("nome_original") or arq or "imagem.jpg") if img_meta else "imagem.jpg"
        return imagem_id, nome, sha, arq, blocos

    img_bytes = storage.gerar_imagem_padrao(texto, cor or "#5F7DE3")
    sha_calc = hashlib.sha256(img_bytes).hexdigest()
    total_blocos = storage.calcular_total_blocos(len(img_bytes))

    # Reaproveita imagem padrão idêntica já existente por SHA-256
    try:
        for snap_ex in db.collection("usuarios").document(uid).collection("midias").where(filter=filtro("sha256", sha_calc)).stream():
            m_ex = snap_ex.to_dict() or {}
            if m_ex.get("tipo") == "imagem" and m_ex.get("arquivo"):
                sha, arq, blocos = _fastpath_midia(db, m_ex)
                return snap_ex.id, (m_ex.get("nome_original") or arq), sha, arq, (blocos or total_blocos)
    except Exception:
        pass

    nome_disco, sha = storage.salvar(img_bytes, ".jpg", db=db)
    mid_id = "img_" + uuid.uuid4().hex[:16]
    nome_original = f"padrao_{slugify(texto)}.jpg"
    meta = {
        "tipo": "imagem",
        "nome_original": nome_original,
        "arquivo": nome_disco,
        "mime": "image/jpeg",
        "tamanho": len(img_bytes),
        "sha256": sha,
        "total_blocos": total_blocos,
        "criado_em": agora_iso(),
    }
    db.collection("usuarios").document(uid).collection("midias").document(mid_id).set(meta)
    return mid_id, nome_original, sha, nome_disco, total_blocos


@router.get("/categorias")
def listar(busca: str | None = None, u=Depends(usuario_atual), db=Depends(get_db)):
    itens = _todas(db, u["uid"])
    if busca:
        itens = [c for c in itens if busca.strip().lower() in c["nome"].lower()]
    return itens


def _normalizar_rotulo(texto: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", (texto or "").strip().lower()).encode("ascii", "ignore").decode()
    return " ".join(s.split())


def _verificar_unicidade_global_botao(db, uid: str, rotulo: str, ignorar_bid: str | None = None) -> None:
    alvo = _normalizar_rotulo(rotulo)
    if not alvo:
        return
    for c in _todas(db, uid):
        for b in c.get("botoes", []):
            if ignorar_bid and b.get("id") == ignorar_bid:
                continue
            if _normalizar_rotulo(b.get("rotulo", "")) == alvo:
                raise erro(
                    409,
                    "botao_duplicado",
                    f"O botão '{rotulo}' já está vinculado à categoria '{c.get('nome', 'outra')}'. Não é permitido repetir botões entre categorias.",
                )


@router.post("/categorias", status_code=201)
def criar(dados: CategoriaIn, adiar_sync: bool = False, u=Depends(usuario_atual), db=Depends(get_db)):
    existentes = _todas(db, u["uid"])
    if len(existentes) >= settings.max_categorias:
        raise erro(409, "limite_categorias", f"Você pode ter no máximo {settings.max_categorias} categorias.")
    if any(c["nome"].lower() == dados.nome.lower() for c in existentes):
        raise erro(409, "categoria_duplicada", "Já existe uma categoria com esse nome.")

    ref = _col(db, u["uid"]).document(uuid.uuid4().hex[:12])
    img_id, img_nome, img_sha, img_arq, img_blocos = _garantir_imagem(db, u["uid"], dados.nome, dados.cor, dados.imagem_id)
    aud = _midia(db, u["uid"], dados.audio_id, "audio")
    aud_sha, aud_arq, aud_blocos = _fastpath_midia(db, aud)

    doc = {
        "nome": dados.nome,
        "slug": slugify(dados.nome),
        "cor": dados.cor,
        "ordem": dados.ordem if dados.ordem is not None else len(existentes),
        "imagem_id": img_id,
        "imagem": dados.imagem or img_nome,
        "imagem_sha": img_sha,
        "imagem_arquivo": img_arq,
        "imagem_blocos": img_blocos,
        "audio_id": dados.audio_id,
        "audio": dados.audio or (aud.get("nome_original") or aud.get("arquivo") if aud else None),
        "audio_sha": aud_sha,
        "audio_arquivo": aud_arq,
        "audio_blocos": aud_blocos,
        "tipo_audio": dados.tipo_audio,
        "emoji": dados.emoji,
        "botoes": [],
    }
    ref.set(doc)
    if not adiar_sync:
        bump_dispositivos(db, u["uid"])
    return {"id": ref.id, **doc}


@router.patch("/categorias/{cid}")
def renomear(cid: str, dados: CategoriaIn, adiar_sync: bool = False, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    if any(c["id"] != cid and c["nome"].lower() == dados.nome.lower() for c in _todas(db, u["uid"])):
        raise erro(409, "categoria_duplicada", "Já existe uma categoria com esse nome.")
    campos = {"nome": dados.nome, "slug": slugify(dados.nome)}
    if "cor" in dados.model_fields_set:
        campos["cor"] = dados.cor
    if "ordem" in dados.model_fields_set and dados.ordem is not None:
        campos["ordem"] = dados.ordem
    if "emoji" in dados.model_fields_set:
        campos["emoji"] = dados.emoji
    if "tipo_audio" in dados.model_fields_set:
        campos["tipo_audio"] = dados.tipo_audio
    if "imagem_id" in dados.model_fields_set:
        img_id, img_nome, img_sha, img_arq, img_blocos = _garantir_imagem(
            db, u["uid"], dados.nome, dados.cor or cat.get("cor"), dados.imagem_id
        )
        campos["imagem_id"] = img_id
        campos["imagem"] = dados.imagem or img_nome
        campos["imagem_sha"] = img_sha
        campos["imagem_arquivo"] = img_arq
        campos["imagem_blocos"] = img_blocos
    elif "imagem" in dados.model_fields_set:
        campos["imagem"] = dados.imagem
    if "audio_id" in dados.model_fields_set:
        campos["audio_id"] = dados.audio_id
        aud = _midia(db, u["uid"], dados.audio_id, "audio")
        aud_sha, aud_arq, aud_blocos = _fastpath_midia(db, aud)
        campos["audio"] = dados.audio or ((aud.get("nome_original") or aud.get("arquivo")) if aud else None)
        campos["audio_sha"] = aud_sha
        campos["audio_arquivo"] = aud_arq
        campos["audio_blocos"] = aud_blocos
    elif "audio" in dados.model_fields_set:
        campos["audio"] = dados.audio

    ref.update(campos)
    if not adiar_sync:
        bump_dispositivos(db, u["uid"])
    return {"id": cid, **ref.get().to_dict()}


@router.delete("/categorias/{cid}", status_code=204)
def excluir(cid: str, adiar_sync: bool = False, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    midias = {m for b in cat.get("botoes", []) for m in (b.get("imagem_id"), b.get("audio_id")) if m}
    if cat.get("imagem_id"):
        midias.add(cat["imagem_id"])
    if cat.get("audio_id"):
        midias.add(cat["audio_id"])
    ref.delete()
    if not adiar_sync:
        bump_dispositivos(db, u["uid"])
    liberar_midias(db, u["uid"], midias)


def _midia(db, uid: str, mid: str | None, tipo: str) -> dict | None:
    if mid is None:
        return None
    snap = db.collection("usuarios").document(uid).collection("midias").document(mid).get()
    if not snap.exists:
        raise erro(422, "midia_invalida", "Arquivo de mídia não encontrado. Envie-o primeiro em POST /midias.")
    m = snap.to_dict()
    if m["tipo"] != tipo:
        raise erro(422, "midia_tipo_errado", f"O arquivo informado não é do tipo '{tipo}'.")
    return m


@router.post("/categorias/{cid}/botoes", status_code=201)
def criar_botao(cid: str, dados: BotaoIn, adiar_sync: bool = False, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    botoes = cat.get("botoes", [])
    if len(botoes) >= settings.max_botoes_por_categoria:
        raise erro(409, "limite_botoes", f"Cada categoria comporta no máximo {settings.max_botoes_por_categoria} botões.")
    rotulo_limpo = dados.rotulo.strip()
    _verificar_unicidade_global_botao(db, u["uid"], rotulo_limpo)

    # Se botão não possui imagem, gera JPEG 240x240 padrão com deduplicação e fast-path
    img_id, img_nome, img_sha, img_arq, img_blocos = _garantir_imagem(db, u["uid"], rotulo_limpo, cat.get("cor"), dados.imagem_id)
    aud = _midia(db, u["uid"], dados.audio_id, "audio")
    aud_sha, aud_arq, aud_blocos = _fastpath_midia(db, aud)

    botao = {
        "id": uuid.uuid4().hex[:12],
        "rotulo": rotulo_limpo,
        "significado": dados.significado or rotulo_limpo,
        "imagem_id": img_id,
        "imagem": dados.imagem or img_nome,
        "imagem_sha": img_sha,
        "imagem_arquivo": img_arq,
        "imagem_blocos": img_blocos,
        "audio_id": dados.audio_id,
        "audio": dados.audio or ((aud.get("nome_original") or aud.get("arquivo")) if aud else None),
        "audio_sha": aud_sha,
        "audio_arquivo": aud_arq,
        "audio_blocos": aud_blocos,
        "tipo_audio": dados.tipo_audio,
        "ordem": dados.ordem if dados.ordem is not None else len(botoes),
        "isPredefined": bool(dados.isPredefined) if dados.isPredefined is not None else False,
        "isCustom": bool(dados.isCustom) if dados.isCustom is not None else (not bool(dados.isPredefined)),
    }
    ref.update({"botoes": botoes + [botao]})
    if not adiar_sync:
        bump_dispositivos(db, u["uid"])
    return botao


@router.patch("/categorias/{cid}/botoes/{bid}")
def editar_botao(cid: str, bid: str, dados: BotaoUpdate, adiar_sync: bool = False, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    botoes = cat.get("botoes", [])
    b = next((x for x in botoes if x["id"] == bid), None)
    if not b:
        raise erro(404, "nao_encontrado", "Botão não encontrado.")
    campos = dados.model_dump(exclude_unset=True)
    if "rotulo" in campos:
        if not campos["rotulo"] or not campos["rotulo"].strip():
            raise erro(422, "validacao", "O rótulo não pode ser vazio.")
        novo_rotulo = " ".join(campos["rotulo"].split())
        _verificar_unicidade_global_botao(db, u["uid"], novo_rotulo, ignorar_bid=bid)
        b["rotulo"] = novo_rotulo
    if "significado" in campos:
        b["significado"] = campos["significado"]
    if "ordem" in campos:
        b["ordem"] = campos["ordem"]
    if "isPredefined" in campos and campos["isPredefined"] is not None:
        b["isPredefined"] = bool(campos["isPredefined"])
    if "isCustom" in campos and campos["isCustom"] is not None:
        b["isCustom"] = bool(campos["isCustom"])

    if "imagem_id" in campos:
        if campos["imagem_id"]:
            m = _midia(db, u["uid"], campos["imagem_id"], "imagem")
            img_sha, img_arq, img_blocos = _fastpath_midia(db, m)
            b["imagem_id"] = campos["imagem_id"]
            b["imagem"] = campos.get("imagem") or ((m.get("nome_original") or img_arq) if m else "imagem.jpg")
            b["imagem_sha"] = img_sha
            b["imagem_arquivo"] = img_arq
            b["imagem_blocos"] = img_blocos
        else:
            img_id, img_nome, img_sha, img_arq, img_blocos = _garantir_imagem(db, u["uid"], b["rotulo"], cat.get("cor"), None)
            b["imagem_id"] = img_id
            b["imagem"] = img_nome
            b["imagem_sha"] = img_sha
            b["imagem_arquivo"] = img_arq
            b["imagem_blocos"] = img_blocos
    elif "imagem" in campos:
        b["imagem"] = campos["imagem"]

    if "audio_id" in campos:
        if campos["audio_id"]:
            m = _midia(db, u["uid"], campos["audio_id"], "audio")
            aud_sha, aud_arq, aud_blocos = _fastpath_midia(db, m)
            b["audio_id"] = campos["audio_id"]
            b["audio"] = campos.get("audio") or ((m.get("nome_original") or aud_arq) if m else "audio.mp3")
            b["audio_sha"] = aud_sha
            b["audio_arquivo"] = aud_arq
            b["audio_blocos"] = aud_blocos
        else:
            b["audio_id"] = None
            b["audio"] = None
            b["audio_sha"] = ""
            b["audio_arquivo"] = ""
            b["audio_blocos"] = 0
    elif "audio" in campos:
        b["audio"] = campos["audio"]

    if "tipo_audio" in campos:
        b["tipo_audio"] = campos["tipo_audio"]

    ref.update({"botoes": botoes})
    if not adiar_sync:
        bump_dispositivos(db, u["uid"])
    return b


@router.delete("/categorias/{cid}/botoes/{bid}", status_code=204)
def excluir_botao(cid: str, bid: str, adiar_sync: bool = False, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    restantes = [b for b in cat.get("botoes", []) if b["id"] != bid]
    if len(restantes) == len(cat.get("botoes", [])):
        raise erro(404, "nao_encontrado", "Botão não encontrado.")
    removido = next(b for b in cat["botoes"] if b["id"] == bid)
    ref.update({"botoes": restantes})
    if not adiar_sync:
        bump_dispositivos(db, u["uid"])
    liberar_midias(db, u["uid"], {m for m in (removido.get("imagem_id"), removido.get("audio_id")) if m})


def _ordem_valida(atuais: list[str], novos: list[str], nome: str):
    if sorted(atuais) != sorted(novos):
        raise erro(422, "ordem_invalida", f"A lista deve conter exatamente todos os {nome}, sem repetir.")


@router.put("/categorias/ordem", summary="Reordena as categorias (envie todos os ids na nova ordem)")
def ordenar_categorias(dados: OrdemIn, adiar_sync: bool = False, u=Depends(usuario_atual), db=Depends(get_db)):
    cats = _todas(db, u["uid"])
    _ordem_valida([c["id"] for c in cats], dados.ids, "categorias")
    for pos, cid in enumerate(dados.ids):
        _col(db, u["uid"]).document(cid).update({"ordem": pos})
    if not adiar_sync:
        bump_dispositivos(db, u["uid"])
    return _todas(db, u["uid"])


@router.put("/categorias/{cid}/botoes/ordem", summary="Reordena os botões de uma categoria")
def ordenar_botoes(cid: str, dados: OrdemIn, adiar_sync: bool = False, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    botoes = cat.get("botoes", [])
    _ordem_valida([b["id"] for b in botoes], dados.ids, "botões")
    por_id = {b["id"]: b for b in botoes}
    novos = [{**por_id[i], "ordem": pos} for pos, i in enumerate(dados.ids)]
    ref.update({"botoes": novos})
    if not adiar_sync:
        bump_dispositivos(db, u["uid"])
    return novos
