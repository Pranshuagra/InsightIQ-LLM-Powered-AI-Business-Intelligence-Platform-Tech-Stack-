"""
report/pdf_builder.py
---------------------
Assembles everything from the session into one PDF.

ReportLab is used rather than an HTML to PDF converter because it is pure
Python and installs cleanly on Windows with no GTK, no Chrome and no
system libraries.

Sections:
    cover
    dataset overview
    column dictionary
    data quality
    suggested questions
    questions you asked, with query, chart and insight
    dashboard blueprints
"""

from __future__ import annotations

import io
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (BaseDocTemplate, Frame, Image, KeepTogether,
                                NextPageTemplate, PageBreak, PageTemplate,
                                Paragraph, Preformatted, Spacer, Table,
                                TableStyle)

from report import charts

log = logging.getLogger(__name__)

INK = colors.HexColor("#15222b")
INK2 = colors.HexColor("#42555f")
INK3 = colors.HexColor("#7d8d95")
ACCENT = colors.HexColor("#14675a")
ACCENT2 = colors.HexColor("#e3efec")
RULE = colors.HexColor("#e0e4dd")
ALERT = colors.HexColor("#9c3a28")
SIGNAL = colors.HexColor("#a3620c")

PAGE_W, PAGE_H = A4
MARGIN = 18 * mm
CONTENT_W = PAGE_W - 2 * MARGIN


# --------------------------------------------------------------------------
# styles
# --------------------------------------------------------------------------

def _styles() -> Dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    s: Dict[str, ParagraphStyle] = {}

    s["title"] = ParagraphStyle("title", parent=base["Title"], fontSize=26,
                                leading=30, textColor=INK, alignment=TA_LEFT,
                                spaceAfter=4)
    s["subtitle"] = ParagraphStyle("subtitle", parent=base["Normal"], fontSize=11,
                                   leading=16, textColor=INK2, spaceAfter=18)
    s["h1"] = ParagraphStyle("h1", parent=base["Heading1"], fontSize=16, leading=20,
                             textColor=INK, spaceBefore=6, spaceAfter=8)
    s["h2"] = ParagraphStyle("h2", parent=base["Heading2"], fontSize=12.5,
                             leading=16, textColor=INK, spaceBefore=12,
                             spaceAfter=5)
    s["h3"] = ParagraphStyle("h3", parent=base["Heading3"], fontSize=10.5,
                             leading=14, textColor=ACCENT, spaceBefore=8,
                             spaceAfter=3)
    s["body"] = ParagraphStyle("body", parent=base["Normal"], fontSize=9.5,
                               leading=14, textColor=INK2, spaceAfter=5)
    s["small"] = ParagraphStyle("small", parent=base["Normal"], fontSize=8,
                                leading=11, textColor=INK3, spaceAfter=3)
    s["label"] = ParagraphStyle("label", parent=base["Normal"], fontSize=7,
                                leading=9, textColor=INK3)
    s["kpi"] = ParagraphStyle("kpi", parent=base["Normal"], fontSize=15,
                              leading=18, textColor=ACCENT,
                              fontName="Helvetica-Bold")
    s["cell"] = ParagraphStyle("cell", parent=base["Normal"], fontSize=7.5,
                               leading=10, textColor=INK2)
    s["cellhead"] = ParagraphStyle("cellhead", parent=base["Normal"], fontSize=7,
                                   leading=9, textColor=INK3,
                                   fontName="Helvetica-Bold")
    s["code"] = ParagraphStyle("code", parent=base["Code"], fontSize=7.2,
                               leading=9.6, textColor=INK,
                               backColor=colors.HexColor("#f4f6f3"),
                               borderPadding=6, leftIndent=2, spaceAfter=6)
    return s


