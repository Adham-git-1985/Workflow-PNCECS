"""PDF export helpers for consolidated employee follow-up reports."""

from __future__ import annotations

from html import escape
from io import BytesIO
import logging
from pathlib import Path

import arabic_reshaper
from bidi.algorithm import get_display
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    KeepTogether,
    Spacer,
    Table,
    TableStyle,
)

from services.followup_assistant import build_followup_item_content


logger = logging.getLogger(__name__)


PDF_MIME = "application/pdf"
_FONT_REGULAR = "FollowupArabic"
_FONT_BOLD = "FollowupArabicBold"
_ARABIC_RESHAPER = arabic_reshaper.ArabicReshaper(
    {"ARABIC LIGATURE ALLAH": False}
)


def _font_path(filename: str) -> Path:
    return Path(__file__).resolve().parents[1] / "assets" / "fonts" / filename


def _register_fonts() -> tuple[str, str]:
    regular_path = _font_path("DejaVuSans.ttf")
    bold_path = _font_path("DejaVuSans-Bold.ttf")
    if _FONT_REGULAR not in pdfmetrics.getRegisteredFontNames() and regular_path.is_file():
        pdfmetrics.registerFont(TTFont(_FONT_REGULAR, str(regular_path)))
    if _FONT_BOLD not in pdfmetrics.getRegisteredFontNames() and bold_path.is_file():
        pdfmetrics.registerFont(TTFont(_FONT_BOLD, str(bold_path)))
    regular = _FONT_REGULAR if _FONT_REGULAR in pdfmetrics.getRegisteredFontNames() else "Helvetica"
    bold = _FONT_BOLD if _FONT_BOLD in pdfmetrics.getRegisteredFontNames() else regular
    return regular, bold


def _has_arabic(value: str) -> bool:
    return any("\u0600" <= character <= "\u06ff" for character in value)


def _shape_text(value) -> str:
    raw = "" if value is None else str(value)
    shaped_lines: list[str] = []
    for line in raw.splitlines() or [""]:
        candidate = line
        if _has_arabic(candidate):
            try:
                candidate = get_display(_ARABIC_RESHAPER.reshape(candidate))
            except Exception:
                candidate = line
        shaped_lines.append(escape(candidate) or " ")
    return "<br/>".join(shaped_lines)


def _date_label(value) -> str:
    return value.strftime("%Y-%m-%d") if value else "-"


def _period_label(start, end) -> str:
    """Keep the two LTR dates in chronological order inside RTL text."""
    # The left-to-right marks around the Arabic connector prevent the bidi
    # algorithm from swapping the two ISO dates when the whole paragraph is
    # shaped for PDF output.
    return f"{_date_label(start)} \u200eإلى\u200e {_date_label(end)}"


def _employee_name(report) -> str:
    employee = getattr(report, "employee", None)
    return (
        getattr(employee, "full_name", None)
        or getattr(employee, "name", None)
        or getattr(employee, "email", None)
        or "موظف غير محدد"
    ).strip()


def _manager_name(report) -> str:
    manager = getattr(report, "manager", None)
    return (
        getattr(manager, "full_name", None)
        or getattr(manager, "name", None)
        or getattr(manager, "email", None)
        or "غير محدد"
    ).strip()


def _organization_label(report, organization_contexts) -> str:
    context = (organization_contexts or {}).get(getattr(report, "id", None))
    if isinstance(context, dict):
        value = context.get("label") or context.get("path")
    else:
        value = context
    if isinstance(value, (list, tuple)):
        value = " / ".join(str(part).strip() for part in value if str(part).strip())
    return str(value or "غير محدد تنظيمياً").strip()


def _report_status_label(value: str | None) -> str:
    return {
        "DRAFT": "مسودة",
        "SUBMITTED": "مرسل للمدير",
        "NEEDS_REVISION": "يحتاج تعديلاً",
        "REVIEWED": "تمت المراجعة والاعتماد",
    }.get((value or "").upper(), value or "-")


def _rating_label(value: str | None) -> str:
    return {
        "EXCELLENT": "ممتاز",
        "GOOD": "جيد",
        "NEEDS_SUPPORT": "يحتاج دعماً",
    }.get((value or "").upper(), value or "-")


def _paragraph(text, style) -> Paragraph:
    return Paragraph(_shape_text(text), style)


