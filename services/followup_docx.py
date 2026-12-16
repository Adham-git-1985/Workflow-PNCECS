"""Word export helpers for employee follow-up reports."""

from __future__ import annotations

import io
from copy import deepcopy
from datetime import date
import re
import zipfile
from pathlib import Path

from services.followup_assistant import build_followup_item_content


DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
ARABIC_FONT = "Sakkal Majalla"
DOCUMENT_FONT_SIZE = 16
DEFAULT_PAGE_MARGIN_INCHES = 0.65
TABLE_MAX_WIDTH_INCHES = 7.0


def _followup_item_title(item, fallback: str) -> str:
    """Return the report-facing title without legacy workflow comment lines."""
    title = str(
        getattr(item, "report_title", None)
        or getattr(item, "title", None)
        or fallback
    ).strip()
    if (getattr(item, "source_type", "") or "").upper() == "WORKFLOW_AUDIT":
        title = title.splitlines()[0].strip()
    return title or fallback


def is_valid_docx(path: str | Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            return "word/document.xml" in archive.namelist()
    except (OSError, zipfile.BadZipFile):
        return False


def extract_docx_text(path: str | Path) -> str:
    """Extract readable paragraphs and table rows from an uploaded DOCX."""
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from docx import Document

    document = Document(str(path))
    blocks: list[str] = []
    body = document.element.body
    for element in body.iterchildren():
        if element.tag.endswith("}p"):
            text = Paragraph(element, document).text.strip()
            if text:
                blocks.append(text)
        elif element.tag.endswith("}tbl"):
            table = Table(element, document)
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                values = [value for value in cells if value]
                if values:
                    blocks.append(" | ".join(values))
    return "\n".join(blocks).strip()


_DOCX_REPORT_SECTION_LABELS = {
    "ملخص الإنجازات",
    "الأعمال الرئيسية",
    "تفاصيل الأعمال",
    "التحديات أو الاحتياجات",
    "المطلوب من المدير",
    "مراجعة المدير",
    "الملفات الداعمة",
    "البيانات الأساسية",
    "البيان",
    "التفاصيل",
}
_DOCX_METADATA_LABELS = {
    "الموظف",
    "المدير المباشر",
    "التبعية التنظيمية",
    "فترة التقرير",
    "الحالة",
    "التقييم المختصر",
}
_DOCX_NUMBERED_ITEM_RE = re.compile(r"^\s*(?:\d+|[٠-٩]+)\s*[.)、-]\s*(.+)$")
_DOCX_BULLET_ITEM_RE = re.compile(r"^\s*[-*•▪◦]\s*(.+)$")
_DOCX_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-/]([01]?\d)[-/]([0-3]?\d)(?!\d)")


def _docx_clean_text(value: object) -> str:
    text = str(value or "")
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" \t-–—•،؛:")


def _docx_label(value: object) -> str:
    return _docx_clean_text(value).casefold().replace(" ", "")


def _docx_date(value: object):
    match = _DOCX_DATE_RE.search(str(value or ""))
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _docx_item_status(value: object) -> str:
    normalized = _docx_clean_text(value).casefold()
    # Check negative states first: ``غير مكتمل`` contains the word
    # ``مكتمل`` and would otherwise be classified as completed.
    if any(marker in normalized for marker in ("غير مكتمل", "لم يكتمل", "incomplete")):
        return "INCOMPLETE"
    if any(marker in normalized for marker in ("منجز", "مكتمل", "انتهت", "completed")):
        return "COMPLETED"
    if any(marker in normalized for marker in ("قيد التنفيذ", "جار", "in progress")):
        return "IN_PROGRESS"
    return "COMPLETED"


def _docx_blocks(path: str | Path) -> list[dict[str, object]]:
    """Read body paragraphs and tables in their original Word order."""
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(str(path))
    blocks: list[dict[str, object]] = []
    for element in document.element.body.iterchildren():
        if element.tag.endswith("}p"):
            paragraph = Paragraph(element, document)
            text = _docx_clean_text(paragraph.text)
            if text:
                blocks.append({
                    "kind": "paragraph",
                    "text": text,
                    "style": str(getattr(paragraph.style, "name", "") or ""),
                })
        elif element.tag.endswith("}tbl"):
            table = Table(element, document)
            rows = []
            for row in table.rows:
                values = [_docx_clean_text(cell.text) for cell in row.cells]
                if any(values):
                    rows.append(values)
            if rows:
                blocks.append({"kind": "table", "rows": rows})
    return blocks