def _esc(v: Any) -> str:
    return (str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _num(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, float):
        if abs(v) >= 1_000_000:
            return f"{v:,.0f}"
        return f"{v:,.2f}".rstrip("0").rstrip(".")
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


# --------------------------------------------------------------------------
# building blocks
# --------------------------------------------------------------------------

def _table(headers: List[str], rows: List[List[Any]], st,
           widths: Optional[List[float]] = None,
           align_right: Optional[List[int]] = None) -> Table:
    data = [[Paragraph(_esc(h), st["cellhead"]) for h in headers]]
    for row in rows:
        data.append([Paragraph(_esc(c), st["cell"]) for c in row])

    table = Table(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#fafbf9")),
        ("LINEBELOW", (0, 0), (-1, 0), 0.6, RULE),
        ("LINEBELOW", (0, 1), (-1, -2), 0.3, RULE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]
    for col in align_right or []:
        style.append(("ALIGN", (col, 0), (col, -1), "RIGHT"))
    table.setStyle(TableStyle(style))
    return table


def _kpi_strip(kpis: List[Dict[str, Any]], st) -> Optional[Table]:
    cells = []
    for k in kpis[:5]:
        if not k.get("label"):
            continue
        value = k.get("value")
        shown = _num(value) + (k.get("unit") or "") if value is not None else "—"
        cells.append([
            Paragraph(_esc(k["label"]).upper(), st["label"]),
            Paragraph(_esc(shown), st["kpi"]),
            Paragraph(_esc(k.get("why", "")), st["small"]),
        ])
    if not cells:
        return None

    width = CONTENT_W / len(cells)
    body = [[Table([[c[0]], [c[1]], [c[2]]], colWidths=[width - 8]) for c in cells]]
    table = Table(body, colWidths=[width] * len(cells), hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.5, RULE),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, RULE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    return table


def _chart_image(spec, columns, rows, chart_type, width_in=6.2, height_in=2.7):
    png = charts.render(spec or {}, columns or [], rows or [], chart_type,
                        width=width_in, height=height_in)
    if not png:
        return None
    image = Image(io.BytesIO(png))
    ratio = image.imageHeight / float(image.imageWidth)
    image.drawWidth = CONTENT_W
    image.drawHeight = CONTENT_W * ratio
    max_h = 78 * mm
    if image.drawHeight > max_h:
        image.drawWidth *= max_h / image.drawHeight
        image.drawHeight = max_h
    return image


def _code(text: str, st, limit: int = 2400):
    body = (text or "").strip()
    if not body:
        return None
    if len(body) > limit:
        body = body[:limit] + "\n... truncated"
    return Preformatted(body, st["code"])


# --------------------------------------------------------------------------
# sections
# --------------------------------------------------------------------------

def _cover(story, st, profile, manifest, history_count, dashboards_count):
    tables = profile.get("tables", {})
    total_rows = sum(t.get("rows", 0) for t in tables.values())
    total_cols = sum(t.get("column_count", 0) for t in tables.values())
    sources = sorted({t.get("source_file") for t in
                      manifest.get("tables", {}).values() if t.get("source_file")})

    story.append(Spacer(1, 34 * mm))
    story.append(Paragraph("Data Analysis Report", st["title"]))
    story.append(Paragraph(
        f"Generated by InsightIQ on "
        f"{datetime.now().strftime('%d %B %Y at %H:%M')}", st["subtitle"]))

    summary = [
        ["Source files", ", ".join(sources) or "—"],
        ["Tables", str(len(tables))],
        ["Total records", f"{total_rows:,}"],
        ["Total columns", str(total_cols)],
        ["Questions answered", str(history_count)],
        ["Dashboard blueprints", str(dashboards_count)],
        ["Quality issues found", str(len(profile.get("issues", [])))],
    ]
    story.append(_table(["", ""], summary, st,
                        widths=[CONTENT_W * 0.38, CONTENT_W * 0.62]))
    story.append(PageBreak())


def _overview(story, st, profile):
    story.append(Paragraph("Dataset overview", st["h1"]))
    tables = profile.get("tables", {})

    rows = []
    for name, meta in tables.items():
        rows.append([
            name, f"{meta.get('rows', 0):,}", str(meta.get("column_count", 0)),
            str(len(meta.get("summable", [])) + len(meta.get("averageable", []))),
            str(len(meta.get("dimensions", []))), str(len(meta.get("dates", []))),
            f"{meta.get('quality_score', 0)}/100",
        ])
    story.append(_table(
        ["Table", "Rows", "Columns", "Measures", "Dimensions", "Dates", "Quality"],
        rows, st, align_right=[1, 2, 3, 4, 5, 6]))

    relations = profile.get("relations", [])
    if relations:
        story.append(Paragraph("Detected relationships", st["h2"]))
        story.append(Paragraph(
            "These were found by comparing values across tables, not by name "
            "alone, so they reflect the data rather than the naming convention.",
            st["body"]))
        story.append(_table(
            ["From", "To", "Overlap", "Cardinality"],
            [[f"{r['left_table']}.{r['left_col']}",
              f"{r['right_table']}.{r['right_col']}",
              f"{r['overlap']:.0%}", r["cardinality"].replace("_", " ")]
             for r in relations[:12]], st, align_right=[2]))


def _dictionary(story, st, profile):
    story.append(PageBreak())
    story.append(Paragraph("Column dictionary", st["h1"]))

    for table, cols in profile.get("schema", {}).items():
        story.append(Paragraph(table, st["h2"]))
        rows = []
        for col, info in cols.items():
            if info.get("top_values"):
                detail = ", ".join(str(v) for v in info["top_values"][:3])
            elif info.get("min") is not None:
                detail = f"{_num(info['min'])} to {_num(info['max'])}"
            else:
                detail = ""
            name = col
            if info.get("original_name") and info["original_name"] != col:
                name = f"{col}\n({info['original_name']})"
            rows.append([name, info["dtype"], info["role"],
                         f"{info['null_pct']}%", f"{info['nunique']:,}", detail])
        story.append(_table(
            ["Column", "Type", "Role", "Missing", "Distinct", "Range or examples"],
            rows, st,
            widths=[CONTENT_W * .22, CONTENT_W * .1, CONTENT_W * .12,
                    CONTENT_W * .1, CONTENT_W * .11, CONTENT_W * .35],
            align_right=[3, 4]))


def _quality(story, st, profile):
    issues = profile.get("issues", [])
    story.append(Paragraph("Data quality", st["h1"]))
    if not issues:
        story.append(Paragraph(
            "No quality issues were flagged. Missing values, duplicate rows, "
            "constant columns and outliers were all checked.", st["body"]))
        return

    story.append(Paragraph(
        f"{len(issues)} issue(s) were flagged during profiling, ordered by "
        "severity. High severity items should be resolved before the numbers "
        "in this report are relied upon.", st["body"]))
    story.append(_table(
        ["Severity", "Where", "Issue"],
        [[i["severity"], f"{i['table']}" + (f".{i['column']}" if i.get("column") else ""),
          i["issue"]] for i in issues[:30]], st,
        widths=[CONTENT_W * .12, CONTENT_W * .26, CONTENT_W * .62]))


def _suggested(story, st, questions):
    if not questions:
        return
    story.append(Paragraph("Questions this dataset can answer", st["h1"]))
    story.append(Paragraph(
        "Generated from the column profile, so every one of these is "
        "answerable with the data as it stands.", st["body"]))

    grouped: Dict[str, List[str]] = {}
    for q in questions:
        grouped.setdefault(q["category"], []).append(q["question"])

    for category, items in grouped.items():
        story.append(Paragraph(category.capitalize(), st["h3"]))
        for q in items[:8]:
            story.append(Paragraph(f"• {_esc(q)}", st["body"]))


def _history(story, st, history):
    if not history:
        return
    story.append(PageBreak())
    story.append(Paragraph("Questions you asked", st["h1"]))
    story.append(Paragraph(
        f"{len(history)} question(s), each with the query that produced the "
        "answer so anyone can reproduce it.", st["body"]))

    for n, entry in enumerate(history, 1):
        story.append(Paragraph(f"{n}. {_esc(entry.get('question', ''))}", st["h2"]))

        insight = entry.get("insight") or {}
        if insight.get("headline"):
            story.append(Paragraph(f"<b>{_esc(insight['headline'])}</b>", st["body"]))

        for para in (insight.get("narrative") or "").split("\n\n"):
            if para.strip():
                story.append(Paragraph(_esc(para.strip()), st["body"]))

        for finding in (insight.get("findings") or [])[:5]:
            story.append(Paragraph(f"• {_esc(finding)}", st["body"]))

        if insight.get("why"):
            story.append(Paragraph(
                f'<font color="#{INK2.hexval()[2:]}"><b>Why:</b></font> '
                f"{_esc(insight['why'])}", st["body"]))

        problem = insight.get("problem")
        if isinstance(problem, dict):
            story.append(Paragraph("The problem", st["h3"]))
            for label, key in (("", "summary"), ("Evidence: ", "evidence"),
                               ("Impact: ", "impact")):
                if problem.get(key):
                    prefix = f"<b>{label}</b>" if label else ""
                    story.append(Paragraph(prefix + _esc(problem[key]), st["body"]))
        elif problem:
            story.append(Paragraph(f"<b>Problem:</b> {_esc(problem)}", st["body"]))

        solution = insight.get("solution") or insight.get("recommendation")
        if isinstance(solution, dict):
            story.append(Paragraph("What to do about it", st["h3"]))
            if solution.get("summary"):
                story.append(Paragraph(_esc(solution["summary"]), st["body"]))
            for n2, step in enumerate(solution.get("steps") or [], 1):
                story.append(Paragraph(f"{n2}. {_esc(step)}", st["body"]))
            if solution.get("expected_outcome"):
                story.append(Paragraph(
                    f"<b>Expected outcome: </b>{_esc(solution['expected_outcome'])}",
                    st["body"]))
        elif solution:
            story.append(Paragraph(f"<b>Next step:</b> {_esc(solution)}", st["body"]))

        image = _chart_image(entry.get("spec"), entry.get("columns"),
                             entry.get("rows"), entry.get("chart_type", ""))
        if image:
            story.append(Spacer(1, 3 * mm))
            story.append(image)

        rows = entry.get("rows") or []
        columns = entry.get("columns") or []
        if rows and columns and len(rows) <= 25:
            story.append(Spacer(1, 2 * mm))
            story.append(_table(
                columns, [[_num(r.get(c)) for c in columns] for r in rows[:25]],
                st, align_right=list(range(1, len(columns)))))
        elif rows:
            story.append(Paragraph(
                f"{len(rows):,} rows returned, first 12 shown.", st["small"]))
            story.append(_table(
                columns, [[_num(r.get(c)) for c in columns] for r in rows[:12]],
                st, align_right=list(range(1, len(columns)))))

        for language, key in (("SQL", "sql"), ("Python", "python"),
                              ("Power BI DAX", "dax"), ("Excel", "excel")):
            code = entry.get("sql") if key == "sql" else \
                (entry.get("formats") or {}).get(key, {}).get("code")
            block = _code(code, st, limit=1200)
            if block:
                story.append(Paragraph(language, st["h3"]))
                story.append(block)

        story.append(Spacer(1, 5 * mm))


def _dashboards(story, st, dashboards):
    if not dashboards:
        return
    story.append(PageBreak())
    story.append(Paragraph("Dashboard blueprints", st["h1"]))
    story.append(Paragraph(
        "Each page below is a complete dashboard specification: the KPIs, the "
        "visuals with their grid positions, and the slicers. Rebuild them in "
        "Power BI or Tableau exactly as laid out.", st["body"]))

    for bp in dashboards:
        story.append(PageBreak())
        story.append(Paragraph(bp["name"], st["h1"]))
        story.append(Paragraph(_esc(bp.get("answers", "")), st["body"]))
        story.append(Paragraph(f"For: {_esc(bp.get('audience', ''))}", st["small"]))
        story.append(Spacer(1, 3 * mm))

        strip = _kpi_strip(bp.get("kpis", []), st)
        if strip:
            story.append(strip)
            story.append(Spacer(1, 4 * mm))

        story.append(Paragraph("Layout", st["h2"]))
        story.append(_table(
            ["Visual", "Chart", "Fields", "Position", "Why"],
            [[v["title"], v["type"],
              ", ".join((v.get("axis") or []) + (v.get("values") or [])),
              f"row {v['grid']['row']}, col {v['grid']['col']}, "
              f"{v['grid']['w']}x{v['grid']['h']}",
              v.get("why", "")] for v in bp.get("visuals", [])], st,
            widths=[CONTENT_W * .24, CONTENT_W * .1, CONTENT_W * .2,
                    CONTENT_W * .16, CONTENT_W * .3]))

        if bp.get("slicers"):
            story.append(Paragraph(
                "Slicers: " + ", ".join(bp["slicers"]), st["small"]))

        for v in bp.get("visuals", []):
            image = _chart_image(v.get("spec"), v.get("columns"), v.get("rows"),
                                 v.get("type", ""), height_in=2.4)
            if not image:
                continue
            story.append(KeepTogether([
                Paragraph(v["title"], st["h3"]),
                image,
                Spacer(1, 3 * mm),
            ]))

        for note in bp.get("notes", []):
            story.append(Paragraph(_esc(note), st["small"]))


# --------------------------------------------------------------------------
# page furniture
# --------------------------------------------------------------------------

def _decorate(canvas, doc):
    canvas.saveState()
    canvas.setStrokeColor(RULE)
    canvas.setLineWidth(0.5)
    canvas.line(MARGIN, PAGE_H - MARGIN + 6, PAGE_W - MARGIN, PAGE_H - MARGIN + 6)
    canvas.setFont("Helvetica", 7.5)
    canvas.setFillColor(INK3)
    canvas.drawString(MARGIN, PAGE_H - MARGIN + 10, "InsightIQ")
    canvas.drawRightString(PAGE_W - MARGIN, PAGE_H - MARGIN + 10,
                           datetime.now().strftime("%d %b %Y"))
    canvas.line(MARGIN, MARGIN - 8, PAGE_W - MARGIN, MARGIN - 8)
    canvas.drawCentredString(PAGE_W / 2, MARGIN - 17, str(canvas.getPageNumber()))
    canvas.restoreState()


def _cover_page(canvas, doc):
    canvas.saveState()
    canvas.setFillColor(ACCENT)
    canvas.rect(0, PAGE_H - 12, PAGE_W, 12, stroke=0, fill=1)
    canvas.restoreState()


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def build_report(profile: Dict[str, Any], manifest: Dict[str, Any],
                 questions: List[Dict[str, Any]],
                 history: List[Dict[str, Any]],
                 dashboards: List[Dict[str, Any]]) -> bytes:
    """Returns the finished PDF as bytes."""
    st = _styles()
    buffer = io.BytesIO()

    doc = BaseDocTemplate(buffer, pagesize=A4,
                          leftMargin=MARGIN, rightMargin=MARGIN,
                          topMargin=MARGIN, bottomMargin=MARGIN,
                          title="InsightIQ Data Analysis Report",
                          author="InsightIQ")
    frame = Frame(MARGIN, MARGIN, CONTENT_W, PAGE_H - 2 * MARGIN, id="body")
    doc.addPageTemplates([
        PageTemplate(id="cover", frames=[frame], onPage=_cover_page),
        PageTemplate(id="main", frames=[frame], onPage=_decorate),
    ])

    story: List[Any] = [NextPageTemplate("main")]
    _cover(story, st, profile, manifest, len(history), len(dashboards))
    _overview(story, st, profile)
    _dictionary(story, st, profile)
    story.append(PageBreak())
    _quality(story, st, profile)
    _suggested(story, st, questions)
    _history(story, st, history)
    _dashboards(story, st, dashboards)

    doc.build(story)
    buffer.seek(0)
    data = buffer.read()
    log.info("built pdf report, %.1f KB", len(data) / 1024)
    return data