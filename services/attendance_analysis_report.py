"""PDF rendering for the HR attendance-analysis report."""

from __future__ import annotations

from html import escape
from pathlib import Path

import arabic_reshaper
from bidi.algorithm import get_display
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


PDF_MIME = "application/pdf"
_FONT_REGULAR = "AttendanceAnalysisArabic"
_FONT_BOLD = "AttendanceAnalysisArabicBold"


def _register_fonts() -> tuple[str, str]:
    root = Path(__file__).resolve().parents[1]
    regular_path = root / "assets" / "fonts" / "DejaVuSans.ttf"
    bold_path = root / "assets" / "fonts" / "DejaVuSans-Bold.ttf"
    if _FONT_REGULAR not in pdfmetrics.getRegisteredFontNames() and regular_path.is_file():
        pdfmetrics.registerFont(TTFont(_FONT_REGULAR, str(regular_path)))
    if _FONT_BOLD not in pdfmetrics.getRegisteredFontNames() and bold_path.is_file():
        pdfmetrics.registerFont(TTFont(_FONT_BOLD, str(bold_path)))
    regular = _FONT_REGULAR if _FONT_REGULAR in pdfmetrics.getRegisteredFontNames() else "Helvetica"
    bold = _FONT_BOLD if _FONT_BOLD in pdfmetrics.getRegisteredFontNames() else regular
    return regular, bold


def _shape(value) -> str:
    raw = "" if value is None else str(value)
    lines = []
    for line in raw.splitlines() or [""]:
        candidate = line
        if any("\u0600" <= char <= "\u06ff" for char in candidate):
            try:
                candidate = get_display(arabic_reshaper.reshape(candidate))
            except Exception:
                candidate = line
        lines.append(escape(candidate) or " ")
    return "<br/>".join(lines)


def _paragraph(value, style: ParagraphStyle) -> Paragraph:
    return Paragraph(_shape(value), style)