def _docx_candidate(title: object, detail: object = "", *, status: str = "COMPLETED", completed_on=None):
    cleaned_title = _docx_clean_text(title)
    if not cleaned_title:
        return None
    numbered = _DOCX_NUMBERED_ITEM_RE.match(cleaned_title)
    bullet = _DOCX_BULLET_ITEM_RE.match(cleaned_title)
    if numbered:
        cleaned_title = _docx_clean_text(numbered.group(1))
    elif bullet:
        cleaned_title = _docx_clean_text(bullet.group(1))
    if not cleaned_title or _docx_label(cleaned_title) in {
        _docx_label(value) for value in _DOCX_REPORT_SECTION_LABELS
    }:
        return None
    return {
        "title": cleaned_title,
        "detail": _docx_clean_text(detail),
        "status": status if status in {"COMPLETED", "IN_PROGRESS", "INCOMPLETE"} else "COMPLETED",
        "completed_on": completed_on,
    }


def _merge_docx_candidate(candidates: list[dict[str, object]], candidate: dict[str, object]) -> None:
    key = _docx_label(candidate.get("title"))
    for existing in candidates:
        if _docx_label(existing.get("title")) != key:
            continue
        detail = _docx_clean_text(existing.get("detail"))
        incoming = _docx_clean_text(candidate.get("detail"))
        if incoming and _docx_label(incoming) != _docx_label(detail):
            existing["detail"] = f"{detail}؛ {incoming}" if detail else incoming
        if candidate.get("completed_on") and not existing.get("completed_on"):
            existing["completed_on"] = candidate["completed_on"]
        if candidate.get("status") != "COMPLETED":
            existing["status"] = candidate["status"]
        return
    candidates.append(candidate)


def extract_docx_report_items(path: str | Path) -> list[dict[str, object]]:
    """Turn a revised Word report into editable title/detail report items.

    The parser prefers a two-column table whose first column is the item and
    whose second column is its detail. If no such table exists, headings,
    bullets, numbered paragraphs, and their following prose are grouped into
    the same structure. It intentionally ignores metadata rows such as the
    employee name and report period.
    """
    blocks = _docx_blocks(path)
    candidates: list[dict[str, object]] = []

    for block in blocks:
        if block.get("kind") != "table":
            continue
        rows = list(block.get("rows") or [])
        if not rows:
            continue
        header = [_docx_label(value) for value in rows[0]]
        title_index = next(
            (index for index, value in enumerate(header)
             if any(marker in value for marker in ("المهمة", "الإنجاز", "العنوان", "العمل", "البيان"))),
            None,
        )
        detail_index = next(
            (index for index, value in enumerate(header)
             if any(marker in value for marker in ("التفصيل", "التفاصيل", "الوصف", "الشرح"))),
            None,
        )
        if title_index is None and len(rows[0]) >= 2:
            title_index, detail_index = 0, 1
        if title_index is None:
            continue
        start_index = 1 if title_index is not None and header else 0
        for row in rows[start_index:]:
            if title_index >= len(row):
                continue
            title = _docx_clean_text(row[title_index])
            if _docx_label(title) in {_docx_label(value) for value in _DOCX_METADATA_LABELS}:
                continue
            if detail_index is not None and detail_index < len(row):
                # Once a dedicated detail column is identified, status/date
                # columns are metadata, not prose to repeat in the detail.
                detail_values = [row[detail_index]] if row[detail_index] else []
            else:
                detail_values = [
                    value
                    for index, value in enumerate(row)
                    if index != title_index and value
                ]
            detail = "؛ ".join(dict.fromkeys(_docx_clean_text(value) for value in detail_values if value))
            candidate = _docx_candidate(
                title,
                detail,
                status=_docx_item_status(" ".join(row)),
                completed_on=_docx_date(" ".join(row)),
            )
            if candidate:
                _merge_docx_candidate(candidates, candidate)

    if candidates:
        return candidates

    current: dict[str, object] | None = None

    def flush_current() -> None:
        nonlocal current
        if current:
            candidate = _docx_candidate(
                current.get("title"),
                current.get("detail"),
                status=str(current.get("status") or "COMPLETED"),
                completed_on=current.get("completed_on"),
            )
            if candidate:
                _merge_docx_candidate(candidates, candidate)
        current = None

    for block in blocks:
        if block.get("kind") != "paragraph":
            continue
        text = _docx_clean_text(block.get("text"))
        label = _docx_label(text)
        if not text or label in {_docx_label(value) for value in _DOCX_REPORT_SECTION_LABELS}:
            continue
        numbered = _DOCX_NUMBERED_ITEM_RE.match(text)
        bullet = _DOCX_BULLET_ITEM_RE.match(text)
        style_name = str(block.get("style") or "").casefold()
        starts_item = bool(numbered or bullet or "heading" in style_name or "عنوان" in style_name)
        if starts_item:
            flush_current()
            current = {
                "title": numbered.group(1) if numbered else bullet.group(1) if bullet else text,
                "detail": "",
                "status": _docx_item_status(text),
                "completed_on": _docx_date(text),
            }
            continue
        if label in {_docx_label(value) for value in _DOCX_METADATA_LABELS}:
            continue
        if current is None:
            # Skip a document-level title when it clearly labels the report;
            # otherwise treat the first meaningful paragraph as an item.
            if any(marker in text for marker in ("تقرير الإنجاز", "ملخص الإنجازات")):
                continue
            current = {
                "title": text,
                "detail": "",
                "status": "COMPLETED",
                "completed_on": _docx_date(text),
            }
        else:
            current["detail"] = f"{current.get('detail')}; {text}".strip("; ")
            if "الحالة" in label:
                current["status"] = _docx_item_status(text)
            if "التاريخ" in label:
                current["completed_on"] = _docx_date(text) or current.get("completed_on")
    flush_current()
    return candidates


