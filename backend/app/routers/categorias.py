"""Categorias (limite 3) com seus botões (limite 5).
Persistência e versionamento sincronizados com o firmware v7 do ESP32.
Garante que categorias e botões sempre possuam imagem (240x240 JPEG baseline)
para evitar tela preta nos displays TFT do aparelho.
"""
import uuid

from fastapi import APIRouter, Depends

from .. import storage
from ..config import settings
from ..deps import erro, get_db, usuario_atual
from ..schemas import BotaoIn, BotaoUpdate, CategoriaIn, OrdemIn
from ..util import agora_iso, bump_dispositivos, liberar_midias, slugify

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


def _garantir_imagem(db, uid: str, texto: str, cor: str | None, imagem_id: str | None) -> tuple[str, str]:
    """Se a imagem não for informada, gera automaticamente imagem JPEG Baseline 240x240 com o texto."""
    if imagem_id:
        img_meta = _midia(db, uid, imagem_id, "imagem")
        return imagem_id, (img_meta["nome_original"] if img_meta else "imagem.jpg")

    img_bytes = storage.gerar_imagem_padrao(texto, cor or "#5F7DE3")
    nome_disco, sha = storage.salvar(img_bytes, ".jpg", db=db)
    mid_id = uuid.uuid4().hex[:16]
    nome_original = f"padrao_{slugify(texto)}.jpg"
    meta = {
        "tipo": "imagem",
        "nome_original": nome_original,
        "arquivo": nome_disco,
        "mime": "image/jpeg",
        "tamanho": len(img_bytes),
        "sha256": sha,
        "criado_em": agora_iso(),
    }
    db.collection("usuarios").document(uid).collection("midias").document(mid_id).set(meta)
    return mid_id, nome_original


@router.get("/categorias")
def listar(busca: str | None = None, u=Depends(usuario_atual), db=Depends(get_db)):
    itens = _todas(db, u["uid"])
    if busca:
        itens = [c for c in itens if busca.strip().lower() in c["nome"].lower()]
    return itens


@router.post("/categorias", status_code=201)
def criar(dados: CategoriaIn, u=Depends(usuario_atual), db=Depends(get_db)):
    existentes = _todas(db, u["uid"])
    if len(existentes) >= settings.max_categorias:
        raise erro(409, "limite_categorias", f"Você pode ter no máximo {settings.max_categorias} categorias.")
    if any(c["nome"].lower() == dados.nome.lower() for c in existentes):
        raise erro(409, "categoria_duplicada", "Já existe uma categoria com esse nome.")

    ref = _col(db, u["uid"]).document(uuid.uuid4().hex[:12])
    # Garante imagem_id (requisito do firmware v7 para evitar tela preta)
    img_id, img_nome = _garantir_imagem(db, u["uid"], dados.nome, dados.cor, dados.imagem_id)
    aud = _midia(db, u["uid"], dados.audio_id, "audio")

    doc = {
        "nome": dados.nome,
        "slug": slugify(dados.nome),
        "cor": dados.cor,
        "ordem": len(existentes),
        "imagem_id": img_id,
        "imagem": dados.imagem or img_nome,
        "audio_id": dados.audio_id,
        "audio": dados.audio or (aud["nome_original"] if aud else None),
        "tipo_audio": dados.tipo_audio,
        "emoji": dados.emoji,
        "botoes": [],
    }
    ref.set(doc)
    bump_dispositivos(db, u["uid"])
    return {"id": ref.id, **doc}


