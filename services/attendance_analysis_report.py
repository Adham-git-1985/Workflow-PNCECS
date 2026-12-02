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
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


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
        add_line(
            ("بند الغياب غير المبرر: ", False),
            (analysis.get("deduction_absent_days") or 0, True),
            (" يوم — التاريخ: ", False),
            (analysis.get("absence_dates_text") or "—", True),
        )
        add_line(("بند التأخير والخروج المبكر والمغادرة الشخصية: إجمالي دقائق ", False), (analysis.get("deduction_chargeable_duration_text") or "0", True))
        add_line(
            ("أيام الخصم من رصيد الموظف: ", False),
            (f"{float(analysis.get('deduction_leave_days') or 0):.2f}", True),
            (" يوم — خروج مبكر وتأخير صباحي، الترحيل للشهر القادم: ", False),
            (analysis.get("deduction_carry_late_early_hours_text") or "0 ساعة و00 دقيقة", True),
            (".", False),
        )
        add_line(
            ("التوصية: خصم إجازة بمقدار ", False),
            (f"{float(analysis.get('deduction_leave_days') or 0):.2f}", True),
            (" يوم — رصيد الإجازات السنوي بعد الخصم: ", False),
            (analysis.get("annual_leave_balance_text") or "غير متوفر", True),
            (".", False),
        )

        story.append(_paragraph("ثانياً: بند توصية الشؤون الإدارية", section))
        add_line(("التأخير الكلي ", False), (analysis.get("late_duration_text") or "0", True))
        add_line(
            ("التأخير المبرر (نماذج معتمدة من الأمين العام) ", False), (analysis.get("justified_late_duration_text") or "0", True),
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
        add_line(
            ("غياب بدون إجازة: يوجد ", False),
            (analysis.get("deduction_absent_days") or 0, True),
            (" يوم — التاريخ: ", False),
            (analysis.get("absence_dates_text") or "—", True),
            (".", False),
        )
        add_line(("تأخير إجمالي: ", False), (analysis.get("late_duration_text") or "0", True))
        add_line(
            ("تأخير مبرر (نماذج معتمدة من الأمين العام): ", False), (analysis.get("justified_late_duration_text") or "0", True),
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


def build_attendance_analysis_summary_pdf(payload: dict) -> bytes:
    """Build a compact, all-employees attendance-analysis summary PDF."""
    regular, bold = _register_fonts()
    body = ParagraphStyle(
        "AttendanceAnalysisSummaryPdfBody",
        fontName=regular,
        fontSize=6.4,
        leading=8,
        alignment=TA_RIGHT,
        wordWrap="RTL",
    )
    header = ParagraphStyle(
        "AttendanceAnalysisSummaryPdfHeader",
        parent=body,
        fontName=bold,
        alignment=TA_CENTER,
        textColor=colors.white,
    )
    title = ParagraphStyle(
        "AttendanceAnalysisSummaryPdfTitle",
        parent=body,
        fontName=bold,
        fontSize=15,
        leading=18,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#3d2a70"),
        spaceAfter=3,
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
        _paragraph(payload.get("report_title") or "تحليل دوام الموظفين", title),
        _paragraph(
            f"الفترة: {payload.get('from_date') or '—'} — {payload.get('to_date') or '—'} | "
            f"{payload.get('selected_scope') or 'جميع الموظفين'}",
            body,
        ),
        Spacer(1, 4),
    ]
    headers = [
        "الموظف", "الرقم", "أيام الدوام", "حاضر", "مجاز", "غياب بدون عذر",
        "تاريخ الغياب", "عن بُعد", "مهمة رسمية", "التأخير الصباحي",
        "الخروج المبكر", "المغادرات الشخصية", "أيام الخصم", "الترحيل",
        "التأخير المبرر", "التأخير غير المبرر", "الرصيد بعد الخصم",
    ]
    table_rows = [[_paragraph(value, header) for value in headers]]
    for analysis in payload.get("analysis_rows") or []:
        table_rows.append([
            _paragraph(analysis.get("employee_name") or "—", body),
            _paragraph(analysis.get("employee_no") or "—", body),
            _paragraph(analysis.get("workday_total") or 0, body),
            _paragraph(analysis.get("present") or 0, body),
            _paragraph(analysis.get("leave") or 0, body),
            _paragraph(analysis.get("deduction_absent_days") or 0, body),
            _paragraph(analysis.get("absence_dates_text") or "—", body),
            _paragraph(analysis.get("remote") or 0, body),
            _paragraph(analysis.get("official_duty") or 0, body),
            _paragraph(analysis.get("late_duration_text") or "0", body),
            _paragraph(analysis.get("early_duration_text") or "0", body),
            _paragraph(analysis.get("private_duration_text") or "0", body),
            _paragraph(f"{float(analysis.get('deduction_leave_days') or 0):.2f} يوم", body),
            _paragraph(analysis.get("deduction_carry_late_early_hours_text") or "0 ساعة و00 دقيقة", body),
            _paragraph(analysis.get("justified_late_duration_text") or "0", body),
            _paragraph(analysis.get("unjustified_late_duration_text") or "0", body),
            _paragraph(analysis.get("annual_leave_balance_text") or "غير متوفر", body),
        ])
    if len(table_rows) == 1:
        table_rows.append([_paragraph("لا توجد بيانات.", body)] + [""] * (len(headers) - 1))

    table = Table(
        table_rows,
        colWidths=[78, 32, 28, 25, 25, 30, 45, 28, 30, 50, 50, 50, 40, 55, 45, 50, 48],
        repeatRows=1,
        hAlign="RIGHT",
    )
    style_commands = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#3d2a70")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#cfd5df")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 1), (-1, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
    ]
    for row_index in range(1, len(table_rows)):
        if row_index % 2 == 0:
            style_commands.append(
                ("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#fafbfc"))
            )
    table.setStyle(TableStyle(style_commands))
    story.append(table)
    doc.build(story)
    return buffer.getvalue()


