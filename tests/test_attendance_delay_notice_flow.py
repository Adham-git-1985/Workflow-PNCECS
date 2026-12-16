import os
import unittest
from datetime import datetime
from pathlib import Path

from docx import Document
from flask import Flask
from flask_login import LoginManager, login_user
from flask_wtf.csrf import generate_csrf

from extensions import db
from assistant import assistant_bp
from chats import chats_bp
from models import (
    AttendanceDailySummary,
    ArchivedFile,
    ChatConversation,
    HRAttendanceDelayAssignment,
    EmployeeFile,
    HRAttendanceDelayRequest,
    Notification,
    User,
    UserPermission,
    WorkflowQuickEndorsement,
    WorkflowInstance,
)
from portal import portal_bp
from users import users_bp
from workflow import workflow_bp


class AttendanceDelayNoticeFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(
            __name__,
            template_folder=str(Path(__file__).resolve().parents[1] / "templates"),
        )
        cls.app.config.update(
            SECRET_KEY="attendance-delay-notice-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            WTF_CSRF_ENABLED=False,
        )
        db.init_app(cls.app)
        cls.login_manager = LoginManager(cls.app)
        cls.app.add_template_global(generate_csrf, "csrf_token")

        @cls.login_manager.user_loader
        def _load_user(user_id):
            return db.session.get(User, int(user_id))

        @cls.app.route("/_test/notice-login/<int:user_id>")
        def _test_login(user_id):
            login_user(db.session.get(User, user_id))
            return "ok"

        @cls.app.route("/logout", endpoint="logout")
        def _test_logout():
            return "logout"

        cls.app.register_blueprint(workflow_bp)
        cls.app.register_blueprint(portal_bp)
        cls.app.register_blueprint(chats_bp)
        cls.app.register_blueprint(users_bp)
        cls.app.register_blueprint(assistant_bp)
        cls.context = cls.app.app_context()
        cls.context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.context.pop()

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()
        self.client = self.app.test_client()
        self.admin = User(email="notice-admin@example.test", name="Notice HR", password_hash="x", role="SUPER_ADMIN")
        self.super_admin = User(
            email="notice-second-super-admin@example.test",
            name="Second Super Admin",
            password_hash="x",
            role="SUPER_ADMIN",
        )
        self.secretary = User(email="notice-secretary@example.test", name="Notice Secretary", password_hash="x", role="GENERAL_SECRETARY")
        self.employee = User(email="notice-employee@example.test", name="Notice Employee", password_hash="x", role="EMPLOYEE")
        self.assignee = User(
            email="notice-assignee@example.test",
            name="Notice Administrative Employee",
            password_hash="x",
            role="EMPLOYEE",
            job_title="موظف الشؤون الإدارية والمالية",
        )
        db.session.add_all((self.admin, self.super_admin, self.secretary, self.employee, self.assignee))
        db.session.flush()
        db.session.add(EmployeeFile(user_id=self.employee.id, employee_no="N-100"))
        self.summary = AttendanceDailySummary(
            user_id=self.employee.id,
            day="2026-10-02",
            first_in=datetime(2026, 10, 2, 8, 42),
            late_minutes=42,
            early_leave_minutes=0,
            status="OK",
        )
        db.session.add(self.summary)
        db.session.commit()

    def tearDown(self):
        for archived in ArchivedFile.query.all():
            path = getattr(archived, "file_path", None)
            if path and os.path.exists(path):
                os.remove(path)
        db.session.rollback()

    def _login(self, user):
        self.client.get(f"/_test/notice-login/{user.id}")

    def test_notice_moves_employee_secretary_assignee_and_back_without_workflow_instance(self):
        self._login(self.admin)
        started = self.client.post(
            f"/portal/hr/reports/attendance/delay/{self.summary.id}/start",
        )
        self.assertEqual(started.status_code, 302)
        case = HRAttendanceDelayRequest.query.one()
        self.assertIsNone(WorkflowInstance.query.filter_by(request_id=case.workflow_request_id).first())
        self.assertEqual(case.case_status, "PENDING_EMPLOYEE")
        employee_notice = Notification.query.filter_by(user_id=self.employee.id).one()
        self.assertEqual(employee_notice.target_type, "HRAttendanceDelayRequest")
        self.assertIn(f"/portal/hr/attendance/delay/{case.id}", employee_notice.link_url)

        self._login(self.employee)
        opened = self.client.get(f"/portal/hr/attendance/delay/{case.id}")
        self.assertEqual(opened.status_code, 200)
        submitted = self.client.post(
            f"/portal/hr/reports/attendance/delay/{case.id}/respond",
            data={"reason": "ازدحام مروري طارئ", "has_document": "NO"},
        )
        self.assertEqual(submitted.status_code, 302)
        db.session.refresh(case)
        self.assertEqual(case.case_status, "PENDING_SECRETARY_GENERAL")
        self.assertEqual(case.response_payload()["reason"], "ازدحام مروري طارئ")
        self.assertTrue(Notification.query.filter_by(user_id=self.secretary.id).count())

        self._login(self.secretary)
        assigned = self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/secretary-action",
            data={"action": "ASSIGN", "assignee_id": str(self.assignee.id), "note": "يرجى اتخاذ الإجراء الإداري"},
        )
        self.assertEqual(assigned.status_code, 302)
        db.session.refresh(case)
        self.assertEqual(case.case_status, "ASSIGNED_ADMIN_FINANCE")
        self.assertEqual(case.current_assignee_id, self.assignee.id)

        self._login(self.assignee)
        action = self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/administrative-action",
            data={"note": "تمت مراجعة الحالة واتخاذ الإجراء اللازم."},
        )
        self.assertEqual(action.status_code, 302)
        db.session.refresh(case)
        self.assertEqual(case.case_status, "RETURNED_TO_SECRETARY_GENERAL")
        self.assertIsNone(case.current_assignee_id)

        self._login(self.secretary)
        closed = self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/secretary-action",
            data={"action": "CLOSE", "note": "تم الإنهاء بعد الاطلاع على الإجراء."},
        )
        self.assertEqual(closed.status_code, 302)
        db.session.refresh(case)
        self.assertEqual(case.case_status, "CLOSED")
        self.assertEqual(case.workflow_request.status, "CLOSED")
        self.assertIsNotNone(case.completed_justification_archived_file_id)
        document = Document(case.completed_justification_archived_file.file_path)
        document_text = "\n".join(
            [paragraph.text for paragraph in document.paragraphs]
            + [
                paragraph.text
                for table in document.tables
                for row in table.rows
                for cell in row.cells
                for paragraph in cell.paragraphs
            ]
        )
        self.assertIn("ازدحام مروري طارئ", document_text)

    def test_super_admin_can_manage_any_standalone_delay_notice(self):
        self._login(self.admin)
        started = self.client.post(
            f"/portal/hr/reports/attendance/delay/{self.summary.id}/start",
        )
        self.assertEqual(started.status_code, 302)
        case = HRAttendanceDelayRequest.query.one()

        # This super admin did not initiate the notice and is not configured
        # as the secretary or administrative assignee.
        self._login(self.super_admin)
        opened = self.client.get(f"/portal/hr/attendance/delay/{case.id}")
        self.assertEqual(opened.status_code, 200)
        self.assertIn(b'name="reason"', opened.data)

        submitted = self.client.post(
            f"/portal/hr/reports/attendance/delay/{case.id}/respond",
            data={"reason": "Reviewed by super admin", "has_document": "NO"},
        )
        self.assertEqual(submitted.status_code, 302)
        db.session.refresh(case)
        self.assertEqual(case.case_status, "PENDING_SECRETARY_GENERAL")

        assigned = self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/secretary-action",
            data={
                "action": "ASSIGN",
                "assignee_id": str(self.assignee.id),
                "note": "Forwarded for administrative review",
            },
        )
        self.assertEqual(assigned.status_code, 302)
        db.session.refresh(case)
        self.assertEqual(case.case_status, "ASSIGNED_ADMIN_FINANCE")

        action = self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/administrative-action",
            data={"note": "Reviewed by super admin."},
        )
        self.assertEqual(action.status_code, 302)
        db.session.refresh(case)
        self.assertEqual(case.case_status, "RETURNED_TO_SECRETARY_GENERAL")

        closed = self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/secretary-action",
            data={"action": "CLOSE", "note": "Closed by super admin."},
        )
        self.assertEqual(closed.status_code, 302)
        db.session.refresh(case)
        self.assertEqual(case.case_status, "CLOSED")

    def test_explicit_delay_action_permission_can_take_over_existing_direction(self):
        reviewer = User(
            email="notice-delay-reviewer@example.test",
            name="Notice Delay Reviewer",
            password_hash="x",
            role="EMPLOYEE",
        )
        db.session.add(reviewer)
        db.session.flush()
        db.session.add(
            UserPermission(
                user_id=reviewer.id,
                key="HR_ATTENDANCE_DELAY_ADMIN_ACTION",
                is_allowed=True,
            )
        )
        db.session.commit()

        self._login(self.admin)
        self.client.post(
            f"/portal/hr/reports/attendance/delay/{self.summary.id}/start",
        )
        case = HRAttendanceDelayRequest.query.one()
        self._login(self.employee)
        self.client.post(
            f"/portal/hr/reports/attendance/delay/{case.id}/respond",
            data={"reason": "تبرير قائم قبل منح الصلاحية", "has_document": "NO"},
        )
        self._login(self.secretary)
        self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/secretary-action",
            data={
                "action": "ASSIGN",
                "assignee_id": str(self.assignee.id),
                "note": "توجيه صادر قبل منح صلاحية المراجع",
            },
        )

        self._login(reviewer)
        opened = self.client.get(f"/portal/hr/attendance/delay/{case.id}")
        self.assertEqual(opened.status_code, 200)
        self.assertIn("الإجراء المطلوب من الشؤون الإدارية والمالية".encode("utf-8"), opened.data)

        action = self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/administrative-action",
            data={"note": "تمت المعالجة بواسطة صاحب الصلاحية."},
        )
        self.assertEqual(action.status_code, 302)
        db.session.refresh(case)
        self.assertEqual(case.case_status, "RETURNED_TO_SECRETARY_GENERAL")
        self.assertEqual(case.administrative_action_by_id, reviewer.id)
        assignment = HRAttendanceDelayAssignment.query.filter_by(
            case_id=case.id,
            user_id=self.assignee.id,
        ).one()
        self.assertEqual(assignment.status, "OVERRIDDEN")
        self.assertIn(reviewer.full_name, assignment.response_note)

    def test_secretary_can_use_endorsement_and_route_multiple_people_in_rounds(self):
        second_assignee = User(
            email="notice-assignee-2@example.test",
            name="Notice Administrative Employee 2",
            password_hash="x",
            role="EMPLOYEE",
            job_title="موظف الشؤون الإدارية والمالية",
        )
        db.session.add(second_assignee)
        db.session.commit()

        self._login(self.admin)
        self.client.post(
            f"/portal/hr/reports/attendance/delay/{self.summary.id}/start",
        )
        case = HRAttendanceDelayRequest.query.one()
        self._login(self.employee)
        self.client.post(
            f"/portal/hr/reports/attendance/delay/{case.id}/respond",
            data={"reason": "سبب متعدد المكلّفين", "has_document": "NO"},
        )

        # Opening the SG page seeds the shared prepared list and exposes it to
        # the standalone response screen.
        self._login(self.secretary)
        self.client.get(f"/portal/hr/attendance/delay/{case.id}")
        endorsement = WorkflowQuickEndorsement.query.filter_by(
            audience="SECRETARY",
            is_active=True,
        ).first()
        self.assertIsNotNone(endorsement)
        self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/secretary-action",
            data={
                "action": "ASSIGN",
                "assignee_ids": [str(self.assignee.id), str(second_assignee.id)],
                "endorsement_ids": [str(endorsement.id)],
                "note": "يرجى الرد كلٌ من جهته",
            },
        )
        db.session.refresh(case)
        self.assertEqual(case.case_status, "ASSIGNED_ADMIN_FINANCE")
        self.assertIn(endorsement.text, case.secretary_general_note)
        assignments = HRAttendanceDelayAssignment.query.filter_by(case_id=case.id).all()
        self.assertEqual({row.user_id for row in assignments}, {self.assignee.id, second_assignee.id})

        self._login(self.assignee)
        self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/administrative-action",
            data={"note": "رد الشخص الأول"},
        )
        db.session.refresh(case)
        self.assertEqual(case.case_status, "ASSIGNED_ADMIN_FINANCE")
        self.assertEqual(
            HRAttendanceDelayAssignment.query.filter_by(
                case_id=case.id,
                user_id=self.assignee.id,
            ).one().status,
            "RESPONDED",
        )

        self._login(second_assignee)
        self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/administrative-action",
            data={"note": "رد الشخص الثاني"},
        )
        db.session.refresh(case)
        self.assertEqual(case.case_status, "RETURNED_TO_SECRETARY_GENERAL")
        self.assertIn("رد الشخص الأول", case.administrative_action_note)
        self.assertIn("رد الشخص الثاني", case.administrative_action_note)

        # A later SG instruction creates a new round without overwriting the
        # history of the first one.
        self._login(self.secretary)
        self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/secretary-action",
            data={
                "action": "ASSIGN",
                "assignee_ids": [str(self.assignee.id)],
                "note": "يرجى متابعة نقطة إضافية",
            },
        )
        rounds = {
            row.round_no
            for row in HRAttendanceDelayAssignment.query.filter_by(case_id=case.id).all()
        }
        self.assertEqual(rounds, {1, 2})

    def test_delay_path_participant_can_open_and_reply_in_protected_chat(self):
        outsider = User(
            email="notice-outsider@example.test",
            name="Notice Outsider",
            password_hash="x",
            role="EMPLOYEE",
        )
        db.session.add(outsider)
        db.session.commit()

        self._login(self.admin)
        self.client.post(
            f"/portal/hr/reports/attendance/delay/{self.summary.id}/start",
        )
        case = HRAttendanceDelayRequest.query.one()
        self._login(self.employee)
        self.client.post(
            f"/portal/hr/reports/attendance/delay/{case.id}/respond",
            data={"reason": "تمهيد للمحادثة", "has_document": "NO"},
        )
        self._login(self.secretary)
        self.client.post(
            f"/portal/hr/attendance/delay/{case.id}/secretary-action",
            data={
                "action": "ASSIGN",
                "assignee_ids": [str(self.assignee.id)],
                "note": "يرجى الرد عبر المسار",
            },
        )

        # The selected employee has no CHAT_ACCESS permission, but is a
        # participant in this protected workflow conversation.
        self._login(self.assignee)
        opened = self.client.post(
            f"/chats/workflow/{case.workflow_request_id}/open",
        )
        self.assertEqual(opened.status_code, 302)
        conversation = ChatConversation.query.filter_by(
            workflow_request_id=case.workflow_request_id,
            kind="WORKFLOW",
        ).one()
        replied = self.client.post(
            f"/chats/{conversation.id}",
            data={"body": "رد المكلّف في محادثة المسار"},
        )
        self.assertEqual(replied.status_code, 302)

        self._login(outsider)
        denied = self.client.post(
            f"/chats/workflow/{case.workflow_request_id}/open",
        )
        self.assertEqual(denied.status_code, 403)

    def test_detailed_collection_pdf_is_removed_and_summary_remains(self):
        self._login(self.admin)
        self.client.post(f"/portal/hr/reports/attendance/delay/{self.summary.id}/start")
        detailed = self.client.get("/portal/hr/reports/attendance/delay-workflow.pdf")
        self.assertEqual(detailed.status_code, 404)
        summary = self.client.get("/portal/hr/reports/attendance/delay-workflow-summary.pdf")
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.mimetype, "application/pdf")


if __name__ == "__main__":
    unittest.main()