@router.patch("/categorias/{cid}")
def renomear(cid: str, dados: CategoriaIn, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    if any(c["id"] != cid and c["nome"].lower() == dados.nome.lower() for c in _todas(db, u["uid"])):
        raise erro(409, "categoria_duplicada", "Já existe uma categoria com esse nome.")
    campos = {"nome": dados.nome, "slug": slugify(dados.nome)}
    if "cor" in dados.model_fields_set:
        campos["cor"] = dados.cor
    if "emoji" in dados.model_fields_set:
        campos["emoji"] = dados.emoji
    if "tipo_audio" in dados.model_fields_set:
        campos["tipo_audio"] = dados.tipo_audio
    if "imagem_id" in dados.model_fields_set:
        img_id, img_nome = _garantir_imagem(db, u["uid"], dados.nome, dados.cor or cat.get("cor"), dados.imagem_id)
        campos["imagem_id"] = img_id
        campos["imagem"] = dados.imagem or img_nome
    elif "imagem" in dados.model_fields_set:
        campos["imagem"] = dados.imagem
    if "audio_id" in dados.model_fields_set:
        campos["audio_id"] = dados.audio_id
        aud = _midia(db, u["uid"], dados.audio_id, "audio")
        campos["audio"] = dados.audio or (aud["nome_original"] if aud else None)
    elif "audio" in dados.model_fields_set:
        campos["audio"] = dados.audio

    ref.update(campos)
    bump_dispositivos(db, u["uid"])
    return {"id": cid, **ref.get().to_dict()}


@router.delete("/categorias/{cid}", status_code=204)
def excluir(cid: str, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    midias = {m for b in cat.get("botoes", []) for m in (b.get("imagem_id"), b.get("audio_id")) if m}
    if cat.get("imagem_id"):
        midias.add(cat["imagem_id"])
    if cat.get("audio_id"):
        midias.add(cat["audio_id"])
    ref.delete()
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
def criar_botao(cid: str, dados: BotaoIn, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    botoes = cat.get("botoes", [])
    if len(botoes) >= settings.max_botoes_por_categoria:
        raise erro(409, "limite_botoes", f"Cada categoria comporta no máximo {settings.max_botoes_por_categoria} botões.")
    rotulo_limpo = dados.rotulo.strip()
    if any(b.get("rotulo", "").strip().lower() == rotulo_limpo.lower() for b in botoes):
        raise erro(409, "botao_duplicado", f"Já existe uma ação com o nome '{rotulo_limpo}' nesta categoria.")

    # Se botão não possui imagem mas possui áudio ou rótulo, gera JPEG 240x240 padrão
    img_id, img_nome = _garantir_imagem(db, u["uid"], rotulo_limpo, cat.get("cor"), dados.imagem_id)
    aud = _midia(db, u["uid"], dados.audio_id, "audio")

    botao = {
        "id": uuid.uuid4().hex[:12],
        "rotulo": rotulo_limpo,
        "significado": dados.significado or rotulo_limpo,
        "imagem_id": img_id,
        "imagem": dados.imagem or img_nome,
        "audio_id": dados.audio_id,
        "audio": dados.audio or (aud["nome_original"] if aud else None),
        "tipo_audio": dados.tipo_audio,
        "ordem": dados.ordem if dados.ordem is not None else len(botoes),
    }
    ref.update({"botoes": botoes + [botao]})
    bump_dispositivos(db, u["uid"])
    return botao


@router.patch("/categorias/{cid}/botoes/{bid}")
def editar_botao(cid: str, bid: str, dados: BotaoUpdate, u=Depends(usuario_atual), db=Depends(get_db)):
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
        if any(x["id"] != bid and x.get("rotulo", "").strip().lower() == novo_rotulo.lower() for x in botoes):
            raise erro(409, "botao_duplicado", f"Já existe uma ação com o nome '{novo_rotulo}' nesta categoria.")
        b["rotulo"] = novo_rotulo
    if "significado" in campos:
        b["significado"] = campos["significado"]
    if "ordem" in campos:
        b["ordem"] = campos["ordem"]

    if "imagem_id" in campos:
        if campos["imagem_id"]:
            m = _midia(db, u["uid"], campos["imagem_id"], "imagem")
            b["imagem_id"] = campos["imagem_id"]
            b["imagem"] = campos.get("imagem") or (m["nome_original"] if m else "imagem.jpg")
        else:
            # Gerar imagem padrão se removeu a existente
            img_id, img_nome = _garantir_imagem(db, u["uid"], b["rotulo"], cat.get("cor"), None)
            b["imagem_id"] = img_id
            b["imagem"] = img_nome
    elif "imagem" in campos:
        b["imagem"] = campos["imagem"]

    if "audio_id" in campos:
        if campos["audio_id"]:
            m = _midia(db, u["uid"], campos["audio_id"], "audio")
            b["audio_id"] = campos["audio_id"]
            b["audio"] = campos.get("audio") or (m["nome_original"] if m else "audio.mp3")
        else:
            b["audio_id"] = None
            b["audio"] = None
    elif "audio" in campos:
        b["audio"] = campos["audio"]

    if "tipo_audio" in campos:
        b["tipo_audio"] = campos["tipo_audio"]

    ref.update({"botoes": botoes})
    bump_dispositivos(db, u["uid"])
    return b


@router.delete("/categorias/{cid}/botoes/{bid}", status_code=204)
def excluir_botao(cid: str, bid: str, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    restantes = [b for b in cat.get("botoes", []) if b["id"] != bid]
    if len(restantes) == len(cat.get("botoes", [])):
        raise erro(404, "nao_encontrado", "Botão não encontrado.")
    removido = next(b for b in cat["botoes"] if b["id"] == bid)
    ref.update({"botoes": restantes})
    bump_dispositivos(db, u["uid"])
    liberar_midias(db, u["uid"], {m for m in (removido.get("imagem_id"), removido.get("audio_id")) if m})


def _ordem_valida(atuais: list[str], novos: list[str], nome: str):
    if sorted(atuais) != sorted(novos):
        raise erro(422, "ordem_invalida", f"A lista deve conter exatamente todos os {nome}, sem repetir.")


@router.put("/categorias/ordem", summary="Reordena as categorias (envie todos os ids na nova ordem)")
def ordenar_categorias(dados: OrdemIn, u=Depends(usuario_atual), db=Depends(get_db)):
    cats = _todas(db, u["uid"])
    _ordem_valida([c["id"] for c in cats], dados.ids, "categorias")
    for pos, cid in enumerate(dados.ids):
        _col(db, u["uid"]).document(cid).update({"ordem": pos})
    bump_dispositivos(db, u["uid"])
    return _todas(db, u["uid"])


@router.put("/categorias/{cid}/botoes/ordem", summary="Reordena os botões de uma categoria")
def ordenar_botoes(cid: str, dados: OrdemIn, u=Depends(usuario_atual), db=Depends(get_db)):
    ref, cat = _carregar(db, u["uid"], cid)
    botoes = cat.get("botoes", [])
    _ordem_valida([b["id"] for b in botoes], dados.ids, "botões")
    por_id = {b["id"]: b for b in botoes}
    novos = [{**por_id[i], "ordem": pos} for pos, i in enumerate(dados.ids)]
    ref.update({"botoes": novos})
    bump_dispositivos(db, u["uid"])
    return novos