def _table(data, *, widths, header_style, body_style, repeat_rows: int = 0) -> Table:
    table = Table(data, colWidths=widths, repeatRows=repeat_rows, hAlign="RIGHT")
    style_commands = [
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D9D9D9")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]
    if repeat_rows:
        style_commands.extend([
            ("BACKGROUND", (0, 0), (-1, repeat_rows - 1), colors.HexColor("#1F4E78")),
            ("TEXTCOLOR", (0, 0), (-1, repeat_rows - 1), colors.white),
        ])
    table.setStyle(TableStyle(style_commands))
    return table


def _styles(font_regular: str, font_bold: str) -> dict[str, ParagraphStyle]:
    body = ParagraphStyle(
        "FollowupPdfBody",
        fontName=font_regular,
        fontSize=11,
        leading=17,
        alignment=TA_RIGHT,
        wordWrap="RTL",
        spaceAfter=5,
    )
    return {
        "body": body,
        "body_center": ParagraphStyle(
            "FollowupPdfBodyCenter",
            parent=body,
            alignment=TA_CENTER,
        ),
        "label": ParagraphStyle(
            "FollowupPdfLabel",
            parent=body,
            fontName=font_bold,
            textColor=colors.HexColor("#1F4E78"),
        ),
        "header": ParagraphStyle(
            "FollowupPdfHeader",
            parent=body,
            fontName=font_bold,
            textColor=colors.white,
        ),
        "title": ParagraphStyle(
            "FollowupPdfTitle",
            parent=body,
            fontName=font_bold,
            fontSize=20,
            leading=28,
            alignment=TA_CENTER,
            textColor=colors.HexColor("#1F4E78"),
            spaceAfter=8,
        ),
        "section": ParagraphStyle(
            "FollowupPdfSection",
            parent=body,
            fontName=font_bold,
            fontSize=16,
            leading=22,
            alignment=TA_CENTER,
            textColor=colors.white,
        ),
        "heading": ParagraphStyle(
            "FollowupPdfHeading",
            parent=body,
            fontName=font_bold,
            fontSize=12,
            leading=18,
            textColor=colors.HexColor("#1F4E78"),
            spaceBefore=8,
            spaceAfter=4,
        ),
    }


def _section_banner(text: str, width: float, style: ParagraphStyle) -> Table:
    banner = Table([[_paragraph(text, style)]], colWidths=[width], hAlign="RIGHT")
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#1F4E78")),
        ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#153A5B")),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    return banner


def _operational_story(sections, *, doc_width: float, styles: dict):
    story = []
    for section in sections or []:
        story.append(_paragraph(section.get("title") or "تقرير تشغيلي", styles["heading"]))
        story.append(_paragraph(section.get("subtitle") or "", styles["body"]))
        metrics = [
            [_paragraph("المؤشر", styles["header"]), _paragraph("القيمة", styles["header"])]
        ]
        metrics.extend([
            [_paragraph(metric.get("label", "-"), styles["body"]), _paragraph(metric.get("value", "-"), styles["body"])]
            for metric in section.get("metrics") or []
        ])
        if len(metrics) > 1:
            story.append(_table(
                metrics,
                widths=[doc_width * 0.45, doc_width * 0.55],
                header_style=styles["header"],
                body_style=styles["body"],
                repeat_rows=1,
            ))
        rows = list(section.get("rows") or [])
        if section.get("key") == "consumables":
            headers = ("التاريخ", "الموظف", "الصنف", "الصرف الصافي", "المستودع")
            values = [
                [row.get("date", "-"), row.get("employee", "-"), row.get("item", "-"), row.get("consumed_qty", 0), row.get("warehouse", "-")]
                for row in rows
            ]
        elif section.get("key") in {"technology_requests", "maintenance_requests"}:
            headers = ("التاريخ", "الموظف", "الصنف", "المطلوب", "المعتمد", "الحالة")
            values = [
                [row.get("date", "-"), row.get("employee", "-"), row.get("item", "-"), row.get("requested_qty", 0), row.get("approved_qty", 0), row.get("status", "-")]
                for row in rows
            ]
        else:
            headers = ("التاريخ", "الموظف", "المسار", "السائق", "الحالة", "الغرض")
            values = [
                [row.get("date", "-"), row.get("employee", "-"), row.get("route", "-"), row.get("driver", "-"), row.get("status", "-"), row.get("purpose", "-")]
                for row in rows
            ]
        if values:
            data = [[_paragraph(header, styles["header"]) for header in headers]]
            data.extend([[_paragraph(value, styles["body"]) for value in row] for row in values])
            story.append(_table(
                data,
                widths=[doc_width / len(headers)] * len(headers),
                header_style=styles["header"],
                body_style=styles["body"],
                repeat_rows=1,
            ))
        else:
            story.append(_paragraph("لا توجد حركات أو طلبات خلال فترة التقرير.", styles["body"]))
    return story


def _item_status_label(value: str | None) -> str:
    return {
        "COMPLETED": "منجز",
        "INCOMPLETE": "غير مكتمل",
        "IN_PROGRESS": "قيد التنفيذ",
    }.get((value or "").upper(), value or "-")


def _structured_work_story(items, *, doc_width: float, styles: dict):
    included_items = [
        item
        for item in (items or [])
        if getattr(item, "is_included", True)
    ]
    story = [_paragraph("الأعمال الرئيسية", styles["heading"])]
    if included_items:
        for number, item in enumerate(included_items, start=1):
            content = build_followup_item_content(item)
            story.append(_paragraph(f"{number}. {content['title']}", styles["label"]))
    else:
        story.append(_paragraph("لا توجد أعمال مدرجة في التقرير.", styles["body"]))

    story.append(_paragraph("تفاصيل الأعمال", styles["heading"]))
    for number, item in enumerate(included_items, start=1):
        content = build_followup_item_content(item)
        story.append(_paragraph(f"{number}. {content['title']}", styles["label"]))
        story.append(_paragraph(
            f"الحالة: {_item_status_label(getattr(item, 'status', None))} - {content['status']}",
            styles["body"],
        ))
        if getattr(item, "completed_on", None):
            story.append(_paragraph(
                f"التاريخ: {_date_label(getattr(item, 'completed_on', None))}",
                styles["body"],
            ))
        if content["detail"]:
            story.append(_paragraph(content["detail"], styles["body"]))

    return story


def _attachments_story(names, styles: dict):
    names = [str(name).strip() for name in (names or []) if str(name).strip()]
    if not names:
        return []
    story = [
        _paragraph("الملفات الداعمة", styles["heading"]),
        _paragraph("أُدرجت أسماء المرفقات هنا، وتُضمّن الملفات نفسها داخل نسختي Word وPDF.", styles["body"]),
    ]
    story.extend(_paragraph(f"- {name}", styles["body"]) for name in names)
    return [KeepTogether(story)]


def _report_story(
    report,
    *,
    organization_label: str,
    number: int,
    doc_width: float,
    styles: dict,
    operational_sections=None,
    attachment_names=None,
):
    employee_name = _employee_name(report)
    story = [
        _section_banner(
            f"تقرير الموظف رقم {number}: {employee_name}",
            doc_width,
            styles["section"],
        ),
        Spacer(1, 5 * mm),
    ]
    details = [
        [_paragraph("البيان", styles["header"]), _paragraph("التفاصيل", styles["header"])],
        [_paragraph("الموظف", styles["label"]), _paragraph(employee_name, styles["body"])],
        [_paragraph("التبعية التنظيمية", styles["label"]), _paragraph(organization_label, styles["body"])],
        [_paragraph("المدير المباشر", styles["label"]), _paragraph(_manager_name(report), styles["body"])],
        [
            _paragraph("فترة التقرير", styles["label"]),
            _paragraph(
                _period_label(
                    getattr(report, "period_start", None),
                    getattr(report, "period_end", None),
                ),
                styles["body"],
            ),
        ],
        [
            _paragraph("الحالة", styles["label"]),
            _paragraph(_report_status_label(getattr(report, "status", None)), styles["body"]),
        ],
    ]
    story.append(
        _table(
            details,
            widths=[doc_width * 0.28, doc_width * 0.72],
            header_style=styles["header"],
            body_style=styles["body"],
            repeat_rows=1,
        )
    )
    story.append(Spacer(1, 4 * mm))

    story.extend(_structured_work_story(
        getattr(report, "items", None),
        doc_width=doc_width,
        styles=styles,
    ))

    employee_summary = (
        getattr(report, "employee_summary", None)
        or getattr(report, "ai_summary", None)
        or "-"
    )
    for label, value in (
        ("ملخص الإنجازات", employee_summary),
        ("التحديات أو الاحتياجات", getattr(report, "challenges", None) or "-"),
        ("المطلوب من المدير", getattr(report, "manager_request", None) or "-"),
    ):
        story.extend([
            _paragraph(label, styles["heading"]),
            _paragraph(value, styles["body"]),
        ])
    if getattr(report, "manager_comment", None) or getattr(report, "manager_rating", None):
        story.extend([
            _paragraph("مراجعة المدير", styles["heading"]),
            _paragraph(getattr(report, "manager_comment", None) or "-", styles["body"]),
            _paragraph(
                f"التقييم المختصر: {_rating_label(getattr(report, 'manager_rating', None))}",
                styles["body"],
            ),
        ])
    story.extend(_operational_story(operational_sections, doc_width=doc_width, styles=styles))
    story.extend(_attachments_story(attachment_names, styles))
    return story


def _draw_footer(canvas, document, font_name: str) -> None:
    canvas.saveState()
    canvas.setFont(font_name, 8)
    canvas.setFillColor(colors.HexColor("#666666"))
    canvas.drawCentredString(A4[0] / 2, 10 * mm, f"صفحة {document.page}")
    canvas.restoreState()


def _apply_letterhead(pdf_bytes: bytes, letterhead_path: str | Path | None) -> bytes:
    """Paint the administrator's shared Word letterhead on every PDF page."""
    path = Path(letterhead_path) if letterhead_path else None
    if not path or not path.is_file():
        return pdf_bytes
    try:
        import fitz

        if path.suffix.lower() == ".docx":
            from utils.office_preview import convert_office_to_pdf

            background_bytes = convert_office_to_pdf(path, original_name=path.name)
        elif path.suffix.lower() == ".pdf":
            background_bytes = path.read_bytes()
        else:
            return pdf_bytes

        background = fitz.open(stream=background_bytes, filetype="pdf")
        output = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            if background.page_count < 1:
                return pdf_bytes
            source_page = background[0]
            header_clip = fitz.Rect(
                source_page.rect.x0,
                source_page.rect.y0,
                source_page.rect.x1,
                source_page.rect.y0 + source_page.rect.height * 0.24,
            )
            pixmap = source_page.get_pixmap(
                matrix=fitz.Matrix(2.4, 2.4),
                clip=header_clip,
                alpha=False,
            )
            image_bytes = pixmap.tobytes("png")
            for page in output:
                header_height = min(page.rect.height * 0.24, 190)
                page.insert_image(
                    fitz.Rect(0, 0, page.rect.width, header_height),
                    stream=image_bytes,
                    keep_proportion=False,
                    overlay=False,
                )
            return output.tobytes(garbage=4, deflate=True)
        finally:
            output.close()
            background.close()
    except Exception:
        logger.exception("Failed to apply followup PDF letterhead")
        return pdf_bytes


def _embed_pdf_attachments(pdf_bytes: bytes, attachments_by_report: dict | None) -> bytes:
    """Attach the supporting files to the PDF package for direct opening."""
    attachments = attachments_by_report or {}
    if not any(attachments.values()):
        return pdf_bytes
    try:
        import fitz

        document = fitz.open(stream=pdf_bytes, filetype="pdf")
        used_names: set[str] = set()
        try:
            for report_id, files in attachments.items():
                for original_name, path in files or []:
                    source_path = Path(path)
                    if not source_path.is_file():
                        continue
                    name = Path(str(original_name or source_path.name)).name or source_path.name
                    attachment_name = name
                    if attachment_name.casefold() in used_names:
                        attachment_name = f"report-{report_id}-{name}"
                    used_names.add(attachment_name.casefold())
                    document.embfile_add(
                        attachment_name,
                        source_path.read_bytes(),
                        filename=name,
                        ufilename=name,
                        desc="مرفق داعم لتقرير الإنجاز",
                    )
            return document.tobytes(garbage=4, deflate=True)
        finally:
            document.close()
    except Exception:
        logger.exception("Failed to embed followup PDF attachments")
        return pdf_bytes


def build_followups_bundle_pdf(
    reports,
    *,
    organization_contexts: dict | None = None,
    title: str = "تقرير الإنجاز الموحّد",
    letterhead_path: str | Path | None = None,
    attachment_names_by_report: dict | None = None,
    embedded_attachments_by_report: dict | None = None,
    operational_sections_by_report: dict | None = None,
) -> bytes:
    """Build a paginated Arabic PDF containing one separated section per employee."""
    reports = list(reports or [])
    if not reports:
        raise ValueError("at least one report is required")

    font_regular, font_bold = _register_fonts()
    styles = _styles(font_regular, font_bold)
    stream = BytesIO()
    document = SimpleDocTemplate(
        stream,
        pagesize=A4,
        rightMargin=16 * mm,
        leftMargin=16 * mm,
        topMargin=(40 if letterhead_path else 16) * mm,
        bottomMargin=18 * mm,
        title=title,
        author="Workflow-PNCECS",
    )
    story = [
        _paragraph(title, styles["title"]),
        _paragraph(
            f"عدد الموظفين: {len(reports)} - تقارير الإنجاز المرتبة حسب الهيكل التنظيمي",
            styles["body_center"],
        ),
    ]
    story.append(PageBreak())
    for index, report in enumerate(reports, start=1):
        if index > 1:
            story.append(PageBreak())
        story.extend(
            _report_story(
                report,
                organization_label=_organization_label(report, organization_contexts),
                number=index,
                doc_width=document.width,
                styles=styles,
                attachment_names=(attachment_names_by_report or {}).get(getattr(report, "id", None)),
                operational_sections=(operational_sections_by_report or {}).get(getattr(report, "id", None)),
            )
        )
    document.build(
        story,
        onFirstPage=lambda canvas, doc: _draw_footer(canvas, doc, font_regular),
        onLaterPages=lambda canvas, doc: _draw_footer(canvas, doc, font_regular),
    )
    pdf_bytes = _apply_letterhead(stream.getvalue(), letterhead_path)
    return _embed_pdf_attachments(pdf_bytes, embedded_attachments_by_report)