def _set_rtl(
    paragraph,
    *,
    bold: bool = False,
    size: int = DOCUMENT_FONT_SIZE,
    color: str | None = None,
    center: bool = False,
    space_after: int = 6,
) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    paragraph.paragraph_format.left_indent = Pt(0)
    paragraph.paragraph_format.right_indent = Pt(0)
    paragraph.paragraph_format.first_line_indent = Pt(0)
    paragraph.paragraph_format.space_before = Pt(0)
    paragraph.paragraph_format.space_after = Pt(space_after)
    p_pr = paragraph._p.get_or_add_pPr()
    if center:
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    else:
        justification = p_pr.find(qn("w:jc"))
        if justification is None:
            justification = OxmlElement("w:jc")
            p_pr.append(justification)
        justification.set(qn("w:val"), "start")
    bidi = p_pr.find(qn("w:bidi"))
    if bidi is None:
        bidi = OxmlElement("w:bidi")
        p_pr.append(bidi)
    bidi.set(qn("w:val"), "1")
    for run in paragraph.runs:
        run.font.name = ARABIC_FONT
        run.font.size = Pt(size)
        run.bold = bold
        if color:
            run.font.color.rgb = RGBColor.from_string(color)
        r_pr = run._element.get_or_add_rPr()
        fonts = r_pr.get_or_add_rFonts()
        fonts.set(qn("w:ascii"), ARABIC_FONT)
        fonts.set(qn("w:hAnsi"), ARABIC_FONT)
        fonts.set(qn("w:cs"), ARABIC_FONT)
        fonts.set(qn("w:eastAsia"), ARABIC_FONT)
        size_cs = r_pr.find(qn("w:szCs"))
        if size_cs is None:
            size_cs = OxmlElement("w:szCs")
            r_pr.append(size_cs)
        size_cs.set(qn("w:val"), str(size * 2))
        rtl = r_pr.find(qn("w:rtl"))
        if rtl is None:
            rtl = OxmlElement("w:rtl")
            r_pr.append(rtl)
        rtl.set(qn("w:val"), "1")


def _set_run_direction(run, *, rtl: bool) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    r_pr = run._element.get_or_add_rPr()
    direction = r_pr.find(qn("w:rtl"))
    if direction is None:
        direction = OxmlElement("w:rtl")
        r_pr.append(direction)
    direction.set(qn("w:val"), "1" if rtl else "0")


def _numbered_paragraph(
    document,
    number: int,
    value: str,
    *,
    bold: bool = False,
    size: int = DOCUMENT_FONT_SIZE,
):
    """Create a stable RTL numbered line with an isolated LTR number."""
    paragraph = document.add_paragraph()
    number_run = paragraph.add_run(f"{number}.")
    paragraph.add_run("\u00a0")
    title_run = paragraph.add_run(value or "-")
    _set_rtl(paragraph, bold=bold, size=size)
    _set_run_direction(number_run, rtl=False)
    _set_run_direction(title_run, rtl=True)
    return paragraph