def build_attendance_analysis_pdf(payload: dict) -> bytes:
    """Build the landscape PDF from the already-filtered report payload."""
    regular, bold = _register_fonts()
    body = ParagraphStyle(
        "AttendanceAnalysisPdfBody",
        fontName=regular,
        fontSize=7.2,
        leading=9,
        alignment=TA_RIGHT,
        wordWrap="RTL",
    )
    small = ParagraphStyle(
        "AttendanceAnalysisPdfSmall",
        parent=body,
        fontSize=6.4,
        leading=8,
    )
    header = ParagraphStyle(
        "AttendanceAnalysisPdfHeader",
        parent=body,
        fontName=bold,
        fontSize=6.7,
        leading=8,
        alignment=TA_CENTER,
        textColor=colors.white,
    )
    title = ParagraphStyle(
        "AttendanceAnalysisPdfTitle",
        parent=body,
        fontName=bold,
        fontSize=15,
        leading=18,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#3d2a70"),
        spaceAfter=3,
    )
    section = ParagraphStyle(
        "AttendanceAnalysisPdfSection",
        parent=body,
        fontName=bold,
        fontSize=10,
        leading=13,
        textColor=colors.HexColor("#17375e"),
        spaceBefore=5,
        spaceAfter=4,
    )

    buffer = __import__("io").BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=10 * mm,
        leftMargin=10 * mm,
        topMargin=10 * mm,
        bottomMargin=10 * mm,
    )
    story = [
        _paragraph(payload.get("report_title") or "تقرير تحليل الدوام", title),
        _paragraph(
            f"الفترة: {payload.get('from_date') or '—'} — {payload.get('to_date') or '—'} | "
            f"{payload.get('selected_scope') or 'جميع الموظفين'}",
            body,
        ),
        Spacer(1, 4),
    ]

    headers = [
        "التاريخ",
        "الرقم",
        "الموظف",
        "الحالة",
        "أول دخول",
        "أول خروج",
        "ساعات العمل",
        "تأخير دقيقة",
        "خروج مبكر",
        "مغادرة بالدقيقة",
    ]
    table_rows = [[_paragraph(value, header) for value in headers]]
    style_commands = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#3d2a70")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#cfd5df")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (-1, -1), "RIGHT"),
        ("ALIGN", (0, 0), (1, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
    ]
    row_index = 1
    for group in payload.get("groups") or []:
        group_title = f"الموظف: {group.get('name') or '—'} | الرقم: {group.get('employee_no') or '—'}"
        table_rows.append([_paragraph(group_title, small)] + [""] * 9)
        style_commands.extend([
            ("SPAN", (0, row_index), (-1, row_index)),
            ("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#eeeafa")),
            ("FONTNAME", (0, row_index), (-1, row_index), bold),
        ])
        row_index += 1
        for row in group.get("rows") or []:
            table_rows.append([
                _paragraph(row.get("day") or "—", small),
                _paragraph(row.get("employee_no") or "—", small),
                _paragraph(row.get("name") or "—", small),
                _paragraph(row.get("status_label") or "—", small),
                _paragraph(row.get("first_in_text") or "—", small),
                _paragraph(row.get("first_out_text") or "—", small),
                _paragraph(row.get("work_hours_text") or "0", small),
                _paragraph(row.get("late_minutes") or 0, small),
                _paragraph(row.get("early_minutes") or 0, small),
                _paragraph(row.get("departure_text") or "رسمية: 0 د\nشخصية: 0 د", small),
            ])
            if row_index % 2:
                style_commands.append(("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#fafbfc")))
            row_index += 1
        subtotal = group.get("totals") or {}
        table_rows.append([
            _paragraph("مجموع الموظف", small),
            "", "", "", "", "", "",
            _paragraph(subtotal.get("late_minutes") or 0, small),
            _paragraph(subtotal.get("early_minutes") or 0, small),
            _paragraph(subtotal.get("departure_text") or "رسمية: 0 د\nشخصية: 0 د", small),
        ])
        style_commands.extend([
            ("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#f0fdf4")),
            ("FONTNAME", (0, row_index), (-1, row_index), bold),
        ])
        row_index += 1

    totals = payload.get("totals") or {}
    table_rows.append([
        _paragraph("الإجمالي", header), "", "", "", "", "", "",
        _paragraph(totals.get("late_minutes") or 0, header),
        _paragraph(totals.get("early_minutes") or 0, header),
        _paragraph(totals.get("departure_text") or "رسمية: 0 د\nشخصية: 0 د", header),
    ])
    style_commands.extend([
        ("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#3d2a70")),
        ("TEXTCOLOR", (0, row_index), (-1, row_index), colors.white),
        ("FONTNAME", (0, row_index), (-1, row_index), bold),
    ])

    table = Table(
        table_rows,
        colWidths=[58, 42, 106, 65, 51, 51, 53, 48, 48, 100],
        repeatRows=1,
        hAlign="RIGHT",
    )
    table.setStyle(TableStyle(style_commands))
    story.append(table)

    analysis = payload.get("analysis")
    if analysis:
        story.append(_paragraph(f"تحليل دوام الموظف ({analysis.get('employee_name') or '—'})", section))
        story.append(_paragraph(analysis.get("note") or "", body))
        story.append(Spacer(1, 3))
        story.append(_paragraph(analysis.get("values_text") or "", body))
        story.append(Spacer(1, 3))
        story.append(_paragraph(analysis.get("recommendation") or "", body))
        story.append(Spacer(1, 3))
        story.append(_paragraph(analysis.get("delay_text") or "", body))
        story.append(_paragraph("توصية الشؤون الإدارية: ........................................................", body))
        story.append(_paragraph(analysis.get("absence_text") or "", body))
        story.append(Spacer(1, 3))
        story.append(_paragraph(analysis.get("final_numbers_text") or "", body))

    doc.build(story)
    return buffer.getvalue()