def _append_employee_analysis_pdf_story(story, analysis: dict, payload: dict, body, section):
    """Append the same detailed analysis fields shown on the employee screen."""

    def add_line(*parts):
        story.append(_rich_paragraph(parts, body))

    story.append(
        _paragraph(
            f"تحليل دوام الموظف ({analysis.get('employee_name') or '—'})",
            section,
        )
    )
    story.append(_paragraph("أولاً: الخصم الآلي من رصيد إجازات الموظف", section))
    add_line(
        (f"ملاحظة: إجمالي عدد أيام دوام الموظف خلال شهر {payload.get('month_label') or '—'} هو ", False),
        (analysis.get("workday_total") or 0, True),
        (" يوم، منها ", False),
        (analysis.get("present") or 0, True),
        (" حاضر، ", False),
        (analysis.get("leave") or 0, True),
        (" مجاز، ", False),
        (analysis.get("absent") or 0, True),
        (" غائب بدون عذر، ", False),
        (analysis.get("remote") or 0, True),
        (" عن بُعد، و", False),
        (analysis.get("official_duty") or 0, True),
        (" مهمة رسمية. عدد مرات التأخير الصباحي ", False),
        (analysis.get("late_occurrences") or 0, True),
        ("، وعدد مرات الخروج المبكر ", False),
        (analysis.get("early_occurrences") or 0, True),
        ("، وعدد المغادرات ", False),
        (analysis.get("private_count") or 0, True),
        (" شخصية و", False),
        (analysis.get("official_count") or 0, True),
        (" رسمية.", False),
    )
    add_line(
        ("عدد الدقائق للتأخير الصباحي: ", False),
        (analysis.get("late_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        (" — تأخير صباحي", False),
    )
    add_line(
        ("عدد الدقائق للخروج المبكر: ", False),
        (analysis.get("early_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        (" — خروج مبكر", False),
    )
    add_line(
        ("عدد الدقائق للمغادرات الشخصية: ", False),
        (analysis.get("private_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        (" — المغادرات الشخصية", False),
    )
    add_line(
        ("عدد الدقائق للمغادرات الرسمية: ", False),
        (analysis.get("official_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        (" — المغادرات الرسمية", False),
    )
    add_line(
        ("بند الغياب غير المبرر: ", False),
        (analysis.get("deduction_absent_days") or 0, True),
        (" يوم — التاريخ: ", False),
        (analysis.get("absence_dates_text") or "—", True),
    )
    add_line(
        ("بند التأخير والخروج المبكر والمغادرة الشخصية: إجمالي دقائق ", False),
        (analysis.get("deduction_chargeable_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
    )
    add_line(
        ("أيام الخصم من رصيد الموظف: ", False),
        (f"{float(analysis.get('deduction_leave_days') or 0):.2f}", True),
        (" يوم — خروج مبكر وتأخير صباحي، الترحيل للشهر القادم: ", False),
        (analysis.get("deduction_carry_late_early_hours_text") or "0 ساعة و00 دقيقة (0 دقيقة)", True),
        (".", False),
    )
    add_line(
        ("التوصية: خصم إجازة بمقدار ", False),
        (f"{float(analysis.get('deduction_leave_days') or 0):.2f}", True),
        (" يوم — رصيد الإجازات السنوي بعد الخصم: ", False),
        (analysis.get("annual_leave_balance_text") or "غير متوفر", True),
        (".", False),
    )

    story.append(_paragraph("ثانياً: بند توصية الشؤون الإدارية", section))
    add_line(
        ("التأخير الكلي ", False),
        (analysis.get("late_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
    )
    add_line(
        ("التأخير المبرر (نماذج معتمدة من الأمين العام) ", False),
        (analysis.get("justified_late_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        (" — خروج مبكر مبرر ", False),
        (analysis.get("justified_early_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
    )
    add_line(
        ("التأخير غير المبرر ", False),
        (analysis.get("unjustified_late_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        (" يوزع حسب الحد المعتمد (", False),
        (analysis.get("unjustified_half_hour_threshold_text") or "الساعة 08:30", True),
        (") إلى: أقل من نصف ساعة ", False),
        (analysis.get("unjustified_under_half_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        ("، أكثر من نصف ساعة ", False),
        (analysis.get("unjustified_over_half_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
    )
    add_line(("التوصية: ........................................................", False))
    add_line(("التأخير:", False))
    add_line(
        ("1- يوجد تأخير عن الدوام المعتمد (", False),
        (analysis.get("late_total") or 0, True),
        (" دقيقة تأخير صباحي و", False),
        (analysis.get("early_total") or 0, True),
        (" دقيقة خروج مبكر).", False),
    )
    add_line(
        ("2- يوجد تأخير عن الحد المسموح به: ", False),
        (analysis.get("above_limit_count") or 0, True),
        (" مرة بقيمة ", False),
        (analysis.get("above_limit_minutes") or 0, True),
        (" دقيقة.", False),
    )
    add_line(
        ("غياب بدون إجازة: يوجد ", False),
        (analysis.get("deduction_absent_days") or 0, True),
        (" يوم — التاريخ: ", False),
        (analysis.get("absence_dates_text") or "—", True),
        (".", False),
    )
    add_line(
        ("تأخير إجمالي: ", False),
        (analysis.get("late_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
    )
    add_line(
        ("تأخير مبرر (نماذج معتمدة من الأمين العام): ", False),
        (analysis.get("justified_late_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        (" — خروج مبكر مبرر: ", False),
        (analysis.get("justified_early_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
    )
    add_line(
        ("تأخير غير مبرر: ", False),
        (analysis.get("unjustified_late_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
    )
    add_line(
        ("تأخير أعلى من الحد المسموح به: ", False),
        (analysis.get("above_limit_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        (" (", False),
        (analysis.get("above_limit_count") or 0, True),
        (" مرة)", False),
    )
    add_line(
        ("تأخير مبرر معتمد: ", False),
        (analysis.get("approved_justified_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        (" (", False),
        (analysis.get("approved_justified_count") or 0, True),
        (" مرة)", False),
    )
    add_line(
        ("مغادرات شخصية: ", False),
        (analysis.get("private_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
        ("، مغادرات رسمية: ", False),
        (analysis.get("official_duration_text") or "0 دقيقة (0 ساعة و00 دقيقة)", True),
    )
    add_line(
        ("إجازة قيد الاعتماد: ", False),
        (analysis.get("pending_leave") or 0, True),
        (" يوم", False),
    )

    story.append(_paragraph("ثالثاً: خاص بالشؤون الإدارية", section))
    add_line(
        ("التحقق من الخصم من كشف رصيد إجازات الموظف: ", False),
        (analysis.get("leave_balance_verification") or "—", True),
    )


def build_attendance_analysis_employee_pdf(payload: dict) -> bytes:
    """Build a detailed, page-separated report for each employee.

    The payload is already assembled by the route.  Keeping the PDF builder
    purely presentational avoids issuing additional attendance or deduction
    queries while rendering a potentially large all-employee report.
    """
    reports = list(payload.get("employee_reports") or [])
    if not reports:
        # Preserve a useful result for callers that still provide the older
        # payload shape.
        return build_attendance_analysis_pdf(payload)

    regular, bold = _register_fonts()
    body = ParagraphStyle(
        "AttendanceAnalysisEmployeePdfBody",
        fontName=regular,
        fontSize=7.1,
        leading=8.7,
        alignment=TA_RIGHT,
        wordWrap="RTL",
    )
    small = ParagraphStyle(
        "AttendanceAnalysisEmployeePdfSmall",
        parent=body,
        fontSize=6.25,
        leading=7.6,
    )
    header = ParagraphStyle(
        "AttendanceAnalysisEmployeePdfHeader",
        parent=body,
        fontName=bold,
        fontSize=6.55,
        leading=7.8,
        alignment=TA_CENTER,
        textColor=colors.white,
    )
    title = ParagraphStyle(
        "AttendanceAnalysisEmployeePdfTitle",
        parent=body,
        fontName=bold,
        fontSize=14,
        leading=17,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#3d2a70"),
        spaceAfter=3,
    )
    employee_title = ParagraphStyle(
        "AttendanceAnalysisEmployeePdfEmployeeTitle",
        parent=body,
        fontName=bold,
        fontSize=10,
        leading=12,
        textColor=colors.HexColor("#17375e"),
        spaceBefore=3,
        spaceAfter=3,
    )
    section = ParagraphStyle(
        "AttendanceAnalysisEmployeePdfSection",
        parent=body,
        fontName=bold,
        fontSize=9.2,
        leading=11.2,
        textColor=colors.HexColor("#17375e"),
        spaceBefore=5,
        spaceAfter=3,
    )

    buffer = __import__("io").BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=10 * mm,
        leftMargin=10 * mm,
        topMargin=9 * mm,
        bottomMargin=9 * mm,
    )
    story = []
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

    for report_index, report in enumerate(reports):
        if report_index:
            story.append(PageBreak())
        group = report.get("group") or {}
        analysis = report.get("analysis") or {}
        employee_name = analysis.get("employee_name") or group.get("name") or "—"
        employee_no = analysis.get("employee_no") or group.get("employee_no") or "—"
        story.append(
            _paragraph(
                payload.get("report_title") or "تقرير تحليل الدوام",
                title,
            )
        )
        story.append(
            _paragraph(
                f"الموظف: {employee_name} | الرقم: {employee_no}",
                employee_title,
            )
        )
        story.append(
            _paragraph(
                f"الفترة: {payload.get('from_date') or '—'} — {payload.get('to_date') or '—'}",
                body,
            )
        )
        story.append(Spacer(1, 3))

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
            ("TOPPADDING", (0, 0), (-1, -1), 2.2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2),
        ]
        row_index = 1
        for row in group.get("rows") or []:
            table_rows.append([
                _paragraph(row.get("day") or "—", small),
                _paragraph(row.get("employee_no") or employee_no, small),
                _paragraph(row.get("name") or employee_name, small),
                _paragraph(row.get("status_label") or "—", small),
                _paragraph(row.get("first_in_text") or "—", small),
                _paragraph(row.get("first_out_text") or "—", small),
                _paragraph(row.get("work_hours_text") or "0:00", small),
                _paragraph(f"{row.get('late_minutes') or 0} دقيقة", small),
                _paragraph(f"{row.get('early_minutes') or 0} دقيقة", small),
                _paragraph(f"{row.get('private_departure_minutes') or 0} دقيقة", small),
                _paragraph(f"{row.get('official_departure_minutes') or 0} دقيقة", small),
            ])
            if row_index % 2:
                style_commands.append(
                    ("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#fafbfc"))
                )
            row_index += 1
        subtotal = group.get("totals") or {}
        table_rows.append([
            _paragraph(f"مجموع الموظف: {employee_name}", small),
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
        table = Table(
            table_rows,
            colWidths=[52, 38, 102, 56, 45, 45, 48, 67, 67, 67, 67],
            repeatRows=1,
            hAlign="RIGHT",
        )
        table.setStyle(TableStyle(style_commands))
        story.append(table)
        story.append(Spacer(1, 3))
        _append_employee_analysis_pdf_story(story, analysis, payload, body, section)

    doc.build(story)
    return buffer.getvalue()