def _label_value_paragraph(
    document,
    label: str,
    value: str,
    *,
    value_is_ltr: bool = False,
):
    """Write a label and value as separate runs to keep dates/punctuation stable."""
    paragraph = document.add_paragraph()
    paragraph.add_run(f"{label}: ")
    value_run = paragraph.add_run(value or "-")
    _set_rtl(paragraph)
    _set_run_direction(value_run, rtl=not value_is_ltr)
    return paragraph


def _paragraph(
    document,
    value: str,
    *,
    bold: bool = False,
    size: int = DOCUMENT_FONT_SIZE,
    center: bool = False,
):
    paragraph = document.add_paragraph(value or "-")
    _set_rtl(
        paragraph,
        bold=bold,
        size=size,
        color="000000" if bold else None,
        center=center,
    )
    return paragraph


def _date_label(value) -> str:
    return value.strftime("%Y-%m-%d") if value else "-"


def _status_label(value: str | None) -> str:
    return {
        "COMPLETED": "منجز",
        "INCOMPLETE": "غير مكتمل",
        "IN_PROGRESS": "قيد التنفيذ",
    }.get((value or "").upper(), value or "-")


def _set_cell_shading(cell, fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tc_pr = cell._tc.get_or_add_tcPr()
    shading = tc_pr.find(qn("w:shd"))
    if shading is None:
        shading = OxmlElement("w:shd")
        tc_pr.append(shading)
    shading.set(qn("w:fill"), fill)


def _set_cell_margins(cell) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tc_pr = cell._tc.get_or_add_tcPr()
    margins = tc_pr.find(qn("w:tcMar"))
    if margins is None:
        margins = OxmlElement("w:tcMar")
        tc_pr.append(margins)
    for edge in ("top", "start", "bottom", "end"):
        margin = margins.find(qn(f"w:{edge}"))
        if margin is None:
            margin = OxmlElement(f"w:{edge}")
            margins.append(margin)
        margin.set(qn("w:w"), "110")
        margin.set(qn("w:type"), "dxa")


def _set_cell(cell, value: str, *, header: bool = False) -> None:
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT

    cell.text = str(value or "-")
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
    _set_cell_margins(cell)
    if header:
        _set_cell_shading(cell, "1F4E78")
    for paragraph in cell.paragraphs:
        _set_rtl(
            paragraph,
            bold=header,
            size=DOCUMENT_FONT_SIZE,
            color="FFFFFF" if header else None,
            space_after=0,
        )


def _set_period_cell(cell, start, end) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn

    paragraph = cell.paragraphs[0]
    paragraph.clear()
    start_run = paragraph.add_run(_date_label(start))
    connector = paragraph.add_run("\u00a0إلى\u00a0")
    end_run = paragraph.add_run(_date_label(end))
    _set_rtl(paragraph, size=DOCUMENT_FONT_SIZE, space_after=0)
    # Keep the date range itself LTR so the visible order remains start → end
    # even though the surrounding table is RTL.
    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    bidi = paragraph._p.get_or_add_pPr().find(qn("w:bidi"))
    if bidi is not None:
        bidi.set(qn("w:val"), "0")
    _set_run_direction(start_run, rtl=False)
    _set_run_direction(end_run, rtl=False)
    _set_run_direction(connector, rtl=False)


def _set_table_rtl(table, widths: tuple[float, ...]) -> None:
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches

    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    table_pr = table._tbl.tblPr
    layout = table_pr.find(qn("w:tblLayout"))
    if layout is None:
        layout = OxmlElement("w:tblLayout")
        table_pr.append(layout)
    layout.set(qn("w:type"), "fixed")
    table_width = table_pr.find(qn("w:tblW"))
    if table_width is None:
        table_width = OxmlElement("w:tblW")
        table_pr.append(table_width)
    table_width.set(qn("w:w"), str(round(sum(widths) * 1440)))
    table_width.set(qn("w:type"), "dxa")
    bidi_visual = table_pr.find(qn("w:bidiVisual"))
    if bidi_visual is None:
        bidi_visual = OxmlElement("w:bidiVisual")
        table_pr.append(bidi_visual)
    bidi_visual.set(qn("w:val"), "1")

    borders = table_pr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        table_pr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        border = borders.find(qn(f"w:{edge}"))
        if border is None:
            border = OxmlElement(f"w:{edge}")
            borders.append(border)
        border.set(qn("w:val"), "single")
        border.set(qn("w:sz"), "4")
        border.set(qn("w:color"), "D9D9D9")

    for index, width in enumerate(widths):
        if index < len(table.columns):
            table.columns[index].width = Inches(width)
    for row in table.rows:
        for index, cell in enumerate(row.cells):
            if index < len(widths):
                cell.width = Inches(widths[index])


def _fit_table_widths(document, proportions: tuple[float, ...]) -> tuple[float, ...]:
    section = document.sections[-1]
    available_width = (
        section.page_width - section.left_margin - section.right_margin
    ) / 914400
    width = min(TABLE_MAX_WIDTH_INCHES, max(available_width - 0.1, 1.0))
    total = sum(proportions)
    return tuple(width * proportion / total for proportion in proportions)


def _add_rtl_table(document, headers: tuple[str, ...], rows, widths: tuple[float, ...]):
    table = document.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    _set_table_rtl(table, widths)
    for cell, label in zip(table.rows[0].cells, headers):
        _set_cell(cell, label, header=True)
    for values in rows:
        cells = table.add_row().cells
        for cell, value in zip(cells, values):
            _set_cell(cell, value)
        _set_table_rtl(table, widths)
    return table


def _add_hyperlink(paragraph, text: str, url: str) -> None:
    """Add a clickable external hyperlink without changing paragraph layout."""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    relationship_id = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), relationship_id)
    run = OxmlElement("w:r")
    properties = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "0563C1")
    properties.append(color)
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    properties.append(underline)
    fonts = OxmlElement("w:rFonts")
    fonts.set(qn("w:ascii"), ARABIC_FONT)
    fonts.set(qn("w:hAnsi"), ARABIC_FONT)
    fonts.set(qn("w:cs"), ARABIC_FONT)
    properties.append(fonts)
    run.append(properties)
    text_node = OxmlElement("w:t")
    text_node.text = text
    run.append(text_node)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)


