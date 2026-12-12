import unittest
import inspect
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from flask import Flask, g
from jinja2 import Environment
from sqlalchemy import event

from extensions import db
from models import (
    EmployeeFile,
    EmployeeResponsibleAssignment,
    HRAttendanceScheduleDay,
    HRAttendanceSchedulePlan,
    HRTrainingCourse,
    HRTrainingEnrollment,
    HRTrainingProgram,
    OrgNode,
    OrgNodeAssignment,
    OrgNodeManager,
    OrgNodeType,
    SystemSetting,
    User,
    WorkSchedule,
    WorkScheduleDay,
)
from portal.routes import (
    _attendance_exemption_reason,
    _attendance_schedule_apply_form,
    _attendance_schedule_direct_reports,
    _attendance_schedule_fork_plan,
    _attendance_schedule_has_reports,
    _attendance_schedule_is_final_approver,
    _attendance_schedule_day_kind,
    _attendance_schedule_latest_plan,
    _attendance_schedule_responsible_managers,
    _attendance_schedule_view_days,
    _attendance_schedule_week_rows,
    _effective_schedule_for_user,
    hr_work_schedule,
    hr_work_schedule_update,
)
from services.attendance_schedule import (
    attendance_schedule_cycle_start,
    attendance_schedule_final_approver_user_ids,
    attendance_schedule_needs_reminder,
    attendance_schedule_stakeholder_user_ids,
    send_attendance_schedule_reminders,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class AttendanceScheduleCycleTests(unittest.TestCase):
    def test_each_selected_date_resolves_to_its_own_week(self):
        self.assertEqual(
            attendance_schedule_cycle_start(date(2026, 9, 10)),
            date(2026, 9, 6),
        )
        self.assertEqual(
            attendance_schedule_cycle_start(date(2026, 9, 19)),
            date(2026, 9, 13),
        )
        self.assertEqual(
            attendance_schedule_cycle_start(date(2026, 9, 20)),
            date(2026, 9, 20),
        )

    def test_employee_completion_reminders_are_disabled(self):
        period_start = date(2026, 9, 6)
        self.assertFalse(attendance_schedule_needs_reminder(None, period_start, date(2026, 9, 9)))
        self.assertFalse(attendance_schedule_needs_reminder(None, period_start, date(2026, 9, 10)))
        self.assertFalse(attendance_schedule_needs_reminder(None, period_start, date(2026, 9, 13)))


class AttendanceSchedulePersistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="attendance-schedule-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)
        cls.context = cls.app.app_context()
        cls.context.push()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.context.pop()

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()
        g._attendance_schedule_cache = {}
        self.employee = User(
            email="schedule-employee@example.test",
            name="موظف الجدول",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        self.manager = User(
            email="schedule-manager@example.test",
            name="مدير الجدول",
            password_hash="not-used",
            role="MANAGER",
        )
        self.super_admin = User(
            email="schedule-super-admin@example.test",
            name="السوبر أدمن",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        self.schedule = WorkSchedule(
            name="الدوام الاعتيادي",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            is_active=True,
        )
        db.session.add_all((self.employee, self.manager, self.super_admin, self.schedule))
        db.session.flush()
        db.session.add_all((
            EmployeeFile(
                user_id=self.employee.id,
                direct_manager_user_id=self.manager.id,
            ),
            SystemSetting(key="HR_WEEKLY_HOLIDAYS_MASK", value="48"),
            SystemSetting(key="HR_DEFAULT_SCHEDULE_ID", value=str(self.schedule.id)),
        ))
        db.session.commit()

    def _final_plan(self):
        plan = HRAttendanceSchedulePlan(
            user_id=self.employee.id,
            manager_user_id=self.manager.id,
            period_start="2026-09-06",
            period_end="2026-09-19",
            version_no=1,
            status="FINAL_APPROVED",
        )
        db.session.add(plan)
        db.session.flush()
        db.session.add_all((
            HRAttendanceScheduleDay(
                plan_id=plan.id,
                work_date="2026-09-10",
                day_type="WORK",
                schedule_id=self.schedule.id,
                start_time="09:00",
                end_time="17:00",
            ),
            HRAttendanceScheduleDay(
                plan_id=plan.id,
                work_date="2026-09-11",
                day_type="OFF",
            ),
        ))
        db.session.commit()
        return plan

    def _secondary_manager(self):
        secondary_manager = User(
            email="schedule-secondary-manager@example.test",
            name="مدير الجدول الثاني",
            password_hash="not-used",
            role="MANAGER",
        )
        node_type = OrgNodeType(
            code="ATTENDANCE_BRANCH",
            name_ar="فرع جدول الدوام",
            sort_order=1,
        )
        db.session.add_all((secondary_manager, node_type))
        db.session.flush()
        node = OrgNode(
            type_id=node_type.id,
            name_ar="التكليف الإضافي",
            is_active=True,
        )
        db.session.add(node)
        db.session.flush()
        db.session.add_all((
            OrgNodeAssignment(
                user_id=self.employee.id,
                node_id=node.id,
                is_primary=False,
            ),
            OrgNodeManager(
                node_id=node.id,
                manager_user_id=secondary_manager.id,
            ),
        ))
        db.session.commit()
        return secondary_manager

    def test_final_plan_overrides_default_attendance_schedule(self):
        self._final_plan()

        effective = _effective_schedule_for_user(self.employee.id, "2026-09-10")

        self.assertEqual(effective.start_time, "09:00")
        self.assertEqual(effective.end_time, "17:00")
        self.assertIsNone(_effective_schedule_for_user(self.employee.id, "2026-09-11"))
        self.assertEqual(
            _attendance_exemption_reason(self.employee.id, "2026-09-11"),
            "PLANNED_OFF",
        )

    def test_internal_mission_is_distinct_but_attendance_remote_equivalent(self):
        plan = self._final_plan()
        day = next(row for row in plan.days if row.work_date == "2026-09-10")
        day.day_type = "INTERNAL_MISSION"
        db.session.commit()

        self.assertEqual(_attendance_schedule_day_kind(day), "INTERNAL_MISSION")
        effective = _effective_schedule_for_user(self.employee.id, "2026-09-10")
        self.assertEqual(effective.kind, "REMOTE")

    def test_approved_training_is_an_official_attendance_exemption(self):
        course = HRTrainingCourse(name_ar="دورة إدارية")
        db.session.add(course)
        db.session.flush()
        program = HRTrainingProgram(
            course_id=course.id,
            start_date="2026-09-10",
            end_date="2026-09-12",
        )
        db.session.add(program)
        db.session.flush()
        enrollment = HRTrainingEnrollment(
            program_id=program.id,
            user_id=self.employee.id,
            status="APPROVED",
        )
        db.session.add(enrollment)
        db.session.commit()

        self.assertEqual(
            _attendance_exemption_reason(self.employee.id, "2026-09-10"),
            "OFFICIAL_TRAINING",
        )

    def test_pending_training_does_not_exempt_attendance(self):
        course = HRTrainingCourse(name_ar="دورة غير معتمدة")
        db.session.add(course)
        db.session.flush()
        program = HRTrainingProgram(
            course_id=course.id,
            start_date="2026-09-10",
            end_date="2026-09-12",
        )
        db.session.add(program)
        db.session.flush()
        db.session.add(HRTrainingEnrollment(
            program_id=program.id,
            user_id=self.employee.id,
            status="CANDIDATE",
        ))
        db.session.commit()

        self.assertIsNone(_attendance_exemption_reason(self.employee.id, "2026-09-10"))

    def test_editing_final_plan_creates_a_new_version(self):
        final_plan = self._final_plan()

        draft = _attendance_schedule_fork_plan(
            final_plan,
            self.employee.id,
            "EMPLOYEE",
        )
        db.session.commit()

        self.assertEqual(draft.version_no, 2)
        self.assertEqual(draft.status, "DRAFT")
        self.assertEqual(draft.replaces_plan_id, final_plan.id)
        self.assertEqual(len(draft.days), 2)
        self.assertEqual(
            _attendance_schedule_latest_plan(
                self.employee.id,
                "2026-09-06",
                final_only=True,
            ).id,
            final_plan.id,
        )

    def test_automatic_employee_reminder_job_is_disabled(self):
        secondary_manager = self._secondary_manager()

        first = send_attendance_schedule_reminders(date(2026, 9, 10))
        second = send_attendance_schedule_reminders(date(2026, 9, 10))
        db.session.commit()

        self.assertEqual(first, 0)
        self.assertEqual(second, 0)
        expected_recipient_ids = {
            self.employee.id,
            self.manager.id,
            secondary_manager.id,
            self.super_admin.id,
        }
        self.assertEqual(
            set(attendance_schedule_stakeholder_user_ids(self.employee)),
            expected_recipient_ids,
        )
        self.assertIn(
            self.employee.id,
            {user.id for user in _attendance_schedule_direct_reports(secondary_manager.id)},
        )

    def test_super_admin_is_a_final_approver(self):
        self.assertTrue(_attendance_schedule_is_final_approver(self.super_admin))
        self.assertIn(
            self.super_admin.id,
            attendance_schedule_final_approver_user_ids(),
        )

    def test_secretary_general_is_a_final_approver_and_notification_stakeholder(self):
        secretary = User(
            email="schedule-secretary@example.test",
            name="الأمين العام",
            password_hash="not-used",
            role="GENERAL_SECRETARY",
        )
        db.session.add(secretary)
        db.session.commit()

        self.assertTrue(_attendance_schedule_is_final_approver(secretary))
        self.assertIn(secretary.id, attendance_schedule_final_approver_user_ids())
        self.assertIn(
            secretary.id,
            attendance_schedule_stakeholder_user_ids(self.employee),
        )

    def test_secretary_general_final_approval_is_persisted_and_notifies(self):
        secretary = User(
            email="schedule-final-secretary@example.test",
            name="الأمين العام",
            password_hash="not-used",
            role="GENERAL_SECRETARY",
        )
        db.session.add(secretary)
        db.session.flush()
        plan = HRAttendanceSchedulePlan(
            user_id=self.employee.id,
            manager_user_id=self.manager.id,
            period_start="2026-09-06",
            period_end="2026-09-19",
            version_no=1,
            status="MANAGER_APPROVED",
        )
        db.session.add(plan)
        db.session.flush()
        db.session.add_all(
            HRAttendanceScheduleDay(
                plan_id=plan.id,
                work_date=(date(2026, 9, 6) + timedelta(days=offset)).isoformat(),
                day_type="WORK",
                schedule_id=self.schedule.id,
                start_time="08:00",
                end_time="15:00",
            )
            for offset in range(14)
        )
        db.session.commit()

        undecorated_update = inspect.unwrap(hr_work_schedule_update)
        with self.app.test_request_context(
            "/portal/hr/attendance/work-schedule/update",
            method="POST",
            data={
                "target_user_id": str(self.employee.id),
                "period_start": "2026-09-06",
                "plan_id": str(plan.id),
                "action": "final_approve",
            },
        ):
            with patch("portal.routes.current_user", secretary), patch(
                "portal.routes.url_for",
                return_value="/portal/hr/attendance/work-schedule",
            ), patch("portal.routes.notify_attendance_schedule_stakeholders") as notify, patch(
                "portal.routes._portal_audit"
            ):
                response = undecorated_update()

        self.assertEqual(response.status_code, 302)
        db.session.refresh(plan)
        self.assertEqual(plan.status, "FINAL_APPROVED")
        self.assertEqual(plan.final_approved_by_id, secretary.id)
        notify.assert_called_once()
        self.assertIn("تم اعتماد جدول دوام", notify.call_args.args[1])
        self.assertNotIn("السوبر أدمن", notify.call_args.args[1])

    def test_secretary_general_can_final_approve_submitted_plan(self):
        secretary = User(
            email="schedule-submitted-secretary@example.test",
            name="الأمين العام",
            password_hash="not-used",
            role="GENERAL_SECRETARY",
        )
        db.session.add(secretary)
        db.session.flush()
        plan = HRAttendanceSchedulePlan(
            user_id=self.employee.id,
            manager_user_id=self.manager.id,
            period_start="2026-09-06",
            period_end="2026-09-19",
            version_no=1,
            status="SUBMITTED",
        )
        db.session.add(plan)
        db.session.flush()
        db.session.add_all(
            HRAttendanceScheduleDay(
                plan_id=plan.id,
                work_date=(date(2026, 9, 6) + timedelta(days=offset)).isoformat(),
                day_type="WORK",
                schedule_id=self.schedule.id,
                start_time="08:00",
                end_time="15:00",
            )
            for offset in range(14)
        )
        db.session.commit()

        undecorated_update = inspect.unwrap(hr_work_schedule_update)
        with self.app.test_request_context(
            "/portal/hr/attendance/work-schedule/update",
            method="POST",
            data={
                "target_user_id": str(self.employee.id),
                "period_start": "2026-09-06",
                "plan_id": str(plan.id),
                "action": "final_approve",
            },
        ):
            with patch("portal.routes.current_user", secretary), patch(
                "portal.routes.url_for",
                return_value="/portal/hr/attendance/work-schedule",
            ), patch("portal.routes.notify_attendance_schedule_stakeholders") as notify, patch(
                "portal.routes._portal_audit"
            ):
                response = undecorated_update()

        self.assertEqual(response.status_code, 302)
        db.session.refresh(plan)
        self.assertEqual(plan.status, "FINAL_APPROVED")
        self.assertEqual(plan.final_approved_by_id, secretary.id)
        self.assertIsNone(plan.manager_approved_by_id)
        notify.assert_called_once()
        self.assertIn("تم اعتماد جدول دوام", notify.call_args.args[1])
        self.assertNotIn("السوبر أدمن", notify.call_args.args[1])

    def test_shift_times_are_visible_in_the_all_employees_report(self):
        shift = WorkSchedule(
            name="مناوبة المساء",
            kind="SHIFT",
            is_active=True,
        )
        db.session.add(shift)
        db.session.flush()
        db.session.add(WorkScheduleDay(
            schedule_id=shift.id,
            weekday=date(2026, 9, 6).weekday(),
            start_time="16:00",
            end_time="23:00",
        ))
        plan = HRAttendanceSchedulePlan(
            user_id=self.employee.id,
            manager_user_id=self.manager.id,
            period_start="2026-09-06",
            period_end="2026-09-19",
            version_no=1,
            status="SUBMITTED",
        )
        db.session.add(plan)
        db.session.flush()
        db.session.add(HRAttendanceScheduleDay(
            plan_id=plan.id,
            work_date="2026-09-06",
            day_type="WORK",
            schedule_id=shift.id,
            start_time=None,
            end_time=None,
        ))
        db.session.commit()

        days = _attendance_schedule_view_days(
            self.employee.id,
            date(2026, 9, 6),
            plan,
            work_days=[date(2026, 9, 6)],
        )

        self.assertEqual(days[0]["schedule_name"], "مناوبة المساء")
        self.assertEqual(days[0]["start_time"], "16:00")
        self.assertEqual(days[0]["end_time"], "23:00")

    def test_shift_template_times_are_saved_when_form_times_are_empty(self):
        shift = WorkSchedule(
            name="مناوبة المساء",
            kind="SHIFT",
            is_active=True,
        )
        db.session.add(shift)
        db.session.flush()
        db.session.add(WorkScheduleDay(
            schedule_id=shift.id,
            weekday=date(2026, 9, 6).weekday(),
            start_time="16:00",
            end_time="23:00",
        ))
        plan = HRAttendanceSchedulePlan(
            user_id=self.employee.id,
            manager_user_id=self.manager.id,
            period_start="2026-09-06",
            period_end="2026-09-19",
            version_no=1,
            status="SUBMITTED",
        )
        db.session.add(plan)
        db.session.flush()
        day = HRAttendanceScheduleDay(
            plan_id=plan.id,
            work_date="2026-09-06",
            day_type="WORK",
        )
        db.session.add(day)
        db.session.commit()

        with self.app.test_request_context(
            "/portal/hr/attendance/work-schedule/update",
            method="POST",
            data={
                "day_type_2026_09_06": "WORK",
                "schedule_id_2026_09_06": str(shift.id),
                "start_time_2026_09_06": "",
                "end_time_2026_09_06": "",
                "note_2026_09_06": "",
            },
        ):
            changed = _attendance_schedule_apply_form(
                plan,
                date(2026, 9, 6),
                self.manager.id,
                "MANAGER",
            )

        self.assertTrue(changed)
        self.assertEqual(day.schedule_id, shift.id)
        self.assertEqual(day.start_time, "16:00")
        self.assertEqual(day.end_time, "23:00")

    def test_week_rows_show_every_day_for_each_employee(self):
        final_plan = self._final_plan()

        week_dates, rows = _attendance_schedule_week_rows(
            [self.employee],
            date(2026, 9, 6),
            1,
            {self.employee.id: final_plan},
        )

        self.assertEqual(len(week_dates), 7)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]["days"]), 7)
        days = {row["date_text"]: row for row in rows[0]["days"]}
        self.assertEqual(days["2026-09-10"]["start_time"], "09:00")
        self.assertEqual(days["2026-09-11"]["day_type"], "OFF")

    def test_manager_resolution_is_reused_within_one_page_request(self):
        with self.app.test_request_context("/portal/hr/attendance/work-schedule"):
            with patch(
                "portal.routes.resolve_responsible_managers",
                return_value=[self.manager],
            ) as resolver:
                first = _attendance_schedule_responsible_managers(self.employee.id)
                second = _attendance_schedule_responsible_managers(self.employee.id)

        self.assertEqual([user.id for user in first], [self.manager.id])
        self.assertEqual([user.id for user in second], [self.manager.id])
        resolver.assert_called_once_with(self.employee.id)

    def test_direct_reports_use_bounded_bulk_queries_and_request_cache(self):
        extra_users = [
            User(
                email=f"schedule-report-{index}@example.test",
                name=f"Schedule report {index}",
                password_hash="not-used",
                role="EMPLOYEE",
            )
            for index in range(25)
        ]
        db.session.add_all(extra_users)
        db.session.flush()
        db.session.add_all(
            EmployeeFile(
                user_id=user.id,
                direct_manager_user_id=self.manager.id,
            )
            for user in extra_users
        )
        db.session.commit()
        manager_id = int(self.manager.id)
        expected_ids = {int(self.employee.id), *(int(user.id) for user in extra_users)}
        statements = []

        def record_statement(*_args):
            statements.append(1)

        event.listen(db.engine, "before_cursor_execute", record_statement)
        try:
            with self.app.test_request_context("/portal/hr/attendance/work-schedule"):
                first = _attendance_schedule_direct_reports(manager_id)
                first_query_count = len(statements)
                second = _attendance_schedule_direct_reports(manager_id)
                second_query_count = len(statements)
        finally:
            event.remove(db.engine, "before_cursor_execute", record_statement)

        self.assertEqual({int(user.id) for user in first}, expected_ids)
        self.assertEqual({int(user.id) for user in second}, expected_ids)
        self.assertLessEqual(first_query_count, 24)
        self.assertEqual(second_query_count, first_query_count)

    def test_has_reports_is_reused_within_one_page_request(self):
        manager_id = int(self.manager.id)
        statements = []

        def record_statement(*_args):
            statements.append(1)

        event.listen(db.engine, "before_cursor_execute", record_statement)
        try:
            with self.app.test_request_context("/portal/hr/attendance/work-schedule"):
                self.assertTrue(_attendance_schedule_has_reports(manager_id))
                first_query_count = len(statements)
                self.assertTrue(_attendance_schedule_has_reports(manager_id))
                second_query_count = len(statements)
        finally:
            event.remove(db.engine, "before_cursor_execute", record_statement)

        self.assertGreater(first_query_count, 0)
        self.assertEqual(second_query_count, first_query_count)

    def test_opening_personal_schedule_defers_team_and_organization_rosters(self):
        undecorated_view = inspect.unwrap(hr_work_schedule)
        with self.app.test_request_context("/portal/hr/attendance/work-schedule"):
            with patch("portal.routes.current_user", self.employee), patch(
                "portal.routes._attendance_schedule_direct_reports",
            ) as load_reports, patch(
                "portal.routes._attendance_schedule_employee_users",
            ) as load_all_users, patch(
                "portal.routes.render_template",
                return_value="rendered",
            ):
                result = undecorated_view()

        self.assertEqual(result, "rendered")
        load_reports.assert_not_called()
        load_all_users.assert_not_called()

    def test_schedule_view_passes_all_direct_managers_to_the_template(self):
        secondary_manager = self._secondary_manager()
        db.session.add_all((
            EmployeeResponsibleAssignment(
                employee_user_id=self.employee.id,
                responsible_user_id=self.manager.id,
                reason="Primary schedule manager",
                created_by_id=self.super_admin.id,
            ),
            EmployeeResponsibleAssignment(
                employee_user_id=self.employee.id,
                responsible_user_id=secondary_manager.id,
                reason="Secondary schedule manager",
                created_by_id=self.super_admin.id,
            ),
        ))
        db.session.commit()
        undecorated_view = inspect.unwrap(hr_work_schedule)
        with self.app.test_request_context("/portal/hr/attendance/work-schedule"):
            g._attendance_schedule_cache = {}
            with patch("portal.routes.current_user", self.employee), patch(
                "portal.routes.render_template",
                return_value="rendered",
            ) as render:
                result = undecorated_view()

        self.assertEqual(result, "rendered")
        managers = render.call_args.kwargs["selected_managers"]
        self.assertEqual(
            {manager.id for manager in managers},
            {self.manager.id, secondary_manager.id},
        )

    def test_super_admin_uses_the_direct_schedule_editor(self):
        undecorated_view = inspect.unwrap(hr_work_schedule)
        with self.app.test_request_context(
            f"/portal/hr/attendance/work-schedule?employee_id={self.employee.id}",
        ):
            g._attendance_schedule_cache = {}
            with patch("portal.routes.current_user", self.super_admin), patch(
                "portal.routes.render_template",
                return_value="rendered",
            ) as render:
                result = undecorated_view()

        self.assertEqual(result, "rendered")
        context = render.call_args.kwargs
        self.assertEqual(context["editor_mode"], "SUPER_ADMIN")
        self.assertTrue(context["is_super_admin"])
        self.assertTrue(context["can_edit_days"])


