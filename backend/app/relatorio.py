"""Relatório de desempenho em PDF (alinhado ao Analytics v2 do app Kotlin)."""
import io
from datetime import datetime

from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .metricas import TZ

ROTULO = {"dia": "Hoje", "semana": "Últimos 7 dias", "mes": "Últimos 30 dias", "todos": "Todo o período"}


def _tabela(linhas, larguras):
    t = Table(linhas, colWidths=larguras, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2563EB")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F1F5F9")]),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CBD5E1")),
        ("ALIGN", (1, 0), (-1, -1), "CENTER"),
    ]))
    return t


def gerar_pdf(nome: str, periodo: str, d: dict) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        title="Relatório de Desempenho — C.A.S.A.",
        leftMargin=2 * cm,
        rightMargin=2 * cm,
        topMargin=2 * cm,
        bottomMargin=2 * cm,
    )
    st = getSampleStyleSheet()
    tel = d.get("telemetria_hardware") or {}
    uso = d.get("uso_hardware") or {}
    urg = d.get("alerta_urgencia")
    menos = d.get("menos_acionado")

    cabecalho_meta = (
        f"Responsável: <b>{nome}</b><br/>"
        f"Período: <b>{ROTULO.get(periodo, periodo)}</b><br/>"
        f"Gerado em: {datetime.now(TZ).strftime('%d/%m/%Y %H:%M')}"
    )
    if tel.get("mac_ativo"):
        cabecalho_meta += f"<br/>Dispositivo ESP32: <b>{tel['mac_ativo']}</b> (último disparo: {tel.get('ultimo_disparo_texto', '-')})"

    resumo_kpis = (
        f"Total de comunicações: <b>{d['total']}</b> &nbsp;·&nbsp; "
        f"Média/dia ativo: <b>{d.get('media_diaria_ativa', d['media_por_dia'])}</b> ({d.get('dias_ativos', 0)} dias ativos) &nbsp;·&nbsp; "
        f"Vocabulário ativo: <b>{d.get('diversidade_vocabulario', 0)}</b> ações distintas"
    )
    if uso:
        resumo_kpis += (
            f"<br/>Origem: <b>{uso.get('percent_dispositivo', 0)}% Dispositivo físico</b> "
            f"({uso.get('dispositivo', 0)}) &nbsp;·&nbsp; "
            f"<b>{uso.get('percent_app', 0)}% App/Web</b> ({uso.get('app', 0)})"
        )
    if menos:
        resumo_kpis += f"<br/>Botão menos acionado: <b>{menos['nome']}</b> ({menos['count']}x)"

    el = [
        Paragraph("Projeto C.A.S.A. — Relatório de Desempenho", st["Title"]),
        Paragraph(cabecalho_meta, st["Normal"]),
        Spacer(1, 0.4 * cm),
        Paragraph(resumo_kpis, st["Normal"]),
        Spacer(1, 0.3 * cm),
    ]

    if urg:
        el.append(
            Paragraph(
                f"<b>Alerta de Insistência/Urgência:</b> '{urg['botao_nome']}' foi acionado "
                f"<b>{urg['quantidade_seguida']}x seguidas</b> em menos de 2 min ({urg['data']} às {urg['horario']}).",
                st["Normal"],
            )
        )
        el.append(Spacer(1, 0.3 * cm))

    if not d["tem_dados"]:
        el.append(Paragraph("Sem acionamentos registrados no período selecionado.", st["Italic"]))
    else:
        serie, desenho, g = d["serie"], Drawing(480, 190), VerticalBarChart()
        g.x, g.y, g.width, g.height = 30, 30, 430, 145
        g.data = [[p["valor"] for p in serie]]
        g.categoryAxis.categoryNames = [p["name"] for p in serie]
        longa = len(serie) > 12
        g.categoryAxis.labels.fontSize, g.categoryAxis.labels.angle = (6, 45) if longa else (8, 0)
        g.categoryAxis.labels.boxAnchor = "ne" if longa else "n"
        g.valueAxis.valueMin, g.valueAxis.labels.fontSize = 0, 8
        g.bars[0].fillColor = colors.HexColor("#F97316")
        desenho.add(g)
        el += [Paragraph("Acionamentos ao longo do tempo", st["Heading3"]), desenho]

        if d.get("top_botoes"):
            el += [
                Paragraph("Top 5 Ações Mais Acionadas", st["Heading3"]),
                _tabela(
                    [["Ação", "Categoria", "Acionamentos"]]
                    + [[p["name"], p.get("categoria_nome", "-"), p["valor"]] for p in d["top_botoes"]],
                    [6.5 * cm, 5.5 * cm, 3 * cm],
                ),
            ]
        if d.get("por_categoria"):
            el += [
                Paragraph("Distribuição por Categoria", st["Heading3"]),
                _tabela(
                    [["Categoria", "Acionamentos", "%"]]
                    + [[p["name"], p["valor"], f"{p.get('percentual', 0)}%"] for p in d["por_categoria"]],
                    [8 * cm, 4 * cm, 3 * cm],
                ),
            ]
        if d.get("por_turno"):
            el += [
                Paragraph("Padrão de Horários por Turno", st["Heading3"]),
                _tabela(
                    [["Turno", "Faixa", "Acionamentos"]]
                    + [[f"{p['name']} (Pico)" if p.get("is_pico") else p["name"], p.get("faixa", ""), p["valor"]] for p in d["por_turno"]],
                    [6 * cm, 5 * cm, 4 * cm],
                ),
            ]

    el += [
        Spacer(1, 0.7 * cm),
        Paragraph(
            "Este relatório descreve apenas a frequência de uso dos botões. "
            "Não constitui avaliação clínica ou terapêutica.",
            st["Italic"],
        ),
    ]
    doc.build(el)
    return buf.getvalue()