def _append_attachment_links(document, attachment_links, *, embedded_attachments=None) -> None:
    links = list(attachment_links or [])
    embedded = [
        (str(name), Path(path))
        for name, path in (embedded_attachments or [])
        if Path(path).is_file()
    ]
    if not links and not embedded:
        return
    _paragraph(document, "الملفات الداعمة", bold=True)
    if embedded:
        _paragraph(
            document,
            "المرفقات مضمّنة داخل هذا الملف. افتح الملف في Microsoft Word ثم انقر مرتين على أيقونة المرفق لفتحه.",
            size=12,
        )
        from services.meeting_service import add_embedded_attachments_to_docx

        add_embedded_attachments_to_docx(
            document,
            embedded,
            icon_path=Path(__file__).resolve().parents[1] / "static" / "images" / "pncecs_logo.png",
        )
    embedded_names = {name.casefold() for name, _path in embedded}
    remaining_links = [
        attachment
        for attachment in links
        if str(attachment.get("name") or "").casefold() not in embedded_names
    ]
    if remaining_links:
        if embedded:
            _paragraph(document, "روابط المرفقات غير المتاحة للإدراج المباشر:", size=12)
        for attachment in remaining_links:
            paragraph = document.add_paragraph()
            _add_hyperlink(
                paragraph,
                f"📎 {attachment.get('name') or 'ملف داعم'}",
                str(attachment.get("url") or ""),
            )
            _set_rtl(paragraph, size=DOCUMENT_FONT_SIZE)


def _append_pending_followup_items(document, items) -> None:
    pending_items = [
        item
        for item in (items or [])
        if getattr(item, "is_included", True)
        and (getattr(item, "status", "") or "").upper() != "COMPLETED"
    ]
    if not pending_items:
        return
    _paragraph(document, "المهام المتأخرة أو قيد التنفيذ", bold=True)
    rows = [
        (
            _followup_item_title(item, "مهمة متابعة"),
            _date_label(getattr(item, "completed_on", None)),
            _status_label(getattr(item, "status", None)),
        )
        for item in pending_items
    ]
    _add_rtl_table(
        document,
        ("المهمة", "الموعد", "الحالة"),
        rows,
        _fit_table_widths(document, (3.5, 1.2, 1.2)),
    )


def _included_followup_items(items):
    return [
        item
        for item in (items or [])
        if getattr(item, "is_included", True)
    ]


