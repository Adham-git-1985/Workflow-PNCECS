"""PDF rendering for the HR attendance-analysis report."""

from __future__ import annotations

from html import escape
from pathlib import Path
import re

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


def _rich_paragraph(parts, style: ParagraphStyle) -> Paragraph:
    """Build a paragraph from (text, is_bold) parts.

    Keeping the numeric parts separate lets the PDF highlight the values while
    still applying the Arabic shaping used by the rest of the report.
    """
    # Shape the complete RTL sentence before adding markup.  Shaping each
    # fragment separately can make adjacent Arabic and numeric fragments look
    # reversed in the rendered PDF.  Numeric tokens are then bolded in the
    # already-shaped text.
    raw = "".join(str(value) for value, _is_bold in parts)
    content = re.sub(r"(?<![A-Za-z0-9])([0-9]+(?:[.:][0-9]+)*)", r"<b>\1</b>", _shape(raw))
    return Paragraph(content or " ", style)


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
        "التأخير الصباحي",
        "الخروج المبكر",
        "المغادرة الشخصية",
        "المغادرة الرسمية",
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
        table_rows.append([_paragraph(group_title, small)] + [""] * 10)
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
                _paragraph(f"{row.get('late_minutes') or 0} د", small),
                _paragraph(f"{row.get('early_minutes') or 0} د", small),
                _paragraph(f"{row.get('private_departure_minutes') or 0} د", small),
                _paragraph(f"{row.get('official_departure_minutes') or 0} د", small),
            ])
            if row_index % 2:
                style_commands.append(("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#fafbfc")))
            row_index += 1
        subtotal = group.get("totals") or {}
        table_rows.append([
            _paragraph("مجموع الموظف", small),
            "", "", "", "", "", "",
            _paragraph(subtotal.get("late_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", small),
            _paragraph(subtotal.get("early_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", small),
            _paragraph(subtotal.get("private_departure_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", small),
            _paragraph(subtotal.get("official_departure_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", small),
        ])
        style_commands.extend([
            ("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#f0fdf4")),
            ("FONTNAME", (0, row_index), (-1, row_index), bold),
        ])
        row_index += 1

    totals = payload.get("totals") or {}
    table_rows.append([
        _paragraph("الإجمالي", header), "", "", "", "", "", "",
        _paragraph(totals.get("late_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", header),
        _paragraph(totals.get("early_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", header),
        _paragraph(totals.get("private_departure_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", header),
        _paragraph(totals.get("official_departure_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", header),
    ])
    style_commands.extend([
        ("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#3d2a70")),
        ("TEXTCOLOR", (0, row_index), (-1, row_index), colors.white),
        ("FONTNAME", (0, row_index), (-1, row_index), bold),
    ])

    table = Table(
        table_rows,
        colWidths=[52, 38, 102, 56, 45, 45, 48, 67, 67, 67, 67],
        repeatRows=1,
        hAlign="RIGHT",
    )
    table.setStyle(TableStyle(style_commands))
    story.append(table)

    analysis = payload.get("analysis")
    if analysis:
        story.append(_paragraph(f"تحليل دوام الموظف ({analysis.get('employee_name') or '—'})", section))

        def add_line(*parts):
            story.append(_rich_paragraph(parts, body))

        story.append(_paragraph("أولاً: الخصم الآلي من رصيد إجازات الموظف", section))
        add_line(
            (f"ملاحظة: إجمالي عدد أيام دوام الموظف خلال شهر {payload.get('month_label') or '—'} هو ", False),
            (analysis.get("workday_total") or 0, True),
            (" يوم، منها ", False), (analysis.get("present") or 0, True), (" حاضر، ", False),
            (analysis.get("leave") or 0, True), (" مجاز، ", False),
            (analysis.get("absent") or 0, True), (" غائب بدون عذر، ", False),
            (analysis.get("remote") or 0, True), (" عن بُعد، و", False),
            (analysis.get("official_duty") or 0, True), (" مهمة رسمية. عدد مرات التأخير الصباحي ", False),
            (analysis.get("late_occurrences") or 0, True), ("، وعدد مرات الخروج المبكر ", False),
            (analysis.get("early_occurrences") or 0, True), ("، وعدد المغادرات ", False),
            (analysis.get("private_count") or 0, True), (" شخصية و", False),
            (analysis.get("official_count") or 0, True), (" رسمية.", False),
        )
        add_line(("عدد الدقائق للتأخير الصباحي: ", False), (analysis.get("late_duration_text") or "0", True), (" — تأخير صباحي", False))
        add_line(("عدد الدقائق للخروج المبكر: ", False), (analysis.get("early_duration_text") or "0", True), (" — خروج مبكر", False))
        add_line(("عدد الدقائق للمغادرات الشخصية: ", False), (analysis.get("private_duration_text") or "0", True), (" — المغادرات الشخصية", False))
        add_line(("عدد الدقائق للمغادرات الرسمية: ", False), (analysis.get("official_duration_text") or "0", True), (" — المغادرات الرسمية", False))
        add_line(("بند الغياب (بدون إجازة أو دوام بدون بصمة أو دوام على خلاف جدول الدوام المعتمد): عدد الأيام ", False), (analysis.get("deduction_absent_days") or 0, True))
        add_line(("بند التأخير والخروج المبكر والمغادرة الشخصية: إجمالي دقائق ", False), (analysis.get("deduction_chargeable_duration_text") or "0", True))
        add_line(
            ("أيام الخصم من رصيد الموظف: ", False),
            (f"{float(analysis.get('deduction_leave_days') or 0):.2f}", True),
            (" يوم، الترحيل للشهر القادم - خروج مبكر: ", False),
            (analysis.get("deduction_carry_early_hours_text") or "0 ساعة و00 دقيقة", True),
            ("، وتأخير صباحي: ", False),
            (analysis.get("deduction_carry_late_hours_text") or "0 ساعة و00 دقيقة", True),
            (".", False),
        )

        status = analysis.get("deduction_status") or "NONE"
        if status == "FINAL":
            add_line(
                ("التوصية: تم تنفيذ الخصم النهائي بمقدار ", False),
                (f"{float(analysis.get('deduction_leave_days') or 0):.2f}", True),
                (" يوم، بإجمالي ", False),
                (analysis.get("deduction_chargeable_duration_text") or "0", True),
                ("، ويُرحّل المتبقي بعد التسوية.", False),
            )
        elif status == "DRAFT":
            add_line(
                ("التوصية: تم إعداد خصم إجازة بمقدار ", False),
                (f"{float(analysis.get('deduction_leave_days') or 0):.2f}", True),
                (" يوم في كشف المعاينة، لكنه غير نهائي ولا يُخصم الرصيد فعلياً قبل اعتماد الكشف؛ المستحق الحالي ", False),
                (analysis.get("deduction_chargeable_duration_text") or "0", True),
                (" ويُرحّل بعد الاعتماد.", False),
            )
        else:
            add_line(
                ("التوصية: لا يوجد كشف خصم معتمد أو معاينة مرتبطة بهذا الموظف لهذا الشهر. المستحق الحالي ", False),
                (analysis.get("deduction_chargeable_duration_text") or "0", True),
                ("، ويُرحّل بعد اعتماد كشف الخصم.", False),
            )

        story.append(_paragraph("ثانياً: بند توصية الشؤون الإدارية", section))
        add_line(("التأخير الكلي ", False), (analysis.get("late_duration_text") or "0", True))
        add_line(
            ("التأخير المبرر ", False), (analysis.get("justified_late_duration_text") or "0", True),
            (" — خروج مبكر مبرر ", False), (analysis.get("justified_early_duration_text") or "0", True),
        )
        add_line(
            ("التأخير غير المبرر ", False), (analysis.get("unjustified_late_duration_text") or "0", True),
            (" يوزع حسب الحد المعتمد (", False),
            (analysis.get("unjustified_half_hour_threshold_text") or "الساعة 08:30", True),
            (") إلى: أقل من نصف ساعة ", False), (analysis.get("unjustified_under_half_duration_text") or "0", True),
            ("، أكثر من نصف ساعة ", False), (analysis.get("unjustified_over_half_duration_text") or "0", True),
        )
        add_line(("التوصية: ........................................................", False))
        add_line(("التأخير:", False))
        add_line(
            ("1- يوجد تأخير عن الدوام المعتمد (", False), (analysis.get("late_total") or 0, True),
            (" دقيقة تأخير صباحي و", False), (analysis.get("early_total") or 0, True), (" دقيقة خروج مبكر).", False),
        )
        add_line(
            ("2- يوجد تأخير عن الحد المسموح به: ", False), (analysis.get("above_limit_count") or 0, True),
            (" مرة بقيمة ", False), (analysis.get("above_limit_minutes") or 0, True), (" دقيقة.", False),
        )
        add_line(("غياب بدون إجازة: يوجد ", False), (analysis.get("absent") or 0, True), (" يوم.", False))
        add_line(("تأخير إجمالي: ", False), (analysis.get("late_duration_text") or "0", True))
        add_line(
            ("تأخير مبرر: ", False), (analysis.get("justified_late_duration_text") or "0", True),
            (" — خروج مبكر مبرر: ", False), (analysis.get("justified_early_duration_text") or "0", True),
        )
        add_line(("تأخير غير مبرر: ", False), (analysis.get("unjustified_late_duration_text") or "0", True))
        add_line(
            ("تأخير أعلى من الحد المسموح به: ", False), (analysis.get("above_limit_duration_text") or "0", True),
            (" (", False), (analysis.get("above_limit_count") or 0, True), (" مرة)", False),
        )
        add_line(
            ("تأخير مبرر معتمد: ", False), (analysis.get("approved_justified_duration_text") or "0", True),
            (" (", False), (analysis.get("approved_justified_count") or 0, True), (" مرة)", False),
        )
        add_line(
            ("مغادرات شخصية: ", False), (analysis.get("private_duration_text") or "0", True),
            ("، مغادرات رسمية: ", False), (analysis.get("official_duration_text") or "0", True),
        )
        add_line(("إجازة قيد الاعتماد: ", False), (analysis.get("pending_leave") or 0, True), (" يوم", False))

        story.append(_paragraph("ثالثاً: خاص بالشؤون الإدارية", section))
        add_line(
            ("التحقق من الخصم من كشف رصيد إجازات الموظف: ", False),
            (analysis.get("leave_balance_verification") or "—", True),
        )

    doc.build(story)
    return buffer.getvalue()
