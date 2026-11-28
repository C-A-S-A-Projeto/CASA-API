"""Cálculos de histórico e desempenho (Analytics v2 alinhado ao app Kotlin) a partir de usuarios/{uid}/acionamentos."""
import hashlib
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import settings

TZ = ZoneInfo(settings.timezone)
DIAS = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
CORES_CATEGORIAS = [
    "#2563EB",  # Azul Royal
    "#10B981",  # Esmeralda
    "#F59E0B",  # Âmbar
    "#0EA5E9",  # Azul Claro
    "#F97316",  # Laranja
    "#14B8A6",  # Verde-água
    "#64748B",  # Ardósia
]
URGENCIA_MIN_CLIQUES = 3
URGENCIA_JANELA_SEGUNDOS = 120


def inicio_janela(periodo: str) -> datetime | None:
    """dia = hoje (00h local) · semana = últimos 7 dias · mes = últimos 30 dias · todos = sem limite."""
    dias = {"dia": 0, "semana": 6, "mes": 29}.get(periodo)
    if dias is None:
        return None
    hoje0 = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return (hoje0 - timedelta(days=dias)).astimezone(timezone.utc)


def janela_anterior(periodo: str) -> tuple[datetime, datetime] | None:
    """Retorna (inicio, fim) do período imediatamente anterior equivalente."""
    dias_span = {"dia": 1, "semana": 7, "mes": 30}.get(periodo)
    if dias_span is None:
        return None
    ini_atual = inicio_janela(periodo)
    if not ini_atual:
        return None
    ini_ant = ini_atual - timedelta(days=dias_span)
    return ini_ant, ini_atual


def _dt(valor) -> datetime:
    if isinstance(valor, datetime):
        d = valor
    elif isinstance(valor, (int, float)):
        ts = valor / 1000.0 if valor > 10_000_000_000 else float(valor)
        d = datetime.fromtimestamp(ts, tz=timezone.utc)
    else:
        s = str(valor).strip().replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def colecao(db, uid):
    return db.collection("usuarios").document(uid).collection("acionamentos")


def carregar(db, uid: str, periodo: str, dispositivo: str | None = None, busca: str | None = None) -> list[dict]:
    ini, out = inicio_janela(periodo), []
    disp_norm = dispositivo.strip().upper() if dispositivo else None
    for s in colecao(db, uid).stream():
        a = s.to_dict() or {}
        dt = _dt(a.get("acionado_em") or agora_iso())
        if ini and dt < ini:
            continue
        if disp_norm:
            d_mac = (a.get("dispositivo") or "").strip().upper()
            if d_mac != disp_norm:
                continue
        if busca and busca.strip().lower() not in (a.get("botao_nome") or "").lower():
            continue
        out.append({**a, "_id": s.id, "_dt": dt})
    return out


def carregar_periodo_anterior(db, uid: str, periodo: str, dispositivo: str | None = None) -> list[dict]:
    limites = janela_anterior(periodo)
    if not limites:
        return []
    ini_ant, fim_ant = limites
    disp_norm = dispositivo.strip().upper() if dispositivo else None
    out = []
    for s in colecao(db, uid).stream():
        a = s.to_dict() or {}
        dt = _dt(a.get("acionado_em") or agora_iso())
        if not (ini_ant <= dt < fim_ant):
            continue
        if disp_norm:
            d_mac = (a.get("dispositivo") or "").strip().upper()
            if d_mac != disp_norm:
                continue
        out.append({**a, "_id": s.id, "_dt": dt})
    return out


def agora_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def id_item(chave: str, nome: str, categoria: str) -> str:
    if chave:
        return chave
    return hashlib.sha1(f"{nome}|{categoria}".encode(), usedforsecurity=False).hexdigest()[:12]


def _fmt_data(dt: datetime) -> str:
    local, hoje = dt.astimezone(TZ).date(), datetime.now(TZ).date()
    if local == hoje:
        return "Hoje"
    if local == hoje - timedelta(days=1):
        return "Ontem"
    return local.strftime("%d/%m/%Y")