def _append_structured_work_sections(document, items) -> None:
    """Append numbered headlines followed by matching professional details."""
    from docx.shared import Pt

    included_items = _included_followup_items(items)
    _paragraph(document, "الأعمال الرئيسية", bold=True, size=DOCUMENT_FONT_SIZE)
    if included_items:
        for number, item in enumerate(included_items, start=1):
            content = build_followup_item_content(item)
            paragraph = _numbered_paragraph(
                document,
                number,
                content["title"],
                bold=True,
                size=DOCUMENT_FONT_SIZE,
            )
            paragraph.paragraph_format.space_after = Pt(3)
    else:
        _paragraph(document, "لا توجد أعمال مدرجة في التقرير.")

    _paragraph(document, "تفاصيل الأعمال", bold=True, size=DOCUMENT_FONT_SIZE)
    for number, item in enumerate(included_items, start=1):
        content = build_followup_item_content(item)
        _numbered_paragraph(
            document,
            number,
            content["title"],
            bold=True,
            size=DOCUMENT_FONT_SIZE,
        )
        status_label = _status_label(getattr(item, "status", None))
        _paragraph(document, f"الحالة: {status_label} - {content['status']}")
        if getattr(item, "completed_on", None):
            _label_value_paragraph(
                document,
                "التاريخ",
                _date_label(getattr(item, "completed_on", None)),
                value_is_ltr=True,
            )
        if content["detail"]:
            _paragraph(document, content["detail"])


def _operational_rows(section: dict) -> tuple[tuple[str, ...], list[tuple[str, ...]], tuple[float, ...]]:
    key = section.get("key")
    rows = list(section.get("rows") or [])
    if key == "consumables":
        headers = ("التاريخ", "الموظف", "الصنف", "الصرف الصافي", "المستودع")
        values = [
            (
                row.get("date", "-"),
                row.get("employee", "-"),
                row.get("item", "-"),
                f"{float(row.get('consumed_qty') or 0):g}",
                row.get("warehouse", "-"),
            )
            for row in rows
        ]
        return headers, values, (1.0, 1.5, 2.6, 1.0, 1.2)
    if key in {"technology_requests", "maintenance_requests"}:
        headers = ("التاريخ", "الموظف", "الصنف", "المطلوب", "المعتمد", "الحالة")
        values = [
            (
                row.get("date", "-"),
                row.get("employee", "-"),
                row.get("item", "-"),
                f"{float(row.get('requested_qty') or 0):g}",
                f"{float(row.get('approved_qty') or 0):g}",
                row.get("status", "-"),
            )
            for row in rows
        ]
        return headers, values, (1.0, 1.4, 2.4, 0.8, 0.8, 1.3)
    headers = ("التاريخ", "الموظف", "المسار", "السائق", "الحالة", "الغرض")
    values = [
        (
            row.get("date", "-"),
            row.get("employee", "-"),
            row.get("route", "-"),
            row.get("driver", "-"),
            row.get("status", "-"),
            row.get("purpose", "-"),
        )
        for row in rows
    ]
    return headers, values, (1.2, 1.4, 2.0, 1.1, 1.2, 1.8)


def _append_operational_sections(document, operational_sections) -> None:
    for section in operational_sections or []:
        _paragraph(document, section.get("title") or "تقرير تشغيلي", bold=True, size=18)
        _paragraph(document, section.get("subtitle") or "")
        metric_rows = [
            (metric.get("label", "-"), str(metric.get("value", "-")))
            for metric in section.get("metrics") or []
        ]
        if metric_rows:
            _add_rtl_table(document, ("المؤشر", "القيمة"), metric_rows, _fit_table_widths(document, (2.0, 3.8)))
        headers, rows, proportions = _operational_rows(section)
        if rows:
            _add_rtl_table(document, headers, rows, _fit_table_widths(document, proportions))
        else:
            _paragraph(document, "لا توجد حركات أو طلبات خلال فترة التقرير.")
        if section.get("truncated"):
            _paragraph(document, "تم عرض أول 250 سجلاً فقط للمحافظة على سرعة التقرير.")


def _template_body_fragments(document) -> list[object]:
    """Capture visible template body content while keeping section settings."""
    body = document.element.body
    return [
        deepcopy(child)
        for child in body.iterchildren()
        if not child.tag.endswith("}sectPr")
    ]


def _clear_document_body(document) -> None:
    body = document.element.body
    for child in list(body):
        if not child.tag.endswith("}sectPr"):
            body.remove(child)


def _append_template_body(document, fragments: list[object]) -> None:
    if not fragments:
        return
    body = document.element.body
    insert_at = max(len(body) - 1, 0)
    for fragment in fragments:
        body.insert(insert_at, deepcopy(fragment))
        insert_at += 1


