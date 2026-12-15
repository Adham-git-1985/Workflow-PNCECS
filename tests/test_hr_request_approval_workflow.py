import json
import unittest
from urllib.parse import unquote
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask, g
from flask_login import LoginManager
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import (
    Delegation,
    Directorate,
    EmployeeFile,
    EmployeeResponsibleAssignment,
    EmployeeSecondment,
    HRLeaveRequest,
    HRLeaveBalance,
    HRLeaveType,
    HRPermissionRequest,
    HRPermissionRequestRevision,
    HRPermissionType,
    HRRequestObserver,
    Notification,
    NotificationEmailDelivery,
    Organization,
    OrgNode,
    OrgNodeAssignment,
    OrgNodeManager,
    OrgNodeType,
    OrgUnitManager,
    RolePermission,
    SystemSetting,
    User,
    UserPermission,
)
from portal import portal_bp
from portal.perm_defs import PERMS as PORTAL_PERMS
from portal.routes import _leave_request_balance_summary, _leave_used_days
from services.hr_request_workflow import (
    ESCALATION_TARGET_AUTO_NEXT,
    ESCALATION_TARGET_HR,
    ESCALATION_TARGET_NONE,
    ESCALATION_TARGET_SECRETARY_GENERAL,
    ESCALATION_UNIT_HOURS,
    ESCALATION_UNIT_MINUTES,
    KIND_LEAVE,
    KIND_PERMISSION,
    HR_NOTIFICATIONS_EXEMPT_PERMISSION,
    STAGE_ADMINISTRATIVE_AFFAIRS,
    STAGE_GENERAL_DIRECTOR,
    STAGE_SECRETARY_GENERAL,
    board_visible_user_ids,
    can_user_act,
    can_view_request,
    current_step,
    decide_request,
    escalation_setting_key,
    _notify,
    process_pending_approvals,
    refresh_pending_escalation_deadlines,
    request_ids_user_can_act_on,
    request_ids_user_participated_in,
    hr_notification_user_ids,
    initial_approval_candidate_names_map,
    hr_approval_user_ids,
    start_request_flow,
)
from services.notification_email import (
    HR_REQUEST_EMAIL_MODE,
    _can_receive_hr_request_notification_email,
)


class HRRequestApprovalWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        project_root = Path(__file__).resolve().parents[1]
        cls.app = Flask(
            __name__,
            template_folder=str(project_root / "templates"),
            static_folder=str(project_root / "static"),
        )
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="hr-request-workflow-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)
        login_manager = LoginManager()
        login_manager.init_app(cls.app)

        @login_manager.user_loader
        def load_user(user_id):
            try:
                return db.session.get(User, int(user_id))
            except (TypeError, ValueError):
                return None

        cls.app.register_blueprint(portal_bp)
        cls.app.add_url_rule(
            "/help/leaves-guide",
            endpoint="users.help_leaves_guide",
            view_func=lambda: "",
        )
        cls.app.jinja_loader = ChoiceLoader([
            DictLoader({"portal/layout.html": "{% block content %}{% endblock %}"}),
            cls.app.jinja_loader,
        ])
        cls.app.jinja_env.globals["csrf_token"] = lambda: "test-token"
        cls.context = cls.app.app_context()
        cls.context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.context.pop()

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()

        self.employee = User(email="employee@example.test", name="Employee", password_hash="x", role="employee")
        self.manager = User(email="manager@example.test", name="Manager", password_hash="x", role="dept_head")
        self.general_director = User(email="director@example.test", name="General Director", password_hash="x", role="directorate_head")
        self.hr = User(email="hr@example.test", name="HR Manager", password_hash="x", role="HR")
        self.secretary = User(email="secretary@example.test", name="Secretary General", password_hash="x", role="General_secretary")
        self.super_admin = User(email="superadmin@example.test", name="Super Admin", password_hash="x", role="SUPER_ADMIN")
        db.session.add_all((self.employee, self.manager, self.general_director, self.hr, self.secretary, self.super_admin))
        db.session.flush()

        organization = Organization(name_ar="Organization", code="ORG")
        db.session.add(organization)
        db.session.flush()
        self.directorate = Directorate(organization_id=organization.id, name_ar="General Directorate", code="DIR")
        db.session.add(self.directorate)
        db.session.flush()
        self.employee.directorate_id = self.directorate.id
        db.session.add(EmployeeFile(user_id=self.employee.id, direct_manager_user_id=self.manager.id, directorate_id=self.directorate.id))
        db.session.add(OrgUnitManager(
            unit_type="DIRECTORATE",
            unit_id=self.directorate.id,
            manager_user_id=self.general_director.id,
        ))

        self.normal_type = HRLeaveType(code="ANNUAL", name_ar="Annual", requires_approval=True, is_active=True)
        self.external_type = HRLeaveType(code="EXTERNAL", name_ar="External", requires_approval=True, is_external=True, is_active=True)
        self.permission_type = HRPermissionType(code="PRIVATE", name_ar="Private", requires_approval=True, is_active=True)
        db.session.add_all((self.normal_type, self.external_type, self.permission_type))
        db.session.add_all([
            UserPermission(user_id=self.general_director.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_ABSENCE_BOARD_VIEW", "HR_REPORTS_EXPORT")
        ])
        db.session.add_all([
            UserPermission(user_id=self.manager.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_READ")
        ])
        db.session.commit()

    def _login(self, client, user_id):
        for key in (
            "_login_user",
            "_role_permission_keys",
            "_portal_approvable_request_ids",
        ):
            g.pop(key, None)
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user_id)
            session["_fresh"] = True

    def _leave(self, leave_type):
        row = HRLeaveRequest(
            user_id=self.employee.id,
            leave_type_id=leave_type.id,
            start_date="2026-09-01",
            end_date="2026-09-02",
            days=2,
            status="SUBMITTED",
            submitted_at=datetime.utcnow(),
        )
        db.session.add(row)
        db.session.flush()
        return row

    def _permission(self, user=None):
        row = HRPermissionRequest(
            user_id=(user or self.employee).id,
            permission_type_id=self.permission_type.id,
            day="2026-09-01",
            from_time="10:00",
            to_time="11:00",
            status="SUBMITTED",
            submitted_at=datetime.utcnow(),
        )
        db.session.add(row)
        db.session.flush()
        return row

    def _configure_two_stage_escalation(
        self,
        request_kind,
        first_user_id,
        second_user_id,
    ):
        policies = {
            1: {
                "value": "30",
                "unit": ESCALATION_UNIT_MINUTES,
                "target": f"USER:{first_user_id}",
            },
            2: {
                "value": "2",
                "unit": ESCALATION_UNIT_HOURS,
                "target": f"USER:{second_user_id}",
            },
        }
        db.session.add_all([
            SystemSetting(
                key=escalation_setting_key(request_kind, level, field),
                value=value,
            )
            for level, policy in policies.items()
            for field, value in policy.items()
        ])
        db.session.flush()

    def _assert_two_stage_escalation(self, request_kind, row):
        first_approver = User(
            email=f"{request_kind.lower()}-first-escalation@example.test",
            name=f"{request_kind} First Escalation",
            password_hash="x",
            role="employee",
        )
        second_approver = User(
            email=f"{request_kind.lower()}-second-escalation@example.test",
            name=f"{request_kind} Second Escalation",
            password_hash="x",
            role="employee",
        )
        db.session.add_all((first_approver, second_approver))
        db.session.flush()
        self._configure_two_stage_escalation(
            request_kind,
            first_approver.id,
            second_approver.id,
        )

        assigned_at = datetime(2026, 9, 8, 8, 0)
        start_request_flow(request_kind, row, now=assigned_at)
        step = current_step(request_kind, row.id)
        first_due_at = assigned_at + timedelta(minutes=30)
        self.assertEqual(step.due_at, first_due_at)

        first_result = process_pending_approvals(
            now=first_due_at,
            send_notifications=True,
        )
        self.assertEqual(first_result["escalated"], 1)
        self.assertEqual(step.approver_user_id, first_approver.id)
        self.assertEqual(step.escalation_count, 1)
        self.assertEqual(step.escalated_from_user_id, self.manager.id)
        self.assertEqual(step.due_at, first_due_at + timedelta(hours=2))
        self.assertTrue(can_user_act(first_approver, step))
        self.assertTrue(can_user_act(self.manager, step))

        second_due_at = step.due_at
        second_result = process_pending_approvals(
            now=second_due_at,
            send_notifications=True,
        )
        self.assertEqual(second_result["escalated"], 1)
        self.assertEqual(step.approver_user_id, second_approver.id)
        self.assertEqual(step.escalation_count, 2)
        self.assertEqual(step.escalated_from_user_id, first_approver.id)
        self.assertIsNone(step.due_at)
        self.assertTrue(can_user_act(second_approver, step))
        self.assertFalse(can_user_act(first_approver, step))
        self.assertTrue(can_user_act(self.manager, step))
        # Escalation removes the former manager from the active inbox. Both
        # earlier reviewers retain read-only access through the history tabs.
        self.assertTrue(can_view_request(self.manager, request_kind, row.id))
        self.assertTrue(can_view_request(first_approver, request_kind, row.id))
        self.assertIn(
            row.id,
            request_ids_user_participated_in(self.manager, request_kind),
        )

        client = self.app.test_client()
        self._login(client, self.manager.id)
        detail_url = (
            f"/portal/hr/approvals/leaves/{row.id}"
            if request_kind == KIND_LEAVE
            else f"/portal/hr/approvals/permissions/{row.id}"
        )
        with patch("portal.routes.render_template", return_value="ok") as render:
            detail = client.get(detail_url)
        self.assertEqual(detail.status_code, 200)
        self.assertTrue(render.call_args.kwargs["can_act"])

        with patch("portal.routes.render_template", return_value="ok") as render:
            inbox = client.get("/portal/hr/approvals")
        self.assertEqual(inbox.status_code, 200)
        visible_rows = (
            render.call_args.kwargs["leave_reqs"]
            if request_kind == KIND_LEAVE
            else render.call_args.kwargs["perm_reqs"]
        )
        self.assertIn(row.id, [visible_row.id for visible_row in visible_rows])

        final_result = process_pending_approvals(
            now=second_due_at + timedelta(days=3),
            send_notifications=True,
        )
        self.assertEqual(final_result["escalated"], 0)
        self.assertEqual(step.approver_user_id, second_approver.id)
        escalation_recipient_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(
                type="HR_APPROVAL_ESCALATED",
            ).all()
        }
        self.assertEqual(
            escalation_recipient_ids,
            {first_approver.id, second_approver.id},
        )

    def test_normal_leave_is_final_after_direct_manager_without_observer_cc(self):
        row = self._leave(self.normal_type)
        steps = start_request_flow(KIND_LEAVE, row)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].approver_user_id, self.manager.id)

        result = decide_request(KIND_LEAVE, row, self.manager, "APPROVE", "ok")
        db.session.commit()

        self.assertEqual(result, "APPROVED")
        self.assertEqual(row.status, "APPROVED")
        observer_ids = {observer.user_id for observer in HRRequestObserver.query.filter_by(request_kind=KIND_LEAVE, request_id=row.id).all()}
        self.assertFalse(observer_ids)
        cc_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(
                type="HR_REQUEST_CC",
                link_url=f"/portal/hr/approvals/leaves/{row.id}",
            ).all()
        }
        self.assertFalse(cc_ids)

    def test_leave_balance_is_visible_before_and_after_final_approval(self):
        db.session.add(HRLeaveBalance(
            user_id=self.employee.id,
            leave_type_id=self.normal_type.id,
            year=2026,
            total_days=30,
        ))
        existing_permissions = {
            (permission.user_id, permission.key)
            for permission in UserPermission.query.filter(
                UserPermission.user_id.in_((self.employee.id, self.manager.id)),
            ).all()
        }
        db.session.add_all([
            UserPermission(user_id=user.id, key=key, is_allowed=True)
            for user in (self.employee, self.manager)
            for key in ("PORTAL_READ", "HR_READ", "HR_REQUESTS_CREATE")
            if (user.id, key) not in existing_permissions
        ])
        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row)
        db.session.commit()

        pending = _leave_request_balance_summary(row)
        self.assertEqual(pending["total"], 30.0)
        self.assertEqual(pending["used_before"], 0.0)
        self.assertEqual(pending["remaining_before"], 30.0)
        self.assertEqual(pending["remaining_after"], 28.0)
        self.assertFalse(pending["after_is_actual"])

        client = self.app.test_client()
        self._login(client, self.employee.id)
        new_form = client.get("/portal/hr/me/leaves/new")
        self.assertEqual(new_form.status_code, 200)
        self.assertIn("رصيد الإجازة".encode("utf-8"), new_form.data)
        self.assertIn(b"balance_remaining", new_form.data)
        edit_form = client.get(f"/portal/hr/me/leaves/{row.id}/edit")
        self.assertEqual(edit_form.status_code, 200)
        self.assertIn(b"balance_remaining", edit_form.data)

        for user in (self.employee, self.manager):
            with self.subTest(user=user.email):
                self._login(client, user.id)
                response = client.get(f"/portal/hr/approvals/leaves/{row.id}")
                self.assertEqual(response.status_code, 200)
                self.assertIn("رصيد الإجازة عند الطلب".encode("utf-8"), response.data)
                self.assertIn("المتاح قبل الاعتماد".encode("utf-8"), response.data)
                self.assertIn("المتبقي المتوقع بعد الاعتماد".encode("utf-8"), response.data)

        self.assertEqual(decide_request(KIND_LEAVE, row, self.manager, "APPROVE"), "APPROVED")
        db.session.commit()
        approved = _leave_request_balance_summary(row)
        self.assertEqual(approved["used_before"], 0.0)
        self.assertEqual(approved["remaining_before"], 30.0)
        self.assertEqual(approved["remaining_after"], 28.0)
        self.assertTrue(approved["after_is_actual"])

        self._login(client, self.employee.id)
        response = client.get(f"/portal/hr/approvals/leaves/{row.id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("المتبقي الفعلي بعد الاعتماد".encode("utf-8"), response.data)
        self.assertIn("28 يوم".encode("utf-8"), response.data)

    def test_official_departure_requires_secretary_general_final_approval(self):
        official_type = HRPermissionType(
            code="OFFICIAL_DEPARTURE",
            name_ar="مغادرة رسمية",
            requires_approval=True,
            counts_as_work=True,
            is_active=True,
        )
        db.session.add(official_type)
        db.session.flush()
        row = self._permission()
        row.permission_type_id = official_type.id
        row.permission_type = official_type

        steps = start_request_flow(KIND_PERMISSION, row)
        self.assertEqual(
            [step.stage_code for step in steps],
            ["DIRECT_MANAGER", STAGE_SECRETARY_GENERAL],
        )
        self.assertEqual(steps[0].status, "PENDING")
        self.assertEqual(steps[1].status, "WAITING")
        self.assertEqual(steps[1].approver_user_id, self.secretary.id)

        link_url = f"/portal/hr/approvals/permissions/{row.id}"
        initial_email_recipient_ids = {
            delivery.user_id
            for delivery in (
                NotificationEmailDelivery.query
                .join(Notification, Notification.id == NotificationEmailDelivery.notification_id)
                .filter(Notification.link_url == link_url)
                .all()
            )
        }
        self.assertEqual(
            initial_email_recipient_ids,
            {self.employee.id, self.manager.id},
        )
        self.assertNotIn(self.secretary.id, initial_email_recipient_ids)

        self.assertEqual(decide_request(KIND_PERMISSION, row, self.manager, "APPROVE"), "NEXT")
        self.assertEqual(row.status, "SUBMITTED")
        self.assertEqual(steps[1].status, "PENDING")
        current_email_recipient_ids = {
            delivery.user_id
            for delivery in (
                NotificationEmailDelivery.query
                .join(Notification, Notification.id == NotificationEmailDelivery.notification_id)
                .filter(Notification.link_url == link_url)
                .all()
            )
        }
        self.assertEqual(
            current_email_recipient_ids,
            {self.employee.id, self.manager.id, self.secretary.id},
        )
        self.assertEqual(decide_request(KIND_PERMISSION, row, self.secretary, "APPROVE"), "APPROVED")
        self.assertEqual(row.status, "APPROVED")

    def test_leave_escalation_keeps_all_original_manager_names_visible(self):
        second_manager = User(
            email="second-manager@example.test",
            name="Second Manager",
            password_hash="x",
            role="dept_head",
        )
        db.session.add(second_manager)
        db.session.flush()
        db.session.add_all((
            EmployeeResponsibleAssignment(
                employee_user_id=self.employee.id,
                responsible_user_id=self.manager.id,
                reason="Primary manager",
            ),
            EmployeeResponsibleAssignment(
                employee_user_id=self.employee.id,
                responsible_user_id=second_manager.id,
                reason="Secondary manager",
            ),
            SystemSetting(
                key=escalation_setting_key(KIND_LEAVE, 1, "VALUE"),
                value="1",
            ),
            SystemSetting(
                key=escalation_setting_key(KIND_LEAVE, 1, "UNIT"),
                value=ESCALATION_UNIT_MINUTES,
            ),
            SystemSetting(
                key=escalation_setting_key(KIND_LEAVE, 1, "TARGET"),
                value=f"USER:{self.general_director.id}",
            ),
        ))
        row = self._leave(self.normal_type)
        assigned_at = datetime(2026, 9, 8, 8, 0)
        start_request_flow(KIND_LEAVE, row, now=assigned_at)
        step = current_step(KIND_LEAVE, row.id)

        self.assertEqual(
            json.loads(step.initial_approver_user_ids),
            [self.manager.id, second_manager.id],
        )
        self.assertEqual(
            json.loads(step.approver_user_ids),
            [self.manager.id, second_manager.id],
        )

        result = process_pending_approvals(
            now=assigned_at + timedelta(minutes=1),
            send_notifications=False,
        )
        self.assertEqual(result["escalated"], 1)
        self.assertEqual(
            initial_approval_candidate_names_map([step])[step.id],
            [self.manager.full_name, second_manager.full_name],
        )
        self.assertTrue(can_view_request(self.manager, KIND_LEAVE, row.id))
        self.assertTrue(can_view_request(second_manager, KIND_LEAVE, row.id))
        self.assertTrue(can_user_act(self.manager, step))
        self.assertTrue(can_user_act(second_manager, step))

    def test_explicit_hr_notification_exemption_keeps_direct_tasks_only(self):
        """An HR member can opt out of broad HR routing without losing a direct task."""
        self.assertIn(self.hr.id, hr_notification_user_ids())

        definition = next(
            item
            for group in PORTAL_PERMS.values()
            for item in group
            if item.key == HR_NOTIFICATIONS_EXEMPT_PERMISSION
        )
        self.assertTrue(definition.user_only)

        db.session.add(UserPermission(
            user_id=self.hr.id,
            key=HR_NOTIFICATIONS_EXEMPT_PERMISSION,
            is_allowed=True,
        ))
        employee_file = EmployeeFile.query.filter_by(user_id=self.employee.id).one()
        employee_file.direct_manager_user_id = self.hr.id
        db.session.commit()

        self.assertNotIn(self.hr.id, hr_notification_user_ids())
        self.assertIn(self.hr.id, hr_approval_user_ids())

        row = self._leave(self.normal_type)
        steps = start_request_flow(KIND_LEAVE, row)
        db.session.flush()

        self.assertEqual(steps[0].approver_user_id, self.hr.id)
        notified_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(
                type="HR_APPROVAL",
                link_url=f"/portal/hr/approvals/leaves/{row.id}",
            ).all()
        }
        self.assertIn(self.hr.id, notified_ids)

        special_row = self._leave(self.external_type)
        special_steps = start_request_flow(KIND_LEAVE, special_row)
        self.assertEqual(special_steps[1].approver_user_id, self.hr.id)

    def test_compensatory_leave_requires_hierarchy_and_administrative_affairs_with_secretary_view_only(self):
        self.hr.role = "HR_MANAGER"
        compensatory_type = HRLeaveType(
            code="COMPENSATORY",
            name_ar="إجازة تعويضية",
            requires_approval=True,
            default_balance_days=0,
            deduct_from_balance=True,
            is_active=True,
        )
        db.session.add(compensatory_type)
        db.session.flush()

        row = self._leave(compensatory_type)
        steps = start_request_flow(KIND_LEAVE, row)

        self.assertEqual(
            [step.stage_code for step in steps],
            [
                "DIRECT_MANAGER",
                STAGE_GENERAL_DIRECTOR,
                STAGE_ADMINISTRATIVE_AFFAIRS,
                STAGE_SECRETARY_GENERAL,
            ],
        )
        self.assertEqual(
            [step.status for step in steps],
            ["PENDING", "WAITING", "WAITING", "VIEW_ONLY"],
        )
        self.assertEqual(steps[1].approver_user_id, self.general_director.id)
        self.assertEqual(steps[2].approver_user_id, self.hr.id)
        self.assertEqual(steps[3].approver_user_id, self.secretary.id)
        self.assertFalse(can_user_act(self.secretary, current_step(KIND_LEAVE, row.id)))

        observer = HRRequestObserver.query.filter_by(
            request_kind=KIND_LEAVE,
            request_id=row.id,
            user_id=self.secretary.id,
            observer_scope="SECRETARY_GENERAL_VIEW_ONLY",
        ).one()
        self.assertIsNotNone(observer)
        self.assertIsNone(observer.notified_at)
        self.assertFalse(Notification.query.filter_by(
            user_id=self.secretary.id,
            type="HR_REQUEST_VIEW_ONLY",
        ).first())
        self.assertFalse(NotificationEmailDelivery.query.filter_by(
            user_id=self.secretary.id,
        ).first())

        self.assertEqual(decide_request(KIND_LEAVE, row, self.manager, "APPROVE"), "NEXT")
        self.assertEqual(decide_request(KIND_LEAVE, row, self.general_director, "APPROVE"), "NEXT")
        self.assertEqual(decide_request(KIND_LEAVE, row, self.hr, "APPROVE"), "APPROVED")
        self.assertEqual(row.status, "APPROVED")
        self.assertEqual(steps[3].status, "VIEW_ONLY")

    def test_annual_leave_approval_cannot_exceed_60_days_in_a_calendar_year(self):
        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row)
        db.session.commit()
        client = self.app.test_client()
        self._login(client, self.manager.id)

        with patch("portal.routes._leave_used_days_as_of", return_value=61.0):
            response = client.post(
                f"/portal/hr/approvals/leaves/{row.id}",
                data={
                    "action": "APPROVE",
                    "covering_employee_name": "Covering Employee",
                    "decision_note": "Reviewed",
                },
            )

        self.assertEqual(response.status_code, 302)
        db.session.expire_all()
        persisted = db.session.get(HRLeaveRequest, row.id)
        self.assertEqual(persisted.status, "SUBMITTED")

    def test_hr_management_permission_does_not_subscribe_to_all_leave_updates(self):
        db.session.add(UserPermission(
            user_id=self.general_director.id,
            key="HR_EMPLOYEE_MANAGE",
            is_allowed=True,
        ))
        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row)
        decide_request(KIND_LEAVE, row, self.manager, "APPROVE")
        db.session.commit()

        cc_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(
                type="HR_REQUEST_CC",
                link_url=f"/portal/hr/approvals/leaves/{row.id}",
            ).all()
        }
        self.assertFalse(cc_ids)

    def test_leave_goes_to_all_hierarchy_managers_and_one_approval_is_enough(self):
        self.manager.name = "خلود"
        irene = User(email="irene@example.test", name="إيرين", password_hash="x", role="dept_head")
        raed = User(email="raed@example.test", name="رائد", password_hash="x", role="dept_head")
        node_type = OrgNodeType(code="LEAVE_BRANCH", name_ar="فرع الإجازة", sort_order=1)
        db.session.add_all((irene, raed, node_type))
        db.session.flush()

        nodes = [
            OrgNode(type_id=node_type.id, name_ar=name, is_active=True)
            for name in ("الفرع الأول", "الفرع الثاني", "الفرع الثالث")
        ]
        db.session.add_all(nodes)
        db.session.flush()
        self.employee.org_node_id = nodes[0].id
        db.session.add_all([
            OrgNodeAssignment(user_id=self.employee.id, node_id=nodes[0].id, is_primary=True),
            OrgNodeAssignment(user_id=self.employee.id, node_id=nodes[1].id, is_primary=False),
            OrgNodeAssignment(user_id=self.employee.id, node_id=nodes[2].id, is_primary=False),
            OrgNodeManager(node_id=nodes[0].id, manager_user_id=self.manager.id),
            OrgNodeManager(node_id=nodes[1].id, manager_user_id=irene.id),
            OrgNodeManager(node_id=nodes[2].id, manager_user_id=raed.id),
        ])
        for user in (self.employee, irene, raed):
            db.session.add_all([
                UserPermission(user_id=user.id, key="PORTAL_READ", is_allowed=True),
                UserPermission(user_id=user.id, key="HR_READ", is_allowed=True),
            ])
        db.session.add(UserPermission(
            user_id=self.employee.id,
            key="HR_REQUESTS_READ",
            is_allowed=True,
        ))
        db.session.commit()

        row = self._leave(self.normal_type)
        steps = start_request_flow(KIND_LEAVE, row)
        db.session.commit()

        expected_ids = [self.manager.id, irene.id, raed.id]
        self.assertEqual(len(steps), 1)
        self.assertEqual(json.loads(steps[0].approver_user_ids), expected_ids)
        self.assertEqual(steps[0].approver_user_id, self.manager.id)
        self.assertTrue(all(can_user_act(user, steps[0]) for user in (self.manager, irene, raed)))
        notified_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(
                type="HR_APPROVAL",
                link_url=f"/portal/hr/approvals/leaves/{row.id}",
            ).all()
        }
        self.assertEqual(notified_ids, set(expected_ids))

        self.assertEqual(decide_request(KIND_LEAVE, row, irene, "APPROVE"), "APPROVED")
        db.session.commit()
        self.assertEqual(row.status, "APPROVED")
        self.assertEqual(steps[0].decided_by_id, irene.id)
        self.assertFalse(can_user_act(self.manager, steps[0]))
        self.assertFalse(can_user_act(raed, steps[0]))

        client = self.app.test_client()
        self._login(client, self.employee.id)
        my_leaves = client.get("/portal/hr/me/leaves")
        self.assertEqual(my_leaves.status_code, 200)
        for name in ("خلود", "إيرين", "رائد"):
            self.assertIn(name.encode("utf-8"), my_leaves.data)

        self._login(client, raed.id)
        history = client.get("/portal/hr/approvals?status=APPROVED")
        self.assertEqual(history.status_code, 200)
        self.assertIn(b"Employee", history.data)

    def test_leave_includes_active_secondment_manager_only(self):
        active_manager = User(
            email="active-secondment@example.test",
            name="Active Secondment Manager",
            password_hash="x",
            role="dept_head",
        )
        expired_manager = User(
            email="expired-secondment@example.test",
            name="Expired Secondment Manager",
            password_hash="x",
            role="dept_head",
        )
        db.session.add_all((active_manager, expired_manager))
        db.session.flush()
        db.session.add_all((
            EmployeeSecondment(
                user_id=self.employee.id,
                date_from="2026-01-01",
                date_to="2026-12-31",
                direct_manager_user_id=active_manager.id,
            ),
            EmployeeSecondment(
                user_id=self.employee.id,
                date_from="2025-01-01",
                date_to="2025-12-31",
                direct_manager_user_id=expired_manager.id,
            ),
        ))
        db.session.commit()

        row = self._leave(self.normal_type)
        steps = start_request_flow(KIND_LEAVE, row)

        self.assertEqual(len(steps), 1)
        self.assertEqual(
            json.loads(steps[0].approver_user_ids),
            [self.manager.id, active_manager.id],
        )
        self.assertTrue(can_user_act(self.manager, steps[0]))
        self.assertTrue(can_user_act(active_manager, steps[0]))
        self.assertFalse(can_user_act(expired_manager, steps[0]))

    def test_external_leave_requires_manager_then_hr_then_secretary_general(self):
        outsider = User(email="leave-observer@example.test", name="Leave Observer", password_hash="x", role="employee")
        db.session.add(outsider)
        db.session.flush()
        db.session.add(UserPermission(
            user_id=outsider.id,
            key="NOTIFICATIONS_GLOBAL_OBSERVER",
            is_allowed=True,
        ))
        db.session.commit()

        row = self._leave(self.external_type)
        steps = start_request_flow(KIND_LEAVE, row)
        self.assertEqual([step.stage_code for step in steps], ["DIRECT_MANAGER", "HR", "SECRETARY_GENERAL"])
        self.assertEqual(json.loads(steps[1].approver_user_ids), [self.hr.id])
        self.assertEqual(json.loads(steps[2].approver_user_ids), [self.secretary.id])

        self.assertEqual(decide_request(KIND_LEAVE, row, self.manager, "APPROVE"), "NEXT")
        self.assertEqual(row.status, "SUBMITTED")
        self.assertEqual(current_step(KIND_LEAVE, row.id).stage_code, "HR")
        self.assertTrue(can_user_act(self.hr, current_step(KIND_LEAVE, row.id)))
        self.assertFalse(can_user_act(self.secretary, current_step(KIND_LEAVE, row.id)))

        self.assertEqual(decide_request(KIND_LEAVE, row, self.hr, "APPROVE"), "NEXT")
        self.assertEqual(current_step(KIND_LEAVE, row.id).stage_code, "SECRETARY_GENERAL")
        self.assertEqual(decide_request(KIND_LEAVE, row, self.secretary, "APPROVE"), "APPROVED")
        self.assertEqual(row.status, "APPROVED")
        db.session.commit()

        recipient_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(
                link_url=f"/portal/hr/approvals/leaves/{row.id}",
                is_mirror=False,
            ).all()
        }
        self.assertEqual(
            recipient_ids,
            {self.employee.id, self.manager.id, self.hr.id, self.secretary.id},
        )
        self.assertNotIn(outsider.id, recipient_ids)
        self.assertFalse(can_user_act(outsider, current_step(KIND_LEAVE, row.id)))
        self.assertEqual(Notification.query.filter_by(
            type="HR_REQUEST_CC",
            link_url=f"/portal/hr/approvals/leaves/{row.id}",
        ).count(), 0)

    def test_study_leave_uses_the_same_statutory_approval_path(self):
        study_type = HRLeaveType(code="STUDY", name_ar="إجازة دراسية", is_active=True)
        db.session.add(study_type)
        db.session.commit()

        row = self._leave(study_type)
        steps = start_request_flow(KIND_LEAVE, row)

        self.assertEqual(
            [step.stage_code for step in steps],
            ["DIRECT_MANAGER", "HR", "SECRETARY_GENERAL"],
        )

    def test_minister_leave_routes_directly_to_secretary_general(self):
        self.employee.role = "MINISTER"
        db.session.commit()

        row = self._leave(self.normal_type)
        steps = start_request_flow(KIND_LEAVE, row)

        self.assertEqual(
            [step.stage_code for step in steps],
            ["SECRETARY_GENERAL"],
        )
        self.assertEqual(steps[0].approver_user_id, self.secretary.id)
        self.assertTrue(can_user_act(self.secretary, current_step(KIND_LEAVE, row.id)))

    def test_leave_requester_can_download_official_pdf_and_word_forms(self):
        row = self._leave(self.normal_type)
        db.session.add(UserPermission(
            user_id=self.employee.id,
            key="PORTAL_READ",
            is_allowed=True,
        ))
        db.session.commit()
        client = self.app.test_client()
        self._login(client, self.employee.id)

        pdf_response = client.get(f"/portal/hr/me/leaves/{row.id}/form.pdf")
        word_response = client.get(f"/portal/hr/me/leaves/{row.id}/form.docx")

        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response.mimetype, "application/pdf")
        self.assertEqual(word_response.status_code, 200)
        self.assertIn("wordprocessingml", word_response.mimetype)
        employee_name = self.employee.full_name or self.employee.name or self.employee.email
        self.assertIn(f"{employee_name} - إجازة.pdf", unquote(pdf_response.headers["Content-Disposition"]))
        self.assertIn(f"{employee_name} - إجازة.docx", unquote(word_response.headers["Content-Disposition"]))

    def test_permission_official_forms_enforce_request_visibility(self):
        row = self._permission()
        for user in (self.employee, self.manager):
            if not UserPermission.query.filter_by(user_id=user.id, key="PORTAL_READ").first():
                db.session.add(UserPermission(user_id=user.id, key="PORTAL_READ", is_allowed=True))
        db.session.commit()
        client = self.app.test_client()
        self._login(client, self.employee.id)
        for extension in ("pdf", "docx"):
            response = client.get(f"/portal/hr/me/permissions/{row.id}/form.{extension}")
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            employee_name = self.employee.full_name or self.employee.name or self.employee.email
            self.assertIn(
                f"{employee_name} - مغادرة.{extension}",
                unquote(response.headers["Content-Disposition"]),
            )
        self.assertEqual(client.get(f"/portal/hr/me/permissions/{row.id}/form.exe").status_code, 404)
        # No workflow assignment grants this manager visibility yet.
        self._login(client, self.manager.id)
        with patch("portal.routes.can_view_hr_request", return_value=False):
            for extension in ("pdf", "docx"):
                self.assertEqual(client.get(f"/portal/hr/me/permissions/{row.id}/form.{extension}").status_code, 403)

    def test_pending_approval_form_does_not_print_candidate_names_as_signatories(self):
        from portal.routes import _leave_form_step_name
        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row)
        step = current_step(KIND_LEAVE, row.id)
        self.assertEqual(_leave_form_step_name(step), "")
        decide_request(KIND_LEAVE, row, self.manager, "APPROVE")
        db.session.commit()
        self.assertEqual(_leave_form_step_name(step), self.manager.full_name or self.manager.name)

    def test_view_all_and_approve_grant_global_leave_and_permission_approval(self):
        db.session.add_all([
            RolePermission(role="GENERAL-SECRETARY", permission=permission)
            for permission in (
                "PORTAL_READ",
                "HR_READ",
                "HR_REQUESTS_APPROVE",
                "HR_REQUESTS_VIEW_ALL",
            )
        ])
        limited_approver = User(
            email="limited-approver@example.test",
            name="Limited Approver",
            password_hash="x",
            role="LIMITED_APPROVER",
        )
        db.session.add(limited_approver)
        db.session.flush()
        db.session.add(RolePermission(
            role="LIMITED_APPROVER",
            permission="HR_REQUESTS_APPROVE",
        ))

        leave = self._leave(self.normal_type)
        permission_request = self._permission()
        leave_step = start_request_flow(KIND_LEAVE, leave)[0]
        permission_step = start_request_flow(KIND_PERMISSION, permission_request)[0]
        db.session.commit()

        self.assertTrue(can_user_act(self.secretary, leave_step))
        self.assertTrue(can_user_act(self.secretary, permission_step))
        self.assertFalse(can_user_act(limited_approver, leave_step))
        self.assertEqual(
            request_ids_user_can_act_on(self.secretary, KIND_LEAVE),
            [leave.id],
        )
        self.assertEqual(
            request_ids_user_can_act_on(self.secretary, KIND_PERMISSION),
            [permission_request.id],
        )

        client = self.app.test_client()
        self._login(client, self.secretary.id)
        with patch("portal.routes.render_template", return_value="ok") as render:
            detail = client.get(
                f"/portal/hr/approvals/permissions/{permission_request.id}"
            )
        self.assertEqual(detail.status_code, 200)
        self.assertTrue(render.call_args.kwargs["can_act"])

        response = client.post(
            f"/portal/hr/approvals/permissions/{permission_request.id}",
            data={"action": "APPROVE"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(permission_request.status, "APPROVED")

    def test_super_admin_can_approve_official_departure_from_final_stage(self):
        official_type = HRPermissionType(
            code="OFFICIAL",
            name_ar="Official departure",
            requires_approval=True,
            is_active=True,
        )
        db.session.add(official_type)
        db.session.flush()
        permission_request = HRPermissionRequest(
            user_id=self.employee.id,
            permission_type_id=official_type.id,
            day="2026-09-01",
            from_time="10:00",
            to_time="11:00",
            status="SUBMITTED",
            submitted_at=datetime.utcnow(),
        )
        db.session.add(permission_request)
        db.session.flush()

        start_request_flow(KIND_PERMISSION, permission_request)
        first_step = current_step(KIND_PERMISSION, permission_request.id)
        self.assertEqual(first_step.approver_user_id, self.manager.id)
        self.assertEqual(
            decide_request(KIND_PERMISSION, permission_request, self.manager, "APPROVE"),
            "NEXT",
        )
        final_step = current_step(KIND_PERMISSION, permission_request.id)
        self.assertEqual(final_step.stage_code, STAGE_SECRETARY_GENERAL)
        self.assertEqual(final_step.approver_user_id, self.secretary.id)
        self.assertTrue(can_user_act(self.super_admin, final_step))

        client = self.app.test_client()
        self._login(client, self.super_admin.id)
        response = client.post(
            f"/portal/hr/approvals/permissions/{permission_request.id}",
            data={"action": "APPROVE"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(permission_request.status, "APPROVED")
        self.assertEqual(final_step.decided_by_id, self.super_admin.id)

    def test_submission_notifies_only_requester_and_assigned_manager(self):
        db.session.add_all([
            RolePermission(role="GENERAL-SECRETARY", permission=permission)
            for permission in ("HR_REQUESTS_APPROVE", "HR_REQUESTS_VIEW_ALL")
        ])
        limited_approver = User(
            email="submission-limited-approver@example.test",
            name="Submission Limited Approver",
            password_hash="x",
            role="LIMITED_APPROVER",
        )
        db.session.add(limited_approver)
        db.session.flush()
        db.session.add(RolePermission(
            role="LIMITED_APPROVER",
            permission="HR_REQUESTS_APPROVE",
        ))

        leave = self._leave(self.normal_type)
        permission_request = self._permission()
        start_request_flow(KIND_LEAVE, leave)
        start_request_flow(KIND_PERMISSION, permission_request)
        db.session.commit()

        expected_by_link = {
            f"/portal/hr/approvals/leaves/{leave.id}": {
                self.employee.id,
                self.manager.id,
            },
            f"/portal/hr/approvals/permissions/{permission_request.id}": {
                self.employee.id,
                self.manager.id,
            },
        }
        for link_url, expected_ids in expected_by_link.items():
            notifications = Notification.query.filter_by(link_url=link_url).all()
            self.assertEqual({notification.user_id for notification in notifications}, expected_ids)
            self.assertTrue(all(notification.source == "portal" for notification in notifications))
            self.assertTrue(all(not notification.is_read for notification in notifications))
            self.assertTrue(all(
                notification.email_delivery_mode == HR_REQUEST_EMAIL_MODE
                for notification in notifications
            ))
            email_deliveries = (
                NotificationEmailDelivery.query
                .join(Notification, Notification.id == NotificationEmailDelivery.notification_id)
                .filter(Notification.link_url == link_url)
                .all()
            )
            self.assertEqual(
                {delivery.user_id for delivery in email_deliveries},
                expected_ids,
            )
            self.assertEqual(
                {notification.user_id for notification in notifications if notification.type == "HR_REQUEST_SUBMITTED"},
                {self.employee.id},
            )
            manager_notification = next(
                notification
                for notification in notifications
                if notification.user_id == self.manager.id
            )
            self.assertTrue(
                _can_receive_hr_request_notification_email(
                    self.manager,
                    manager_notification,
                )
            )
            self.assertFalse(
                _can_receive_hr_request_notification_email(
                    self.secretary,
                    manager_notification,
                )
            )
            self.assertFalse(
                _can_receive_hr_request_notification_email(
                    self.hr,
                    manager_notification,
                )
            )
            self.assertNotIn(limited_approver.id, {notification.user_id for notification in notifications})
            self.assertNotIn(self.secretary.id, {notification.user_id for notification in notifications})
            self.assertNotIn(self.hr.id, {notification.user_id for notification in notifications})
        self.assertEqual(NotificationEmailDelivery.query.count(), 4)

    def test_manager_decision_notifies_and_emails_requester_and_deciding_manager_once(self):
        for action, expected_type in (
            ("APPROVE", "HR_REQUEST_APPROVED"),
            ("REJECT", "HR_REQUEST_REJECTED"),
        ):
            with self.subTest(action=action):
                row = self._leave(self.normal_type)
                start_request_flow(KIND_LEAVE, row)
                db.session.commit()
                link_url = f"/portal/hr/approvals/leaves/{row.id}"

                decide_request(KIND_LEAVE, row, self.manager, action)
                db.session.commit()

                decision_notifications = Notification.query.filter_by(
                    link_url=link_url,
                    type=expected_type,
                ).all()
                self.assertEqual(
                    {notification.user_id for notification in decision_notifications},
                    {self.employee.id, self.manager.id},
                )
                self.assertEqual(
                    len({notification.event_key for notification in decision_notifications}),
                    1,
                )
                self.assertTrue(all(
                    notification.actor_id == self.manager.id
                    for notification in decision_notifications
                ))
                manager_notification = next(
                    notification
                    for notification in decision_notifications
                    if notification.user_id == self.manager.id
                )
                self.assertTrue(
                    _can_receive_hr_request_notification_email(
                        self.manager,
                        manager_notification,
                    )
                )
                self.assertFalse(
                    _can_receive_hr_request_notification_email(
                        self.secretary,
                        manager_notification,
                    )
                )
                decision_event_key = decision_notifications[0].event_key
                self.assertTrue(decision_event_key.startswith("hr-request:"))
                self.assertLessEqual(len(decision_event_key), 64)

                deliveries = (
                    NotificationEmailDelivery.query
                    .join(
                        Notification,
                        Notification.id == NotificationEmailDelivery.notification_id,
                    )
                    .filter(Notification.event_key == decision_event_key)
                    .all()
                )
                self.assertEqual(
                    {delivery.user_id for delivery in deliveries},
                    {self.employee.id, self.manager.id},
                )

                # Retrying the same logical event must not create another
                # notification or another email outbox row.
                _notify(
                    [self.employee.id, self.manager.id],
                    "Repeated decision event",
                    kind=KIND_LEAVE,
                    request_id=row.id,
                    ntype=expected_type,
                    event_key=decision_event_key,
                    decision_actor_id=self.manager.id,
                )
                db.session.commit()
                self.assertEqual(
                    Notification.query.filter_by(event_key=decision_event_key).count(),
                    2,
                )
                self.assertEqual(
                    NotificationEmailDelivery.query
                    .join(
                        Notification,
                        Notification.id == NotificationEmailDelivery.notification_id,
                    )
                    .filter(Notification.event_key == decision_event_key)
                    .count(),
                    2,
                )

    def test_decision_hides_previous_manager_task_reminder_before_final_approval(self):
        official_type = HRPermissionType(
            code="OFFICIAL_DEPARTURE",
            name_ar="مغادرة رسمية",
            requires_approval=True,
            counts_as_work=True,
            is_active=True,
        )
        db.session.add(official_type)
        db.session.flush()
        row = self._permission()
        row.permission_type_id = official_type.id
        row.permission_type = official_type
        start_request_flow(KIND_PERMISSION, row)
        db.session.commit()
        link_url = f"/portal/hr/approvals/permissions/{row.id}"

        stale_reminder = Notification(
            user_id=self.manager.id,
            message="تذكير: الطلب ما زال بانتظار قرارك.",
            type="HR_APPROVAL_REMINDER",
            source="portal",
            link_url=link_url,
            is_read=False,
            is_visible=True,
            is_mirror=False,
        )
        db.session.add(stale_reminder)
        db.session.commit()

        self.assertEqual(decide_request(KIND_PERMISSION, row, self.manager, "APPROVE"), "NEXT")
        db.session.commit()
        self.assertFalse(stale_reminder.is_visible)
        self.assertTrue(stale_reminder.is_read)

        self.assertEqual(decide_request(KIND_PERMISSION, row, self.secretary, "APPROVE"), "APPROVED")
        db.session.commit()
        self.assertFalse(any(
            notification.is_visible
            for notification in Notification.query.filter(
                Notification.link_url == link_url,
                Notification.type.in_((
                    "HR_APPROVAL",
                    "HR_APPROVAL_REMINDER",
                    "HR_APPROVAL_ESCALATED",
                )),
            ).all()
        ))

    def test_notification_inbox_hides_legacy_terminal_reminders_and_localizes_hr_types(self):
        terminal_row = self._leave(self.normal_type)
        terminal_row.status = "APPROVED"
        active_row = self._leave(self.normal_type)
        db.session.add_all([
            Notification(
                user_id=self.manager.id,
                message="تذكير قديم لطلب مغلق.",
                type="HR_APPROVAL_REMINDER",
                source="portal",
                link_url=f"/portal/hr/approvals/leaves/{terminal_row.id}",
                is_read=False,
                is_visible=True,
                is_mirror=False,
            ),
            Notification(
                user_id=self.manager.id,
                message="طلب يحتاج إلى اعتمادك.",
                type="HR_APPROVAL",
                source="portal",
                link_url=f"/portal/hr/approvals/leaves/{active_row.id}",
                is_read=False,
                is_visible=True,
                is_mirror=False,
            ),
        ])
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.manager.id)
        response = client.get("/portal/notifications")
        self.assertEqual(response.status_code, 200)
        rendered = response.get_data(as_text=True)
        self.assertIn("اعتماد طلب", rendered)
        self.assertNotIn("HR_APPROVAL", rendered)
        self.assertNotIn("تذكير قديم لطلب مغلق.", rendered)

        db.session.expire_all()
        terminal_notification = Notification.query.filter_by(
            message="تذكير قديم لطلب مغلق.",
        ).one()
        self.assertFalse(terminal_notification.is_visible)
        self.assertTrue(terminal_notification.is_read)

    def test_intermediate_approval_emails_decision_parties_and_assigns_only_next_stage(self):
        official_type = HRPermissionType(
            code="OFFICIAL_DEPARTURE",
            name_ar="مغادرة رسمية",
            requires_approval=True,
            counts_as_work=True,
            is_active=True,
        )
        db.session.add(official_type)
        db.session.flush()
        row = self._permission()
        row.permission_type_id = official_type.id
        row.permission_type = official_type
        start_request_flow(KIND_PERMISSION, row)
        db.session.commit()
        link_url = f"/portal/hr/approvals/permissions/{row.id}"

        self.assertFalse(Notification.query.filter_by(
            link_url=link_url,
            user_id=self.secretary.id,
        ).first())
        previous_notification_id = Notification.query.order_by(
            Notification.id.desc(),
        ).first().id

        self.assertEqual(
            decide_request(KIND_PERMISSION, row, self.manager, "APPROVE"),
            "NEXT",
        )
        db.session.commit()

        new_notifications = Notification.query.filter(
            Notification.link_url == link_url,
            Notification.id > previous_notification_id,
        ).all()
        decision_recipients = {
            notification.user_id
            for notification in new_notifications
            if notification.type == "HR_REQUEST_APPROVED"
        }
        assignment_recipients = {
            notification.user_id
            for notification in new_notifications
            if notification.type == "HR_APPROVAL"
        }
        self.assertEqual(
            decision_recipients,
            {self.employee.id, self.manager.id},
        )
        self.assertEqual(assignment_recipients, {self.secretary.id})
        self.assertNotIn(self.hr.id, {
            notification.user_id for notification in new_notifications
        })
        self.assertEqual(
            {
                delivery.user_id
                for delivery in (
                    NotificationEmailDelivery.query
                    .join(
                        Notification,
                        Notification.id == NotificationEmailDelivery.notification_id,
                    )
                    .filter(Notification.id > previous_notification_id)
                    .all()
                )
            },
            {self.employee.id, self.manager.id, self.secretary.id},
        )

    def test_escalation_target_is_silent_until_escalation_and_gets_decision_receipt(self):
        escalation_target = User(
            email="notification-escalation-target@example.test",
            name="Notification Escalation Target",
            password_hash="x",
            role="employee",
        )
        db.session.add(escalation_target)
        db.session.flush()
        db.session.add_all((
            SystemSetting(
                key=escalation_setting_key(KIND_LEAVE, 1, "VALUE"),
                value="1",
            ),
            SystemSetting(
                key=escalation_setting_key(KIND_LEAVE, 1, "UNIT"),
                value=ESCALATION_UNIT_MINUTES,
            ),
            SystemSetting(
                key=escalation_setting_key(KIND_LEAVE, 1, "TARGET"),
                value=f"USER:{escalation_target.id}",
            ),
        ))

        assigned_at = datetime(2026, 9, 8, 8, 0)
        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row, now=assigned_at)
        db.session.commit()
        link_url = f"/portal/hr/approvals/leaves/{row.id}"

        self.assertFalse(Notification.query.filter_by(
            link_url=link_url,
            user_id=escalation_target.id,
        ).first())
        self.assertFalse(
            NotificationEmailDelivery.query.filter_by(
                user_id=escalation_target.id,
            ).first()
        )

        step = current_step(KIND_LEAVE, row.id)
        first_result = process_pending_approvals(
            now=step.due_at,
            send_notifications=True,
        )
        db.session.commit()
        self.assertEqual(first_result["escalated"], 1)
        escalation_notifications = Notification.query.filter_by(
            link_url=link_url,
            type="HR_APPROVAL_ESCALATED",
        ).all()
        self.assertEqual(
            {notification.user_id for notification in escalation_notifications},
            {escalation_target.id},
        )

        second_result = process_pending_approvals(
            now=step.escalated_at,
            send_notifications=True,
        )
        db.session.commit()
        self.assertEqual(second_result["escalated"], 0)
        self.assertEqual(
            Notification.query.filter_by(
                link_url=link_url,
                type="HR_APPROVAL_ESCALATED",
            ).count(),
            1,
        )

        decide_request(KIND_LEAVE, row, escalation_target, "APPROVE")
        db.session.commit()
        decision_notifications = Notification.query.filter_by(
            link_url=link_url,
            type="HR_REQUEST_APPROVED",
        ).all()
        self.assertEqual(
            {notification.user_id for notification in decision_notifications},
            {self.employee.id, escalation_target.id},
        )
        self.assertNotIn(self.manager.id, {
            notification.user_id for notification in decision_notifications
        })

        rejected_row = self._leave(self.normal_type)
        start_request_flow(
            KIND_LEAVE,
            rejected_row,
            now=assigned_at + timedelta(days=1),
        )
        db.session.commit()
        rejected_link_url = f"/portal/hr/approvals/leaves/{rejected_row.id}"
        self.assertFalse(Notification.query.filter_by(
            link_url=rejected_link_url,
            user_id=escalation_target.id,
        ).first())
        rejected_step = current_step(KIND_LEAVE, rejected_row.id)
        process_pending_approvals(
            now=rejected_step.due_at,
            send_notifications=True,
        )
        db.session.commit()

        decide_request(KIND_LEAVE, rejected_row, escalation_target, "REJECT")
        db.session.commit()
        rejected_decision_notifications = Notification.query.filter_by(
            link_url=rejected_link_url,
            type="HR_REQUEST_REJECTED",
        ).all()
        self.assertEqual(
            {
                notification.user_id
                for notification in rejected_decision_notifications
            },
            {self.employee.id, escalation_target.id},
        )
        self.assertNotIn(self.manager.id, {
            notification.user_id
            for notification in rejected_decision_notifications
        })

    def test_database_rejects_duplicate_hr_request_event_for_same_recipient(self):
        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row)
        db.session.commit()
        original = Notification.query.filter_by(
            user_id=self.employee.id,
            type="HR_REQUEST_SUBMITTED",
        ).one()
        db.session.add(Notification(
            user_id=original.user_id,
            type=original.type,
            message=original.message,
            source=original.source,
            link_url=original.link_url,
            email_delivery_mode=original.email_delivery_mode,
            event_key=original.event_key,
            is_mirror=False,
        ))
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_hr_request_notification_dedupe_migration_is_repeatable(self):
        import importlib

        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        migration = importlib.import_module(
            "migrations.versions.zh7c8d9e0f1_add_hr_request_notification_dedupe"
        )
        db.session.remove()
        with db.engine.begin() as connection:
            connection.exec_driver_sql(
                "DROP INDEX IF EXISTS uq_notification_hr_request_event"
            )
            original_op = migration.op
            migration.op = Operations(MigrationContext.configure(connection))
            try:
                migration.upgrade()
                migration.upgrade()
                self.assertIn(
                    migration.INDEX_NAME,
                    {
                        index["name"]
                        for index in sa.inspect(connection).get_indexes("notification")
                    },
                )
                migration.downgrade()
                self.assertNotIn(
                    migration.INDEX_NAME,
                    {
                        index["name"]
                        for index in sa.inspect(connection).get_indexes("notification")
                    },
                )
                migration.upgrade()
            finally:
                migration.op = original_op

    def test_pending_migrations_accept_runtime_precreated_schema(self):
        import importlib

        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        module_names = (
            "migrations.versions.zb2c3d4e5f6_add_initial_hr_approver_snapshot",
            "migrations.versions.c1d2e3f4a5b6_add_attendance_delay_workflow",
            "migrations.versions.zc3d4e5f6a7_add_user_calendar_events",
            "migrations.versions.zd3e4f5a6b7_add_user_calendar_reminders",
            "migrations.versions.ze4f5a6b7c8d_add_supply_request_special_routes",
            "migrations.versions.zf5a6b7c8d9e_add_attendance_approval_inbox_indexes",
            "migrations.versions.zg6b7c8d9e0_add_workflow_request_views_and_reminder_guard",
            "migrations.versions.zh7c8d9e0f1_add_hr_request_notification_dedupe",
            "migrations.versions.zi8d9e0f1a2_add_notification_work_queue_indexes",
        )
        migrations = [importlib.import_module(name) for name in module_names]
        db.session.remove()
        with db.engine.begin() as connection:
            operations = Operations(MigrationContext.configure(connection))
            original_ops = [(migration, migration.op) for migration in migrations]
            try:
                for migration in migrations:
                    migration.op = operations
                    migration.upgrade()
                    migration.upgrade()
            finally:
                for migration, original_op in original_ops:
                    migration.op = original_op

            inspector = sa.inspect(connection)
            self.assertIn(
                "initial_approver_user_ids",
                {
                    column["name"]
                    for column in inspector.get_columns("hr_request_approval_step")
                },
            )
            self.assertIn("user_calendar_events", inspector.get_table_names())
            self.assertTrue({
                "reminder_minutes_before",
                "reminder_sent_at",
                "reminder_sent_for_start_at",
            }.issubset({
                column["name"]
                for column in inspector.get_columns("user_calendar_events")
            }))

    def test_repaired_migrations_still_create_missing_schema(self):
        import importlib

        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        snapshot_migration = importlib.import_module(
            "migrations.versions.zb2c3d4e5f6_add_initial_hr_approver_snapshot"
        )
        calendar_migration = importlib.import_module(
            "migrations.versions.zc3d4e5f6a7_add_user_calendar_events"
        )
        reminder_migration = importlib.import_module(
            "migrations.versions.zd3e4f5a6b7_add_user_calendar_reminders"
        )
        migrations = (
            snapshot_migration,
            calendar_migration,
            reminder_migration,
        )
        db.session.remove()
        with db.engine.begin() as connection:
            operations = Operations(MigrationContext.configure(connection))
            original_ops = [(migration, migration.op) for migration in migrations]
            try:
                for migration in migrations:
                    migration.op = operations
                snapshot_migration.downgrade()
                calendar_migration.downgrade()
                snapshot_migration.upgrade()
                calendar_migration.upgrade()
                reminder_migration.upgrade()
            finally:
                for migration, original_op in original_ops:
                    migration.op = original_op

            inspector = sa.inspect(connection)
            self.assertIn(
                "initial_approver_user_ids",
                {
                    column["name"]
                    for column in inspector.get_columns("hr_request_approval_step")
                },
            )
            self.assertTrue({
                "reminder_minutes_before",
                "reminder_sent_at",
                "reminder_sent_for_start_at",
            }.issubset({
                column["name"]
                for column in inspector.get_columns("user_calendar_events")
            }))

    def test_secretary_general_returns_to_the_leave_after_final_approval(self):
        db.session.add(UserPermission(
            user_id=self.secretary.id,
            key="PORTAL_READ",
            is_allowed=True,
        ))
        row = self._leave(self.external_type)
        start_request_flow(KIND_LEAVE, row)
        decide_request(KIND_LEAVE, row, self.manager, "APPROVE")
        decide_request(KIND_LEAVE, row, self.hr, "APPROVE")
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.secretary.id)
        response = client.post(
            f"/portal/hr/approvals/leaves/{row.id}",
            data={"action": "APPROVE"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers["Location"],
            f"/portal/hr/approvals/leaves/{row.id}",
        )
        self.assertEqual(
            client.get(response.headers["Location"]).status_code,
            200,
        )

    def test_overdue_manager_step_escalates_without_auto_approval(self):
        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row)
        step = current_step(KIND_LEAVE, row.id)
        step.due_at = datetime.utcnow() - timedelta(minutes=1)
        db.session.flush()

        result = process_pending_approvals(now=datetime.utcnow(), send_notifications=False)

        self.assertEqual(result["escalated"], 1)
        self.assertEqual(row.status, "SUBMITTED")
        self.assertEqual(step.status, "PENDING")
        self.assertEqual(step.approver_user_id, self.general_director.id)
        self.assertEqual(step.escalation_reason, "SLA_1_GENERAL_DIRECTOR")

    def test_missing_escalation_target_is_terminal_and_not_repeated(self):
        employee_file = EmployeeFile.query.filter_by(user_id=self.employee.id).one()
        employee_file.direct_manager_user_id = self.secretary.id
        OrgUnitManager.query.delete(synchronize_session=False)
        db.session.flush()

        row = self._leave(self.normal_type)
        assigned_at = datetime(2026, 9, 8, 8, 0)
        start_request_flow(KIND_LEAVE, row, now=assigned_at)
        step = current_step(KIND_LEAVE, row.id)
        self.assertEqual(step.approver_user_id, self.secretary.id)
        first_due_at = step.due_at
        self.assertIsNotNone(first_due_at)

        first_result = process_pending_approvals(
            now=first_due_at,
            send_notifications=True,
        )

        self.assertEqual(first_result["unresolved"], 1)
        self.assertIsNone(step.due_at)
        self.assertEqual(step.escalation_reason, "NO_ESCALATION_TARGET")
        first_error_count = Notification.query.filter_by(
            user_id=self.secretary.id,
            type="HR_REQUEST_ROUTING_ERROR",
        ).count()
        self.assertEqual(first_error_count, 1)

        # Refreshing policy deadlines must not reopen a terminal no-target
        # escalation, and a later worker run must remain silent.
        refresh_pending_escalation_deadlines(now=first_due_at + timedelta(days=1))
        self.assertIsNone(step.due_at)
        second_result = process_pending_approvals(
            now=first_due_at + timedelta(days=2),
            send_notifications=True,
        )

        self.assertEqual(second_result["unresolved"], 0)
        self.assertEqual(second_result["reminded"], 0)
        self.assertEqual(
            Notification.query.filter_by(
                user_id=self.secretary.id,
                type="HR_REQUEST_ROUTING_ERROR",
            ).count(),
            first_error_count,
        )

    def test_permission_no_target_escalation_stops_future_reminders(self):
        employee_file = EmployeeFile.query.filter_by(user_id=self.employee.id).one()
        employee_file.direct_manager_user_id = self.secretary.id
        OrgUnitManager.query.delete(synchronize_session=False)
        db.session.add_all([
            SystemSetting(
                key=escalation_setting_key(KIND_PERMISSION, 1, "VALUE"),
                value="1",
            ),
            SystemSetting(
                key=escalation_setting_key(KIND_PERMISSION, 1, "UNIT"),
                value=ESCALATION_UNIT_MINUTES,
            ),
            SystemSetting(
                key=escalation_setting_key(KIND_PERMISSION, 1, "TARGET"),
                value=ESCALATION_TARGET_AUTO_NEXT,
            ),
        ])
        db.session.flush()

        row = self._permission()
        assigned_at = datetime(2026, 9, 8, 8, 0)
        start_request_flow(KIND_PERMISSION, row, now=assigned_at)
        step = current_step(KIND_PERMISSION, row.id)
        self.assertEqual(step.approver_user_id, self.secretary.id)
        self.assertEqual(step.due_at, assigned_at + timedelta(minutes=1))

        first_result = process_pending_approvals(
            now=step.due_at,
            send_notifications=True,
        )

        self.assertEqual(first_result["unresolved"], 1)
        self.assertIsNone(step.due_at)
        self.assertEqual(step.escalation_reason, "NO_ESCALATION_TARGET")
        self.assertEqual(
            Notification.query.filter_by(
                user_id=self.secretary.id,
                type="HR_REQUEST_ROUTING_ERROR",
            ).count(),
            1,
        )

        refresh_pending_escalation_deadlines(now=assigned_at + timedelta(days=1))
        later_result = process_pending_approvals(
            now=assigned_at + timedelta(days=2),
            send_notifications=True,
        )

        self.assertEqual(later_result["unresolved"], 0)
        self.assertEqual(later_result["reminded"], 0)
        self.assertEqual(
            Notification.query.filter_by(
                user_id=self.secretary.id,
                type="HR_APPROVAL_REMINDER",
            ).count(),
            0,
        )
        self.assertEqual(
            Notification.query.filter_by(
                user_id=self.secretary.id,
                type="HR_REQUEST_ROUTING_ERROR",
            ).count(),
            1,
        )

    def test_overdue_permission_step_is_not_escalated(self):
        row = self._permission()
        start_request_flow(KIND_PERMISSION, row)
        step = current_step(KIND_PERMISSION, row.id)
        step.due_at = datetime.utcnow() - timedelta(minutes=1)
        db.session.flush()

        result = process_pending_approvals(now=datetime.utcnow(), send_notifications=False)

        self.assertEqual(result["escalated"], 0)
        self.assertEqual(row.status, "SUBMITTED")
        self.assertEqual(step.status, "PENDING")
        self.assertEqual(step.approver_user_id, self.manager.id)
        self.assertIsNone(step.escalated_at)
        self.assertIsNone(step.escalation_reason)

    def test_leave_uses_two_configured_escalation_periods_and_targets(self):
        row = self._leave(self.normal_type)
        self._assert_two_stage_escalation(KIND_LEAVE, row)

    def test_permission_uses_two_configured_escalation_periods_and_targets(self):
        row = self._permission()
        self._assert_two_stage_escalation(KIND_PERMISSION, row)

    def test_permission_escalation_resolves_hr_then_secretary_general(self):
        configured_values = {
            escalation_setting_key(KIND_PERMISSION, 1, "VALUE"): "10",
            escalation_setting_key(KIND_PERMISSION, 1, "UNIT"): ESCALATION_UNIT_MINUTES,
            escalation_setting_key(KIND_PERMISSION, 1, "TARGET"): ESCALATION_TARGET_HR,
            escalation_setting_key(KIND_PERMISSION, 2, "VALUE"): "1",
            escalation_setting_key(KIND_PERMISSION, 2, "UNIT"): ESCALATION_UNIT_HOURS,
            escalation_setting_key(KIND_PERMISSION, 2, "TARGET"): ESCALATION_TARGET_SECRETARY_GENERAL,
        }
        db.session.add_all([
            SystemSetting(key=key, value=value)
            for key, value in configured_values.items()
        ])
        row = self._permission()
        assigned_at = datetime(2026, 9, 8, 8, 0)
        start_request_flow(KIND_PERMISSION, row, now=assigned_at)
        step = current_step(KIND_PERMISSION, row.id)

        first_due_at = assigned_at + timedelta(minutes=10)
        self.assertEqual(step.due_at, first_due_at)
        process_pending_approvals(now=first_due_at, send_notifications=True)
        self.assertEqual(step.approver_user_id, self.hr.id)

        second_due_at = first_due_at + timedelta(hours=1)
        self.assertEqual(step.due_at, second_due_at)
        process_pending_approvals(now=second_due_at, send_notifications=True)
        self.assertEqual(step.approver_user_id, self.secretary.id)
        self.assertEqual(step.escalation_count, 2)
        self.assertIsNone(step.due_at)

    def test_escalation_settings_page_saves_all_four_policies(self):
        db.session.add(UserPermission(
            user_id=self.secretary.id,
            key="HR_REQUESTS_VIEW_ALL",
            is_allowed=True,
        ))
        row = self._leave(self.normal_type)
        permission_row = self._permission()
        assigned_at = datetime(2026, 9, 8, 9, 0)
        start_request_flow(KIND_LEAVE, row, now=assigned_at)
        start_request_flow(KIND_PERMISSION, permission_row, now=assigned_at)
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.secretary.id)
        response = client.post(
            "/portal/hr/alerts/escalation-settings",
            data={
                "leave_escalation_1_value": "15",
                "leave_escalation_1_unit": ESCALATION_UNIT_MINUTES,
                "leave_escalation_1_target": f"USER:{self.general_director.id}",
                "leave_escalation_2_value": "2",
                "leave_escalation_2_unit": ESCALATION_UNIT_HOURS,
                "leave_escalation_2_target": f"USER:{self.secretary.id}",
                "permission_escalation_1_value": "45",
                "permission_escalation_1_unit": ESCALATION_UNIT_MINUTES,
                "permission_escalation_1_target": f"USER:{self.hr.id}",
                "permission_escalation_2_value": "3",
                "permission_escalation_2_unit": ESCALATION_UNIT_HOURS,
                "permission_escalation_2_target": ESCALATION_TARGET_NONE,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/portal/hr/alerts")
        expected_values = {
            escalation_setting_key(KIND_LEAVE, 1, "VALUE"): "15",
            escalation_setting_key(KIND_LEAVE, 1, "UNIT"): ESCALATION_UNIT_MINUTES,
            escalation_setting_key(KIND_LEAVE, 1, "TARGET"): f"USER:{self.general_director.id}",
            escalation_setting_key(KIND_LEAVE, 2, "VALUE"): "2",
            escalation_setting_key(KIND_LEAVE, 2, "UNIT"): ESCALATION_UNIT_HOURS,
            escalation_setting_key(KIND_LEAVE, 2, "TARGET"): f"USER:{self.secretary.id}",
            escalation_setting_key(KIND_PERMISSION, 1, "VALUE"): "45",
            escalation_setting_key(KIND_PERMISSION, 1, "UNIT"): ESCALATION_UNIT_MINUTES,
            escalation_setting_key(KIND_PERMISSION, 1, "TARGET"): f"USER:{self.hr.id}",
            escalation_setting_key(KIND_PERMISSION, 2, "VALUE"): "3",
            escalation_setting_key(KIND_PERMISSION, 2, "UNIT"): ESCALATION_UNIT_HOURS,
            escalation_setting_key(KIND_PERMISSION, 2, "TARGET"): ESCALATION_TARGET_NONE,
        }
        stored_values = {
            setting.key: setting.value
            for setting in SystemSetting.query.filter(
                SystemSetting.key.in_(expected_values),
            ).all()
        }
        self.assertEqual(stored_values, expected_values)
        step = current_step(KIND_LEAVE, row.id)
        self.assertEqual(step.due_at, assigned_at + timedelta(minutes=15))
        permission_step = current_step(KIND_PERMISSION, permission_row.id)
        self.assertEqual(
            permission_step.due_at,
            assigned_at + timedelta(minutes=45),
        )

        with (
            patch(
                "portal.routes._check_pending_leave_requests",
                return_value={"pending": [], "pending_days": 1},
            ),
            patch("portal.routes.render_template", return_value="ok") as render,
        ):
            page = client.get("/portal/hr/alerts")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(render.call_args.args[0], "portal/hr/alerts.html")
        self.assertTrue(render.call_args.kwargs["can_manage_escalation"])
        self.assertEqual(
            render.call_args.kwargs["escalation_policies"][KIND_LEAVE][1]["value"],
            15,
        )
        self.assertEqual(
            render.call_args.kwargs["escalation_policies"][KIND_PERMISSION][2]["target"],
            ESCALATION_TARGET_NONE,
        )

    def test_escalation_settings_reject_second_level_when_first_is_disabled(self):
        db.session.add(UserPermission(
            user_id=self.secretary.id,
            key="HR_REQUESTS_VIEW_ALL",
            is_allowed=True,
        ))
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.secretary.id)
        response = client.post(
            "/portal/hr/alerts/escalation-settings",
            data={
                "leave_escalation_1_value": "1",
                "leave_escalation_1_unit": ESCALATION_UNIT_HOURS,
                "leave_escalation_1_target": ESCALATION_TARGET_NONE,
                "leave_escalation_2_value": "2",
                "leave_escalation_2_unit": ESCALATION_UNIT_HOURS,
                "leave_escalation_2_target": f"USER:{self.secretary.id}",
                "permission_escalation_1_value": "30",
                "permission_escalation_1_unit": ESCALATION_UNIT_MINUTES,
                "permission_escalation_1_target": ESCALATION_TARGET_NONE,
                "permission_escalation_2_value": "30",
                "permission_escalation_2_unit": ESCALATION_UNIT_MINUTES,
                "permission_escalation_2_target": ESCALATION_TARGET_NONE,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/portal/hr/alerts")
        self.assertEqual(SystemSetting.query.count(), 0)

    def test_active_delegation_is_used_when_the_request_is_submitted(self):
        delegate = User(email="delegate@example.test", name="Delegate", password_hash="x", role="employee")
        db.session.add(delegate)
        db.session.flush()
        now = datetime.utcnow()
        db.session.add(Delegation(
            from_user_id=self.manager.id,
            to_user_id=delegate.id,
            starts_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=1),
            is_active=True,
        ))
        row = self._leave(self.normal_type)
        steps = start_request_flow(KIND_LEAVE, row, now=now)

        self.assertEqual(steps[0].approver_user_id, delegate.id)
        self.assertEqual(steps[0].escalation_reason, "ACTIVE_DELEGATION")

    def test_legacy_submitted_request_gets_a_flow_before_alert_processing(self):
        row = self._leave(self.normal_type)
        db.session.commit()

        result = process_pending_approvals(now=datetime.utcnow(), send_notifications=False)

        self.assertEqual(result["initialized"], 1)
        step = current_step(KIND_LEAVE, row.id)
        self.assertIsNotNone(step)
        self.assertEqual(step.approver_user_id, self.manager.id)

    def test_permission_goes_to_all_hierarchy_managers_and_one_approval_is_enough(self):
        requester = User(
            email="permission-requester@example.test",
            name="Permission Requester",
            password_hash="x",
            role="employee",
        )
        irene = User(email="permission-irene@example.test", name="Irene", password_hash="x", role="dept_head")
        raed = User(email="permission-raed@example.test", name="Raed", password_hash="x", role="dept_head")
        node_type = OrgNodeType(code="PERMISSION_BRANCH", name_ar="Permission branch", sort_order=1)
        db.session.add_all((requester, irene, raed, node_type))
        db.session.flush()

        nodes = [
            OrgNode(type_id=node_type.id, name_ar=name, is_active=True)
            for name in ("Permission branch one", "Permission branch two", "Permission branch three")
        ]
        db.session.add_all(nodes)
        db.session.flush()
        requester.org_node_id = nodes[0].id
        db.session.add_all([
            OrgNodeAssignment(user_id=requester.id, node_id=nodes[0].id, is_primary=True),
            OrgNodeAssignment(user_id=requester.id, node_id=nodes[1].id, is_primary=False),
            OrgNodeAssignment(user_id=requester.id, node_id=nodes[2].id, is_primary=False),
            OrgNodeManager(node_id=nodes[0].id, manager_user_id=self.manager.id),
            OrgNodeManager(node_id=nodes[1].id, manager_user_id=irene.id),
            OrgNodeManager(node_id=nodes[2].id, manager_user_id=raed.id),
        ])
        db.session.add_all([
            UserPermission(user_id=requester.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_READ", "HR_REQUESTS_READ", "HR_REQUESTS_CREATE")
        ])
        db.session.commit()

        row = self._permission(requester)
        steps = start_request_flow(KIND_PERMISSION, row)
        db.session.commit()

        expected_ids = [self.manager.id, irene.id, raed.id]
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].approver_user_id, self.manager.id)
        self.assertEqual(json.loads(steps[0].approver_user_ids), expected_ids)
        self.assertTrue(all(can_user_act(user, steps[0]) for user in (self.manager, irene, raed)))
        notified_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(
                type="HR_APPROVAL",
                link_url=f"/portal/hr/approvals/permissions/{row.id}",
            ).all()
        }
        self.assertEqual(notified_ids, set(expected_ids))

        self.assertEqual(decide_request(KIND_PERMISSION, row, raed, "APPROVE"), "APPROVED")
        self.assertEqual(row.status, "APPROVED")
        self.assertEqual(steps[0].decided_by_id, raed.id)

        allowed_notification_ids = set(expected_ids) | {requester.id}
        recipient_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(
                link_url=f"/portal/hr/approvals/permissions/{row.id}",
            ).all()
        }
        self.assertEqual(recipient_ids, allowed_notification_ids)
        self.assertNotIn(self.general_director.id, recipient_ids)
        self.assertNotIn(self.secretary.id, recipient_ids)

        observer_ids = {
            observer.user_id
            for observer in HRRequestObserver.query.filter_by(
                request_kind=KIND_PERMISSION,
                request_id=row.id,
            ).all()
        }
        self.assertEqual(observer_ids, set(expected_ids) | {self.hr.id})

        client = self.app.test_client()
        self._login(client, requester.id)
        my_permissions = client.get("/portal/hr/me/permissions")
        self.assertEqual(my_permissions.status_code, 200)
        for name in ("Manager", "Irene", "Raed"):
            self.assertIn(name.encode("utf-8"), my_permissions.data)

    def test_employee_can_edit_a_submitted_permission(self):
        requester = User(
            email="editable-permission-requester@example.test",
            name="Editable Permission Requester",
            password_hash="x",
            role="employee",
        )
        db.session.add(requester)
        db.session.flush()
        db.session.add(EmployeeFile(
            user_id=requester.id,
            direct_manager_user_id=self.manager.id,
        ))
        db.session.add_all([
            UserPermission(user_id=requester.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_READ", "HR_REQUESTS_READ", "HR_REQUESTS_CREATE")
        ])
        row = self._permission(requester)
        start_request_flow(KIND_PERMISSION, row)
        db.session.commit()

        client = self.app.test_client()
        self._login(client, requester.id)
        listing = client.get("/portal/hr/me/permissions")
        self.assertEqual(listing.status_code, 200)
        self.assertIn(f"/portal/hr/permissions/{row.id}/edit".encode("utf-8"), listing.data)

        edit_page = client.get(f"/portal/hr/permissions/{row.id}/edit")
        self.assertEqual(edit_page.status_code, 200)
        response = client.post(
            f"/portal/hr/permissions/{row.id}/edit",
            data={
                "permission_type_id": self.permission_type.id,
                "day": "2026-09-02",
                "from_time": "11:00",
                "to_time": "12:30",
                "note": "Updated departure",
            },
        )
        self.assertEqual(response.status_code, 302)
        updated = db.session.get(HRPermissionRequest, row.id)
        self.assertEqual(updated.day, "2026-09-02")
        self.assertEqual(updated.from_time, "11:00")
        self.assertEqual(updated.to_time, "12:30")
        self.assertEqual(updated.note, "Updated departure")
        self.assertEqual(updated.status, "SUBMITTED")

    def test_employee_can_reopen_an_approved_permission_and_restart_approval(self):
        db.session.add_all([
            UserPermission(user_id=self.employee.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_READ", "HR_REQUESTS_READ", "HR_REQUESTS_CREATE")
        ])
        row = self._permission()
        first_round = start_request_flow(KIND_PERMISSION, row)
        self.assertEqual(decide_request(KIND_PERMISSION, row, self.manager, "APPROVE"), "APPROVED")
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.employee.id)
        response = client.post(
            f"/portal/hr/permissions/{row.id}/edit",
            data={
                "permission_type_id": self.permission_type.id,
                "day": "2026-01-01",
                "from_time": "10:00",
                "to_time": "12:30",
                "note": "Returned later than planned",
                "reopen_reason": "Returned at 12:30",
            },
        )
        self.assertEqual(response.status_code, 302)

        updated = db.session.get(HRPermissionRequest, row.id)
        self.assertEqual(updated.status, "SUBMITTED")
        self.assertEqual(updated.day, "2026-01-01")
        self.assertEqual(updated.to_time, "12:30")

        revision = HRPermissionRequestRevision.query.filter_by(request_id=row.id).one()
        self.assertEqual(revision.revision_no, 1)
        self.assertEqual(revision.previous_day, "2026-09-01")
        self.assertEqual(revision.current_day, "2026-01-01")
        self.assertEqual(revision.previous_to_time, "11:00")
        self.assertEqual(revision.current_to_time, "12:30")
        self.assertEqual(revision.reason, "Returned at 12:30")

        rounds = {
            step.flow_revision
            for step in db.session.query(type(first_round[0])).filter_by(
                request_kind=KIND_PERMISSION,
                request_id=row.id,
            ).all()
        }
        self.assertEqual(rounds, {1, 2})
        current = current_step(KIND_PERMISSION, row.id)
        self.assertIsNotNone(current)
        self.assertEqual(current.flow_revision, 2)
        self.assertEqual(current.status, "PENDING")

        notified_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(type="HR_PERMISSION_REOPENED").all()
        }
        self.assertEqual(notified_ids, {self.employee.id, self.manager.id})

        self._login(client, self.manager.id)
        detail = client.get(f"/portal/hr/approvals/permissions/{row.id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn("12:30", detail.get_data(as_text=True))

    def test_new_permission_allows_a_selected_date_and_24_hour_time_choices(self):
        db.session.add_all([
            UserPermission(user_id=self.employee.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_READ", "HR_REQUESTS_READ", "HR_REQUESTS_CREATE")
        ])
        db.session.commit()
        client = self.app.test_client()
        self._login(client, self.employee.id)

        form = client.get("/portal/hr/me/permissions/new")
        self.assertEqual(form.status_code, 200)
        html = form.get_data(as_text=True)
        self.assertIn('name="from_time"', html)
        self.assertIn('value="08:00"', html)
        self.assertIn('value="12:30"', html)
        self.assertIn('value="15:00"', html)
        self.assertNotIn('value="07:55"', html)
        self.assertNotIn('type="time"', html)
        self.assertIn('type="date"', html)
        self.assertIn('دليل الإجازات والمغادرات', html)

        response = client.post(
            "/portal/hr/me/permissions/new",
            data={
                "permission_type_id": self.permission_type.id,
                "day": "2000-01-01",
                "from_time": "11:00",
                "to_time": "12:30",
                "note": "Selected-date permission",
            },
        )
        self.assertEqual(response.status_code, 302)
        created = HRPermissionRequest.query.order_by(HRPermissionRequest.id.desc()).first()
        self.assertEqual(created.day, "2000-01-01")
        self.assertEqual(created.from_time, "11:00")
        self.assertEqual(created.to_time, "12:30")

    def test_permission_rejects_times_outside_the_workday(self):
        db.session.add_all([
            UserPermission(user_id=self.employee.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_READ", "HR_REQUESTS_READ", "HR_REQUESTS_CREATE")
        ])
        db.session.commit()
        client = self.app.test_client()
        self._login(client, self.employee.id)

        response = client.post(
            "/portal/hr/me/permissions/new",
            data={
                "permission_type_id": self.permission_type.id,
                "day": date.today().isoformat(),
                "from_time": "07:55",
                "to_time": "12:30",
                "note": "Outside the permitted workday",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(HRPermissionRequest.query.count(), 0)
        self.assertIn("08:00", response.get_data(as_text=True))

    def test_employee_can_edit_unapproved_external_leave_and_its_details_are_visible(self):
        requester = User(
            email="editable-leave-requester@example.test",
            name="Editable Leave Requester",
            password_hash="x",
            role="employee",
        )
        db.session.add(requester)
        db.session.flush()
        db.session.add(EmployeeFile(
            user_id=requester.id,
            direct_manager_user_id=self.manager.id,
        ))
        db.session.add_all([
            UserPermission(user_id=requester.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_READ", "HR_REQUESTS_READ", "HR_REQUESTS_CREATE")
        ])
        row = HRLeaveRequest(
            user_id=requester.id,
            leave_type_id=self.normal_type.id,
            start_date="2026-09-01",
            end_date="2026-09-02",
            days=2,
            leave_place="EXTERNAL",
            travel_country="Before update",
            status="SUBMITTED",
            submitted_at=datetime.utcnow(),
        )
        db.session.add(row)
        db.session.flush()
        start_request_flow(KIND_LEAVE, row)
        db.session.commit()

        client = self.app.test_client()
        self._login(client, requester.id)
        listing = client.get("/portal/hr/me/leaves")
        self.assertEqual(listing.status_code, 200)
        self.assertIn(f"/portal/hr/me/leaves/{row.id}/edit".encode("utf-8"), listing.data)

        edit_page = client.get(f"/portal/hr/me/leaves/{row.id}/edit")
        self.assertEqual(edit_page.status_code, 200)
        self.assertIn(b"Before update", edit_page.data)
        response = client.post(
            f"/portal/hr/me/leaves/{row.id}/edit",
            data={
                "leave_type_id": self.normal_type.id,
                "start_date": "2026-09-03",
                "end_date": "2026-09-05",
                "days": "3",
                "leave_place": "EXTERNAL",
                "travel_country": "Jordan",
                "travel_city": "Amman",
                "travel_address": "External address",
                "travel_contact_phone": "12345",
                "travel_purpose": "Family visit",
                "border_crossing": "Bridge",
                "note": "Updated external leave",
            },
        )
        self.assertEqual(response.status_code, 302)
        updated = db.session.get(HRLeaveRequest, row.id)
        self.assertEqual(updated.status, "SUBMITTED")
        self.assertEqual(updated.start_date, "2026-09-03")
        self.assertEqual(updated.end_date, "2026-09-05")
        self.assertEqual(updated.leave_place, "EXTERNAL")
        self.assertEqual(updated.travel_country, "Jordan")
        self.assertEqual(updated.travel_city, "Amman")
        self.assertEqual(updated.travel_purpose, "Family visit")

        self._login(client, self.manager.id)
        detail = client.get(f"/portal/hr/approvals/leaves/{row.id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"Jordan", detail.data)
        self.assertIn(b"Family visit", detail.data)

    def test_requester_can_follow_leave_and_departure_approval_in_arabic(self):
        db.session.add_all([
            UserPermission(user_id=self.employee.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_REQUESTS_READ")
        ])
        leave = self._leave(self.normal_type)
        permission = self._permission()
        start_request_flow(KIND_LEAVE, leave)
        start_request_flow(KIND_PERMISSION, permission)
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.employee.id)

        leave_page = client.get(f"/portal/hr/approvals/leaves/{leave.id}")
        self.assertEqual(leave_page.status_code, 200)
        leave_body = leave_page.get_data(as_text=True)
        self.assertIn("متابعة طلب إجازة", leave_body)
        self.assertIn("قيد الاعتماد — بانتظار المسؤولون على الهيكلية", leave_body)
        self.assertIn("مسار الاعتماد", leave_body)
        self.assertNotIn("SUBMITTED", leave_body)

        permission_page = client.get(f"/portal/hr/approvals/permissions/{permission.id}")
        self.assertEqual(permission_page.status_code, 200)
        permission_body = permission_page.get_data(as_text=True)
        self.assertIn("متابعة طلب مغادرة", permission_body)
        self.assertIn("قيد الاعتماد — بانتظار المسؤولون على الهيكلية", permission_body)
        self.assertIn("مسار الاعتماد", permission_body)
        self.assertNotIn("SUBMITTED", permission_body)

        leave_list = client.get("/portal/hr/me/leaves")
        self.assertEqual(leave_list.status_code, 200)
        self.assertIn(f"/portal/hr/approvals/leaves/{leave.id}", leave_list.get_data(as_text=True))

        permission_list = client.get("/portal/hr/me/permissions")
        self.assertEqual(permission_list.status_code, 200)
        self.assertIn(f"/portal/hr/approvals/permissions/{permission.id}", permission_list.get_data(as_text=True))

    def test_unrelated_employee_opens_empty_inbox_but_cannot_view_request_or_updates(self):
        outsider = User(
            email="outsider@example.test",
            name="Outsider",
            password_hash="x",
            role="employee",
        )
        db.session.add(outsider)
        db.session.flush()
        db.session.add_all([
            UserPermission(user_id=outsider.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_READ", "HR_REQUESTS_READ")
        ])
        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row)
        db.session.commit()

        client = self.app.test_client()
        self._login(client, outsider.id)
        self.assertEqual(client.get(f"/portal/hr/approvals/leaves/{row.id}").status_code, 403)
        rendered_inbox = client.get("/portal/hr/approvals")
        self.assertEqual(rendered_inbox.status_code, 200)
        self.assertIn("الموافقات", rendered_inbox.get_data(as_text=True))
        self.assertNotIn(
            f"/portal/hr/approvals/leaves/{row.id}",
            rendered_inbox.get_data(as_text=True),
        )
        employee_services = client.get("/portal/hr/me")
        self.assertEqual(employee_services.status_code, 200)
        self.assertIn(
            "الموافقات المطلوبة مني",
            employee_services.get_data(as_text=True),
        )
        with patch("portal.routes.render_template", return_value="ok") as render:
            inbox = client.get("/portal/hr/approvals")
        self.assertEqual(inbox.status_code, 200)
        self.assertEqual(render.call_args.kwargs["leave_reqs"], [])
        self.assertEqual(render.call_args.kwargs["perm_reqs"], [])
        self.assertEqual(render.call_args.kwargs["attendance_schedule_reqs"], [])
        self.assertEqual(render.call_args.kwargs["attendance_manual_reqs"], [])

        _notify(
            [self.manager.id, outsider.id],
            "تحديث خاص بطلب إجازة.",
            kind=KIND_LEAVE,
            request_id=row.id,
        )
        db.session.commit()
        self.assertEqual(
            {
                notification.user_id
                for notification in Notification.query.filter_by(type="HR_APPROVAL").all()
            },
            {self.manager.id},
        )

    def test_legacy_unrelated_observer_cannot_receive_request_updates(self):
        outsider = User(
            email="legacy-observer@example.test",
            name="Legacy Observer",
            password_hash="x",
            role="employee",
        )
        db.session.add(outsider)
        db.session.flush()

        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row)
        db.session.add_all((
            HRRequestObserver(
                request_kind=KIND_LEAVE,
                request_id=row.id,
                user_id=self.hr.id,
                observer_scope="HR",
            ),
            HRRequestObserver(
                request_kind=KIND_LEAVE,
                request_id=row.id,
                user_id=outsider.id,
                observer_scope="HR",
            ),
        ))
        db.session.flush()

        _notify(
            [self.manager.id, self.hr.id, outsider.id],
            "تحديث خاص بطلب إجازة.",
            kind=KIND_LEAVE,
            request_id=row.id,
        )
        db.session.commit()

        self.assertEqual(
            {
                notification.user_id
                for notification in Notification.query.filter_by(type="HR_APPROVAL").all()
            },
            {self.manager.id},
        )

    def test_permission_updates_exclude_observers_and_global_approvers(self):
        db.session.add_all([
            RolePermission(role="GENERAL-SECRETARY", permission=permission)
            for permission in ("HR_REQUESTS_APPROVE", "HR_REQUESTS_VIEW_ALL")
        ])
        row = self._permission()
        start_request_flow(KIND_PERMISSION, row)
        db.session.add(HRRequestObserver(
            request_kind=KIND_PERMISSION,
            request_id=row.id,
            user_id=self.hr.id,
            observer_scope="HR",
        ))
        db.session.flush()

        _notify(
            [self.employee.id, self.manager.id, self.hr.id, self.secretary.id],
            "تحديث خاص بطلب مغادرة.",
            kind=KIND_PERMISSION,
            request_id=row.id,
            ntype="HR_PERMISSION_PRIVATE_UPDATE",
        )
        db.session.commit()

        recipient_ids = {
            notification.user_id
            for notification in Notification.query.filter_by(
                type="HR_PERMISSION_PRIVATE_UPDATE",
            ).all()
        }
        self.assertEqual(recipient_ids, {self.employee.id, self.manager.id})

    def test_general_director_board_scope_contains_directorate_employee(self):
        visible_ids = board_visible_user_ids(self.general_director)
        self.assertIsNotNone(visible_ids)
        self.assertIn(self.employee.id, visible_ids)

    def test_unscoped_absence_board_permission_has_global_read_scope(self):
        db.session.add(UserPermission(
            user_id=self.employee.id,
            key="HR_ABSENCE_BOARD_VIEW",
            is_allowed=True,
        ))
        db.session.commit()

        self.assertIsNone(board_visible_user_ids(self.employee))

    def test_absence_board_and_excel_export_show_only_approved_rows(self):
        row = self._leave(self.normal_type)
        start_request_flow(KIND_LEAVE, row)
        decide_request(KIND_LEAVE, row, self.manager, "APPROVE")
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.general_director.id)
        dashboard = client.get("/portal/hr/absence-board?day=2026-09-01")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("لوحة الموظفين المجازين والمغادرين".encode("utf-8"), dashboard.data)
        self.assertIn(b"view=permissions", dashboard.data)

        departures = client.get("/portal/hr/absence-board?day=2026-09-01&view=permissions")
        self.assertEqual(departures.status_code, 200)
        self.assertIn("الموظفون المغادرون".encode("utf-8"), departures.data)

        page = client.get("/portal/hr/absence-board/leaves?day=2026-09-01")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Employee", page.data)

        export = client.get("/portal/hr/absence-board/leaves?day=2026-09-01&export=xlsx")
        self.assertEqual(export.status_code, 200)
        self.assertEqual(export.mimetype, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    def test_assigned_manager_can_use_inbox_without_a_global_approve_permission(self):
        row = self._leave(self.normal_type)
        row.start_date = "2099-09-01"
        row.end_date = "2099-09-02"
        start_request_flow(KIND_LEAVE, row)
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.manager.id)
        inbox = client.get("/portal/hr/approvals")
        self.assertEqual(inbox.status_code, 200)
        detail = client.get(f"/portal/hr/approvals/leaves/{row.id}")
        self.assertEqual(detail.status_code, 200)
        response = client.post(
            f"/portal/hr/approvals/leaves/{row.id}",
            data={
                "action": "APPROVE",
                "decision_note": "approved",
                "covering_employee_name": "Covering Employee",
            },
        )
        self.assertEqual(response.status_code, 302)
        approved = db.session.get(HRLeaveRequest, row.id)
        self.assertEqual(approved.status, "APPROVED")
        self.assertEqual(approved.covering_employee_name, "Covering Employee")
        self.assertEqual(_leave_used_days(self.employee.id, self.normal_type.id, 2099), 2.0)
        history = client.get("/portal/hr/approvals?status=APPROVED")
        self.assertEqual(history.status_code, 200)
        self.assertIn(b"Employee", history.data)


if __name__ == "__main__":
    unittest.main()
