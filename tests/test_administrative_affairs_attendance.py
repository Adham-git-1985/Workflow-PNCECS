import io
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from flask_login import LoginManager, login_user, logout_user
from werkzeug.exceptions import Forbidden

from extensions import db
from models import (
    AttendanceDailySummary,
    AttendanceEvent,
    EmployeeFile,
    HRAttendanceScheduleDay,
    HRAttendanceSchedulePlan,
    HRAttendanceSpecialCase,
    HRLeaveAttachment,
    HRLeaveRequest,
    HRLeaveType,
    HRLookupItem,
    HRPermissionRequest,
    HRPermissionType,
    HROfficialMission,
    HROfficialOccasion,
    HRRequestApprovalStep,
    HRStatusDef,
    Notification,
    OrgNode,
    OrgNodeManager,
    OrgNodeType,
    SystemSetting,
    User,
    UserPermission,
    WorkAssignment,
    WorkPolicy,
    WorkSchedule,
)
from portal import portal_bp
from portal.routes import (
    ATTENDANCE_AUTO_LEAVE_SOURCE,
    ATTENDANCE_RECONCILIATION_LEAVE_SOURCE,
    HR_REPORTS_VIEW,
    _administrative_affairs_daily_rows,
    _attach_manual_attendance_flags,
    _attendance_edit_hr_approver_user_ids,
    _casual_leave_policy_error,
    _can_review_manual_attendance,
    _hr_can_approve_attendance_edit,
    _convert_auto_annual_leave_after_sick_approval,
    _effective_schedule_for_user,
    _leave_balance_display_values,
    _leave_used_days,
    _manual_attendance_event_rows_for_report,
    _hr_absence_board_rows,
    _portal_admin_hr_report_shortcut_definitions,
    _process_unrecorded_office_attendance,
    _rollback_attendance_auto_annual_leaves,
    hr_approval_leave,
    hr_attendance_daily,
    hr_attendance_manual_edit,
    hr_attendance_manual_review,
    hr_leave_cancel_by_hr,
    hr_leaves_admin_edit,
    hr_leave_request_edit,
    hr_report_permissions_fingerprint,
)
from services.hr_request_workflow import (
    KIND_LEAVE,
    STAGE_DIRECT_MANAGER,
    STAGE_HR,
    STAGE_SECRETARY_GENERAL,
    administrative_affairs_manager_user_ids,
    hr_notification_user_ids,
    start_request_flow,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class AdministrativeAffairsAttendanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(
            __name__,
            template_folder=str(PROJECT_ROOT / "templates"),
        )
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="administrative-affairs-attendance-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)
        LoginManager(cls.app)
        cls.app.register_blueprint(portal_bp)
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
        # Friday/Saturday are the standard weekly holidays.
        db.session.add(SystemSetting(key="HR_WEEKLY_HOLIDAYS_MASK", value="48"))
        db.session.commit()

    def _user(self, email, name, role="EMPLOYEE", *, employee_file=True, **file_values):
        user = User(email=email, name=name, password_hash="x", role=role)
        db.session.add(user)
        db.session.flush()
        if employee_file:
            db.session.add(EmployeeFile(user_id=user.id, full_name_quad=name, **file_values))
        db.session.flush()
        return user

    def _final_schedule_day(self, user, work_day, day_type, *, manager=None, schedule=None):
        manager = manager or user
        plan = HRAttendanceSchedulePlan(
            user_id=user.id,
            manager_user_id=manager.id,
            period_start=work_day,
            period_end=work_day,
            version_no=1,
            status="FINAL_APPROVED",
        )
        db.session.add(plan)
        db.session.flush()
        day_row = HRAttendanceScheduleDay(
            plan_id=plan.id,
            work_date=work_day,
            day_type=day_type,
            schedule_id=schedule.id if schedule else None,
            start_time="08:00" if day_type == "WORK" else None,
            end_time="15:00" if day_type == "WORK" else None,
        )
        db.session.add(day_row)
        db.session.flush()
        return day_row

    def test_assigned_administrative_affairs_manager_is_resolved_without_hr_role(self):
        manager = self._user(
            "admin-affairs-manager@example.test",
            "مدير الشؤون الإدارية",
            "directorate_head",
            employee_file=False,
        )
        node_type = OrgNodeType(code="DIRECTORATE", name_ar="إدارة عامة")
        db.session.add(node_type)
        db.session.flush()
        node = OrgNode(
            type_id=node_type.id,
            name_ar="الإدارة العامة للشؤون الإدارية والمالية",
        )
        db.session.add(node)
        db.session.flush()
        db.session.add(OrgNodeManager(node_id=node.id, manager_user_id=manager.id))
        db.session.commit()

        self.assertIn(manager.id, administrative_affairs_manager_user_ids())
        self.assertIn(manager.id, hr_notification_user_ids())

    def test_unified_report_combines_present_leave_and_remote_employees(self):
        present = self._user("present@example.test", "موظف حاضر")
        on_leave = self._user("leave@example.test", "موظف مجاز")
        remote = self._user("remote@example.test", "موظف مناوب")
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            day_count_basis="CALENDAR_DAYS",
        )
        db.session.add(annual)
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(
                user_id=present.id,
                event_dt=datetime(2026, 9, 14, 8, 1),
                event_type="I",
            ),
            HRLeaveRequest(
                user_id=on_leave.id,
                leave_type_id=annual.id,
                start_date="2026-09-14",
                end_date="2026-09-14",
                days=1,
                entered_by="SELF",
                status="APPROVED",
            ),
        ))
        self._final_schedule_day(remote, "2026-09-14", "REMOTE")
        db.session.commit()

        rows = _administrative_affairs_daily_rows(
            date(2026, 9, 14),
            date(2026, 9, 14),
        )
        categories = {row["user_id"]: row["category"] for row in rows}

        self.assertEqual(categories[present.id], "PRESENT")
        self.assertEqual(categories[on_leave.id], "LEAVE")
        self.assertEqual(categories[remote.id], "REMOTE")

    def test_internal_mission_is_reported_separately_without_office_absence(self):
        employee = self._user("internal-mission@example.test", "موظف مهمة داخلية")
        schedule = WorkSchedule(
            name="الدوام الاعتيادي",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add(schedule)
        db.session.flush()
        self._final_schedule_day(
            employee,
            "2026-09-14",
            "INTERNAL_MISSION",
            schedule=schedule,
        )
        db.session.commit()

        processed = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 17, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
        )
        report_row = _administrative_affairs_daily_rows(
            date(2026, 9, 14),
            date(2026, 9, 14),
            user_ids=[employee.id],
        )[0]

        self.assertEqual(processed["created"], 0)
        self.assertEqual(report_row["category"], "INTERNAL_MISSION")
        self.assertEqual(report_row["category_label"], "مهمة عمل داخلية")
        self.assertEqual(
            _effective_schedule_for_user(employee.id, "2026-09-14").kind,
            "REMOTE",
        )

    def test_official_mission_remains_allowed_on_internal_mission_day(self):
        employee = self._user("internal-official@example.test", "موظف مهمة رسمية")
        schedule = WorkSchedule(
            name="الدوام الاعتيادي",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
        )
        mission_status = HRStatusDef(
            entity="MISSION",
            code="APPROVED",
            name_ar="معتمدة",
        )
        db.session.add_all((schedule, mission_status))
        db.session.flush()
        self._final_schedule_day(
            employee,
            "2026-09-14",
            "INTERNAL_MISSION",
            schedule=schedule,
        )
        db.session.add(HROfficialMission(
            user_id=employee.id,
            title="مهمة خارجية معتمدة",
            start_day="2026-09-14",
            end_day="2026-09-14",
            status_def_id=mission_status.id,
        ))
        db.session.commit()

        report_row = _administrative_affairs_daily_rows(
            date(2026, 9, 14),
            date(2026, 9, 14),
            user_ids=[employee.id],
        )[0]

        self.assertEqual(report_row["category"], "OFFICIAL_DUTY")
        self.assertEqual(report_row["category_label"], "مهمة رسمية")

    def test_daily_summary_passes_present_leave_remote_and_absent_statuses_to_template(self):
        viewer = self._user(
            "viewer@example.test",
            "HR viewer",
            "HR",
            employee_file=False,
        )
        present = self._user("present@example.test", "Present")
        on_leave = self._user("leave@example.test", "On leave")
        remote = self._user("remote@example.test", "Remote")
        absent = self._user("absent@example.test", "Absent")
        annual = HRLeaveType(code="ANNUAL", name_ar="إجازة سنوية")
        remote_schedule = WorkSchedule(
            name="عمل عن بُعد",
            kind="REMOTE",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add_all((
            annual,
            remote_schedule,
            UserPermission(
                user_id=viewer.id,
                key="HR_ATTENDANCE_READ",
                is_allowed=True,
            ),
            AttendanceEvent(
                user_id=present.id,
                event_dt=datetime(2026, 9, 14, 8, 5),
                event_type="I",
            ),
        ))
        db.session.flush()
        db.session.add(HRLeaveRequest(
            user_id=on_leave.id,
            leave_type_id=annual.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            status="APPROVED",
        ))
        self._final_schedule_day(
            remote,
            "2026-09-14",
            "REMOTE",
            manager=viewer,
            schedule=remote_schedule,
        )
        db.session.commit()

        with self.app.test_request_context(
            "/portal/hr/attendance/daily?day_from=2026-09-14&day_to=2026-09-14",
        ):
            login_user(viewer)
            with patch("portal.routes.render_template", return_value="rendered") as render:
                response = hr_attendance_daily()
            logout_user()

        rendered_rows = render.call_args.kwargs["rows"]
        categories = {row["user_id"]: row["category"] for row in rendered_rows}
        self.assertEqual(response, "rendered")
        self.assertEqual(categories[present.id], "PRESENT")
        self.assertEqual(categories[on_leave.id], "LEAVE")
        self.assertEqual(categories[remote.id], "REMOTE")
        self.assertEqual(categories[absent.id], "ABSENT")
        self.assertEqual(render.call_args.kwargs["status_counts"]["ABSENT"], 1)

        with self.app.test_request_context(
            "/portal/hr/attendance/daily?day_from=2026-09-14&day_to=2026-09-14&category=ABSENT",
        ):
            login_user(viewer)
            with patch("portal.routes.render_template", return_value="filtered") as render:
                response = hr_attendance_daily()
            logout_user()

        self.assertEqual(response, "filtered")
        self.assertEqual(render.call_args.kwargs["selected_category"], "ABSENT")
        self.assertEqual(render.call_args.kwargs["selected_category_label"], "غائب")
        self.assertEqual(
            [row["user_id"] for row in render.call_args.kwargs["rows"]],
            [absent.id],
        )

    def test_remote_schedule_template_is_not_classified_as_missing_punch(self):
        employee = self._user("remote-template@example.test", "موظف قالب عن بعد")
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        remote_schedule = WorkSchedule(
            name="قالب العمل عن بعد",
            kind="REMOTE",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add_all((annual, remote_schedule))
        db.session.flush()
        # Legacy/previously saved rows may still say WORK while pointing to a
        # remote template. The template must keep the day out of office-missing.
        self._final_schedule_day(
            employee,
            "2026-09-14",
            "WORK",
            schedule=remote_schedule,
        )
        db.session.commit()

        processed = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 17, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
        )
        report_row = _administrative_affairs_daily_rows(
            date(2026, 9, 14),
            date(2026, 9, 14),
            user_ids=[employee.id],
        )[0]

        self.assertEqual(processed["created"], 0)
        self.assertEqual(report_row["category"], "REMOTE")
        self.assertNotEqual(report_row["category"], "MISSING_PUNCH")
        self.assertEqual(
            HRLeaveRequest.query.filter_by(
                user_id=employee.id,
                source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            ).count(),
            0,
        )

    def test_remote_work_policy_is_respected_without_a_schedule_day(self):
        employee = self._user("remote-policy@example.test", "موظف سياسة عن بعد")
        schedule = WorkSchedule(
            name="قالب ساعات العمل",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
        )
        policy = WorkPolicy(
            name="سياسة عن بعد",
            days_policy="FIXED",
            fixed_days_mask=1,
            location_policy="REMOTE",
            is_active=True,
        )
        db.session.add_all((schedule, policy))
        db.session.flush()
        db.session.add(WorkAssignment(
            name="تكليف عن بعد",
            schedule_id=schedule.id,
            policy_id=policy.id,
            target_type="USER",
            target_user_id=employee.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            is_active=True,
        ))
        db.session.commit()

        report_row = _administrative_affairs_daily_rows(
            date(2026, 9, 14),
            date(2026, 9, 14),
            user_ids=[employee.id],
        )[0]

        self.assertEqual(report_row["category"], "REMOTE")
        self.assertNotEqual(report_row["category"], "MISSING_PUNCH")

    def test_office_day_without_punch_creates_one_auto_annual_leave_and_notifications(self):
        employee = self._user("missing@example.test", "موظف بلا بصمة")
        hr_user = self._user("hr@example.test", "الشؤون الإدارية", "HR", employee_file=False)
        secretary = self._user(
            "secretary@example.test",
            "الأمين العام",
            "GENERAL_SECRETARY",
            employee_file=False,
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        schedule = WorkSchedule(
            name="دوام مكتبي",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add_all((annual, schedule))
        db.session.flush()
        self._final_schedule_day(employee, "2026-09-14", "WORK", manager=hr_user, schedule=schedule)
        db.session.commit()

        first = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 17, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
        )
        db.session.commit()
        second = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 18, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
        )
        db.session.commit()

        auto_leave = HRLeaveRequest.query.filter_by(
            user_id=employee.id,
            source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            source_attendance_day="2026-09-14",
        ).one()
        notified_ids = {
            row.user_id
            for row in Notification.query.filter_by(
                event_key=f"att-auto-leave-2026-09-14-{employee.id}"
            ).all()
        }
        self.assertEqual(first["created"], 1)
        self.assertEqual(second["created"], 0)
        self.assertEqual(auto_leave.status, "APPROVED")
        self.assertEqual(auto_leave.leave_type_id, annual.id)
        self.assertEqual(notified_ids, {employee.id, hr_user.id, secretary.id})

        # A delayed clock sync must restore attendance and release only the
        # machine-created annual charge for that day.
        db.session.add(AttendanceEvent(
            user_id=employee.id,
            event_dt=datetime(2026, 9, 14, 8, 3),
            event_type="I",
        ))
        db.session.commit()
        third = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 19, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
        )
        db.session.commit()
        db.session.refresh(auto_leave)

        self.assertEqual(third["reversed"], 1)
        self.assertEqual(auto_leave.status, "CANCELLED")
        self.assertEqual(auto_leave.replacement_reason, "LATE_CLOCK_ATTENDANCE")
        self.assertEqual(_leave_used_days(employee.id, annual.id, 2026), 0.0)

    def test_manual_reconciliation_can_confirm_current_day_before_cutoff(self):
        employee = self._user(
            "current-day-missing@example.test",
            "Current day missing punch",
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual leave",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        schedule = WorkSchedule(
            name="Office schedule",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add_all((annual, schedule))
        db.session.flush()
        self._final_schedule_day(
            employee,
            "2026-09-23",
            "WORK",
            schedule=schedule,
        )
        db.session.commit()

        result = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 23, 14, 0),
            day_from=date(2026, 9, 23),
            day_to=date(2026, 9, 23),
            target_user_id=employee.id,
            force_review=True,
        )
        db.session.commit()

        leave = HRLeaveRequest.query.filter_by(
            user_id=employee.id,
            source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            source_attendance_day="2026-09-23",
        ).one()
        report_row = _administrative_affairs_daily_rows(
            date(2026, 9, 23),
            date(2026, 9, 23),
            user_ids=[employee.id],
        )[0]

        self.assertEqual(result["created"], 1)
        self.assertEqual(leave.status, "APPROVED")
        self.assertEqual(
            _leave_balance_display_values(employee.id, annual, 2026)["remaining"],
            29.0,
        )
        self.assertEqual(report_row["category"], "LEAVE")
        self.assertEqual(report_row["leave_request_id"], leave.id)

    def test_reconciliation_can_create_selected_sick_leave_visible_on_absence_board(self):
        employee = self._user("matched-sick@example.test", "موظف مطابقة مرضية")
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        sick = HRLeaveType(
            code="SICK",
            name_ar="إجازة مرضية",
            requires_documents=True,
            deduct_from_balance=False,
        )
        schedule = WorkSchedule(
            name="دوام المطابقة المرضية",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add_all((annual, sick, schedule))
        db.session.flush()
        self._final_schedule_day(employee, "2026-09-14", "WORK", schedule=schedule)
        db.session.commit()

        result = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 17, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
            target_user_id=employee.id,
            leave_type_id=sick.id,
        )
        db.session.commit()

        matched = HRLeaveRequest.query.filter_by(
            user_id=employee.id,
            source=ATTENDANCE_RECONCILIATION_LEAVE_SOURCE,
            source_attendance_day="2026-09-14",
        ).one()
        board_rows = _hr_absence_board_rows(
            KIND_LEAVE,
            "2026-09-14",
            None,
        )

        self.assertEqual(result["created"], 1)
        self.assertEqual(matched.leave_type_id, sick.id)
        self.assertEqual(matched.status, "APPROVED")
        self.assertIn(matched.id, {row.id for row in board_rows})

        switched = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 18, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
            target_user_id=employee.id,
            leave_type_id=annual.id,
        )
        db.session.commit()
        db.session.refresh(matched)
        annual_match = HRLeaveRequest.query.filter_by(
            user_id=employee.id,
            source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            source_attendance_day="2026-09-14",
            status="APPROVED",
        ).one()

        self.assertEqual(switched["created"], 1)
        self.assertEqual(matched.status, "CANCELLED")
        self.assertEqual(annual_match.leave_type_id, annual.id)

    def test_manual_sick_reconciliation_waits_for_report_before_deducting_balance(self):
        employee = self._user("pending-sick@example.test", "موظف مرضي بانتظار التقرير")
        sick = HRLeaveType(
            code="SICK",
            name_ar="إجازة مرضية",
            default_balance_days=10,
            requires_documents=False,
            deduct_from_balance=False,
        )
        schedule = WorkSchedule(
            name="دوام طلب مرضي",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add_all((sick, schedule))
        db.session.flush()
        self._final_schedule_day(employee, "2026-09-14", "WORK", schedule=schedule)
        db.session.commit()

        result = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 17, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
            target_user_id=employee.id,
            leave_type_id=sick.id,
            actor_id=employee.id,
            force_review=True,
        )
        db.session.commit()

        request_row = HRLeaveRequest.query.filter_by(
            user_id=employee.id,
            source=ATTENDANCE_RECONCILIATION_LEAVE_SOURCE,
            source_attendance_day="2026-09-14",
        ).one()
        report_row = _administrative_affairs_daily_rows(
            date(2026, 9, 14),
            date(2026, 9, 14),
            user_ids=[employee.id],
        )[0]

        self.assertEqual(result["medical_report_requested"], 1)
        self.assertEqual(request_row.status, "SUBMITTED")
        self.assertTrue(sick.requires_documents)
        self.assertTrue(sick.deduct_from_balance)
        self.assertEqual(_leave_used_days(employee.id, sick.id, 2026), 0.0)
        self.assertEqual(report_row["category"], "LEAVE_PENDING")

        # The balance allocator sees the request only after final approval.
        request_row.status = "APPROVED"
        db.session.commit()
        self.assertEqual(_leave_used_days(employee.id, sick.id, 2026), 1.0)

    def test_hr_cancelling_automatic_leave_releases_its_full_balance_charge(self):
        administrator = self._user(
            "automatic-cancel-admin@example.test",
            "Automatic cancel administrator",
            "ADMIN",
            employee_file=False,
        )
        employee = self._user(
            "automatic-cancel-employee@example.test",
            "Automatic cancel employee",
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual leave",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        db.session.add(annual)
        db.session.flush()
        automatic = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=annual.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            entered_by="SYSTEM",
            source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            source_attendance_day="2026-09-14",
            status="APPROVED",
        )
        db.session.add(automatic)
        db.session.commit()

        self.assertEqual(_leave_used_days(employee.id, annual.id, 2026), 1.0)

        with self.app.test_request_context(
            f"/portal/hr/approvals/leaves/{automatic.id}/cancel",
            method="POST",
            data={"cancel_note": "Attendance was verified."},
        ):
            login_user(administrator)
            response = hr_leave_cancel_by_hr(automatic.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.expire_all()
        cancelled = db.session.get(HRLeaveRequest, automatic.id)
        self.assertEqual(cancelled.status, "CANCELLED")
        self.assertEqual(
            cancelled.replacement_reason,
            "ADMINISTRATIVE_AFFAIRS_MANUAL_ROLLBACK",
        )
        self.assertIsNotNone(cancelled.replaced_at)
        self.assertEqual(cancelled.cancel_note, "Attendance was verified.")
        self.assertEqual(_leave_used_days(employee.id, annual.id, 2026), 0.0)

    def test_legacy_cancelled_automatic_leave_no_longer_consumes_balance(self):
        employee = self._user(
            "legacy-automatic-cancel@example.test",
            "Legacy automatic cancel employee",
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual leave",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        db.session.add(annual)
        db.session.flush()
        db.session.add(HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=annual.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            entered_by="SYSTEM",
            source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            source_attendance_day="2026-09-14",
            status="CANCELLED",
            cancelled_from_status="APPROVED",
            # This mimics the former generic cancellation path, which used
            # the cancellation day and therefore retained a past charge.
            cancel_effective_date="2026-09-22",
        ))
        db.session.commit()

        self.assertEqual(_leave_used_days(employee.id, annual.id, 2026), 0.0)

    def test_bulk_rollback_releases_only_selected_automatic_leave_charges(self):
        first_employee = self._user("rollback-first@example.test", "First employee")
        second_employee = self._user("rollback-second@example.test", "Second employee")
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        db.session.add(annual)
        db.session.flush()
        first_auto = HRLeaveRequest(
            user_id=first_employee.id,
            leave_type_id=annual.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            entered_by="SYSTEM",
            source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            source_attendance_day="2026-09-14",
            status="APPROVED",
        )
        second_auto = HRLeaveRequest(
            user_id=second_employee.id,
            leave_type_id=annual.id,
            start_date="2026-09-15",
            end_date="2026-09-15",
            days=1,
            entered_by="SYSTEM",
            source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            source_attendance_day="2026-09-15",
            status="APPROVED",
        )
        db.session.add_all((first_auto, second_auto))
        db.session.commit()

        self.assertEqual(
            _leave_balance_display_values(first_employee.id, annual, 2026)["remaining"],
            29.0,
        )

        released = _rollback_attendance_auto_annual_leaves(
            start_day=date(2026, 9, 14),
            end_day=date(2026, 9, 14),
        )
        db.session.commit()
        db.session.refresh(first_auto)
        db.session.refresh(second_auto)

        self.assertEqual(released, 1)
        self.assertEqual(first_auto.status, "CANCELLED")
        self.assertEqual(
            first_auto.replacement_reason,
            "ADMINISTRATIVE_AFFAIRS_BULK_ROLLBACK",
        )
        self.assertEqual(second_auto.status, "APPROVED")
        self.assertEqual(_leave_used_days(first_employee.id, annual.id, 2026), 0.0)
        self.assertEqual(_leave_used_days(second_employee.id, annual.id, 2026), 1.0)
        self.assertEqual(
            _leave_balance_display_values(first_employee.id, annual, 2026)["remaining"],
            30.0,
        )

    def test_auto_annual_is_reversed_when_office_schedule_changes_to_remote_or_off(self):
        remote_employee = self._user(
            "reclassified-remote@example.test",
            "Reclassified remote employee",
        )
        off_employee = self._user(
            "reclassified-off@example.test",
            "Reclassified off employee",
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        schedule = WorkSchedule(
            name="Office schedule",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add_all((annual, schedule))
        db.session.flush()
        remote_day = self._final_schedule_day(
            remote_employee,
            "2026-09-14",
            "WORK",
            schedule=schedule,
        )
        off_day = self._final_schedule_day(
            off_employee,
            "2026-09-14",
            "WORK",
            schedule=schedule,
        )
        db.session.commit()

        initial = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 17, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
        )
        db.session.commit()
        self.assertEqual(initial["created"], 2)

        remote_day.day_type = "REMOTE"
        remote_day.start_time = None
        remote_day.end_time = None
        off_day.day_type = "OFF"
        off_day.start_time = None
        off_day.end_time = None
        db.session.commit()

        reconciled = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 18, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
        )
        db.session.commit()
        auto_rows = (
            HRLeaveRequest.query
            .filter(HRLeaveRequest.source == ATTENDANCE_AUTO_LEAVE_SOURCE)
            .order_by(HRLeaveRequest.user_id.asc())
            .all()
        )
        categories = {
            row["user_id"]: row["category"]
            for row in _administrative_affairs_daily_rows(
                date(2026, 9, 14),
                date(2026, 9, 14),
                user_ids=[remote_employee.id, off_employee.id],
            )
        }

        self.assertEqual(reconciled["reversed"], 2)
        self.assertEqual(len(auto_rows), 2)
        self.assertTrue(all(row.status == "CANCELLED" for row in auto_rows))
        self.assertTrue(all(row.replaced_at is not None for row in auto_rows))
        self.assertEqual(categories[remote_employee.id], "REMOTE")
        self.assertEqual(categories[off_employee.id], "OFF")

    def test_official_holiday_takes_priority_over_work_schedule_in_report(self):
        employee = self._user(
            "holiday-work-schedule@example.test",
            "Scheduled employee on holiday",
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        schedule = WorkSchedule(
            name="Office schedule",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add_all((
            annual,
            schedule,
            HROfficialOccasion(
                title="Official holiday",
                day="2026-09-14",
                is_day_off=True,
            ),
        ))
        db.session.flush()
        self._final_schedule_day(
            employee,
            "2026-09-14",
            "WORK",
            schedule=schedule,
        )
        db.session.commit()

        processed = _process_unrecorded_office_attendance(
            reference_dt=datetime(2026, 9, 14, 17, 0),
            day_from=date(2026, 9, 14),
            day_to=date(2026, 9, 14),
        )
        db.session.commit()
        report_row = _administrative_affairs_daily_rows(
            date(2026, 9, 14),
            date(2026, 9, 14),
            user_ids=[employee.id],
        )[0]

        self.assertEqual(processed["created"], 0)
        self.assertEqual(
            HRLeaveRequest.query.filter_by(
                user_id=employee.id,
                source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            ).count(),
            0,
        )
        self.assertEqual(report_row["category"], "OFF")
        self.assertNotEqual(report_row["category"], "MISSING_PUNCH")

    def test_final_sick_approval_releases_the_auto_annual_charge(self):
        employee = self._user("sick@example.test", "موظف مريض")
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        sick_type = HRLeaveType(
            code="SICK",
            name_ar="إجازة مرضية",
            requires_documents=True,
            deduct_from_balance=False,
            day_count_basis="CALENDAR_DAYS",
        )
        db.session.add_all((annual, sick_type))
        db.session.flush()
        automatic = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=annual.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            entered_by="SYSTEM",
            source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            source_attendance_day="2026-09-14",
            status="APPROVED",
        )
        sick_request = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=sick_type.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            entered_by="SELF",
            status="APPROVED",
        )
        db.session.add_all((automatic, sick_request))
        db.session.flush()
        db.session.add(HRLeaveAttachment(
            request_id=sick_request.id,
            doc_type="REPORT",
            original_name="medical-report.pdf",
            stored_name="medical-report.pdf",
            uploaded_by_id=employee.id,
        ))
        db.session.commit()

        converted = _convert_auto_annual_leave_after_sick_approval(sick_request)
        db.session.commit()
        db.session.refresh(automatic)

        self.assertEqual(converted, 1)
        self.assertEqual(automatic.status, "CANCELLED")
        self.assertEqual(automatic.replaced_by_leave_request_id, sick_request.id)
        self.assertEqual(automatic.replacement_reason, "APPROVED_SICK_LEAVE")
        self.assertEqual(_leave_used_days(employee.id, annual.id, 2026), 0.0)

    def test_approved_sick_leave_without_supporting_document_does_not_release_auto_annual(self):
        employee = self._user("sick-no-document@example.test", "Sick without document")
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual",
            default_balance_days=30,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        sick_type = HRLeaveType(
            code="SICK",
            name_ar="Sick",
            requires_documents=True,
            deduct_from_balance=False,
            day_count_basis="CALENDAR_DAYS",
        )
        db.session.add_all((annual, sick_type))
        db.session.flush()
        automatic = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=annual.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            entered_by="SYSTEM",
            source=ATTENDANCE_AUTO_LEAVE_SOURCE,
            source_attendance_day="2026-09-14",
            status="APPROVED",
        )
        sick_request = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=sick_type.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            entered_by="SELF",
            status="APPROVED",
        )
        db.session.add_all((automatic, sick_request))
        db.session.commit()

        converted = _convert_auto_annual_leave_after_sick_approval(sick_request)
        db.session.commit()
        db.session.refresh(automatic)

        self.assertEqual(converted, 0)
        self.assertEqual(automatic.status, "APPROVED")
        self.assertIsNone(automatic.replaced_by_leave_request_id)
        self.assertIsNone(automatic.replaced_at)

    def test_sick_leave_cannot_advance_approval_without_supporting_document(self):
        manager = self._user(
            "sick-document-manager@example.test",
            "Direct manager",
            "MANAGER",
            employee_file=False,
        )
        employee = self._user(
            "sick-document-employee@example.test",
            "Sick employee",
            direct_manager_user_id=manager.id,
        )
        self._user(
            "sick-document-hr@example.test",
            "Administrative affairs",
            "HR_MANAGER",
            employee_file=False,
        )
        self._user(
            "sick-document-secretary@example.test",
            "Secretary General",
            "GENERAL_SECRETARY",
            employee_file=False,
        )
        db.session.add(UserPermission(
            user_id=manager.id,
            key="PORTAL_READ",
            is_allowed=True,
        ))
        sick_type = HRLeaveType(
            code="SICK",
            name_ar="Sick",
            requires_documents=True,
            deduct_from_balance=False,
        )
        db.session.add(sick_type)
        db.session.flush()
        sick_request = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=sick_type.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            entered_by="SELF",
            status="SUBMITTED",
            submitted_at=datetime.utcnow(),
        )
        db.session.add(sick_request)
        db.session.flush()
        steps = start_request_flow(KIND_LEAVE, sick_request)
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/approvals/leaves/{sick_request.id}",
            method="POST",
            data={
                "action": "APPROVE",
                "covering_employee_name": "Covering employee",
                "decision_note": "Reviewed",
            },
        ):
            login_user(manager)
            response = hr_approval_leave(sick_request.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.refresh(sick_request)
        db.session.refresh(steps[0])
        self.assertEqual(sick_request.status, "SUBMITTED")
        self.assertEqual(steps[0].status, "PENDING")
        self.assertIsNone(steps[0].decided_at)

    def test_sick_leave_flow_includes_manager_hr_and_secretary_general(self):
        manager = self._user("manager@example.test", "المدير المباشر", "MANAGER", employee_file=False)
        employee = self._user(
            "workflow-sick@example.test",
            "موظف مرضي",
            direct_manager_user_id=manager.id,
        )
        self._user("workflow-hr@example.test", "مدير الشؤون الإدارية", "HR", employee_file=False)
        self._user(
            "workflow-secretary@example.test",
            "الأمين العام",
            "GENERAL_SECRETARY",
            employee_file=False,
        )
        sick_type = HRLeaveType(
            code="SICK",
            name_ar="إجازة مرضية",
            requires_documents=True,
            deduct_from_balance=False,
        )
        db.session.add(sick_type)
        db.session.flush()
        request_row = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=sick_type.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            status="SUBMITTED",
        )
        db.session.add(request_row)
        db.session.flush()

        steps = start_request_flow(KIND_LEAVE, request_row)
        db.session.commit()

        self.assertEqual(
            [step.stage_code for step in steps],
            [STAGE_DIRECT_MANAGER, STAGE_HR, STAGE_SECRETARY_GENERAL],
        )
        self.assertEqual(HRRequestApprovalStep.query.filter_by(request_id=request_row.id).count(), 3)

    def test_employee_edit_from_annual_to_sick_restarts_the_approval_route(self):
        manager = self._user(
            "edit-leave-manager@example.test",
            "Direct manager",
            "MANAGER",
            employee_file=False,
        )
        employee = self._user(
            "edit-leave-employee@example.test",
            "Employee editing leave",
            direct_manager_user_id=manager.id,
        )
        self._user(
            "edit-leave-hr@example.test",
            "Administrative affairs",
            "HR_MANAGER",
            employee_file=False,
        )
        self._user(
            "edit-leave-secretary@example.test",
            "Secretary General",
            "GENERAL_SECRETARY",
            employee_file=False,
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual",
            requires_approval=True,
            is_active=True,
        )
        sick = HRLeaveType(
            code="SICK",
            name_ar="Sick",
            requires_approval=True,
            requires_documents=True,
            is_active=True,
        )
        db.session.add_all((annual, sick))
        db.session.flush()
        db.session.add_all([
            UserPermission(user_id=employee.id, key=key, is_allowed=True)
            for key in ("PORTAL_READ", "HR_READ", "HR_REQUESTS_CREATE")
        ])
        request_row = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=annual.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            status="SUBMITTED",
            submitted_at=datetime.utcnow(),
        )
        db.session.add(request_row)
        db.session.flush()
        original_steps = start_request_flow(KIND_LEAVE, request_row)
        original_step_ids = {step.id for step in original_steps}
        db.session.commit()

        def save_medical_report(files, request_id, *, doc_type):
            self.assertTrue(files)
            db.session.add(HRLeaveAttachment(
                request_id=request_id,
                doc_type=doc_type,
                original_name="medical-report.pdf",
                stored_name="medical-report.pdf",
                uploaded_by_id=employee.id,
            ))
            db.session.flush()
            return 1

        with self.app.test_request_context(
            f"/portal/hr/me/leaves/{request_row.id}/edit",
            method="POST",
            data={
                "leave_type_id": str(sick.id),
                "start_date": "2026-09-14",
                "end_date": "2026-09-14",
                "note": "Reported sick later that day",
                "attachments": (io.BytesIO(b"medical evidence"), "medical-report.pdf"),
            },
            content_type="multipart/form-data",
        ), patch("portal.routes._save_leave_files", side_effect=save_medical_report):
            login_user(employee)
            response = hr_leave_request_edit(request_row.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.expire_all()
        updated = db.session.get(HRLeaveRequest, request_row.id)
        all_steps = (
            HRRequestApprovalStep.query
            .filter_by(request_kind=KIND_LEAVE, request_id=request_row.id)
            .order_by(HRRequestApprovalStep.step_order.asc())
            .all()
        )
        restarted_steps = [step for step in all_steps if step.id not in original_step_ids]

        self.assertEqual(updated.leave_type_id, sick.id)
        self.assertEqual(updated.status, "SUBMITTED")
        self.assertEqual([step.status for step in all_steps if step.id in original_step_ids], ["CANCELLED"])
        self.assertEqual(
            [step.stage_code for step in restarted_steps],
            [STAGE_DIRECT_MANAGER, STAGE_HR, STAGE_SECRETARY_GENERAL],
        )
        self.assertEqual({step.flow_revision for step in restarted_steps}, {2})
        self.assertEqual(restarted_steps[0].status, "PENDING")
        self.assertTrue(all(step.status == "WAITING" for step in restarted_steps[1:]))
        self.assertEqual(HRLeaveAttachment.query.filter_by(request_id=request_row.id).count(), 1)

    def test_admin_cannot_edit_an_approved_leave_request(self):
        admin = self._user(
            "admin-edit-approved-leave@example.test",
            "Administrative editor",
            "ADMIN",
            employee_file=False,
        )
        employee = self._user(
            "approved-leave-employee@example.test",
            "Employee with approved leave",
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual",
            requires_approval=True,
            is_active=True,
        )
        db.session.add(annual)
        db.session.flush()
        request_row = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=annual.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            note="Original approved request",
            status="APPROVED",
        )
        db.session.add(request_row)
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/leaves/admin/{request_row.id}/edit",
            method="POST",
            data={
                "leave_type_id": str(annual.id),
                "start_date": "2026-09-15",
                "end_date": "2026-09-15",
                "note": "Must not be saved",
            },
        ), patch("portal.routes.start_request_flow") as restart_flow:
            login_user(admin)
            response = hr_leaves_admin_edit(request_row.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.expire_all()
        unchanged = db.session.get(HRLeaveRequest, request_row.id)
        self.assertEqual(unchanged.status, "APPROVED")
        self.assertEqual(unchanged.start_date, "2026-09-14")
        self.assertEqual(unchanged.end_date, "2026-09-14")
        self.assertEqual(unchanged.note, "Original approved request")
        restart_flow.assert_not_called()

    def test_admin_edit_from_annual_to_sick_restarts_the_approval_route(self):
        admin = self._user(
            "admin-edit-submitted-leave@example.test",
            "Administrative editor",
            "ADMIN",
            employee_file=False,
        )
        manager = self._user(
            "admin-edit-leave-manager@example.test",
            "Direct manager",
            "MANAGER",
            employee_file=False,
        )
        employee = self._user(
            "admin-edit-leave-employee@example.test",
            "Employee whose leave is edited",
            direct_manager_user_id=manager.id,
        )
        self._user(
            "admin-edit-leave-hr@example.test",
            "Administrative affairs manager",
            "HR_MANAGER",
            employee_file=False,
        )
        self._user(
            "admin-edit-leave-secretary@example.test",
            "Secretary General",
            "GENERAL_SECRETARY",
            employee_file=False,
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual",
            requires_approval=True,
            is_active=True,
        )
        sick = HRLeaveType(
            code="SICK",
            name_ar="Sick",
            requires_approval=True,
            requires_documents=True,
            is_active=True,
        )
        db.session.add_all((annual, sick))
        db.session.flush()
        request_row = HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=annual.id,
            start_date="2026-09-14",
            end_date="2026-09-14",
            days=1,
            note="Annual leave",
            status="SUBMITTED",
            submitted_at=datetime.utcnow(),
        )
        db.session.add(request_row)
        db.session.flush()
        original_steps = start_request_flow(KIND_LEAVE, request_row)
        original_step_ids = {step.id for step in original_steps}
        db.session.commit()

        def save_medical_report(files, request_id, *, doc_type):
            self.assertTrue(files)
            self.assertEqual(doc_type, "ADMIN_DOC")
            db.session.add(HRLeaveAttachment(
                request_id=request_id,
                doc_type=doc_type,
                original_name="medical-report.pdf",
                stored_name="medical-report.pdf",
                uploaded_by_id=admin.id,
            ))
            db.session.flush()
            return 1

        with self.app.test_request_context(
            f"/portal/hr/leaves/admin/{request_row.id}/edit",
            method="POST",
            data={
                "leave_type_id": str(sick.id),
                "start_date": "2026-09-14",
                "end_date": "2026-09-14",
                "note": "Reported sick later that day",
                "attachments": (io.BytesIO(b"medical evidence"), "medical-report.pdf"),
            },
            content_type="multipart/form-data",
        ), patch("portal.routes._save_leave_files", side_effect=save_medical_report):
            login_user(admin)
            response = hr_leaves_admin_edit(request_row.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.expire_all()
        updated = db.session.get(HRLeaveRequest, request_row.id)
        all_steps = (
            HRRequestApprovalStep.query
            .filter_by(request_kind=KIND_LEAVE, request_id=request_row.id)
            .order_by(HRRequestApprovalStep.step_order.asc())
            .all()
        )
        old_steps = [step for step in all_steps if step.id in original_step_ids]
        restarted_steps = [step for step in all_steps if step.id not in original_step_ids]

        self.assertEqual(updated.leave_type_id, sick.id)
        self.assertEqual(updated.status, "SUBMITTED")
        self.assertTrue(old_steps)
        self.assertTrue(all(step.status == "CANCELLED" for step in old_steps))
        self.assertTrue(all(step.decided_at is not None for step in old_steps))
        self.assertEqual(
            [step.stage_code for step in restarted_steps],
            [STAGE_DIRECT_MANAGER, STAGE_HR, STAGE_SECRETARY_GENERAL],
        )
        self.assertEqual({step.flow_revision for step in restarted_steps}, {2})
        self.assertEqual(restarted_steps[0].status, "PENDING")
        self.assertTrue(all(step.status == "WAITING" for step in restarted_steps[1:]))
        self.assertEqual(HRLeaveAttachment.query.filter_by(request_id=request_row.id).count(), 1)

    def test_casual_leave_requires_confirmed_staff_and_zero_annual_balance(self):
        confirmed_type = HRLookupItem(
            category="APPOINTMENT_TYPE",
            code="PERMANENT",
            name_ar="مثبت",
            name_en="Permanent",
        )
        contract_type = HRLookupItem(
            category="APPOINTMENT_TYPE",
            code="CONTRACT",
            name_ar="عقد",
            name_en="Contract",
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            default_balance_days=2,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        casual = HRLeaveType(
            code="CASUAL",
            name_ar="إجازة عارضة",
            deduct_from_balance=False,
            day_count_basis="CALENDAR_DAYS",
        )
        db.session.add_all((confirmed_type, contract_type, annual, casual))
        db.session.flush()
        confirmed = self._user(
            "confirmed@example.test",
            "موظف مثبت",
            appointment_type_lookup_id=confirmed_type.id,
        )
        contractor = self._user(
            "contractor@example.test",
            "موظف عقد",
            appointment_type_lookup_id=contract_type.id,
        )
        db.session.commit()

        remaining_error = _casual_leave_policy_error(
            confirmed.id,
            casual,
            date(2026, 9, 14),
            date(2026, 9, 14),
        )
        contract_error = _casual_leave_policy_error(
            contractor.id,
            casual,
            date(2026, 9, 14),
            date(2026, 9, 14),
        )
        db.session.add(HRLeaveRequest(
            user_id=confirmed.id,
            leave_type_id=annual.id,
            start_date="2026-01-05",
            end_date="2026-01-06",
            days=2,
            status="APPROVED",
        ))
        db.session.commit()
        exhausted_error = _casual_leave_policy_error(
            confirmed.id,
            casual,
            date(2026, 9, 14),
            date(2026, 9, 14),
        )

        self.assertIn("الرصيد المتبقي", remaining_error)
        self.assertIn("المثبتين فقط", contract_error)
        self.assertIsNone(exhausted_error)

    def test_casual_leave_accepts_tathbeet_classification_after_annual_is_exhausted(self):
        confirmed_type = HRLookupItem(
            category="APPOINTMENT_TYPE",
            code="CLASSIFIED_STAFF",
            name_ar="\u062a\u062b\u0628\u064a\u062a",
            name_en="",
        )
        annual = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual",
            default_balance_days=1,
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
        )
        casual = HRLeaveType(
            code="CASUAL",
            name_ar="Casual",
            deduct_from_balance=False,
            day_count_basis="CALENDAR_DAYS",
        )
        db.session.add_all((confirmed_type, annual, casual))
        db.session.flush()
        employee = self._user(
            "tathbeet@example.test",
            "Tathbeet employee",
            appointment_type_lookup_id=confirmed_type.id,
        )
        db.session.add(HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=annual.id,
            start_date="2026-01-05",
            end_date="2026-01-05",
            days=1,
            status="APPROVED",
        ))
        db.session.commit()

        policy_error = _casual_leave_policy_error(
            employee.id,
            casual,
            date(2026, 9, 14),
            date(2026, 9, 14),
        )

        self.assertIsNone(policy_error)

    def test_generic_attendance_approver_cannot_take_human_resources_stage(self):
        employee = self._user("manual-scope-employee@example.test", "Manual scope employee")
        generic_approver = self._user(
            "manual-generic-approver@example.test",
            "Generic attendance approver",
            "EMPLOYEE",
            employee_file=False,
        )
        affairs_manager = self._user(
            "manual-affairs-manager@example.test",
            "Administrative affairs manager",
            "HR_MANAGER",
            employee_file=False,
        )
        self._user(
            "manual-scope-secretary@example.test",
            "Secretary General",
            "GENERAL_SECRETARY",
            employee_file=False,
        )
        db.session.add(UserPermission(
            user_id=generic_approver.id,
            key="HR_ATTENDANCE_EDIT_APPROVE",
            is_allowed=True,
        ))
        correction = HRAttendanceSpecialCase(
            user_id=employee.id,
            day="2026-09-14",
            day_to="2026-09-14",
            kind="MANUAL_ATTENDANCE",
            start_time="08:05",
            approval_status="PENDING",
            applied=False,
            created_by_id=generic_approver.id,
        )
        db.session.add(correction)
        db.session.commit()

        self.assertFalse(_can_review_manual_attendance(correction, generic_approver))
        self.assertTrue(_can_review_manual_attendance(correction, affairs_manager))

        with self.app.test_request_context(
            f"/portal/hr/attendance/manual/{correction.id}/review",
            method="POST",
            data={"action": "approve", "approval_note": "Generic approval"},
        ):
            login_user(generic_approver)
            with self.assertRaises(Forbidden):
                hr_attendance_manual_review(correction.id)
            logout_user()

        db.session.refresh(correction)
        self.assertEqual(correction.approval_status, "PENDING")
        self.assertFalse(correction.applied)
        self.assertIsNone(correction.approved_at)

    def test_assigned_hr_department_manager_can_take_manual_attendance_stage(self):
        employee = self._user("manual-hr-dept-employee@example.test", "Manual employee")
        manager = self._user(
            "manual-hr-dept-manager@example.test",
            "Human Resources Department manager",
            "dept_head",
            employee_file=False,
        )
        self._user(
            "manual-hr-dept-secretary@example.test",
            "Secretary General",
            "GENERAL_SECRETARY",
            employee_file=False,
        )
        node_type = OrgNodeType(code="DEPARTMENT", name_ar="دائرة")
        db.session.add(node_type)
        db.session.flush()
        node = OrgNode(type_id=node_type.id, name_ar="دائرة الموارد البشرية")
        db.session.add(node)
        db.session.flush()
        db.session.add(OrgNodeManager(node_id=node.id, manager_user_id=manager.id))
        correction = HRAttendanceSpecialCase(
            user_id=employee.id,
            day="2026-09-14",
            day_to="2026-09-14",
            kind="MANUAL_ATTENDANCE",
            start_time="08:05",
            approval_status="PENDING",
            applied=False,
            created_by_id=employee.id,
        )
        db.session.add(correction)
        db.session.commit()

        self.assertIn(manager.id, _attendance_edit_hr_approver_user_ids())
        self.assertTrue(_can_review_manual_attendance(correction, manager))

        with self.app.test_request_context(
            f"/portal/hr/attendance/manual/{correction.id}/review",
            method="POST",
            data={"action": "approve", "approval_note": "HR approval"},
        ):
            login_user(manager)
            self.assertTrue(_hr_can_approve_attendance_edit())
            response = hr_attendance_manual_review(correction.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.refresh(correction)
        self.assertEqual(correction.approved_by_id, manager.id)
        self.assertEqual(correction.approval_status, "PENDING")

    def test_manual_attendance_does_not_skip_secretary_stage_when_unconfigured(self):
        employee = self._user("manual-no-secretary-employee@example.test", "Manual employee")
        affairs_manager = self._user(
            "manual-no-secretary-manager@example.test",
            "Administrative affairs manager",
            "HR_MANAGER",
            employee_file=False,
        )
        correction = HRAttendanceSpecialCase(
            user_id=employee.id,
            day="2026-09-14",
            day_to="2026-09-14",
            kind="MANUAL_ATTENDANCE",
            start_time="08:05",
            approval_status="PENDING",
            applied=False,
            created_by_id=affairs_manager.id,
        )
        db.session.add(correction)
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/attendance/manual/{correction.id}/review",
            method="POST",
            data={"action": "approve", "approval_note": "First-stage approval"},
        ):
            login_user(affairs_manager)
            response = hr_attendance_manual_review(correction.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.refresh(correction)
        self.assertEqual(correction.approval_status, "PENDING")
        self.assertFalse(correction.applied)
        self.assertIsNone(correction.approved_by_id)
        self.assertIsNone(correction.approved_at)
        self.assertIsNone(correction.final_approved_by_id)
        self.assertIsNone(
            AttendanceDailySummary.query.filter_by(
                user_id=employee.id,
                day="2026-09-14",
            ).first()
        )

    def test_start_only_manual_entry_needs_both_approvals_and_is_marked_manual(self):
        employee = self._user("manual-employee@example.test", "موظف يدوي")
        editor = self._user("manual-editor@example.test", "مدخل الدوام", "HR", employee_file=False)
        hr_approver = self._user("manual-hr@example.test", "مدير الشؤون الإدارية", "HR_MANAGER", employee_file=False)
        secretary = self._user(
            "manual-secretary@example.test",
            "الأمين العام",
            "GENERAL_SECRETARY",
            employee_file=False,
        )
        db.session.add_all((
            UserPermission(user_id=editor.id, key="HR_ATTENDANCE_EDIT", is_allowed=True),
            UserPermission(user_id=hr_approver.id, key="HR_ATTENDANCE_EDIT_APPROVE", is_allowed=True),
            UserPermission(user_id=secretary.id, key="HR_ATTENDANCE_EDIT_APPROVE", is_allowed=True),
        ))
        db.session.commit()

        with self.app.test_request_context(
            "/portal/hr/attendance/manual",
            method="POST",
            data={
                "user_id": str(employee.id),
                "day": "2026-09-14",
                "day_to": "2026-09-14",
                "start_time": "08:05",
                "end_time": "",
                "note": "تأكيد حضور هاتفي",
            },
        ):
            login_user(editor)
            response = hr_attendance_manual_edit()
            self.assertEqual(response.status_code, 302)
            logout_user()

        correction = HRAttendanceSpecialCase.query.one()
        with self.app.test_request_context(
            f"/portal/hr/attendance/manual/{correction.id}/review",
            method="POST",
            data={"action": "approve", "approval_note": "اعتماد الشؤون الإدارية"},
        ):
            login_user(hr_approver)
            response = hr_attendance_manual_review(correction.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.refresh(correction)
        self.assertEqual(correction.approval_status, "PENDING")
        self.assertFalse(correction.applied)
        self.assertIsNone(
            AttendanceDailySummary.query.filter_by(user_id=employee.id, day="2026-09-14").first()
        )

        with self.app.test_request_context(
            f"/portal/hr/attendance/manual/{correction.id}/review",
            method="POST",
            data={"action": "approve", "approval_note": "اعتماد نهائي"},
        ):
            login_user(secretary)
            response = hr_attendance_manual_review(correction.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.refresh(correction)
        summary = AttendanceDailySummary.query.filter_by(
            user_id=employee.id,
            day="2026-09-14",
        ).one()
        _attach_manual_attendance_flags([summary])
        manual_events = _manual_attendance_event_rows_for_report(
            date(2026, 9, 14),
            date(2026, 9, 14),
            user_id=employee.id,
        )

        self.assertEqual(correction.approval_status, "APPROVED")
        self.assertTrue(correction.applied)
        self.assertEqual(correction.approved_by_id, hr_approver.id)
        self.assertEqual(correction.final_approved_by_id, secretary.id)
        self.assertEqual(summary.first_in.strftime("%H:%M"), "08:05")
        self.assertIsNone(summary.last_out)
        self.assertEqual(summary.status, "INCOMPLETE")
        self.assertTrue(summary.manual_attendance)
        self.assertEqual(len(manual_events), 1)
        self.assertEqual(manual_events[0].event_type, "I")
        self.assertEqual(manual_events[0].display_event_label, "دخول يدوي")
        self.assertTrue(manual_events[0].is_manual_attendance)

    def test_changed_templates_compile(self):
        for template_name in (
            "portal/hr/reports_administrative_affairs_daily.html",
            "portal/hr/print/reports_administrative_affairs_daily.html",
            "portal/hr/attendance_daily.html",
            "portal/hr/print/attendance_daily.html",
            "portal/hr/attendance_events.html",
            "portal/hr/print/attendance_events.html",
            "portal/hr/attendance_manual_edit.html",
            "portal/hr/attendance_manual_approval_queue.html",
        ):
            with self.subTest(template=template_name):
                self.app.jinja_env.get_template(template_name)

    def test_administrative_report_exposes_import_and_attendance_print_actions(self):
        report = (
            PROJECT_ROOT
            / "templates"
            / "portal"
            / "hr"
            / "reports_administrative_affairs_daily.html"
        ).read_text(encoding="utf-8")
        print_view = (
            PROJECT_ROOT
            / "templates"
            / "portal"
            / "hr"
            / "print"
            / "reports_administrative_affairs_daily.html"
        ).read_text(encoding="utf-8")

        self.assertIn("portal.hr_attendance_import", report)
        self.assertIn("print=1", report)
        self.assertIn("طباعة قسم الدوام", report)
        self.assertIn("كشف الدوام اليومي", print_view)
        for column in ("التاريخ", "الموظف", "الحالة", "الدخول", "الخروج", "الساعات"):
            self.assertIn(column, print_view)

    def test_nonresponse_review(self):
        from portal.routes import hr_report_attendance_nonresponse
        from models import AttendanceFollowup
        from jinja2 import ChoiceLoader, DictLoader
        from werkzeug.exceptions import Conflict

        actor = self._user("review@example.test", "HR", "SUPER_ADMIN", employee_file=False)
        absent = self._user("missing@example.test", "Absent")
        late = self._user("late@example.test", "Late")
        self._user("unknown@example.test", "Unknown")
        day = "2026-09-14"
        self._final_schedule_day(absent, day, "WORK")
        db.session.add(AttendanceDailySummary(user_id=late.id, day=day,
                       first_in=datetime(2026, 9, 14, 9), late_minutes=30))
        db.session.commit()
        path = "/portal/hr/reports/attendance/nonresponse?from_date=" + day

        def call(data=None, suffix=""):
            with self.app.test_request_context(path + suffix, method="POST" if data else "GET", data=data):
                login_user(actor)
                try:
                    with patch("portal.routes.render_template", side_effect=lambda name, **kw: kw):
                        return hr_report_attendance_nonresponse()
                finally:
                    logout_user()

        result = call()
        self.assertEqual([row["user_id"] for row in result["absent"]], [absent.id])
        key = result["absent"][0]["key"]
        form = dict(key=key, version=0, count="1")
        self.assertEqual(call(form).status_code, 302)
        with self.assertRaises(Conflict):
            call(form)
        self.assertEqual(call()["absent"][0]["total"], 1)
        call(dict(key=key, version=1, count="0"))
        self.assertEqual(call()["absent"][0]["total"], 0)
        call(dict(key=result["late"][0]["key"], version=0, reply="phone", note="reviewed", proposal="OTHER"))
        call(dict(key=result["scope"], version=0, note="recommendation"))
        self.assertEqual(AttendanceFollowup.query.count(), 3)
        env = self.app.jinja_env.overlay(loader=ChoiceLoader([
            DictLoader({"portal/hr/base.html": "{% block hr_content %}{% endblock %}"}),
            self.app.jinja_env.loader,
        ]))
        template = env.get_template("portal/hr/reports_attendance_nonresponse.html")
        for suffix in ("", "&print=1"):
            context = call(suffix=suffix)
            with self.app.test_request_context(path):
                html = template.render(**context, csrf_token=lambda: "test", request=type("Request", (), {
                    "endpoint": "portal.hr_report_attendance_nonresponse"}))
                for value in ("phone", "reviewed", "recommendation"):
                    self.assertIn(value, html)
                self.assertEqual("<form" in html, not suffix)

    def test_report_shortcuts_include_absence_matching(self):
        shortcut = next(
            item
            for item in _portal_admin_hr_report_shortcut_definitions()
            if item["title"] == "مطابقة الغياب"
        )

        self.assertEqual(shortcut["endpoint"], "portal.hr_report_administrative_affairs_daily")
        self.assertEqual(shortcut["icon"], "bi-arrow-repeat")
        self.assertIn("HR_ATTENDANCE_CREATE", shortcut["permissions"])

    def test_permissions_fingerprint_route_renders_matched_sources_and_print_view(self):
        viewer = self._user(
            "fingerprint-viewer@example.test",
            "مراجع البصمة",
            "HR",
            employee_file=False,
        )
        employee = self._user(
            "fingerprint-employee@example.test",
            "موظف المطابقة",
            employee_no="E-7",
        )
        permission_type = HRPermissionType(
            code="PRIVATE",
            name_ar="مغادرة شخصية",
            counts_as_work=False,
            is_active=True,
        )
        db.session.add_all((
            permission_type,
            UserPermission(
                user_id=viewer.id,
                key=HR_REPORTS_VIEW,
                is_allowed=True,
            ),
        ))
        db.session.flush()
        db.session.add_all((
            HRPermissionRequest(
                user_id=employee.id,
                permission_type_id=permission_type.id,
                day="2026-09-01",
                from_time="10:00",
                to_time="11:00",
                status="APPROVED",
                note="طلب اختبار",
            ),
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 1, 10, 5),
                event_type="C",
            ),
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 1, 11, 4),
                event_type="D",
            ),
        ))
        db.session.commit()

        with self.app.test_request_context(
            "/portal/hr/reports/attendance/permissions-fingerprint"
            "?from_date=2026-09-01&to_date=2026-09-01&print=1",
        ):
            login_user(viewer)
            with patch("portal.routes.render_template", return_value="rendered") as render:
                response = hr_report_permissions_fingerprint()
            logout_user()

        self.assertEqual(response, "rendered")
        self.assertEqual(
            render.call_args.args[0],
            "portal/hr/print/reports_permissions_fingerprint.html",
        )
        rendered_rows = render.call_args.kwargs["rows"]
        self.assertEqual(len(rendered_rows), 1)
        self.assertEqual(rendered_rows[0]["issue"], "ok")
        self.assertEqual(rendered_rows[0]["masar_range"], "من 10:00 إلى 11:00")
        self.assertEqual(rendered_rows[0]["fingerprint_range"], "من 10:05 إلى 11:04")
        self.assertIn("الخروج: +5 د", rendered_rows[0]["delta_text"])

    def test_report_shortcuts_include_leave_balances_and_deductions_log(self):
        shortcuts = {
            item["title"]: item
            for item in _portal_admin_hr_report_shortcut_definitions()
        }

        balances = shortcuts["تعبئة وتعديل أرصدة الإجازات"]
        self.assertEqual(balances["endpoint"], "portal.hr_leave_balances")

        deductions = shortcuts["سجل الخصومات"]
        self.assertEqual(deductions["endpoint"], "portal.hr_deductions_log")
        self.assertEqual(deductions["icon"], "bi-journal-text")
        self.assertEqual(
            deductions["permissions"],
            ("HR_ATTENDANCE_DEDUCTIONS_MANAGE",),
        )

    def test_report_shortcuts_include_permissions_fingerprint_matching(self):
        shortcuts = {
            item["title"]: item
            for item in _portal_admin_hr_report_shortcut_definitions()
        }

        matching = shortcuts["تقرير المغادرات مع البصمة"]
        self.assertEqual(matching["endpoint"], "portal.hr_report_permissions_fingerprint")
        self.assertEqual(matching["icon"], "bi-fingerprint")
        self.assertIn("HR_REPORTS_VIEW", matching["permissions"])

    def test_permissions_fingerprint_templates_compile(self):
        for template_name in (
            "portal/hr/reports_permissions_fingerprint.html",
            "portal/hr/print/reports_permissions_fingerprint.html",
        ):
            with self.subTest(template=template_name):
                self.app.jinja_env.get_template(template_name)

if __name__ == "__main__":
    unittest.main()
