from datetime import date, datetime
from io import BytesIO
import json
import tempfile
import unittest
from pathlib import Path

from docx import Document
from flask import Flask
from flask_login import LoginManager
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy import event

from extensions import db
from models import (
    AuditLog,
    EmployeeFile,
    EmployeeSecondment,
    EmployeeFollowupCopyRecipient,
    EmployeeFollowupItem,
    EmployeeFollowupReport,
    HRAttendanceDelayRequest,
    HRAttendanceScheduleChangeRequest,
    InvEmployeeRequest,
    InvEmployeeRequestLine,
    InvIssueVoucher,
    InvItem,
    InvWarehouse,
    Notification,
    NotificationEmailDelivery,
    PortalMeeting,
    PortalMeetingParticipant,
    PortalMeetingTask,
    User,
    UserPermission,
    WorkflowInstance,
    WorkflowInstanceStep,
    WorkflowRequest,
    WorkflowTemplate,
)
from portal import portal_bp
from portal.followups import (
    _extract_completed_meetings,
    _extract_completed_meeting_tasks,
    _extract_workflow_accomplishments,
    _followup_attachment_link_token,
    _followup_public_base_url,
    _report_docx_filename,
    send_followup_reminders,
)
from services.followup_operational_reports import build_followup_operational_sections


class FollowupFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        project_root = Path(__file__).resolve().parents[1]
        cls.app = Flask(
            __name__,
            instance_path=cls.temp_dir.name,
            template_folder=str(project_root / "templates"),
        )
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="followup-flow-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)
        login_manager = LoginManager(cls.app)

        @login_manager.user_loader
        def load_user(user_id):
            return db.session.get(User, int(user_id))

        cls.app.register_blueprint(portal_bp)
        cls.app.jinja_loader = ChoiceLoader([
            DictLoader({"portal/layout.html": "{% block content %}{% endblock %}"}),
            cls.app.jinja_loader,
        ])
        cls.app.jinja_env.globals["csrf_token"] = lambda: "test-token"

    @classmethod
    def tearDownClass(cls):
        cls.temp_dir.cleanup()

    def setUp(self):
        with self.app.app_context():
            db.drop_all()
            db.create_all()
            manager = User(
                email="followup-manager@example.test",
                name="Manager",
                password_hash="not-used-in-test",
                role="EMPLOYEE",
            )
            second_manager = User(
                email="followup-second-manager@example.test",
                name="Second Manager",
                password_hash="not-used-in-test",
                role="EMPLOYEE",
            )
            employee = User(
                email="followup-employee@example.test",
                name="Employee",
                password_hash="not-used-in-test",
                role="EMPLOYEE",
            )
            outsider = User(
                email="followup-outsider@example.test",
                name="Outsider",
                password_hash="not-used-in-test",
                role="EMPLOYEE",
            )
            db.session.add_all([manager, second_manager, employee, outsider])
            db.session.flush()
            self.manager_id = manager.id
            self.second_manager_id = second_manager.id
            self.employee_id = employee.id
            self.outsider_id = outsider.id
            db.session.add_all([
                UserPermission(
                    user_id=self.employee_id,
                    key="FOLLOWUPS_CREATE",
                    is_allowed=True,
                ),
                UserPermission(
                    user_id=self.employee_id,
                    key="FOLLOWUPS_READ",
                    is_allowed=True,
                ),
                UserPermission(
                    user_id=self.manager_id,
                    key="FOLLOWUPS_REVIEW",
                    is_allowed=True,
                ),
                UserPermission(
                    user_id=self.second_manager_id,
                    key="FOLLOWUPS_REVIEW",
                    is_allowed=True,
                ),
                UserPermission(
                    user_id=self.outsider_id,
                    key="FOLLOWUPS_READ",
                    is_allowed=True,
                ),
                EmployeeFile(
                    user_id=self.employee_id,
                    direct_manager_user_id=self.manager_id,
                ),
            ])
            db.session.commit()

        self.employee_client = self.app.test_client()
        self.manager_client = self.app.test_client()
        self.second_manager_client = self.app.test_client()
        self.outsider_client = self.app.test_client()
        with self.employee_client.session_transaction() as session:
            session["_user_id"] = str(self.employee_id)
            session["_fresh"] = True
        with self.manager_client.session_transaction() as session:
            session["_user_id"] = str(self.manager_id)
            session["_fresh"] = True
        with self.second_manager_client.session_transaction() as session:
            session["_user_id"] = str(self.second_manager_id)
            session["_fresh"] = True
        with self.outsider_client.session_transaction() as session:
            session["_user_id"] = str(self.outsider_id)
            session["_fresh"] = True

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()

    def _authenticated_client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(user_id)
            session["_fresh"] = True
        return client

    def test_direct_manager_can_review_only_after_employee_submits(self):
        with self.app.app_context():
            db.session.add(UserPermission(
                user_id=self.manager_id,
                key="FOLLOWUPS_MANAGE",
                is_allowed=True,
            ))
            db.session.commit()

        response = self.employee_client.post(
            "/portal/followups/new",
            data={"period_start": "2026-09-01", "period_end": "2026-09-05"},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report_id = EmployeeFollowupReport.query.one().id

        self.assertEqual(
            self.manager_client.get(f"/portal/followups/{report_id}").status_code,
            403,
        )
        dashboard = self.manager_client.get("/portal/followups")
        self.assertEqual(dashboard.status_code, 200)
        self.assertNotIn(b"2026-09-05", dashboard.data)

        response = self.employee_client.post(
            f"/portal/followups/{report_id}/update",
            data={"action": "submit"},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, report_id)
            self.assertEqual(report.status, "SUBMITTED")
            self.assertEqual(
                Notification.query.filter_by(
                    user_id=self.manager_id,
                    type="FOLLOWUP_SUBMITTED",
                ).count(),
                1,
            )

        self.assertEqual(
            self.manager_client.get(f"/portal/followups/{report_id}").status_code,
            200,
        )

        response = self.manager_client.post(
            f"/portal/followups/{report_id}/review",
            data={
                "action": "review",
                "manager_comment": "Reviewed",
                "manager_rating": "GOOD",
            },
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, report_id)
            self.assertEqual(report.status, "REVIEWED")
            self.assertEqual(report.manager_comment, "Reviewed")
            self.assertIsNotNone(report.reviewed_at)
            review_notification = Notification.query.filter_by(
                user_id=self.employee_id,
                type="FOLLOWUP_REVIEWED",
                target_type="EMPLOYEE_FOLLOWUP_REPORT",
                target_id=report_id,
            ).one()
            self.assertEqual(review_notification.created_at, report.reviewed_at)
            self.assertIn("مراجعة تقرير الإنجاز", review_notification.message)

        employee_view = self.employee_client.get(f"/portal/followups/{report_id}")
        self.assertEqual(employee_view.status_code, 200)
        self.assertIn("تمت مراجعة التقرير بتاريخ".encode("utf-8"), employee_view.data)

    def test_employee_cannot_duplicate_a_report_period_until_old_report_is_deleted(self):
        report_data = {
            "period_start": "2026-09-01",
            "period_end": "2026-09-05",
        }

        first = self.employee_client.post("/portal/followups/new", data=report_data)
        self.assertEqual(first.status_code, 302)

        duplicate = self.employee_client.post("/portal/followups/new", data=report_data)
        self.assertEqual(duplicate.status_code, 200)

        with self.app.app_context():
            reports = EmployeeFollowupReport.query.filter_by(
                employee_user_id=self.employee_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 5),
            ).all()
            self.assertEqual(len(reports), 1)
            report_id = reports[0].id

        deleted = self.employee_client.post(f"/portal/followups/{report_id}/delete")
        self.assertEqual(deleted.status_code, 302)

        second = self.employee_client.post("/portal/followups/new", data=report_data)
        self.assertEqual(second.status_code, 302)
        with self.app.app_context():
            self.assertEqual(
                EmployeeFollowupReport.query.filter_by(
                    employee_user_id=self.employee_id,
                    period_start=date(2026, 9, 1),
                    period_end=date(2026, 9, 5),
                ).count(),
                1,
            )

    def test_manager_approval_notifies_secretary_and_secretary_sees_approved_reports(self):
        with self.app.app_context():
            secretary = User(
                email="followup-secretary@example.test",
                name="Secretary General",
                password_hash="not-used-in-test",
                role="General_secretary",
            )
            super_admin = User(
                email="followup-super@example.test",
                name="Super Admin",
                password_hash="not-used-in-test",
                role="SUPER_ADMIN",
            )
            approved_report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 5),
                status="SUBMITTED",
                submitted_at=datetime(2026, 9, 5, 12, 0),
            )
            pending_report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 5),
                status="SUBMITTED",
                submitted_at=datetime(2026, 10, 5, 12, 0),
            )
            db.session.add_all([secretary, super_admin, approved_report, pending_report])
            db.session.commit()
            approved_report_id = approved_report.id
            pending_report_id = pending_report.id
            secretary_id = secretary.id
            super_admin_id = super_admin.id

        response = self.manager_client.post(
            f"/portal/followups/{approved_report_id}/review",
            data={"action": "review", "manager_comment": "Approved"},
        )
        self.assertEqual(response.status_code, 302)

        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, approved_report_id)
            self.assertEqual(report.status, "REVIEWED")
            self.assertEqual(
                Notification.query.filter_by(
                    user_id=secretary_id,
                    type="FOLLOWUP_REVIEWED",
                ).count(),
                1,
            )
            self.assertEqual(
                Notification.query.filter_by(
                    user_id=super_admin_id,
                    type="FOLLOWUP_REVIEWED",
                ).count(),
                1,
            )

        secretary_client = self._authenticated_client(secretary_id)
        dashboard = secretary_client.get("/portal/followups")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"Employee", dashboard.data)
        self.assertEqual(
            secretary_client.get(f"/portal/followups/{approved_report_id}").status_code,
            200,
        )
        self.assertEqual(
            secretary_client.get(f"/portal/followups/{pending_report_id}").status_code,
            403,
        )

    def test_super_admin_cannot_see_drafts_and_admin_page_is_paginated(self):
        with self.app.app_context():
            secretary = User(
                email="followup-secretary-paging@example.test",
                name="Secretary Paging",
                password_hash="not-used-in-test",
                role="General_secretary",
            )
            super_admin = User(
                email="followup-super-paging@example.test",
                name="Super Paging",
                password_hash="not-used-in-test",
                role="SUPER_ADMIN",
            )
            reports = [
                EmployeeFollowupReport(
                    employee_user_id=self.employee_id,
                    period_start=date(2026, 11, index + 1),
                    period_end=date(2026, 11, index + 2),
                    status="REVIEWED",
                    reviewed_at=datetime(2026, 11, index + 2, 12, 0),
                )
                for index in range(11)
            ]
            bypass_report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                period_start=date(2026, 12, 1),
                period_end=date(2026, 12, 2),
                status="DRAFT",
            )
            db.session.add_all([secretary, super_admin, *reports, bypass_report])
            db.session.commit()
            secretary_id = secretary.id
            super_admin_id = super_admin.id
            bypass_report_id = bypass_report.id

        super_client = self._authenticated_client(super_admin_id)
        self.assertEqual(
            super_client.get(f"/portal/followups/{bypass_report_id}").status_code,
            403,
        )
        response = super_client.post(
            f"/portal/followups/{bypass_report_id}/review",
            data={"action": "approve"},
        )
        self.assertEqual(response.status_code, 403)
        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, bypass_report_id)
            self.assertEqual(report.status, "DRAFT")
            self.assertIsNone(report.reviewed_at)
            self.assertEqual(
                AuditLog.query.filter_by(
                    target_type="EMPLOYEE_FOLLOWUP_REPORT",
                    target_id=bypass_report_id,
                    action="FOLLOWUP_SUPER_ADMIN_APPROVE",
                ).count(),
                0,
            )

        old_page_size = self.app.config.get("FOLLOWUPS_PAGE_SIZE")
        self.app.config["FOLLOWUPS_PAGE_SIZE"] = 10
        try:
            dashboard = super_client.get("/portal/followups?secretary_page=2&latest=0")
        finally:
            self.app.config["FOLLOWUPS_PAGE_SIZE"] = old_page_size
        self.assertEqual(dashboard.status_code, 200)
        self.assertNotIn(b"2026-12-01", dashboard.data)

        secretary_client = self._authenticated_client(secretary_id)
        self.assertEqual(
            secretary_client.get(f"/portal/followups/{bypass_report_id}").status_code,
            403,
        )
        self.assertIn("صفحة 2 من 2".encode(), dashboard.data)

        with self.app.app_context():
            self.assertEqual(
                Notification.query.filter_by(
                    user_id=secretary_id,
                    type="FOLLOWUP_REVIEWED",
                ).count(),
                0,
            )

    def test_employee_can_choose_one_direct_manager_for_submission(self):
        with self.app.app_context():
            db.session.add(EmployeeSecondment(
                user_id=self.employee_id,
                date_from="2000-01-01",
                date_to="2099-12-31",
                direct_manager_user_id=self.second_manager_id,
            ))
            db.session.commit()

        form_page = self.employee_client.get("/portal/followups/new")
        self.assertEqual(form_page.status_code, 200)
        self.assertIn(b"manager_user_id", form_page.data)
        self.assertIn(b"Second Manager", form_page.data)

        response = self.employee_client.post(
            "/portal/followups/new",
            data={
                "period_start": "2026-09-01",
                "period_end": "2026-09-05",
                "manager_user_id": str(self.second_manager_id),
            },
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report_id = EmployeeFollowupReport.query.one().id
            report = db.session.get(EmployeeFollowupReport, report_id)
            self.assertEqual(report.manager_user_id, self.second_manager_id)

        response = self.employee_client.post(
            f"/portal/followups/{report_id}/update",
            data={"action": "submit"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.manager_client.get(f"/portal/followups/{report_id}").status_code,
            403,
        )
        self.assertEqual(
            self.second_manager_client.get(f"/portal/followups/{report_id}").status_code,
            200,
        )

    def test_user_with_followups_read_can_delete_any_report(self):
        with self.app.app_context():
            report = EmployeeFollowupReport(
                employee_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 5),
                status="DRAFT",
            )
            db.session.add(report)
            db.session.commit()
            report_id = report.id

        response = self.employee_client.post(f"/portal/followups/{report_id}/delete")

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertIsNone(db.session.get(EmployeeFollowupReport, report_id))

    def test_manual_achievement_accepts_long_text(self):
        long_title = "إنجاز تفصيلي " * 400
        with self.app.app_context():
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 5),
                status="DRAFT",
            )
            db.session.add(report)
            db.session.commit()
            report_id = report.id

        response = self.employee_client.post(
            f"/portal/followups/{report_id}/items",
            data={"title": long_title, "completed_on": "2026-09-03"},
        )

        self.assertEqual(response.status_code, 302)
        view = self.employee_client.get(f"/portal/followups/{report_id}")
        self.assertEqual(view.status_code, 200)
        self.assertIn(b'<textarea id="title_', view.data)
        self.assertIn(b'name="title" required rows="5"', view.data)
        self.assertIn(b'include-all-items-', view.data)
        self.assertIn("مهام على مسار".encode(), view.data)
        self.assertLess(
            view.data.index("إضافة إنجاز يدوي".encode()),
            view.data.index("مهام على مسار".encode()),
        )
        with self.app.app_context():
            item = EmployeeFollowupReport.query.get(report_id).items[0]
            self.assertEqual(item.title, long_title.strip())

    def test_manual_achievement_json_add_is_immediate_and_keeps_manual_item_included(self):
        with self.app.app_context():
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 5),
                status="DRAFT",
            )
            path_item = EmployeeFollowupItem(
                report=report,
                source_type="WORKFLOW_AUDIT",
                source_id=901,
                title="Path work",
                completed_on=date(2026, 9, 2),
                status="COMPLETED",
                is_included=True,
            )
            db.session.add_all([report, path_item])
            db.session.commit()
            report_id = report.id

        response = self.employee_client.post(
            f"/portal/followups/{report_id}/items",
            data={"title": "Manual achievement", "completed_on": "2026-09-03"},
            headers={
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["item"]["title"], "Manual achievement")

        manual_id = payload["item"]["id"]
        response = self.employee_client.post(
            f"/portal/followups/{report_id}/update",
            data={"action": "save"},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            items = {item.id: item for item in EmployeeFollowupReport.query.get(report_id).items}
            self.assertTrue(items[manual_id].is_included)
            self.assertFalse(items[path_item.id].is_included)

    def test_late_completed_and_overdue_meeting_tasks_are_imported(self):
        with self.app.app_context():
            meeting = PortalMeeting(
                title="Follow-up meeting",
                start_at=datetime(2026, 9, 1, 9, 0),
                created_by_user_id=self.manager_id,
            )
            late_completed = PortalMeetingTask(
                meeting=meeting,
                title="Late completed task",
                assignee_user_id=self.employee_id,
                due_date=date(2026, 9, 3),
                status="DONE",
                completed_at=datetime(2026, 10, 1, 10, 0),
            )
            overdue = PortalMeetingTask(
                meeting=meeting,
                title="Overdue task",
                assignee_user_id=self.employee_id,
                due_date=date(2026, 9, 4),
                status="OPEN",
            )
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 30),
                status="DRAFT",
            )
            db.session.add_all([meeting, report])
            db.session.commit()

            self.assertEqual(_extract_completed_meeting_tasks(report), 2)
            db.session.commit()
            items = {
                item.title: item
                for item in EmployeeFollowupItem.query.filter_by(report_id=report.id).all()
            }
            self.assertEqual(items["Late completed task"].status, "COMPLETED")
            self.assertEqual(items["Late completed task"].completed_on, date(2026, 9, 3))
            self.assertEqual(items["Overdue task"].status, "INCOMPLETE")

    def test_employee_can_hide_permission_backed_operational_report(self):
        with self.app.app_context():
            db.session.add(UserPermission(
                user_id=self.employee_id,
                key="INVENTORY_REQUEST_APPROVE",
                is_allowed=True,
            ))
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 30),
                status="DRAFT",
            )
            db.session.add(report)
            db.session.commit()
            report_id = report.id

        page = self.employee_client.get(f"/portal/followups/{report_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"show_operational_consumables", page.data)
        self.assertNotIn(b"bi-box-seam", page.data)

        preview = self.employee_client.get(
            f"/portal/followups/{report_id}/operational-sections"
            "?show_operational_consumables=1"
        )
        self.assertEqual(preview.status_code, 200)
        self.assertIn(b"bi-box-seam", preview.data)

        hidden_preview = self.employee_client.get(
            f"/portal/followups/{report_id}/operational-sections"
            "?show_operational_consumables=0"
        )
        self.assertEqual(hidden_preview.status_code, 200)
        self.assertNotIn(b"bi-box-seam", hidden_preview.data)

        response = self.employee_client.post(
            f"/portal/followups/{report_id}/update",
            data={
                "action": "save",
                "operational_visibility_form": "1",
                "show_operational_consumables": "1",
            },
        )
        self.assertEqual(response.status_code, 302)
        enabled_page = self.employee_client.get(f"/portal/followups/{report_id}")
        self.assertIn(b"bi-box-seam", enabled_page.data)
        operational_start = enabled_page.data.find(b'<details class="followup-operational mb-4"')
        self.assertGreaterEqual(operational_start, 0)
        self.assertIn(b" open>", enabled_page.data[operational_start:operational_start + 300])

        response = self.employee_client.post(
            f"/portal/followups/{report_id}/update",
            data={
                "action": "save",
                "operational_visibility_form": "1",
                "show_operational_consumables": "0",
            },
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, report_id)
            self.assertFalse(json.loads(report.operational_sections_json)["consumables"])

        hidden_page = self.employee_client.get(f"/portal/followups/{report_id}")
        self.assertEqual(hidden_page.status_code, 200)
        self.assertIn(b"show_operational_consumables", hidden_page.data)
        self.assertNotIn(b"bi-box-seam", hidden_page.data)

    def test_consumables_report_includes_linked_vouchers_regardless_of_voucher_kind(self):
        with self.app.app_context():
            db.session.add(UserPermission(
                user_id=self.employee_id,
                key="INVENTORY_REQUEST_APPROVE",
                is_allowed=True,
            ))
            warehouse = InvWarehouse(name="Main warehouse", code="MAIN")
            item = InvItem(name="Printer paper", code="PAPER-001", unit="pack")
            request = InvEmployeeRequest(
                requester_user_id=self.outsider_id,
                items_text="Printer paper",
                purpose="Office supplies",
                status="APPROVED",
            )
            db.session.add_all([warehouse, item, request])
            db.session.flush()
            voucher = InvIssueVoucher(
                issue_kind="ROOM",
                voucher_no="ROOM-2026-001",
                voucher_date="2026-09-15",
                from_warehouse_id=warehouse.id,
            )
            db.session.add(voucher)
            db.session.flush()
            db.session.add(InvEmployeeRequestLine(
                request_id=request.id,
                item_id=item.id,
                requested_qty=2,
                approved_qty=2,
                warehouse_id=warehouse.id,
                issue_voucher_id=voucher.id,
            ))
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 30),
                status="DRAFT",
                operational_sections_json=json.dumps({"consumables": True}),
            )
            db.session.add(report)
            db.session.commit()

            sections = build_followup_operational_sections(report)
            consumables = next(
                section for section in sections if section["key"] == "consumables"
            )
            self.assertEqual(len(consumables["rows"]), 1)
            self.assertEqual(consumables["rows"][0]["request_id"], request.id)
            self.assertEqual(consumables["rows"][0]["consumed_qty"], 2.0)

    def test_overdue_meeting_task_is_synced_on_existing_report_and_can_be_removed(self):
        with self.app.app_context():
            meeting = PortalMeeting(
                title="Older follow-up meeting",
                start_at=datetime(2026, 8, 1, 9, 0),
                created_by_user_id=self.manager_id,
            )
            overdue = PortalMeetingTask(
                meeting=meeting,
                title="Meeting task that must appear",
                assignee_user_id=self.employee_id,
                due_date=date(2026, 8, 20),
                status="OPEN",
            )
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 30),
                status="DRAFT",
            )
            db.session.add_all([meeting, report])
            db.session.commit()
            report_id = report.id
            task_id = overdue.id

        page = self.employee_client.get(f"/portal/followups/{report_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Meeting task that must appear".encode(), page.data)
        with self.app.app_context():
            item = EmployeeFollowupItem.query.filter_by(
                report_id=report_id,
                source_type="MEETING_TASK",
                source_id=task_id,
            ).one()
            item_id = item.id

        removed = self.employee_client.post(
            f"/portal/followups/{report_id}/items/{item_id}/delete"
        )
        self.assertEqual(removed.status_code, 302)
        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, report_id)
            item = EmployeeFollowupItem.query.filter_by(id=item_id).one()
            self.assertFalse(item.is_included)
            self.assertEqual(json.loads(report.excluded_meeting_task_ids_json), [task_id])
            self.assertEqual(_extract_completed_meeting_tasks(report), 0)

    def test_invited_past_meeting_is_added_to_report_even_without_a_task(self):
        with self.app.app_context():
            meeting = PortalMeeting(
                title="Invited October meeting",
                description="Meeting details",
                start_at=datetime(2026, 10, 20, 10, 0),
                created_by_user_id=self.manager_id,
            )
            db.session.add(meeting)
            db.session.flush()
            db.session.add(PortalMeetingParticipant(
                meeting_id=meeting.id,
                user_id=self.employee_id,
                role="ATTENDEE",
                attendance_status="INVITED",
            ))
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                status="DRAFT",
            )
            db.session.add(report)
            db.session.commit()
            report_id = report.id
            meeting_id = meeting.id

        page = self.employee_client.get(f"/portal/followups/{report_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("اجتماع: Invited October meeting".encode(), page.data)
        with self.app.app_context():
            item = EmployeeFollowupItem.query.filter_by(
                report_id=report_id,
                source_type="MEETING",
                source_id=meeting_id,
            ).one()
            self.assertEqual(item.completed_on, date(2026, 10, 20))
            self.assertEqual(item.status, "COMPLETED")

    def test_attendance_delay_workflows_are_never_imported_or_left_in_report(self):
        with self.app.app_context():
            delay_request = WorkflowRequest(
                requester_id=self.employee_id,
                title="نموذج تبرير غياب / تأخير",
                description="مسار تبرير العمل",
                status="IN_PROGRESS",
            )
            normal_request = WorkflowRequest(
                requester_id=self.employee_id,
                title="معاملة عمل عادية",
                description="إنجاز فعلي",
                status="IN_PROGRESS",
            )
            schedule_request = WorkflowRequest(
                requester_id=self.employee_id,
                title="تعديل جدول الدوام",
                description="طلب إداري لتعديل الدوام",
                status="IN_PROGRESS",
            )
            db.session.add_all([delay_request, normal_request, schedule_request])
            db.session.flush()
            db.session.add(HRAttendanceDelayRequest(
                workflow_request_id=delay_request.id,
                employee_id=self.employee_id,
                initiated_by_id=self.manager_id,
                delay_day="2026-10-20",
                late_minutes=25,
            ))
            db.session.add(HRAttendanceScheduleChangeRequest(
                workflow_request_id=schedule_request.id,
                employee_id=self.employee_id,
                period_start="2026-10-01",
                period_end="2026-10-31",
                reason="سبب إداري",
                current_schedule_json="{}",
                requested_schedule_json="{}",
                comparison_text="لا يوجد",
                manager_user_id=self.manager_id,
                general_director_user_id=self.manager_id,
                hr_approver_user_id=self.manager_id,
                secretary_general_user_id=self.manager_id,
            ))
            delay_audit = AuditLog(
                request_id=delay_request.id,
                user_id=self.manager_id,
                action="STEP_APPROVED",
                created_at=datetime(2026, 10, 20, 11, 0),
            )
            normal_audit = AuditLog(
                request_id=normal_request.id,
                user_id=self.employee_id,
                action="STEP_APPROVED",
                created_at=datetime(2026, 10, 21, 11, 0),
            )
            schedule_audit = AuditLog(
                request_id=schedule_request.id,
                user_id=self.employee_id,
                action="STEP_APPROVED",
                created_at=datetime(2026, 10, 22, 11, 0),
            )
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
                status="DRAFT",
            )
            db.session.add_all([delay_audit, normal_audit, schedule_audit, report])
            db.session.flush()
            db.session.add(EmployeeFollowupItem(
                report_id=report.id,
                source_type="WORKFLOW_AUDIT",
                source_id=delay_audit.id,
                title="مسار تبرير قديم يجب إزالته",
                completed_on=date(2026, 10, 20),
                status="COMPLETED",
                is_included=True,
            ))
            db.session.add(EmployeeFollowupItem(
                report_id=report.id,
                source_type="WORKFLOW_AUDIT",
                source_id=schedule_audit.id,
                title="طلب تعديل دوام قديم يجب إزالته",
                completed_on=date(2026, 10, 22),
                status="COMPLETED",
                is_included=True,
            ))
            db.session.commit()
            report_id = report.id

            imported = _extract_workflow_accomplishments(report)
            db.session.commit()
            items = EmployeeFollowupItem.query.filter_by(report_id=report_id).all()
            self.assertEqual(imported, 1)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].source_id, normal_request.id)

    def test_word_attachment_link_returns_the_file_without_report_page_redirect(self):
        with self.app.app_context():
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 5),
                status="DRAFT",
            )
            db.session.add(report)
            db.session.commit()
            report_id = report.id

        upload = self.employee_client.post(
            f"/portal/followups/{report_id}/attachments",
            data={"supporting_files": (BytesIO(b"direct attachment bytes"), "evidence.txt")},
        )
        self.assertEqual(upload.status_code, 302)
        with self.app.app_context():
            attachment = EmployeeFollowupReport.query.get(report_id).attachments[0]
            token = _followup_attachment_link_token(report_id, attachment.id)

        # A signed link must not disclose an employee's private draft.
        direct = self.app.test_client().get(
            f"/portal/followups/attachments/link/{token}?inline=1"
        )
        self.assertEqual(direct.status_code, 404)

        # The employee can still open the draft attachment through the
        # authenticated download route.
        employee_direct = self.employee_client.get(
            f"/portal/followups/{report_id}/attachments/{attachment.id}/download?inline=1"
        )
        self.assertEqual(employee_direct.status_code, 200)
        self.assertEqual(employee_direct.data, b"direct attachment bytes")

        # Once the employee submits the report, the exported-document link is
        # allowed to work without an application session.
        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, report_id)
            report.status = "SUBMITTED"
            db.session.commit()

        direct = self.app.test_client().get(
            f"/portal/followups/attachments/link/{token}?inline=1"
        )
        self.assertEqual(direct.status_code, 200)
        self.assertEqual(direct.data, b"direct attachment bytes")
        self.assertIn("inline", direct.headers.get("Content-Disposition", "").lower())

    def test_followup_links_use_internal_host_inside_and_public_host_outside(self):
        old_config = {
            key: self.app.config.get(key)
            for key in ("PUBLIC_BASE_URL", "TESTING", "DEBUG")
        }
        self.app.config.update(
            PUBLIC_BASE_URL="http://masar.plo.ps",
            TESTING=False,
            DEBUG=False,
        )
        try:
            with self.app.test_request_context(
                "/portal/followups/1",
                base_url="http://10.10.10.204",
            ):
                self.assertEqual(
                    _followup_public_base_url(),
                    "http://10.10.10.204",
                )

            with self.app.test_request_context(
                "/portal/followups/1",
                base_url="http://masar.plo.ps",
            ):
                self.assertEqual(
                    _followup_public_base_url(),
                    "http://masar.plo.ps",
                )

            with self.app.test_request_context(
                "/portal/followups/1",
                base_url="http://127.0.0.1",
            ):
                self.assertEqual(
                    _followup_public_base_url(),
                    "http://10.10.10.204",
                )
        finally:
            self.app.config.update(old_config)

    def test_uploading_report_docx_replaces_the_previous_version(self):
        with self.app.app_context():
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 5),
                status="DRAFT",
            )
            db.session.add(report)
            db.session.commit()
            report_id = report.id

        def docx_content(text: str) -> bytes:
            document = Document()
            document.add_paragraph(text)
            content = BytesIO()
            document.save(content)
            return content.getvalue()

        first_document = docx_content("first version")
        second_document = docx_content("second version")

        response = self.employee_client.post(
            f"/portal/followups/{report_id}/attachments",
            data={"report_docx": (BytesIO(first_document), "first.docx")},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            first_attachment = EmployeeFollowupReport.query.get(report_id).attachments[0]
            first_path = (
                Path(self.app.instance_path) / "uploads" / "employee_followups"
                / str(report_id) / first_attachment.stored_name
            )
            self.assertTrue(first_path.is_file())
            extracted_items = [
                item
                for item in EmployeeFollowupReport.query.get(report_id).items
                if item.source_type == "REPORT_DOCX"
            ]
            self.assertEqual(len(extracted_items), 1)
            self.assertIn("first version", extracted_items[0].title)

        response = self.employee_client.post(
            f"/portal/followups/{report_id}/attachments",
            data={"report_docx": (BytesIO(second_document), "second.docx")},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            attachments = EmployeeFollowupReport.query.get(report_id).attachments
            report_attachments = [
                attachment for attachment in attachments if attachment.kind == "REPORT_DOCX"
            ]
            self.assertEqual(len(report_attachments), 1)
            self.assertEqual(report_attachments[0].original_name, "second.docx")
            self.assertFalse(first_path.exists())
            extracted_items = [
                item
                for item in EmployeeFollowupReport.query.get(report_id).items
                if item.source_type == "REPORT_DOCX"
            ]
            self.assertEqual(len(extracted_items), 1)
            self.assertIn("second version", extracted_items[0].title)

        # Saving the draft after uploading the revised file must generate the
        # official report document while preserving the parsed file content.
        response = self.employee_client.post(
            f"/portal/followups/{report_id}/update",
            data={"action": "save", "employee_summary": "Updated draft fields"},
        )
        self.assertEqual(response.status_code, 302)
        download = self.employee_client.get(f"/portal/followups/{report_id}/export.docx")
        self.assertEqual(download.status_code, 200)
        exported = Document(BytesIO(download.data))
        exported_text = " ".join(
            paragraph.text for paragraph in exported.paragraphs
        )
        self.assertIn("second version", exported_text)
        self.assertIn("الأعمال الرئيسية", exported_text)
        self.assertIn("تفاصيل الأعمال", exported_text)
        self.assertNotEqual(download.data, second_document)
        self.assertNotIn("second.docx", download.headers["Content-Disposition"])

        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, report_id)
            report.status = "SUBMITTED"
            db.session.commit()
        manager_download = self.manager_client.get(
            f"/portal/followups/{report_id}/export.docx"
        )
        self.assertEqual(manager_download.status_code, 200)
        manager_exported = Document(BytesIO(manager_download.data))
        manager_text = " ".join(
            paragraph.text for paragraph in manager_exported.paragraphs
        )
        self.assertIn("second version", manager_text)
        self.assertIn("تفاصيل الأعمال", manager_text)

    def test_employee_can_edit_and_apply_suggestions_to_manual_and_system_items(self):
        with self.app.app_context():
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 5),
                status="DRAFT",
            )
            db.session.add(report)
            db.session.flush()
            manual_item = EmployeeFollowupItem(
                report_id=report.id,
                source_type="MANUAL",
                title="قمت بإعداد تقرير مطول عن الأعمال المنجزة",
                status="COMPLETED",
                is_included=True,
            )
            system_item = EmployeeFollowupItem(
                report_id=report.id,
                source_type="WORKFLOW_AUDIT",
                source_id=91,
                title="متابعة واعتماد خطوة: طلب شراء أجهزة\nتفاصيل المعاملة: مراجعة المواصفات",
                status="COMPLETED",
                is_included=True,
            )
            db.session.add_all([manual_item, system_item])
            db.session.commit()
            report_id = report.id
            manual_item_id = manual_item.id
            system_item_id = system_item.id
            manual_title = manual_item.title
            system_title = system_item.title

        response = self.employee_client.post(
            f"/portal/followups/{report_id}/update",
            data={
                "action": "ai",
                f"title_{manual_item_id}": manual_title,
                f"included_{manual_item_id}": "1",
                f"title_{system_item_id}": system_title,
                f"included_{system_item_id}": "1",
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, report_id)
            by_id = {item.id: item for item in report.items}
            self.assertTrue(by_id[manual_item_id].ai_suggestion)
            self.assertTrue(by_id[system_item_id].ai_suggestion)
            self.assertTrue(report.ai_summary)
            self.assertLessEqual(len(report.ai_summary), 240)
            ai_summary = report.ai_summary
            self.assertEqual(by_id[manual_item_id].title, manual_title)
            self.assertEqual(by_id[system_item_id].title, system_title)

        view = self.employee_client.get(f"/portal/followups/{report_id}")
        self.assertEqual(view.status_code, 200)
        self.assertIn(f'name="ai_suggestion_{manual_item_id}"'.encode(), view.data)
        self.assertIn(f'name="ai_suggestion_{system_item_id}"'.encode(), view.data)
        self.assertIn(ai_summary.encode(), view.data)
        self.assertNotIn("تفاصيل المعاملة: مراجعة المواصفات".encode(), view.data)
        self.assertIn('value="apply_ai"'.encode(), view.data)
        self.assertLess(
            view.data.find(b'name="action" value="ai"'),
            view.data.find(b'class="followup-extra-actions"'),
        )

        edited_manual = "تم إعداد تقرير الإنجازات الشهري ومراجعته."
        edited_system = "تمت مراجعة واعتماد طلب شراء الأجهزة."
        response = self.employee_client.post(
            f"/portal/followups/{report_id}/update",
            data={
                "action": "apply_ai",
                f"title_{manual_item_id}": manual_title,
                f"ai_suggestion_{manual_item_id}": edited_manual,
                f"included_{manual_item_id}": "1",
                f"title_{system_item_id}": system_title,
                f"ai_suggestion_{system_item_id}": edited_system,
                f"included_{system_item_id}": "1",
            },
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report = db.session.get(EmployeeFollowupReport, report_id)
            by_id = {item.id: item for item in report.items}
            self.assertEqual(by_id[manual_item_id].title, edited_manual)
            self.assertEqual(by_id[system_item_id].title, edited_system)
            self.assertIsNone(by_id[manual_item_id].ai_suggestion)
            self.assertIsNone(by_id[system_item_id].ai_suggestion)

    def test_copied_employee_cannot_view_another_employees_report(self):
        with self.app.app_context():
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 9, 1),
                period_end=date(2026, 9, 5),
                status="SUBMITTED",
            )
            db.session.add(report)
            db.session.flush()
            db.session.add(EmployeeFollowupCopyRecipient(
                report_id=report.id,
                user_id=self.outsider_id,
            ))
            db.session.commit()
            report_id = report.id

        response = self.outsider_client.get(f"/portal/followups/{report_id}")

        self.assertEqual(response.status_code, 403)

    def test_new_report_imports_completed_masar_work(self):
        with self.app.app_context():
            workflow_request = WorkflowRequest(
                requester_id=self.employee_id,
                title="معاملة لاختبار الاستيراد",
                description="تفاصيل المعاملة من مسار",
                status="IN_PROGRESS",
            )
            db.session.add(workflow_request)
            db.session.flush()
            workflow_template = WorkflowTemplate(name="مسار اختبار الإنجاز")
            db.session.add(workflow_template)
            db.session.flush()
            db.session.add(WorkflowInstance(
                request_id=workflow_request.id,
                template_id=workflow_template.id,
                is_completed=False,
            ))
            db.session.add(AuditLog(
                request_id=workflow_request.id,
                user_id=self.employee_id,
                action="STEP_APPROVED",
                note="ملاحظة الإجراء من مسار",
                created_at=datetime(2026, 9, 3, 10, 30),
            ))
            db.session.add(AuditLog(
                request_id=workflow_request.id,
                user_id=self.employee_id,
                action="WORKFLOW_COMPLETED",
                note="اكتملت المعاملة من مسار",
                created_at=datetime(2026, 9, 4, 10, 30),
            ))
            workflow_request_id = workflow_request.id
            db.session.commit()

        response = self.employee_client.post(
            "/portal/followups/new",
            data={"period_start": "2026-09-01", "period_end": "2026-09-05"},
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report = EmployeeFollowupReport.query.one()
            imported_item = next(
                item for item in report.items if item.source_type == "WORKFLOW_AUDIT"
            )
            self.assertIn("تم إنشاء المسار", imported_item.title)
            self.assertIn(f"#{workflow_request_id}", imported_item.title)
            self.assertIn("«مسار اختبار الإنجاز»", imported_item.title)
            self.assertIn("معاملة لاختبار الاستيراد", imported_item.title)
            self.assertNotIn("الإجراءات:", imported_item.title)
            self.assertNotIn("تفاصيل المعاملة من مسار", imported_item.title)
            self.assertNotIn("ملاحظة الإجراء من مسار", imported_item.title)
            self.assertEqual(imported_item.source_id, workflow_request_id)
            self.assertEqual(imported_item.description, "تفاصيل المعاملة من مسار")
            self.assertEqual(imported_item.completed_on.isoformat(), "2026-09-04")

        with self.app.app_context():
            audit_log = AuditLog.query.filter_by(action="STEP_APPROVED").one()
            audit_log.note = "ملاحظة محدّثة من مسار"
            db.session.commit()

        response = self.employee_client.post(
            f"/portal/followups/{report.id}/import-workflow"
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertEqual(
                EmployeeFollowupReport.query.one().items[0].source_type,
                "WORKFLOW_AUDIT",
            )
            self.assertEqual(
                len(EmployeeFollowupReport.query.one().items),
                1,
            )
            self.assertNotIn(
                "ملاحظة محدّثة من مسار",
                EmployeeFollowupReport.query.one().items[0].title,
            )

    def test_new_report_imports_completed_mention_response(self):
        with self.app.app_context():
            workflow_request = WorkflowRequest(
                requester_id=self.manager_id,
                title="معاملة استجابة المنشن",
                description="متابعة أضيفت عبر المنشن",
                status="IN_PROGRESS",
            )
            db.session.add(workflow_request)
            db.session.flush()
            db.session.add(AuditLog(
                request_id=workflow_request.id,
                user_id=self.employee_id,
                action="WORKFLOW_MENTION_TASK_COMPLETED",
                note="الخطوة=2 | تمت المتابعة عبر المنشن بعد إضافة تعليق",
                created_at=datetime(2026, 9, 4, 11, 15),
            ))
            db.session.commit()

        response = self.employee_client.post(
            "/portal/followups/new",
            data={"period_start": "2026-09-01", "period_end": "2026-09-05"},
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report = EmployeeFollowupReport.query.one()
            self.assertEqual(len(report.items), 1)
            imported_item = report.items[0]
            self.assertEqual(imported_item.source_type, "WORKFLOW_AUDIT")
            self.assertIn("العمل على المسار", imported_item.title)
            self.assertIn("معاملة استجابة المنشن", imported_item.title)
            self.assertEqual(imported_item.completed_on.isoformat(), "2026-09-04")

    def test_new_report_imports_open_workflow_as_in_progress(self):
        with self.app.app_context():
            workflow_request = WorkflowRequest(
                requester_id=self.manager_id,
                title="مسار مفتوح بلا إجراء حديث",
                description="وصف المسار المفتوح",
                status="IN_PROGRESS",
                created_at=datetime(2026, 9, 2, 8, 0),
            )
            db.session.add(workflow_request)
            db.session.flush()
            instance = WorkflowInstance(
                request_id=workflow_request.id,
                current_step_order=1,
                is_completed=False,
            )
            db.session.add(instance)
            db.session.flush()
            db.session.add(WorkflowInstanceStep(
                instance_id=instance.id,
                step_order=1,
                mode="SEQUENTIAL",
                approver_kind="USER",
                approver_user_id=self.employee_id,
                status="PENDING",
            ))
            db.session.commit()
            workflow_request_id = workflow_request.id

        response = self.employee_client.post(
            "/portal/followups/new",
            data={"period_start": "2026-11-01", "period_end": "2026-11-30"},
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            report = EmployeeFollowupReport.query.one()
            self.assertEqual(len(report.items), 1)
            imported_item = report.items[0]
            self.assertEqual(imported_item.source_id, workflow_request_id)
            self.assertEqual(imported_item.status, "IN_PROGRESS")
            self.assertIn("متابعة العمل على المسار", imported_item.title)
            self.assertIn("مسار مفتوح بلا إجراء حديث", imported_item.title)
            self.assertEqual(imported_item.description, "وصف المسار المفتوح")
            self.assertEqual(imported_item.completed_on, date(2026, 11, 30))

        view = self.employee_client.get(f"/portal/followups/{report.id}")
        self.assertEqual(view.status_code, 200)
        self.assertIn("تضمنت المتابعة المرتبطة".encode(), view.data)
        self.assertIn("وصف المسار المفتوح".encode(), view.data)

    def test_word_export_filename_uses_the_requested_period_format(self):
        report = EmployeeFollowupReport(
            period_start=datetime(2026, 9, 1).date(),
            period_end=datetime(2026, 9, 6).date(),
        )

        self.assertEqual(
            _report_docx_filename(report),
            "تقرير_انجاز_من_2026-09-01_الى_2026-09-06.docx",
        )

    def test_manager_reminder_is_once_per_local_day_and_never_queues_email(self):
        with self.app.app_context():
            secretary = User(
                email="followup-reminder-secretary@example.test",
                name="Reminder Secretary",
                password_hash="not-used-in-test",
                role="General_secretary",
            )
            report = EmployeeFollowupReport(
                employee_user_id=self.employee_id,
                manager_user_id=self.manager_id,
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 5),
                status="SUBMITTED",
                submitted_at=datetime(2026, 10, 1, 8, 0),
            )
            db.session.add_all([secretary, report])
            db.session.flush()
            db.session.add(UserPermission(
                user_id=secretary.id,
                key="NOTIFICATIONS_GLOBAL_OBSERVER",
                is_allowed=True,
            ))
            db.session.commit()
            report_id = report.id
            secretary_id = secretary.id

            # 23:11 UTC is 02:11 on 7 October in Asia/Jerusalem. The old
            # UTC-date comparison emitted another row on every minute here.
            self.assertEqual(
                send_followup_reminders(now=datetime(2026, 10, 6, 23, 11)),
                1,
            )
            reminder_queries = []

            def capture_reminder_queries(_conn, _cursor, statement, _params, _context, _many):
                normalized = " ".join(statement.lower().split())
                if normalized.startswith("select") and "employee_followup_reports" in normalized:
                    reminder_queries.append(normalized)

            event.listen(db.engine, "before_cursor_execute", capture_reminder_queries)
            try:
                self.assertEqual(
                    send_followup_reminders(now=datetime(2026, 10, 6, 23, 12)),
                    0,
                )
            finally:
                event.remove(db.engine, "before_cursor_execute", capture_reminder_queries)
            self.assertEqual(len(reminder_queries), 2)
            self.assertTrue(any(
                "last_manager_reminder_at" in statement
                for statement in reminder_queries
            ))
            self.assertEqual(
                send_followup_reminders(now=datetime(2026, 10, 7, 0, 0)),
                0,
            )

            event_prefix = f"followup-reminder:manager:{report_id}:2026-10-07"
            self.assertEqual(
                Notification.query.filter_by(
                    user_id=self.manager_id,
                    event_key=event_prefix,
                ).count(),
                1,
            )
            self.assertEqual(
                Notification.query.filter_by(
                    user_id=secretary_id,
                    event_key=event_prefix,
                ).count(),
                1,
            )
            reminder_messages = [
                notification.message
                for notification in Notification.query.filter_by(event_key=event_prefix).all()
            ]
            self.assertTrue(reminder_messages)
            for message in reminder_messages:
                self.assertIn("Employee", message)
                self.assertIn("2026-10-01", message)
                self.assertIn("2026-10-05", message)
                self.assertIn(f"#{report_id}", message)
            self.assertEqual(NotificationEmailDelivery.query.count(), 0)

            # A genuinely new local day may produce one new reminder.
            self.assertEqual(
                send_followup_reminders(now=datetime(2026, 10, 7, 21, 1)),
                1,
            )
            self.assertEqual(
                Notification.query.filter_by(user_id=self.manager_id).count(),
                2,
            )
            self.assertEqual(NotificationEmailDelivery.query.count(), 0)


if __name__ == "__main__":
    unittest.main()
