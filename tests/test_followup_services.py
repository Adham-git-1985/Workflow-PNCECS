from datetime import date
from io import BytesIO
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from flask import Flask
from unittest.mock import patch

from services.followup_assistant import build_followup_analysis
from services.followup_docx import build_followup_docx, extract_docx_report_items
from services.followup_pdf import build_followups_bundle_pdf
from services.meeting_service import validate_embedded_attachments


class FollowupServicesTests(unittest.TestCase):
    def _item(self, item_id, title, status="COMPLETED", included=True, source_type="MANUAL"):
        return SimpleNamespace(
            id=item_id,
            title=title,
            description="تفاصيل البند",
            source_type=source_type,
            status=status,
            is_included=included,
            completed_on=date(2026, 9, 1),
            ai_suggestion=None,
            duplicate_hint=None,
        )

    def test_analysis_marks_duplicates_and_incomplete_items(self):
        analysis = build_followup_analysis([
            self._item(1, "إنجاز التقرير"),
            self._item(2, "إنجاز التقرير"),
            self._item(3, "متابعة الطلب", status="IN_PROGRESS"),
        ])

        self.assertEqual(analysis["duplicate_ids"], {1, 2})
        self.assertIn("يحتاج متابعة", analysis["summary"])
        self.assertIn("غير مكتملة", analysis["notes"])
        self.assertIn("تم إنجاز", analysis["suggestions"][1])

    def test_analysis_shortens_and_rephrases_manual_and_system_items(self):
        manual = self._item(
            1,
            "إعداد التقرير الشهري ومراجعة جميع البيانات والتأكد من اكتمالها " * 20,
        )
        automatic = self._item(
            2,
            "متابعة واعتماد خطوة: طلب توريد أجهزة\n"
            "تفاصيل المعاملة: استكمال مراجعة المواصفات الفنية\n"
            "ملاحظة الإجراء: تم التنسيق مع الوحدة المختصة",
            source_type="WORKFLOW_AUDIT",
        )
        automatic.description = None

        analysis = build_followup_analysis([manual, automatic])

        self.assertLess(len(analysis["suggestions"][1]), len(manual.title))
        self.assertLessEqual(len(analysis["suggestions"][1]), 421)
        self.assertIn(
            "تمت متابعة واعتماد خطوة في «طلب توريد أجهزة»",
            analysis["suggestions"][2],
        )
        self.assertNotIn("تفاصيل المعاملة:", analysis["suggestions"][2])
        self.assertIn("استكمال مراجعة المواصفات الفنية", analysis["suggestions"][2])
        self.assertIn("شملت أبرز الأعمال خلال الفترة", analysis["summary"])
        self.assertLessEqual(len(analysis["summary"]), 240)
        self.assertLessEqual(len(analysis["suggestions"][2]), 240)

    def test_workflow_rewrite_is_formal_and_ignores_correspondence_comments(self):
        workflow = self._item(
            9,
            "العمل على المسار رقم #439 «مسار المشاريع»: مذكرة مشاريع سابقة",
            source_type="WORKFLOW_AUDIT",
        )
        workflow.source_id = 439
        workflow.description = "تحياتي شروق وادهم"

        analysis = build_followup_analysis([workflow])

        suggestion = analysis["suggestions"][9]
        self.assertEqual(
            suggestion,
            "تم العمل على المسار رقم #439 «مسار المشاريع» بشأن مذكرة مشاريع سابقة.",
        )
        self.assertNotIn("تحياتي", suggestion)
        self.assertNotIn("شروق", suggestion)

    def test_analysis_uses_openai_for_natural_rewrites_when_explicitly_enabled(self):
        app = Flask(__name__)
        app.config.update(
            SECRET_KEY="followup-ai-test",
            FOLLOWUPS_AI_ENABLED="1",
            FOLLOWUPS_AI_EXTERNAL_ENABLED="1",
            ASSISTANT_AI_PRIVACY_MODE="PUBLIC_ONLY",
            ASSISTANT_OPENAI_API_KEY="test-key",
            ASSISTANT_OPENAI_MODEL="test-model",
        )
        first = self._item(7, "قمت بإعداد التقرير الشهري ومراجعة البيانات")
        second = self._item(13, "متابعة طلب التوريد والتنسيق مع الجهة المختصة")
        client_response = SimpleNamespace(output_text=json.dumps({
            "suggestions": [
                {"index": 1, "text": "أُعدّ التقرير الشهري ورُوجعت بياناته."},
                {"index": 2, "text": "تمت متابعة طلب التوريد والتنسيق مع الجهة المختصة."},
            ]
        }, ensure_ascii=False))

        client = unittest.mock.MagicMock()
        client.responses.create.return_value = client_response
        with (
            app.app_context(),
            patch("openai.OpenAI", return_value=client),
            patch("assistant.service._openai_http_client", return_value=None),
        ):
            analysis = build_followup_analysis([first, second], user=SimpleNamespace(id=42))

        self.assertEqual(analysis["provider"], "openai")
        self.assertEqual(
            analysis["suggestions"],
            {
                7: "أُعدّ التقرير الشهري ورُوجعت بياناته.",
                13: "تمت متابعة طلب التوريد والتنسيق مع الجهة المختصة.",
            },
        )
        payload = client.responses.create.call_args.kwargs
        self.assertEqual(payload["model"], "test-model")
        self.assertFalse(payload["store"])
        self.assertEqual(payload["text"]["format"]["type"], "json_schema")
        self.assertIn("قمت بإعداد التقرير الشهري", payload["input"][0]["content"])
        self.assertNotIn("followup-ai-test", repr(payload))

    def test_analysis_keeps_external_rewrite_opt_in(self):
        app = Flask(__name__)
        app.config.update(
            FOLLOWUPS_AI_ENABLED="1",
            FOLLOWUPS_AI_EXTERNAL_ENABLED="0",
            ASSISTANT_OPENAI_API_KEY="test-key",
            ASSISTANT_OPENAI_MODEL="test-model",
        )
        with app.app_context(), patch("openai.OpenAI") as openai_client:
            analysis = build_followup_analysis([self._item(1, "إعداد التقرير")])

        self.assertEqual(analysis["provider"], "local")
        openai_client.assert_not_called()

    def test_docx_export_contains_report_details(self):
        report = SimpleNamespace(
            employee=SimpleNamespace(full_name="موظف تجريبي"),
            manager=SimpleNamespace(full_name="مدير تجريبي"),
            period_start=date(2026, 9, 1),
            period_end=date(2026, 9, 5),
            status="REVIEWED",
            items=[self._item(1, "إنجاز التقرير")],
            employee_summary="ملخص الإنجاز",
            ai_summary=None,
            challenges="لا توجد",
            manager_request="دعم بسيط",
            manager_comment="تمت المراجعة",
            manager_rating="GOOD",
        )

        document = Document(BytesIO(build_followup_docx(report)))
        text = " ".join(paragraph.text for paragraph in document.paragraphs)
        table_text = " ".join(cell.text for table in document.tables for row in table.rows for cell in row.cells)
        period_cell = document.tables[0].rows[3].cells[1]
        title = document.paragraphs[0]

        self.assertEqual(title.text, "ملخص الإنجازات")
        self.assertEqual(title.alignment, WD_ALIGN_PARAGRAPH.CENTER)
        self.assertTrue(title.runs[0].bold)
        self.assertEqual(title.runs[0].font.size.pt, 16)
        self.assertEqual(
            title.runs[0]._element.rPr.find(qn("w:szCs")).get(qn("w:val")),
            "32",
        )
        self.assertEqual(
            title.runs[0]._element.rPr.rFonts.get(qn("w:cs")),
            "Sakkal Majalla",
        )
        self.assertNotIn("تقرير إنجاز الموظف", text)
        paragraph_texts = [paragraph.text for paragraph in document.paragraphs]
        self.assertEqual(paragraph_texts.count("ملخص الإنجازات"), 2)
        self.assertIn("ملخص الإنجاز", paragraph_texts)
        self.assertIn("موظف تجريبي", table_text)
        self.assertIn("إنجاز التقرير", text)
        self.assertIn("تضمن العمل ما يلي: تفاصيل البند", text)
        self.assertIn("انتهت المهمة.", text)
        self.assertIn("تمت المراجعة", text)
        self.assertEqual(
            [run.text for run in period_cell.paragraphs[0].runs],
            ["2026-09-01", "\u00a0إلى\u00a0", "2026-09-05"],
        )
        self.assertIsNotNone(
            period_cell.paragraphs[0].runs[1]._element.rPr.find(qn("w:rtl"))
        )
        # The task/date grid was intentionally removed.  Only the compact
        # report metadata table remains; work is shown as numbered headings
        # followed by professional details.
        self.assertEqual(len(document.tables), 1)
        self.assertEqual(
            [cell.text for cell in document.tables[0].rows[0].cells],
            ["البيان", "التفاصيل"],
        )
        for table in document.tables:
            widths = [
                int(cell._tc.tcPr.tcW.get(qn("w:w")))
                for cell in table.rows[0].cells
            ]
            self.assertGreaterEqual(sum(widths), int(6.9 * 1440))
            self.assertLessEqual(sum(widths), int(7.0 * 1440))
            self.assertEqual(table.alignment, WD_TABLE_ALIGNMENT.CENTER)
            self.assertEqual(
                table._tbl.tblPr.find(qn("w:tblLayout")).get(qn("w:type")),
                "fixed",
            )
            self.assertEqual(
                table._tbl.tblPr.find(qn("w:tblW")).get(qn("w:type")),
                "dxa",
            )
        for paragraph in document.paragraphs[1:]:
            self.assertIsNotNone(paragraph._p.pPr.find(qn("w:bidi")))
            self.assertEqual(
                paragraph._p.pPr.find(qn("w:jc")).get(qn("w:val")),
                "start",
            )
            self.assertEqual(paragraph.runs[0].font.size.pt, 16)
            self.assertEqual(
                paragraph.runs[0]._element.rPr.find(qn("w:szCs")).get(qn("w:val")),
                "32",
            )
        for table in document.tables:
            for row in table.rows:
                for cell in row.cells:
                    paragraph = cell.paragraphs[0]
                    self.assertIsNotNone(paragraph._p.pPr.find(qn("w:bidi")))
                    self.assertEqual(
                        paragraph._p.pPr.find(qn("w:jc")).get(qn("w:val")),
                        "right" if "2026-09-01" in paragraph.text else "start",
                    )
                    self.assertEqual(paragraph.runs[0].font.size.pt, 16)
                    self.assertEqual(
                        paragraph.runs[0]._element.rPr.find(qn("w:szCs")).get(qn("w:val")),
                        "32",
                    )

    def test_docx_export_omits_the_empty_task_date_table(self):
        report = SimpleNamespace(
            employee=SimpleNamespace(full_name="موظف تجريبي"),
            manager=SimpleNamespace(full_name="مدير تجريبي"),
            period_start=date(2026, 9, 1),
            period_end=date(2026, 9, 5),
            status="DRAFT",
            items=[],
            employee_summary=None,
            ai_summary=None,
            challenges=None,
            manager_request=None,
            manager_comment=None,
            manager_rating=None,
        )

        document = Document(BytesIO(build_followup_docx(report)))
        self.assertEqual(len(document.tables), 1)
        self.assertIn("لا توجد أعمال مدرجة", " ".join(paragraph.text for paragraph in document.paragraphs))

    def test_revised_docx_table_is_parsed_into_title_detail_items(self):
        document = Document()
        table = document.add_table(rows=1, cols=3)
        table.rows[0].cells[0].text = "البيان"
        table.rows[0].cells[1].text = "التفصيل"
        table.rows[0].cells[2].text = "الحالة"
        row = table.add_row().cells
        row[0].text = "مراجعة ملف الموظف"
        row[1].text = "تدقيق المستندات واستكمال الملاحظات"
        row[2].text = "غير مكتمل"
        content = BytesIO()
        document.save(content)

        with tempfile.TemporaryDirectory() as temp_dir:
            uploaded = Path(temp_dir) / "revised-report.docx"
            uploaded.write_bytes(content.getvalue())
            items = extract_docx_report_items(uploaded)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "مراجعة ملف الموظف")
        self.assertEqual(items[0]["detail"], "تدقيق المستندات واستكمال الملاحظات")
        self.assertEqual(items[0]["status"], "INCOMPLETE")

    def test_docx_export_embeds_supporting_files_as_openable_word_objects(self):
        report = SimpleNamespace(
            employee=SimpleNamespace(full_name="موظف تجريبي"),
            manager=SimpleNamespace(full_name="مدير تجريبي"),
            period_start=date(2026, 9, 1),
            period_end=date(2026, 9, 5),
            status="REVIEWED",
            items=[self._item(1, "إنجاز التقرير")],
            employee_summary=None,
            ai_summary=None,
            challenges=None,
            manager_request=None,
            manager_comment=None,
            manager_rating=None,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            attachment = Path(temp_dir) / "evidence.txt"
            attachment.write_text("supporting evidence", encoding="utf-8")
            document_bytes = build_followup_docx(
                report,
                embedded_attachments=[("evidence.txt", attachment)],
            )
            import fitz
            pdf_bytes = build_followups_bundle_pdf(
                [report],
                attachment_names_by_report={1: ["evidence.txt"]},
                embedded_attachments_by_report={1: [("evidence.txt", attachment)]},
            )

        validate_embedded_attachments(document_bytes, 1)
        document = Document(BytesIO(document_bytes))
        self.assertIn("evidence.txt", " ".join(paragraph.text for paragraph in document.paragraphs))

        pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            self.assertIn("evidence.txt", pdf.embfile_names())
        finally:
            pdf.close()


if __name__ == "__main__":
    unittest.main()