class AttendanceScheduleTemplateTests(unittest.TestCase):
    def test_template_and_navigation_expose_the_full_workflow(self):
        template_path = PROJECT_ROOT / "templates" / "portal" / "hr" / "work_schedule.html"
        template = template_path.read_text(encoding="utf-8")
        navigation = (
            PROJECT_ROOT / "templates" / "portal" / "hr" / "_module_nav.html"
        ).read_text(encoding="utf-8")
        attendance_events = (
            PROJECT_ROOT / "templates" / "portal" / "hr" / "attendance_events.html"
        ).read_text(encoding="utf-8")

        Environment().parse(template)
        for token in (
            "employee_note",
            "request_change",
            "hr_publish",
            "ws-roster-table",
            "organization_loaded",
            "can_edit_past_days",
            "past_day_locked",
            "selected_managers",
            "cancel_change",
            "SUPER_ADMIN",
            "super_publish",
            "super_admin_publish_batch",
            "ws-task",
            "ws-secondary",
            "data-day-fields",
            "مدة التغيير",
        ):
            with self.subTest(token=token):
                self.assertIn(token, template)
        self.assertIn("الأمين العام", template)
        self.assertNotIn("data-copy-first-week", template)
        self.assertIn("portal.hr_work_schedule", navigation)
        self.assertIn("جدول الدوام", navigation)
        self.assertIn("جدول دوام الموظفين", attendance_events)


if __name__ == "__main__":
    unittest.main()