def _fmt_relativo(dt: datetime) -> str:
    seg = int((datetime.now(timezone.utc) - dt).total_seconds())
    if seg < 90:
        return "Agora"
    if seg < 3600:
        return f"{seg // 60} min atrás"
    if seg < 86400:
        return f"{seg // 3600} h atrás"
    return f"{seg // 86400} d atrás"


def listar_eventos(registros: list[dict], limite: int = 200) -> list[dict]:
    """Retorna lista cronológica individual de acionamentos (mais recentes primeiro)."""
    ordenados = sorted(registros, key=lambda r: r["_dt"].timestamp(), reverse=True)[:limite]
    eventos = []
    for a in ordenados:
        dt_local = a["_dt"].astimezone(TZ)
        origem_raw = (a.get("origem") or "").strip().lower()
        dispositivo = a.get("dispositivo")
        origem = "dispositivo" if (origem_raw == "dispositivo" or bool(dispositivo)) else "app"
        eventos.append({
            "id": a["_id"],
            "botao_id": a.get("botao_id") or "",
            "botao_nome": a.get("botao_nome") or "Ação",
            "categoria_nome": a.get("categoria_nome") or "Geral",
            "origem": origem,
            "dispositivo": dispositivo,
            "acionado_em": a["_dt"].isoformat(),
            "hora": dt_local.strftime("%H:%M"),
            "data": _fmt_data(a["_dt"]),
            "data_completa": dt_local.strftime("%d/%m/%Y às %H:%M"),
            "tempo_aproximado": bool(a.get("tempo_aproximado", False)),
        })
    return eventos


def ranking(registros: list[dict], limite: int) -> dict:
    grupos: dict[str, dict] = {}
    for a in registros:
        b_id = a.get("botao_id") or f"{a.get('botao_nome', '')}|{a.get('categoria_nome', '')}"
        g = grupos.setdefault(b_id, {
            "total": 0,
            "ultimo": a["_dt"],
            "botao_id": a.get("botao_id") or b_id,
            "nome": a.get("botao_nome") or "Ação",
            "categoria": a.get("categoria_nome") or "Geral",
            "tempo_aproximado": False,
        })
        g["total"] += 1
        if a["_dt"] >= g["ultimo"]:
            g["ultimo"] = a["_dt"]
            g["nome"] = a.get("botao_nome") or g["nome"]
            g["categoria"] = a.get("categoria_nome") or g["categoria"]
        if a.get("tempo_aproximado"):
            g["tempo_aproximado"] = True

    itens = []
    for _, g in grupos.items():
        t, ult = g["total"], g["ultimo"]
        itens.append({
            "id": g["botao_id"],
            "botao_id": g["botao_id"],
            "nome": g["nome"],
            "categoria": g["categoria"],
            "total": t,
            "ultimo_acionamento": ult.isoformat(),
            "detalhe": f"{t} {'VEZ' if t == 1 else 'VEZES'} - {_fmt_relativo(ult)}",
            "hora": ult.astimezone(TZ).strftime("%H:%M"),
            "data": _fmt_data(ult),
            "tempo_aproximado": g["tempo_aproximado"],
            "_u": ult,
        })
    itens.sort(key=lambda i: (-i["total"], -i["_u"].timestamp()))
    for i in itens:
        del i["_u"]
    metade = (len(itens) + 1) // 2
    return {
        "total": len(registros),
        "mais": itens[:metade][:limite],
        "menos": list(reversed(itens[metade:]))[:limite],
    }


def _detectar_urgencia(registros: list[dict]) -> dict | None:
    """Detecta >= 3 acionamentos do mesmo botão em janela <= 120s (alerta de insistência/urgência)."""
    por_botao: dict[str, list[dict]] = {}
    for a in registros:
        bid = a.get("botao_id") or a.get("botao_nome") or ""
        if not bid:
            continue
        por_botao.setdefault(bid, []).append(a)

    melhor: dict | None = None
    for bid, lista in por_botao.items():
        if len(lista) < URGENCIA_MIN_CLIQUES:
            continue
        ordenada = sorted(lista, key=lambda x: x["_dt"].timestamp())
        i = 0
        for j in range(len(ordenada)):
            while (ordenada[j]["_dt"] - ordenada[i]["_dt"]).total_seconds() > URGENCIA_JANELA_SEGUNDOS:
                i += 1
            qtd = j - i + 1
            if qtd >= URGENCIA_MIN_CLIQUES:
                dt_ult = ordenada[j]["_dt"]
                if melhor is None or dt_ult > melhor["_dt"]:
                    dt_local = dt_ult.astimezone(TZ)
                    melhor = {
                        "botao_id": bid,
                        "botao_nome": ordenada[j].get("botao_nome") or "Ação",
                        "quantidade_seguida": qtd,
                        "horario": dt_local.strftime("%H:%M"),
                        "data": _fmt_data(dt_ult),
                        "_dt": dt_ult,
                    }
    if melhor:
        del melhor["_dt"]
    return melhor