def build_followup_docx(
    report,
    template_path: str | Path | None = None,
    *,
    attachment_links=None,
    embedded_attachments=None,
    operational_sections=None,
) -> bytes:
    """Build a reviewable report document and preserve an uploaded letterhead."""
    from docx import Document
    from docx.shared import Inches, Pt

    path = Path(template_path) if template_path else None
    document = Document(str(path)) if path and path.is_file() else Document()
    template_fragments = _template_body_fragments(document) if path and path.is_file() else []
    if template_fragments:
        _clear_document_body(document)
    if not path or not path.is_file():
        for section in document.sections:
            section.left_margin = Inches(DEFAULT_PAGE_MARGIN_INCHES)
            section.right_margin = Inches(DEFAULT_PAGE_MARGIN_INCHES)
    try:
        normal = document.styles["Normal"]
        normal.font.name = ARABIC_FONT
        normal.font.size = Pt(DOCUMENT_FONT_SIZE)
    except KeyError:
        pass

    _append_template_body(document, template_fragments)

    title = document.add_paragraph("ملخص الإنجازات")
    try:
        title.style = document.styles["Title"]
    except KeyError:
        pass
    _set_rtl(
        title,
        bold=True,
        size=DOCUMENT_FONT_SIZE,
        color="000000",
        center=True,
    )

    details_rows = []
    for label, value in (
        ("الموظف", getattr(getattr(report, "employee", None), "full_name", "-")),
        ("المدير المباشر", getattr(getattr(report, "manager", None), "full_name", "-")),
        ("فترة التقرير", f"{_date_label(report.period_start)} إلى {_date_label(report.period_end)}"),
        ("الحالة", _report_status_label(report.status)),
    ):
        details_rows.append((label, value))
    details_table = _add_rtl_table(
        document,
        ("البيان", "التفاصيل"),
        details_rows,
        _fit_table_widths(document, (1.9, 3.8)),
    )
    _set_period_cell(details_table.rows[3].cells[1], report.period_start, report.period_end)

    _append_structured_work_sections(document, getattr(report, "items", None))
    employee_summary = (
        getattr(report, "employee_summary", None)
        or getattr(report, "ai_summary", None)
        or "-"
    )
    _paragraph(document, "ملخص الإنجازات", bold=True)
    _paragraph(document, employee_summary)
    _paragraph(document, "التحديات أو الاحتياجات", bold=True)
    _paragraph(document, report.challenges or "-")
    _paragraph(document, "المطلوب من المدير", bold=True)
    _paragraph(document, report.manager_request or "-")

    if report.manager_comment or report.manager_rating:
        _paragraph(document, "مراجعة المدير", bold=True)
        _paragraph(document, report.manager_comment or "-")
        _paragraph(document, f"التقييم المختصر: {report.manager_rating or '-'}")

    _append_operational_sections(document, operational_sections)
    _append_attachment_links(
        document,
        attachment_links,
        embedded_attachments=embedded_attachments,
    )

    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


def _bundle_employee_name(report) -> str:
    employee = getattr(report, "employee", None)
    return (
        getattr(employee, "full_name", None)
        or getattr(employee, "name", None)
        or getattr(employee, "email", None)
        or "موظف غير محدد"
    ).strip()


def _bundle_manager_name(report) -> str:
    manager = getattr(report, "manager", None)
    return (
        getattr(manager, "full_name", None)
        or getattr(manager, "name", None)
        or getattr(manager, "email", None)
        or "غير محدد"
    ).strip()


def _bundle_org_label(report, organization_contexts) -> str:
    contexts = organization_contexts or {}
    context = contexts.get(getattr(report, "id", None))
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


def _prepare_bundle_document(document, *, set_margins: bool = True) -> None:
    from docx.shared import Inches, Pt

    if set_margins:
        for section in document.sections:
            section.left_margin = Inches(DEFAULT_PAGE_MARGIN_INCHES)
            section.right_margin = Inches(DEFAULT_PAGE_MARGIN_INCHES)
            section.top_margin = Inches(DEFAULT_PAGE_MARGIN_INCHES)
            section.bottom_margin = Inches(DEFAULT_PAGE_MARGIN_INCHES)
    try:
        normal = document.styles["Normal"]
        normal.font.name = ARABIC_FONT
        normal.font.size = Pt(DOCUMENT_FONT_SIZE)
    except KeyError:
        pass