def _calcular_turnos(locais: list[tuple]) -> list[dict]:
    """Agrupa acionamentos nos 4 turnos locais (Madrugada, Manhã, Tarde, Noite) destacando o pico."""
    faixas = [
        ("Madrugada", "00h–05h", range(0, 6)),
        ("Manhã", "06h–11h", range(6, 12)),
        ("Tarde", "12h–17h", range(12, 18)),
        ("Noite", "18h–23h", range(18, 24)),
    ]
    contagem = [0, 0, 0, 0]
    for item in locais:
        dt_local, _, _, _, tempo_aprox = item
        if tempo_aprox:
            continue
        h = dt_local.hour
        for idx, (_, _, horas) in enumerate(faixas):
            if h in horas:
                contagem[idx] += 1
                break
    max_val = max(contagem) if contagem else 0
    return [
        {
            "name": nome,
            "faixa": faixa,
            "valor": contagem[idx],
            "is_pico": (max_val > 0 and contagem[idx] == max_val),
        }
        for idx, (nome, faixa, _) in enumerate(faixas)
    ]


def desempenho(registros: list[dict], periodo: str, registros_anteriores: list[dict] | None = None) -> dict:
    locais = [
        (
            a["_dt"].astimezone(TZ),
            a.get("botao_id") or a.get("botao_nome") or "acao",
            a.get("botao_nome") or "Ação",
            a.get("categoria_nome") or "Geral",
            bool(a.get("tempo_aproximado", False)),
        )
        for a in registros
    ]
    agora = datetime.now(TZ)
    if periodo == "dia":
        locais_validos = [l for l in locais if not l[4]]
        c = Counter(l[0].hour for l in locais_validos)
        serie, dias = [{"name": f"{h:02d}h", "valor": c.get(h, 0)} for h in range(24)], 1
    elif periodo in ("semana", "mes"):
        n = 7 if periodo == "semana" else 30
        c = Counter(l[0].date() for l in locais)
        lista = [(agora - timedelta(days=i)).date() for i in range(n - 1, -1, -1)]
        serie = [{"name": DIAS[d.weekday()] if n == 7 else d.strftime("%d/%m"), "valor": c.get(d, 0)} for d in lista]
        dias = n
    else:
        c = Counter(l[0].strftime("%Y-%m") for l in locais)
        serie = [{"name": f"{k[5:]}/{k[:4]}", "valor": v} for k, v in sorted(c.items())]
        dias = max(1, (agora.date() - min(l[0] for l in locais).date()).days + 1) if locais else 1

    total = len(locais)
    dias_ativos = len({l[0].date() for l in locais}) if locais else 0
    media_diaria_ativa = round(total / dias_ativos, 1) if dias_ativos > 0 else 0.0
    media_linha_diaria = round(sum(p["valor"] for p in serie) / len(serie), 2) if serie else 0.0

    # Variação percentual vs período anterior equivalente
    variacao_percentual = None
    if periodo != "todos" and registros_anteriores is not None and len(registros_anteriores) > 0:
        ant = len(registros_anteriores)
        variacao_percentual = round(((total - ant) / ant) * 100.0, 1)

    # Categorias com cores consistentes e percentual
    cat_counts = Counter(l[3] for l in locais).most_common()
    cor_por_categoria: dict[str, str] = {}
    por_categoria = []
    for idx, (cat_nome, val) in enumerate(cat_counts):
        cor = CORES_CATEGORIAS[idx % len(CORES_CATEGORIAS)]
        cor_por_categoria[cat_nome] = cor
        pct = round((val / total) * 100.0, 1) if total > 0 else 0.0
        por_categoria.append({"name": cat_nome, "valor": val, "percentual": pct, "cor": cor})

    # Agrupamento por botao_id (mantendo último nome e categoria históricos)
    por_botao: dict[str, dict] = {}
    for a in registros:
        bid = a.get("botao_id") or a.get("botao_nome") or "acao"
        g = por_botao.setdefault(bid, {
            "botao_id": bid,
            "name": a.get("botao_nome") or "Ação",
            "categoria_nome": a.get("categoria_nome") or "Geral",
            "valor": 0,
            "_dt": a["_dt"],
        })
        g["valor"] += 1
        if a["_dt"] >= g["_dt"]:
            g["_dt"] = a["_dt"]
            g["name"] = a.get("botao_nome") or g["name"]
            g["categoria_nome"] = a.get("categoria_nome") or g["categoria_nome"]

    acoes_ordenadas = sorted(por_botao.values(), key=lambda x: (-x["valor"], -x["_dt"].timestamp()))
    top_botoes = [
        {
            "botao_id": x["botao_id"],
            "name": x["name"],
            "categoria_nome": x["categoria_nome"],
            "valor": x["valor"],
            "percentual": round((x["valor"] / total) * 100.0, 1) if total > 0 else 0.0,
            "cor": cor_por_categoria.get(x["categoria_nome"], CORES_CATEGORIAS[0]),
        }
        for x in acoes_ordenadas[:5]
    ]

    acao_mais_usada = (
        {
            "nome": acoes_ordenadas[0]["name"],
            "count": acoes_ordenadas[0]["valor"],
            "percentual": round((acoes_ordenadas[0]["valor"] / total) * 100.0, 1) if total > 0 else 0.0,
        }
        if acoes_ordenadas
        else None
    )
    menos_acionado = (
        {
            "nome": acoes_ordenadas[-1]["name"],
            "count": acoes_ordenadas[-1]["valor"],
        }
        if len(acoes_ordenadas) > 1
        else ({"nome": acoes_ordenadas[0]["name"], "count": acoes_ordenadas[0]["valor"]} if acoes_ordenadas else None)
    )

    # Hardware (ESP32) vs App
    regs_disp = [
        a for a in registros
        if (a.get("origem") or "").strip().lower() == "dispositivo" or bool(a.get("dispositivo"))
    ]
    total_disp = len(regs_disp)
    total_app = total - total_disp
    uso_hardware = {
        "dispositivo": total_disp,
        "app": total_app,
        "percent_dispositivo": round((total_disp / total) * 100.0, 1) if total > 0 else 0.0,
        "percent_app": round((total_app / total) * 100.0, 1) if total > 0 else 0.0,
    }

    # Telemetria de hardware (MAC + último disparo físico)
    ultimo_fisico = max(regs_disp, key=lambda x: x["_dt"].timestamp()) if regs_disp else None
    telemetria_hardware = {
        "mac_ativo": (ultimo_fisico.get("dispositivo") or None) if ultimo_fisico else None,
        "ultimo_disparo_iso": ultimo_fisico["_dt"].isoformat() if ultimo_fisico else None,
        "ultimo_disparo_texto": _fmt_relativo(ultimo_fisico["_dt"]) if ultimo_fisico else "Nenhum disparo físico no período",
    }

    return {
        "periodo": periodo,
        "total": total,
        "tem_dados": total > 0,
        "media_por_dia": round(total / dias, 2),
        "dias_ativos": dias_ativos,
        "media_diaria_ativa": media_diaria_ativa,
        "media_linha_diaria": media_linha_diaria,
        "variacao_percentual": variacao_percentual,
        "acao_mais_usada": acao_mais_usada,
        "menos_acionado": menos_acionado,
        "uso_hardware": uso_hardware,
        "alerta_urgencia": _detectar_urgencia(registros),
        "diversidade_vocabulario": len(por_botao),
        "telemetria_hardware": telemetria_hardware,
        "serie": serie,
        "por_categoria": por_categoria,
        "top_botoes": top_botoes,
        "por_turno": _calcular_turnos(locais),
    }