def _append_bundle_report(
    document,
    report,
    *,
    organization_label: str,
    number: int,
    attachment_links=None,
    embedded_attachments=None,
    operational_sections=None,
) -> None:
    """Append one self-contained employee section to a consolidated document."""
    from docx.shared import Pt

    employee_name = _bundle_employee_name(report)
    heading = _paragraph(
        document,
        f"تقرير الموظف رقم {number}: {employee_name}",
        bold=True,
        size=20,
        center=True,
    )
    heading.paragraph_format.space_after = Pt(2)
    org_heading = _paragraph(
        document,
        f"التبعية التنظيمية: {organization_label}",
        bold=True,
        size=14,
        center=True,
    )
    org_heading.paragraph_format.space_after = Pt(12)

    details_rows = [
        ("الموظف", employee_name),
        ("التبعية التنظيمية", organization_label),
        ("المدير المباشر", _bundle_manager_name(report)),
        (
            "فترة التقرير",
            f"{_date_label(getattr(report, 'period_start', None))} إلى "
            f"{_date_label(getattr(report, 'period_end', None))}",
        ),
        ("الحالة", _report_status_label(getattr(report, "status", None))),
    ]
    details_table = _add_rtl_table(
        document,
        ("البيان", "التفاصيل"),
        details_rows,
        _fit_table_widths(document, (1.9, 3.8)),
    )
    _set_period_cell(
        details_table.rows[4].cells[1],
        getattr(report, "period_start", None),
        getattr(report, "period_end", None),
    )

    _append_structured_work_sections(document, getattr(report, "items", None))

    employee_summary = (
        getattr(report, "employee_summary", None)
        or getattr(report, "ai_summary", None)
        or "-"
    )
    _paragraph(document, "ملخص الإنجازات", bold=True)
    _paragraph(document, employee_summary)
    _paragraph(document, "التحديات أو الاحتياجات", bold=True)
    _paragraph(document, getattr(report, "challenges", None) or "-")
    _paragraph(document, "المطلوب من المدير", bold=True)
    _paragraph(document, getattr(report, "manager_request", None) or "-")

    manager_comment = getattr(report, "manager_comment", None)
    manager_rating = getattr(report, "manager_rating", None)
    if manager_comment or manager_rating:
        _paragraph(document, "مراجعة المدير", bold=True)
        _paragraph(document, manager_comment or "-")
        _paragraph(document, f"التقييم المختصر: {manager_rating or '-'}")

    _append_operational_sections(document, operational_sections)
    _append_attachment_links(
        document,
        attachment_links,
        embedded_attachments=embedded_attachments,
    )


def build_followups_bundle_docx(
    reports,
    *,
    organization_contexts: dict | None = None,
    title: str = "تقرير الإنجاز الموحّد",
    template_path: str | Path | None = None,
    attachment_links_by_report: dict | None = None,
    embedded_attachments_by_report: dict | None = None,
    operational_sections_by_report: dict | None = None,
) -> bytes:
    """Build one Word file containing approved employee reports.

    Every employee starts on a new page and carries its organizational path in
    the heading and details table, so the document remains readable after it
    is printed or shared outside the portal.
    """
    from docx import Document
    from docx.shared import Pt

    reports = list(reports or [])
    if not reports:
        raise ValueError("at least one report is required")

    path = Path(template_path) if template_path else None
    document = Document(str(path)) if path and path.is_file() else Document()
    template_fragments = _template_body_fragments(document) if path and path.is_file() else []
    if template_fragments:
        _clear_document_body(document)
    _prepare_bundle_document(document, set_margins=not bool(path and path.is_file()))
    _append_template_body(document, template_fragments)

    title_paragraph = _paragraph(document, title, bold=True, size=22, center=True)
    title_paragraph.paragraph_format.space_after = Pt(8)
    _paragraph(
        document,
        f"عدد الموظفين: {len(reports)} - تقارير الإنجاز المرتبة حسب الهيكل التنظيمي",
        size=14,
        center=True,
    )

    for index, report in enumerate(reports, start=1):
        document.add_page_break()
        _append_template_body(document, template_fragments)
        _append_bundle_report(
            document,
            report,
            organization_label=_bundle_org_label(report, organization_contexts),
            number=index,
            attachment_links=(attachment_links_by_report or {}).get(getattr(report, "id", None)),
            embedded_attachments=(embedded_attachments_by_report or {}).get(getattr(report, "id", None)),
            operational_sections=(operational_sections_by_report or {}).get(getattr(report, "id", None)),
        )

    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()
