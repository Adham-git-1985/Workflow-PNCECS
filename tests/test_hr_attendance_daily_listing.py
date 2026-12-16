import unittest
from datetime import date, datetime
from types import SimpleNamespace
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
    HRLeaveRequest,
    HRLeaveType,
    HRPermissionRequest,
    HRPermissionType,
    HRRequestApprovalStep,
    Notification,
    User,
    UserPermission,
    WorkSchedule,
)
from portal import portal_bp
from portal.routes import (
    _attendance_count_day,
    _attendance_daily_dashboard_rows,
    _attendance_daily_without_absences,
    _attendance_absence_candidates,
    _attendance_event_date_range,
    _attendance_refresh_summaries_after_active_permissions,
    _attendance_refresh_summaries_after_approved_permissions,
    _hr_can_approve_attendance_edit,
    _hr_can_edit_attendance,
    _summary_compute_one,
    _reconciled_departure_records,
    _attach_reconciled_departures,
    _sort_and_number_attendance_daily_rows,
    hr_attendance_manual_edit,
    hr_attendance_manual_review,
    hr_leave_request_new,
    hr_maternity_departure_new,
    hr_maternity_departure_review,
    hr_permission_request_cancel,
    hr_permission_request_new,
    _visible_maternity_departures,
)


class AttendanceDailyListingTests(unittest.TestCase):
    def test_attendance_counter_uses_the_selected_day_for_a_single_day_filter(self):
        self.assertEqual(
            _attendance_count_day("2026-08-30", "2026-08-30", "2026-09-01"),
            "2026-08-30",
        )

    def test_attendance_counter_uses_today_for_a_multi_day_filter(self):
        self.assertEqual(
            _attendance_count_day("2026-08-30", "2026-09-01", "2026-09-01"),
            "2026-09-01",
        )

    def test_attendance_events_defaults_to_today_and_retains_selected_dates(self):
        today = "2026-09-01"
        self.assertEqual(_attendance_event_date_range("", "", today), (today, today))
        self.assertEqual(
            _attendance_event_date_range("2026-08-30", "", today),
            ("2026-08-30", "2026-08-30"),
        )
        self.assertEqual(
            _attendance_event_date_range("2026-01-01", "2026-09-01", today),
            ("2026-01-01", "2026-09-01"),
        )

    def test_rows_are_numbered_by_first_checkin_within_each_day(self):
        first = SimpleNamespace(user_id=1, day="2026-09-01", first_in=datetime(2026, 9, 1, 8, 0))
        second = SimpleNamespace(user_id=2, day="2026-09-01", first_in=datetime(2026, 9, 1, 8, 15))
        missing = SimpleNamespace(user_id=3, day="2026-09-01", first_in=None)
        next_day = SimpleNamespace(user_id=4, day="2026-09-02", first_in=datetime(2026, 9, 2, 8, 5))

        rows = _sort_and_number_attendance_daily_rows([second, missing, next_day, first])

        self.assertEqual(rows, [next_day, first, second, missing])
        self.assertEqual(next_day.daily_employee_number, 1)
        self.assertEqual(first.daily_employee_number, 1)
        self.assertEqual(second.daily_employee_number, 2)
        self.assertIsNone(missing.daily_employee_number)


class AttendanceManualEditPermissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config.update(
            SECRET_KEY="attendance-editor-permission-test",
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
        cls.context.pop()

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()

    def test_manual_edit_and_approval_permissions_are_independent(self):
        hr_user = User(email="hr@example.test", name="HR", password_hash="x", role="HR")
        attendance_editor = User(
            email="secretary@example.test",
            name="Secretary General",
            password_hash="x",
            role="GENERAL-SECRETARY",
        )
        attendance_approver = User(
            email="approver@example.test",
            name="Attendance Approver",
            password_hash="x",
            role="HR",
        )
        affairs_manager = User(
            email="affairs-manager@example.test",
            name="Administrative Affairs Manager",
            password_hash="x",
            role="HR_MANAGER",
        )
        super_admin = User(
            email="superadmin@example.test",
            name="Super Admin",
            password_hash="x",
            role="SUPER_ADMIN",
        )
        db.session.add_all((
            hr_user,
            attendance_editor,
            attendance_approver,
            affairs_manager,
            super_admin,
        ))
        db.session.flush()
        db.session.add_all((
            UserPermission(
                user_id=attendance_editor.id,
                key="HR_ATTENDANCE_EDIT",
                is_allowed=True,
            ),
            UserPermission(
                user_id=attendance_approver.id,
                key="HR_ATTENDANCE_EDIT_APPROVE",
                is_allowed=True,
            ),
        ))
        db.session.commit()

        with self.app.test_request_context():
            login_user(hr_user)
            self.assertFalse(_hr_can_edit_attendance())
            self.assertFalse(_hr_can_approve_attendance_edit())
            logout_user()

            login_user(attendance_editor)
            self.assertTrue(_hr_can_edit_attendance())
            # The Secretary General is the final approver in the two-stage
            # manual-attendance workflow.
            self.assertTrue(_hr_can_approve_attendance_edit())
            logout_user()

            login_user(attendance_approver)
            self.assertFalse(_hr_can_edit_attendance())
            self.assertFalse(_hr_can_approve_attendance_edit())
            logout_user()

            login_user(affairs_manager)
            self.assertFalse(_hr_can_edit_attendance())
            self.assertTrue(_hr_can_approve_attendance_edit())
            logout_user()

            login_user(super_admin)
            self.assertTrue(_hr_can_edit_attendance())
            self.assertTrue(_hr_can_approve_attendance_edit())
            logout_user()

    def test_submitted_edit_affects_attendance_only_after_approval(self):
        employee = User(email="employee@example.test", name="Employee", password_hash="x", role="USER")
        editor = User(email="editor@example.test", name="Editor", password_hash="x", role="HR")
        generic_approver = User(
            email="generic-approver@example.test",
            name="Generic attendance approver",
            password_hash="x",
            role="HR",
        )
        affairs_manager = User(
            email="affairs-manager@example.test",
            name="Administrative affairs manager",
            password_hash="x",
            role="HR_MANAGER",
        )
        secretary = User(
            email="secretary@example.test",
            name="Secretary General",
            password_hash="x",
            role="GENERAL_SECRETARY",
        )
        db.session.add_all((employee, editor, generic_approver, affairs_manager, secretary))
        db.session.flush()
        db.session.add_all((
            UserPermission(user_id=editor.id, key="HR_ATTENDANCE_EDIT", is_allowed=True),
            UserPermission(user_id=generic_approver.id, key="HR_ATTENDANCE_EDIT_APPROVE", is_allowed=True),
        ))
        db.session.commit()

        with self.app.test_request_context(
            "/portal/hr/attendance/manual",
            method="POST",
            data={
                "user_id": str(employee.id),
                "day": "2026-09-01",
                "day_to": "2026-09-01",
                "start_time": "08:00",
                "end_time": "15:00",
                "note": "تصحيح معتمد المصدر",
            },
        ):
            login_user(editor)
            response = hr_attendance_manual_edit()
            self.assertEqual(response.status_code, 302)
            logout_user()

        correction = HRAttendanceSpecialCase.query.one()
        self.assertEqual(correction.approval_status, "PENDING")
        self.assertFalse(correction.applied)
        self.assertIsNone(AttendanceDailySummary.query.filter_by(user_id=employee.id, day="2026-09-01").first())

        with self.app.test_request_context(
            f"/portal/hr/attendance/manual/{correction.id}/review",
            method="POST",
            data={"action": "approve", "approval_note": "تمت المراجعة"},
        ):
            login_user(generic_approver)
            with self.assertRaises(Forbidden):
                hr_attendance_manual_review(correction.id)
            logout_user()

        correction = db.session.get(HRAttendanceSpecialCase, correction.id)
        self.assertEqual(correction.approval_status, "PENDING")
        self.assertFalse(correction.applied)
        self.assertIsNone(correction.approved_by_id)
        self.assertIsNone(
            AttendanceDailySummary.query.filter_by(
                user_id=employee.id,
                day="2026-09-01",
            ).first()
        )

        with self.app.test_request_context(
            f"/portal/hr/attendance/manual/{correction.id}/review",
            method="POST",
            data={"action": "approve", "approval_note": "Administrative affairs approval"},
        ):
            login_user(affairs_manager)
            response = hr_attendance_manual_review(correction.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        correction = db.session.get(HRAttendanceSpecialCase, correction.id)
        self.assertEqual(correction.approval_status, "PENDING")
        self.assertFalse(correction.applied)
        self.assertEqual(correction.approved_by_id, affairs_manager.id)
        self.assertIsNone(correction.final_approved_by_id)
        self.assertIsNone(
            AttendanceDailySummary.query.filter_by(
                user_id=employee.id,
                day="2026-09-01",
            ).first()
        )

        with self.app.test_request_context(
            f"/portal/hr/attendance/manual/{correction.id}/review",
            method="POST",
            data={"action": "approve", "approval_note": "Secretary-General final approval"},
        ):
            login_user(secretary)
            response = hr_attendance_manual_review(correction.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        correction = db.session.get(HRAttendanceSpecialCase, correction.id)
        summary = AttendanceDailySummary.query.filter_by(
            user_id=employee.id,
            day="2026-09-01",
        ).one()
        self.assertEqual(correction.approval_status, "APPROVED")
        self.assertTrue(correction.applied)
        self.assertEqual(correction.approved_by_id, affairs_manager.id)
        self.assertEqual(correction.final_approved_by_id, secretary.id)
        self.assertEqual(summary.first_in.hour, 8)
        self.assertEqual(summary.last_out.hour, 15)

    def test_editor_cannot_resubmit_a_request_after_administrative_affairs_approval(self):
        """A stale edit form must not erase the first approval decision."""
        employee = User(email="locked-employee@example.test", name="Employee", password_hash="x", role="USER")
        editor = User(email="locked-editor@example.test", name="Editor", password_hash="x", role="HR")
        affairs_manager = User(
            email="locked-affairs@example.test",
            name="Administrative affairs manager",
            password_hash="x",
            role="HR_MANAGER",
        )
        secretary = User(
            email="locked-secretary@example.test",
            name="Secretary General",
            password_hash="x",
            role="GENERAL_SECRETARY",
        )
        db.session.add_all((employee, editor, affairs_manager, secretary))
        db.session.flush()
        db.session.add(UserPermission(
            user_id=editor.id,
            key="HR_ATTENDANCE_EDIT",
            is_allowed=True,
        ))
        correction = HRAttendanceSpecialCase(
            user_id=employee.id,
            day="2026-09-02",
            day_to="2026-09-02",
            kind="MANUAL_ATTENDANCE",
            start_time="08:00",
            note="Original correction",
            applied=False,
            approval_status="PENDING",
            created_by_id=editor.id,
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
        self.assertEqual(correction.approved_by_id, affairs_manager.id)
        self.assertIsNone(correction.final_approved_by_id)

        # This is the payload an editor can still have open in another tab
        # when the first reviewer completes their decision.
        with self.app.test_request_context(
            "/portal/hr/attendance/manual",
            method="POST",
            data={
                "override_id": str(correction.id),
                "user_id": str(employee.id),
                "day": "2026-09-02",
                "day_to": "2026-09-02",
                "start_time": "09:15",
                "end_time": "",
                "note": "Stale resubmission",
            },
        ):
            login_user(editor)
            response = hr_attendance_manual_edit()
            self.assertEqual(response.status_code, 302)
            logout_user()

        db.session.refresh(correction)
        self.assertEqual(correction.approval_status, "PENDING")
        self.assertFalse(correction.applied)
        self.assertEqual(correction.approved_by_id, affairs_manager.id)
        self.assertIsNone(correction.final_approved_by_id)
        self.assertEqual(correction.start_time, "08:00")
        self.assertEqual(correction.note, "Original correction")

    def test_pending_personal_departure_with_start_and_end_is_effective_checkout(self):
        employee = User(email="pending-departure@example.test", name="Pending Departure", password_hash="x", role="USER")
        permission_type = HRPermissionType(
            code="PERSONAL_PENDING_CHECKOUT",
            name_ar="مغادرة شخصية",
            requires_approval=True,
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 13, 7, 32),
                event_type="I",
            ),
            HRPermissionRequest(
                user_id=employee.id,
                permission_type_id=permission_type.id,
                day="2026-09-13",
                from_time="13:35",
                to_time="15:00",
                status="SUBMITTED",
            ),
        ))
        db.session.commit()

        summary = _summary_compute_one(employee.id, "2026-09-13")

        self.assertEqual(summary["first_in"].hour, 7)
        self.assertEqual(summary["first_in"].minute, 32)
        self.assertEqual(summary["last_out"], datetime(2026, 9, 13, 13, 35))
        self.assertEqual(summary["status"], "OK")

    def test_last_clock_departure_is_not_a_checkout_for_both_kinds_and_times(self):
        scenarios = (
            ("C", datetime(2026, 9, 14, 10, 30)),
            ("E", datetime(2026, 9, 14, 13, 30)),
        )
        for index, (event_type, departure_at) in enumerate(scenarios, start=1):
            employee = User(
                email=f"clock-departure-{index}@example.test",
                name=f"Clock Departure {index}",
                password_hash="x",
                role="USER",
            )
            db.session.add(employee)
            db.session.flush()
            db.session.add_all((
                AttendanceEvent(
                    user_id=employee.id,
                    event_dt=datetime(2026, 9, 14, 8, 0),
                    event_type="I",
                ),
                AttendanceEvent(
                    user_id=employee.id,
                    event_dt=departure_at,
                    event_type=event_type,
                ),
            ))
            db.session.commit()

            with self.subTest(event_type=event_type, departure_at=departure_at):
                summary = _summary_compute_one(employee.id, "2026-09-14")
                self.assertIsNone(summary["last_out"])
                self.assertEqual(summary["status"], "INCOMPLETE")

    def test_last_system_departure_is_checkout_regardless_of_approval_or_noon(self):
        scenarios = (
            ("SUBMITTED", False, "10:30", datetime(2026, 9, 14, 10, 30)),
            ("APPROVED", True, "13:30", datetime(2026, 9, 14, 13, 30)),
        )
        for index, (status, counts_as_work, from_time, expected) in enumerate(scenarios, start=1):
            employee = User(
                email=f"system-departure-{index}@example.test",
                name=f"System Departure {index}",
                password_hash="x",
                role="USER",
            )
            permission_type = HRPermissionType(
                code=f"SYSTEM_DEPARTURE_{index}",
                name_ar=f"مغادرة {index}",
                counts_as_work=counts_as_work,
            )
            db.session.add_all((employee, permission_type))
            db.session.flush()
            db.session.add_all((
                AttendanceEvent(
                    user_id=employee.id,
                    event_dt=datetime(2026, 9, 14, 8, 0),
                    event_type="I",
                ),
                HRPermissionRequest(
                    user_id=employee.id,
                    permission_type_id=permission_type.id,
                    day="2026-09-14",
                    from_time=from_time,
                    to_time="15:00",
                    status=status,
                ),
            ))
            db.session.commit()

            with self.subTest(status=status, counts_as_work=counts_as_work, from_time=from_time):
                summary = _summary_compute_one(employee.id, "2026-09-14")
                self.assertEqual(summary["last_out"], expected)
                self.assertEqual(summary["status"], "OK")

    def test_clock_departure_within_half_hour_of_masar_uses_clock_checkout(self):
        scenarios = (
            ("12:50", datetime(2026, 9, 15, 12, 50), "OK"),
            ("13:20", None, "INCOMPLETE"),
        )
        for index, (clock_time, expected_last_out, expected_status) in enumerate(scenarios, start=1):
            employee = User(
                email=f"clock-masar-tolerance-{index}@example.test",
                name=f"Clock Masar Tolerance {index}",
                password_hash="x",
                role="USER",
            )
            permission_type = HRPermissionType(
                code=f"CLOCK_MASAR_TOLERANCE_{index}",
                name_ar="مغادرة شخصية",
                counts_as_work=False,
            )
            db.session.add_all((employee, permission_type))
            db.session.flush()
            db.session.add_all((
                AttendanceEvent(
                    user_id=employee.id,
                    event_dt=datetime(2026, 9, 15, 8, 14),
                    event_type="I",
                ),
                AttendanceEvent(
                    user_id=employee.id,
                    event_dt=datetime.fromisoformat(f"2026-09-15T{clock_time}:00"),
                    event_type="C",
                ),
                HRPermissionRequest(
                    user_id=employee.id,
                    permission_type_id=permission_type.id,
                    day="2026-09-15",
                    from_time="12:40",
                    to_time="15:00",
                    status="SUBMITTED",
                ),
            ))
            db.session.commit()

            with self.subTest(clock_time=clock_time):
                summary = _summary_compute_one(employee.id, "2026-09-15")
                self.assertEqual(summary["last_out"], expected_last_out)
                self.assertEqual(summary["status"], expected_status)

    def test_clock_movement_after_system_departure_prevents_checkout_inference(self):
        employee = User(email="returned-after-departure@example.test", name="Returned", password_hash="x", role="USER")
        permission_type = HRPermissionType(code="RETURNED", name_ar="مغادرة شخصية", counts_as_work=False)
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 14, 8, 0), event_type="I"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 14, 11, 30), event_type="I"),
            HRPermissionRequest(
                user_id=employee.id,
                permission_type_id=permission_type.id,
                day="2026-09-14",
                from_time="10:30",
                to_time="11:00",
                status="SUBMITTED",
            ),
        ))
        db.session.commit()

        summary = _summary_compute_one(employee.id, "2026-09-14")
        self.assertIsNone(summary["last_out"])
        self.assertEqual(summary["status"], "INCOMPLETE")

        db.session.add(AttendanceEvent(
            user_id=employee.id,
            event_dt=datetime(2026, 9, 14, 15, 0),
            event_type="O",
        ))
        db.session.commit()
        self.assertEqual(
            _summary_compute_one(employee.id, "2026-09-14")["last_out"],
            datetime(2026, 9, 14, 15, 0),
        )

    def test_clock_checkout_wins_over_a_later_approved_masar_departure(self):
        employee = User(email="latest-departure@example.test", name="Latest Departure", password_hash="x", role="USER")
        permission_type = HRPermissionType(code="LATEST", name_ar="مغادرة رسمية", counts_as_work=True)
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 14, 8, 0), event_type="I"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 14, 12, 0), event_type="O"),
            HRPermissionRequest(
                user_id=employee.id,
                permission_type_id=permission_type.id,
                day="2026-09-14",
                from_time="13:30",
                to_time="15:00",
                status="APPROVED",
            ),
        ))
        db.session.commit()

        summary = _summary_compute_one(employee.id, "2026-09-14")
        self.assertEqual(summary["last_out"], datetime(2026, 9, 14, 12, 0))

    def test_permission_submission_and_cancellation_recompute_daily_summary(self):
        employee = User(email="permission-lifecycle@example.test", name="Permission Lifecycle", password_hash="x", role="USER")
        permission_type = HRPermissionType(code="LIFECYCLE", name_ar="مغادرة شخصية", counts_as_work=False)
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 14, 8, 0), event_type="I"),
            UserPermission(user_id=employee.id, key="PORTAL_READ", is_allowed=True),
            UserPermission(user_id=employee.id, key="HR_READ", is_allowed=True),
            UserPermission(user_id=employee.id, key="HR_REQUESTS_CREATE", is_allowed=True),
        ))
        db.session.commit()

        with self.app.test_request_context(
            "/portal/hr/me/permissions/new",
            method="POST",
            data={
                "permission_type_id": str(permission_type.id),
                "day": "2026-09-14",
                "from_time": "13:30",
                "to_time": "15:00",
            },
        ):
            login_user(employee)
            response = hr_permission_request_new()
            self.assertEqual(response.status_code, 302)
            logout_user()

        request_row = HRPermissionRequest.query.one()
        summary = AttendanceDailySummary.query.filter_by(user_id=employee.id, day="2026-09-14").one()
        self.assertEqual(summary.last_out, datetime(2026, 9, 14, 13, 30))
        self.assertEqual(summary.status, "OK")

        with self.app.test_request_context(
            f"/portal/hr/me/permissions/{request_row.id}/cancel",
            method="POST",
        ):
            login_user(employee)
            response = hr_permission_request_cancel(request_row.id)
            self.assertEqual(response.status_code, 302)
            logout_user()

        summary = AttendanceDailySummary.query.filter_by(user_id=employee.id, day="2026-09-14").one()
        self.assertIsNone(summary.last_out)
        self.assertEqual(summary.status, "INCOMPLETE")

    def test_approved_permission_refreshes_a_summary_created_while_pending(self):
        employee = User(
            email="approved-after-summary@example.test",
            name="Approved After Summary",
            password_hash="x",
            role="USER",
        )
        permission_type = HRPermissionType(
            code="APPROVED_AFTER_SUMMARY",
            name_ar="مغادرة شخصية",
            counts_as_work=False,
        )
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 9, 7, 52),
                event_type="I",
            ),
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 9, 13, 3),
                event_type="O",
            ),
            HRPermissionRequest(
                user_id=employee.id,
                permission_type_id=permission_type.id,
                day="2026-09-09",
                from_time="13:00",
                to_time="14:45",
                status="APPROVED",
                decided_at=datetime(2026, 9, 10, 6, 39),
                updated_at=datetime(2026, 9, 10, 6, 39),
            ),
            AttendanceDailySummary(
                user_id=employee.id,
                day="2026-09-09",
                first_in=datetime(2026, 9, 9, 7, 52),
                last_out=datetime(2026, 9, 9, 13, 3),
                work_minutes=311,
                early_leave_minutes=102,
                status="OK",
                computed_at=datetime(2026, 9, 9, 12, 6),
            ),
        ))
        db.session.commit()

        summary = AttendanceDailySummary.query.filter_by(
            user_id=employee.id,
            day="2026-09-09",
        ).one()
        schedule = SimpleNamespace(
            id=None,
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            break_minutes=0,
            grace_minutes=15,
            start_grace_minutes=15,
            end_grace_minutes=15,
            overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            refreshed = _attendance_refresh_summaries_after_approved_permissions([summary])

        self.assertEqual(refreshed, 1)
        self.assertEqual(summary.early_leave_minutes, 0)
        self.assertEqual(summary.last_out, datetime(2026, 9, 9, 13, 3))

    def test_submitted_permission_backfills_checkout_in_a_stale_daily_summary(self):
        employee = User(
            email="submitted-checkout@example.test",
            name="Submitted Checkout",
            password_hash="x",
            role="USER",
        )
        permission_type = HRPermissionType(
            code="SUBMITTED_CHECKOUT",
            name_ar="مغادرة شخصية",
            counts_as_work=False,
        )
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add(EmployeeFile(user_id=employee.id, full_name_quad="Submitted Checkout"))
        db.session.add_all((
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 10, 8, 14),
                event_type="I",
            ),
            HRPermissionRequest(
                user_id=employee.id,
                permission_type_id=permission_type.id,
                day="2026-09-10",
                from_time="12:00",
                to_time="14:00",
                status="SUBMITTED",
                submitted_at=datetime(2026, 9, 10, 9, 0),
                updated_at=datetime(2026, 9, 10, 9, 0),
            ),
            # This summary was calculated before the new checkout rule was
            # available, so its timestamp is newer than the request.
            AttendanceDailySummary(
                user_id=employee.id,
                day="2026-09-10",
                first_in=datetime(2026, 9, 10, 8, 14),
                last_out=None,
                status="INCOMPLETE",
                computed_at=datetime(2026, 9, 11, 8, 0),
            ),
        ))
        db.session.commit()

        summary = AttendanceDailySummary.query.filter_by(
            user_id=employee.id,
            day="2026-09-10",
        ).one()
        schedule = SimpleNamespace(
            id=None,
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            break_minutes=0,
            grace_minutes=15,
            start_grace_minutes=15,
            end_grace_minutes=15,
            overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            refreshed = _attendance_refresh_summaries_after_active_permissions([summary])

        self.assertEqual(refreshed, 1)
        self.assertEqual(summary.last_out, datetime(2026, 9, 10, 12, 0))
        self.assertEqual(summary.status, "OK")

        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            dashboard_rows = _attendance_daily_dashboard_rows(
                date(2026, 9, 10),
                date(2026, 9, 10),
                user_ids=[employee.id],
            )
        self.assertEqual(dashboard_rows[0]["last_out"], datetime(2026, 9, 10, 12, 0))

    def test_active_permission_refresh_uses_nearby_clock_departure_as_checkout(self):
        employee = User(
            email="submitted-clock-checkout@example.test",
            name="Submitted Clock Checkout",
            password_hash="x",
            role="USER",
        )
        permission_type = HRPermissionType(
            code="SUBMITTED_CLOCK_CHECKOUT",
            name_ar="مغادرة شخصية",
            counts_as_work=False,
        )
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 11, 8, 14),
                event_type="I",
            ),
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 11, 12, 50),
                event_type="C",
            ),
            HRPermissionRequest(
                user_id=employee.id,
                permission_type_id=permission_type.id,
                day="2026-09-11",
                from_time="12:40",
                to_time="15:00",
                status="SUBMITTED",
            ),
            AttendanceDailySummary(
                user_id=employee.id,
                day="2026-09-11",
                first_in=datetime(2026, 9, 11, 8, 14),
                last_out=None,
                status="INCOMPLETE",
                computed_at=datetime(2026, 9, 12, 8, 0),
            ),
        ))
        db.session.commit()

        summary = AttendanceDailySummary.query.filter_by(
            user_id=employee.id,
            day="2026-09-11",
        ).one()
        schedule = SimpleNamespace(
            id=None,
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            break_minutes=0,
            grace_minutes=15,
            start_grace_minutes=15,
            end_grace_minutes=15,
            overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            refreshed = _attendance_refresh_summaries_after_active_permissions([summary])

        self.assertEqual(refreshed, 1)
        self.assertEqual(summary.last_out, datetime(2026, 9, 11, 12, 50))
        self.assertEqual(summary.status, "OK")

    def test_approved_maternity_departure_does_not_create_early_leave_deduction(self):
        employee = User(email="maternity@example.test", name="Maternity Employee", password_hash="x", role="USER")
        db.session.add(employee)
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 1, 8, 0), event_type="IN"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 1, 14, 0), event_type="OUT"),
            HRAttendanceSpecialCase(
                user_id=employee.id,
                target_kind="USER",
                day="2026-09-01",
                day_to="2027-08-31",
                kind="MATERNITY_DEPARTURE",
                allow_evening_minutes=60,
                applied=True,
                approval_status="APPROVED",
            ),
        ))
        db.session.commit()

        schedule = SimpleNamespace(
            id=None,
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            break_minutes=0,
            grace_minutes=0,
            start_grace_minutes=None,
            end_grace_minutes=None,
            overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            result = _summary_compute_one(employee.id, "2026-09-01")

        self.assertEqual(result["early_leave_minutes"], 0)

    def test_multiple_checkins_are_not_inferred_as_a_checkout(self):
        employee = User(email="duplicate-checkins@example.test", name="Duplicate Checkins", password_hash="x", role="USER")
        db.session.add(employee)
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 3, 7, 54), event_type="I"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 3, 7, 55), event_type="I"),
        ))
        db.session.commit()

        result = _summary_compute_one(employee.id, "2026-09-03")

        self.assertEqual(result["first_in"], datetime(2026, 9, 3, 7, 54))
        self.assertIsNone(result["last_out"])
        self.assertEqual(result["work_minutes"], 0)
        self.assertEqual(result["early_leave_minutes"], 0)
        self.assertEqual(result["status"], "INCOMPLETE")

    def test_checkout_only_punch_is_not_reused_as_checkin(self):
        employee = User(email="checkout-only@example.test", name="Checkout Only", password_hash="x", role="USER")
        db.session.add(employee)
        db.session.flush()
        db.session.add(AttendanceEvent(
            user_id=employee.id,
            event_dt=datetime(2026, 9, 12, 14, 49),
            event_type="O",
        ))
        db.session.commit()

        result = _summary_compute_one(employee.id, "2026-09-12")

        self.assertIsNone(result["first_in"])
        self.assertEqual(result["last_out"], datetime(2026, 9, 12, 14, 49))
        self.assertEqual(result["late_minutes"], 0)
        self.assertEqual(result["status"], "INCOMPLETE")

    def test_submitted_personal_departure_is_visible_without_affecting_calculation(self):
        employee = User(email="pending-departure@example.test", name="Employee", password_hash="x", role="USER")
        permission_type = HRPermissionType(
            code="PERSONAL", name_ar="Personal departure", counts_as_work=False,
        )
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add(HRPermissionRequest(
            user_id=employee.id,
            permission_type_id=permission_type.id,
            day="2026-09-13",
            from_time="11:00",
            to_time="12:00",
            status="SUBMITTED",
        ))
        db.session.commit()

        row = SimpleNamespace(user_id=employee.id, day="2026-09-13", early_leave_minutes=0)
        _attach_reconciled_departures([row], include_pending=True)

        self.assertEqual(row.private_departure_minutes, 0)
        self.assertEqual(len(row.pending_private_departure_details), 1)
        self.assertEqual(row.pending_private_departure_details[0]["approval_status"], "SUBMITTED")

    def test_approved_personal_departure_shows_duration_even_when_exempt_from_allowance(self):
        employee = User(email="display-departure@example.test", name="Employee", password_hash="x", role="USER")
        permission_type = HRPermissionType(
            code="PERSONAL_EXEMPT",
            name_ar="مغادرة شخصية معفاة",
            counts_as_work=False,
            deduct_from_allowance=False,
        )
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add(HRPermissionRequest(
            user_id=employee.id,
            permission_type_id=permission_type.id,
            day="2026-09-13",
            from_time="11:00",
            to_time="12:40",
            status="APPROVED",
        ))
        db.session.commit()

        row = SimpleNamespace(user_id=employee.id, day="2026-09-13", early_leave_minutes=0)
        _attach_reconciled_departures([row], include_pending=True)

        # Financial/allowance minutes remain unchanged, while the daily view
        # exposes the actual 100-minute movement and its details.
        self.assertEqual(row.private_departure_minutes, 0)
        self.assertEqual(row.private_departure_display_minutes, 100)
        self.assertEqual(row.private_departure_details[0]["minutes"], 100)

    def test_final_personal_departure_is_exposed_without_early_leave_until_return_arrives(self):
        employee = User(email="open-departure@example.test", name="Employee", password_hash="x", role="USER")
        db.session.add(employee)
        db.session.flush()
        db.session.add_all([
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 13, h, m), event_type=code)
            for h, m, code in [(8, 0, 'I'), (11, 0, 'C'), (11, 46, 'D'), (13, 35, 'C')]
        ])
        db.session.commit()
        schedule = SimpleNamespace(
            id=None, kind='FIXED', start_time='08:00', end_time='15:00',
            break_minutes=0, grace_minutes=0, overtime_threshold_minutes=0,
        )
        with patch('portal.routes._effective_schedule_for_user', return_value=schedule), patch(
            'portal.routes._attendance_exemption_reason', return_value=None,
        ):
            result = _summary_compute_one(employee.id, '2026-09-13')
            self.assertIsNone(result['last_out'])
            self.assertEqual(result['status'], 'INCOMPLETE')
            self.assertEqual(result['work_minutes'], 0)
            # The final C movement is a departure, not a confirmed final
            # checkout, and must not create an early-leave penalty by itself.
            self.assertEqual(result['early_leave_minutes'], 0)
            records = _reconciled_departure_records([employee.id], '2026-09-13', '2026-09-13')
            self.assertEqual(sum(r['counted_minutes'] for r in records), 46)
            # A late-arriving return restores the missing-checkout state.
            db.session.add(AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 13, 14, 0), event_type='D'))
            db.session.commit()
            result = _summary_compute_one(employee.id, '2026-09-13')
            self.assertIsNone(result['last_out'])
            self.assertEqual(result['status'], 'INCOMPLETE')
            db.session.add(AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 13, 15, 0), event_type='O'))
            db.session.commit()
            self.assertEqual(_summary_compute_one(employee.id, '2026-09-13')['last_out'], datetime(2026, 9, 13, 15, 0))

    def test_system_departure_creates_checkout_without_early_leave(self):
        employee = User(email="departure-checkout@example.test", name="Employee", password_hash="x", role="USER")
        permission_type = HRPermissionType(
            code="PERSONAL_CHECKOUT",
            name_ar="مغادرة شخصية",
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        db.session.add_all((employee, permission_type))
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 23, 7, 28),
                event_type="A",
            ),
            HRPermissionRequest(
                user_id=employee.id,
                permission_type_id=permission_type.id,
                day="2026-09-23",
                from_time="09:55",
                to_time="10:05",
                status="APPROVED",
            ),
        ))
        db.session.commit()

        schedule = SimpleNamespace(
            id=None,
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            break_minutes=0,
            grace_minutes=15,
            overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            result = _summary_compute_one(employee.id, "2026-09-23")

        self.assertEqual(result["last_out"], datetime(2026, 9, 23, 9, 55))
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["work_minutes"], 147)
        self.assertEqual(result["early_leave_minutes"], 0)
        self.assertEqual(result["overtime_minutes"], 0)

    def test_maternity_departure_workflow(self):
        employee = User(email="employee@example.test", name="Employee", password_hash="x", role="USER")
        editor = User(email="editor@example.test", name="Editor", password_hash="x", role="HR")
        approver = User(email="approver@example.test", name="Approver", password_hash="x", role="HR")
        db.session.add_all((employee, editor, approver))
        db.session.flush()
        db.session.add_all((
            UserPermission(user_id=editor.id, key="HR_ATTENDANCE_EDIT", is_allowed=True),
            UserPermission(user_id=approver.id, key="HR_ATTENDANCE_EDIT_APPROVE", is_allowed=True),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 1, 8, 0), event_type="IN"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 1, 14, 0), event_type="OUT"),
        ))
        db.session.commit()

        schedule = SimpleNamespace(
            id=None,
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            break_minutes=0,
            grace_minutes=0,
            start_grace_minutes=None,
            end_grace_minutes=None,
            overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            self.assertEqual(_summary_compute_one(employee.id, "2026-09-01")["early_leave_minutes"], 60)

            with self.app.test_request_context(
                "/portal/hr/attendance/maternity-departures/new",
                method="POST",
                data={
                    "user_id": str(employee.id),
                    "start_day": "2026-09-01",
                    "note": "عودة من إجازة أمومة",
                },
            ):
                login_user(editor)
                response = hr_maternity_departure_new()
                self.assertEqual(response.status_code, 302)
                logout_user()

            maternity_departure = HRAttendanceSpecialCase.query.filter_by(
                kind="MATERNITY_DEPARTURE"
            ).one()
            self.assertEqual(maternity_departure.day, "2026-09-01")
            self.assertEqual(maternity_departure.day_to, "2027-08-31")
            self.assertEqual(maternity_departure.approval_status, "PENDING")
            self.assertFalse(maternity_departure.applied)
            self.assertEqual(_summary_compute_one(employee.id, "2026-09-01")["early_leave_minutes"], 60)

            with self.app.test_request_context(
                f"/portal/hr/attendance/maternity-departures/{maternity_departure.id}/review",
                method="POST",
                data={"action": "approve", "approval_note": "تمت المراجعة"},
            ):
                login_user(approver)
                response = hr_maternity_departure_review(maternity_departure.id)
                self.assertEqual(response.status_code, 302)
                logout_user()

        maternity_departure = db.session.get(HRAttendanceSpecialCase, maternity_departure.id)
        summary = AttendanceDailySummary.query.filter_by(user_id=employee.id, day="2026-09-01").one()
        self.assertEqual(maternity_departure.approval_status, "APPROVED")
        self.assertTrue(maternity_departure.applied)
        self.assertEqual(summary.early_leave_minutes, 0)
        self.assertEqual(AttendanceDailySummary.query.count(), 1)

    def test_maternity_departure_accepts_dates_and_rejects_invalid_periods(self):
        employee = User(email="mother@example.test", name="Employee", password_hash="x", role="USER")
        editor = User(email="editor@example.test", name="Editor", password_hash="x", role="HR")
        db.session.add_all((employee, editor))
        db.session.flush()
        db.session.add(UserPermission(user_id=editor.id, key="HR_ATTENDANCE_EDIT", is_allowed=True))
        db.session.commit()
        for end_day in ("2026-08-31", "2027-09-01", "invalid", "2026-12-31"):
            with self.app.test_request_context(
                "/portal/hr/attendance/maternity-departures/new", method="POST",
                data={"user_id": employee.id, "start_day": "2026-09-01", "end_day": end_day},
            ):
                login_user(editor)
                self.assertEqual(hr_maternity_departure_new().status_code, 302)
                logout_user()
            self.assertEqual(HRAttendanceSpecialCase.query.count(), int(end_day == "2026-12-31"))
        row = HRAttendanceSpecialCase.query.one()
        self.assertEqual(row.day_to, "2026-12-31")
        self.assertEqual(row.allow_evening_minutes, 60)
        self.assertIsNone(row.start_time)
        self.assertIsNone(row.end_time)

    def test_maternity_departure_is_visible_to_manager_and_super_admin(self):
        employee = User(email="mother2@example.test", name="Employee", password_hash="x", role="USER")
        manager = User(email="manager@example.test", name="Manager", password_hash="x", role="USER")
        super_admin = User(email="super@example.test", name="Super", password_hash="x", role="SUPER_ADMIN")
        db.session.add_all((employee, manager, super_admin))
        db.session.flush()
        db.session.add_all((
            EmployeeFile(user_id=employee.id, direct_manager_user_id=manager.id),
            UserPermission(user_id=employee.id, key="PORTAL_READ", is_allowed=True),
            UserPermission(user_id=employee.id, key="HR_REQUESTS_CREATE", is_allowed=True),
            UserPermission(user_id=manager.id, key="PORTAL_READ", is_allowed=True),
        ))
        db.session.commit()

        with self.app.test_request_context(
            "/portal/hr/attendance/maternity-departures/new", method="POST",
            data={"start_day": "2026-09-01", "end_day": "2026-12-31"},
        ):
            login_user(employee)
            self.assertEqual(hr_maternity_departure_new().status_code, 302)
            logout_user()

        row = HRAttendanceSpecialCase.query.filter_by(kind="MATERNITY_DEPARTURE").one()
        self.assertIsNotNone(Notification.query.filter_by(user_id=manager.id).first())
        self.assertIsNotNone(Notification.query.filter_by(user_id=super_admin.id).first())
        with self.app.test_request_context():
            login_user(manager)
            self.assertEqual([item.id for item in _visible_maternity_departures()], [row.id])
            logout_user()
            login_user(super_admin)
            self.assertEqual([item.id for item in _visible_maternity_departures()], [row.id])
            logout_user()

        with self.app.test_request_context(
            f"/portal/hr/attendance/maternity-departures/{row.id}/review", method="POST",
            data={"action": "approve", "approval_note": "اعتماد المدير"},
        ):
            login_user(manager)
            self.assertEqual(hr_maternity_departure_review(row.id).status_code, 302)
            logout_user()
        self.assertEqual(db.session.get(HRAttendanceSpecialCase, row.id).approval_status, "APPROVED")

    def test_departure_overlap_is_not_charged_as_early_exit(self):
        employee = User(email="overlap@example.test", name="Employee", password_hash="x", role="USER")
        permission_type = HRPermissionType(code="PRIVATE", name_ar="شخصية")
        db.session.add_all((employee, permission_type))
        db.session.flush()
        permission = HRPermissionRequest(user_id=employee.id, permission_type_id=permission_type.id,
                                         day="2026-09-10", from_time="14:00", to_time="15:00", status="APPROVED")
        db.session.add_all((permission,
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 10, 8, 20), event_type="IN"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 10, 13, 58), event_type="OUT")))
        db.session.commit()
        schedule = SimpleNamespace(id=None, kind="FIXED", start_time="08:00", end_time="15:00",
                                   break_minutes=0, grace_minutes=15, overtime_threshold_minutes=0)
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            result = _summary_compute_one(employee.id, "2026-09-10")
            self.assertEqual(result['early_leave_minutes'], 0)
            self.assertEqual(result['late_minutes'], 20)
            # The display helper must not alter an already-computed result.
            row = SimpleNamespace(**result)
            _attach_reconciled_departures([row])
            _attach_reconciled_departures([row])
            self.assertEqual(row.early_leave_minutes, 0)
            self.assertEqual(row.private_departure_minutes, 60)
            schedule.grace_minutes = 0
            # The clock recorded an actual exit at 13:58, so the two minutes
            # before the approved 14:00 departure remain an early exit.
            self.assertEqual(_summary_compute_one(employee.id, "2026-09-10")['early_leave_minutes'], 2)
            permission.to_time = "14:30"
            db.session.flush()
            self.assertEqual(_summary_compute_one(employee.id, "2026-09-10")['early_leave_minutes'], 32)
            permission.status = "PENDING"
            db.session.flush()
            self.assertEqual(_summary_compute_one(employee.id, "2026-09-10")['early_leave_minutes'], 62)

    def test_morning_grace_is_a_threshold_without_subtracting_from_late_duration(self):
        employee = User(email="morning-grace@example.test", name="Morning Grace", password_hash="x", role="USER")
        db.session.add(employee)
        db.session.flush()
        arrival = AttendanceEvent(
            user_id=employee.id,
            event_dt=datetime(2026, 9, 11, 8, 10),
            event_type="IN",
        )
        departure = AttendanceEvent(
            user_id=employee.id,
            event_dt=datetime(2026, 9, 11, 15, 0),
            event_type="OUT",
        )
        db.session.add_all((
            arrival,
            departure,
        ))
        db.session.commit()

        schedule = SimpleNamespace(
            id=None,
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            break_minutes=0,
            grace_minutes=15,
            start_grace_minutes=None,
            end_grace_minutes=None,
            overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            self.assertEqual(_summary_compute_one(employee.id, "2026-09-11")["late_minutes"], 0)
            arrival.event_dt = datetime(2026, 9, 11, 8, 20)
            db.session.flush()
            self.assertEqual(_summary_compute_one(employee.id, "2026-09-11")["late_minutes"], 20)
            arrival.event_dt = datetime(2026, 9, 11, 8, 16)
            departure.event_dt = datetime(2026, 9, 11, 14, 45)
            db.session.flush()
            result = _summary_compute_one(employee.id, "2026-09-11")
            self.assertEqual(result["late_minutes"], 16)
            self.assertEqual(result["early_leave_minutes"], 0)

            departure.event_dt = datetime(2026, 9, 11, 14, 30)
            db.session.flush()
            result = _summary_compute_one(employee.id, "2026-09-11")
            self.assertEqual(result["late_minutes"], 16)
            self.assertEqual(result["early_leave_minutes"], 30)

    def test_remote_schedule_calculates_late_arrival_from_its_start_time(self):
        employee = User(
            email="remote-late@example.test",
            name="Remote Late",
            password_hash="x",
            role="USER",
        )
        db.session.add(employee)
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 22, 8, 26),
                event_type="IN",
            ),
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 22, 15, 0),
                event_type="OUT",
            ),
        ))
        db.session.commit()

        schedule = SimpleNamespace(
            id=None,
            kind="REMOTE",
            start_time="08:00",
            end_time="15:00",
            required_minutes=420,
            break_minutes=0,
            grace_minutes=15,
            start_grace_minutes=None,
            end_grace_minutes=None,
            overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            result = _summary_compute_one(employee.id, "2026-09-22")

        self.assertEqual(result["late_minutes"], 26)
        self.assertEqual(result["early_leave_minutes"], 0)

    def test_timeclock_punch_on_remote_day_uses_office_template_rules(self):
        employee = User(
            email="remote-clocked@example.test",
            name="Remote but clocked",
            password_hash="x",
            role="USER",
        )
        office_schedule = WorkSchedule(
            name="Ordinary office schedule",
            kind="FIXED",
            start_time="08:15",
            end_time="14:45",
            # This field is harmless for FIXED schedules, but was incorrectly
            # used as the remote-work threshold before the physical-punch rule.
            required_minutes=15,
            break_minutes=0,
            grace_minutes=0,
            start_grace_minutes=0,
            end_grace_minutes=0,
            overtime_threshold_minutes=0,
        )
        db.session.add_all((employee, office_schedule))
        db.session.flush()
        plan = HRAttendanceSchedulePlan(
            user_id=employee.id,
            manager_user_id=employee.id,
            period_start="2026-09-22",
            period_end="2026-09-28",
            version_no=1,
            status="FINAL_APPROVED",
        )
        db.session.add(plan)
        db.session.flush()
        db.session.add_all((
            HRAttendanceScheduleDay(
                plan_id=plan.id,
                work_date="2026-09-22",
                day_type="REMOTE",
                schedule_id=office_schedule.id,
                start_time="08:15",
                end_time="14:45",
            ),
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 22, 9, 20),
                event_type="IN",
            ),
            AttendanceEvent(
                user_id=employee.id,
                event_dt=datetime(2026, 9, 22, 12, 0),
                event_type="OUT",
            ),
        ))
        db.session.commit()

        result = _summary_compute_one(employee.id, "2026-09-22")

        self.assertEqual(result["work_minutes"], 160)
        self.assertEqual(result["late_minutes"], 65)
        self.assertEqual(result["early_leave_minutes"], 165)
        self.assertEqual(result["overtime_minutes"], 0)

    def test_morning_clock_departure_does_not_reduce_an_unrelated_early_exit(self):
        employee = User(email="morning-departure@example.test", name="Morning Departure", password_hash="x", role="USER")
        db.session.add(employee)
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 10, 8, 0), event_type="I"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 10, 10, 0), event_type="C"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 10, 11, 0), event_type="D"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 10, 14, 0), event_type="O"),
        ))
        db.session.commit()

        schedule = SimpleNamespace(
            id=None, kind="FIXED", start_time="08:00", end_time="15:00",
            break_minutes=0, grace_minutes=0, overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            result = _summary_compute_one(employee.id, "2026-09-10")
            self.assertEqual(result["early_leave_minutes"], 60)

            row = SimpleNamespace(**result)
            _attach_reconciled_departures([row])
            self.assertEqual(row.private_departure_minutes, 60)
            self.assertEqual(row.early_leave_minutes, 60)

    def test_maternity_leave_uses_regular_leave_workflow_and_allows_shorter_period(self):
        employee = User(email="employee@example.test", name="Employee", password_hash="x", role="USER")
        db.session.add(employee)
        db.session.flush()
        maternity_type = HRLeaveType(
            code="M",
            name_ar="إجازة أمومة",
            max_days=365,
            deduct_from_balance=False,
            day_count_basis="CALENDAR_DAYS",
            is_active=True,
        )
        db.session.add_all((
            maternity_type,
            UserPermission(user_id=employee.id, key="PORTAL_READ", is_allowed=True),
            UserPermission(user_id=employee.id, key="HR_READ", is_allowed=True),
            UserPermission(user_id=employee.id, key="HR_REQUESTS_CREATE", is_allowed=True),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 1, 8, 0), event_type="IN"),
            AttendanceEvent(user_id=employee.id, event_dt=datetime(2026, 9, 1, 14, 0), event_type="OUT"),
        ))
        db.session.commit()

        with self.app.test_request_context(
            "/portal/hr/me/leaves/new",
            method="POST",
            data={
                "leave_type_id": str(maternity_type.id),
                "start_date": "2026-09-01",
                "end_date": "2027-02-28",
                "note": "مغادرة أمومة",
            },
        ):
            login_user(employee)
            response = hr_leave_request_new()
            self.assertEqual(response.status_code, 302)
            logout_user()

        leave_request = HRLeaveRequest.query.one()
        self.assertEqual(leave_request.status, "SUBMITTED")
        self.assertEqual(leave_request.start_date, "2026-09-01")
        self.assertEqual(leave_request.end_date, "2027-02-28")
        self.assertEqual(leave_request.days, 181)
        self.assertTrue(
            HRRequestApprovalStep.query.filter_by(
                request_kind="LEAVE",
                request_id=leave_request.id,
            ).count()
        )
        schedule = SimpleNamespace(
            id=None,
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            break_minutes=0,
            grace_minutes=0,
            start_grace_minutes=None,
            end_grace_minutes=None,
            overtime_threshold_minutes=0,
        )
        with patch("portal.routes._effective_schedule_for_user", return_value=schedule):
            self.assertEqual(_summary_compute_one(employee.id, "2026-09-01")["early_leave_minutes"], 60)
            leave_request.status = "APPROVED"
            db.session.commit()
            self.assertEqual(_summary_compute_one(employee.id, "2026-09-01")["early_leave_minutes"], 0)


class AttendanceAbsenceCandidatesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config.update(
            SECRET_KEY="attendance-absence-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)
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

    def test_candidates_exclude_punched_and_leave_recorded_employees(self):
        absent = User(email="absent@example.test", name="Absent", password_hash="x", role="USER")
        punched = User(email="punched@example.test", name="Punched", password_hash="x", role="USER")
        on_leave = User(email="leave@example.test", name="Leave", password_hash="x", role="USER")
        secretary_general = User(
            email="secretary@example.test",
            name="Secretary General",
            password_hash="x",
            role="GENERAL-SECRETARY",
        )
        unmapped = User(email="unmapped@example.test", name="Unmapped", password_hash="x", role="USER")
        db.session.add_all((absent, punched, on_leave, secretary_general, unmapped))
        db.session.flush()
        db.session.add_all((
            EmployeeFile(user_id=absent.id, timeclock_code="1001"),
            EmployeeFile(user_id=punched.id, timeclock_code="1002"),
            EmployeeFile(user_id=on_leave.id, timeclock_code="1003"),
            EmployeeFile(user_id=secretary_general.id, timeclock_code="1004"),
            EmployeeFile(user_id=unmapped.id),
        ))
        leave_type = HRLeaveType(code="ANNUAL", name_ar="Annual", is_active=True)
        db.session.add(leave_type)
        db.session.flush()
        db.session.add(AttendanceEvent(
            user_id=punched.id,
            event_dt=datetime(2026, 9, 2, 8, 0),
            event_type="IN",
        ))
        db.session.add(HRLeaveRequest(
            user_id=on_leave.id,
            leave_type_id=leave_type.id,
            start_date="2026-09-02",
            end_date="2026-09-02",
            status="SUBMITTED",
        ))
        db.session.commit()

        rows, excluded_reason = _attendance_absence_candidates("2026-09-02")

        self.assertIsNone(excluded_reason)
        self.assertEqual([row.user_id for row in rows], [absent.id])

    def test_approved_maternity_leave_hides_an_employee_from_absence(self):
        employee = User(email="employee@example.test", name="Employee", password_hash="x", role="USER")
        db.session.add(employee)
        db.session.flush()
        maternity_type = HRLeaveType(code="M", name_ar="إجازة أمومة", is_active=True)
        db.session.add_all((
            maternity_type,
            EmployeeFile(user_id=employee.id, timeclock_code="1001"),
        ))
        db.session.flush()
        db.session.add(HRLeaveRequest(
            user_id=employee.id,
            leave_type_id=maternity_type.id,
            start_date="2026-09-02",
            end_date="2027-02-28",
            status="APPROVED",
        ))
        db.session.commit()

        rows, excluded_reason = _attendance_absence_candidates("2026-09-02")

        self.assertIsNone(excluded_reason)
        self.assertEqual([row.user_id for row in rows], [])

    def test_daily_dashboard_includes_leave_remote_and_absent_employees(self):
        present = User(email="present@example.test", name="Present", password_hash="x", role="USER")
        on_leave = User(email="leave@example.test", name="On leave", password_hash="x", role="USER")
        remote = User(email="remote@example.test", name="Remote", password_hash="x", role="USER")
        absent = User(email="absent@example.test", name="Absent", password_hash="x", role="USER")
        db.session.add_all((present, on_leave, remote, absent))
        db.session.flush()
        db.session.add_all((
            EmployeeFile(user_id=present.id, full_name_quad="Present"),
            EmployeeFile(user_id=on_leave.id, full_name_quad="On leave"),
            EmployeeFile(user_id=remote.id, full_name_quad="Remote"),
            EmployeeFile(user_id=absent.id, full_name_quad="Absent"),
        ))
        annual = HRLeaveType(code="ANNUAL", name_ar="إجازة سنوية", is_active=True)
        remote_schedule = WorkSchedule(
            name="عمل عن بُعد",
            kind="REMOTE",
            start_time="08:00",
            end_time="15:00",
        )
        db.session.add_all((annual, remote_schedule))
        db.session.flush()
        remote_plan = HRAttendanceSchedulePlan(
            user_id=remote.id,
            manager_user_id=remote.id,
            period_start="2026-09-14",
            period_end="2026-09-14",
            version_no=1,
            status="FINAL_APPROVED",
        )
        db.session.add(remote_plan)
        db.session.flush()
        db.session.add_all((
            AttendanceEvent(
                user_id=present.id,
                event_dt=datetime(2026, 9, 14, 8, 5),
                event_type="I",
            ),
            AttendanceDailySummary(
                user_id=present.id,
                day="2026-09-14",
                first_in=datetime(2026, 9, 14, 8, 5),
                status="OK",
            ),
            HRLeaveRequest(
                user_id=on_leave.id,
                leave_type_id=annual.id,
                start_date="2026-09-14",
                end_date="2026-09-14",
                status="APPROVED",
            ),
            HRAttendanceScheduleDay(
                plan_id=remote_plan.id,
                work_date="2026-09-14",
                day_type="REMOTE",
                schedule_id=remote_schedule.id,
            ),
        ))
        db.session.commit()

        rows = _attendance_daily_dashboard_rows(
            date(2026, 9, 14),
            date(2026, 9, 14),
        )
        rows_by_user_id = {row["user_id"]: row for row in rows}

        self.assertEqual(rows_by_user_id[present.id]["category"], "PRESENT")
        self.assertEqual(rows_by_user_id[present.id]["daily_employee_number"], 1)
        self.assertEqual(rows_by_user_id[on_leave.id]["category"], "LEAVE")
        self.assertEqual(rows_by_user_id[remote.id]["category"], "REMOTE")
        self.assertEqual(rows_by_user_id[absent.id]["category"], "ABSENT")
        self.assertEqual(rows_by_user_id[absent.id]["category_label"], "غائب")
        self.assertEqual(rows_by_user_id[absent.id]["status_badge_class"], "bg-danger")
        self.assertIsNone(rows_by_user_id[absent.id]["daily_employee_number"])

    def test_daily_attendance_query_excludes_explicit_absence_rows(self):
        present = User(email="present@example.test", name="Present", password_hash="x", role="USER")
        absent = User(email="absent@example.test", name="Absent", password_hash="x", role="USER")
        db.session.add_all((present, absent))
        db.session.flush()
        db.session.add_all((
            AttendanceDailySummary(
                user_id=present.id,
                day="2026-09-02",
                status="OK",
            ),
            AttendanceDailySummary(
                user_id=absent.id,
                day="2026-09-02",
                status="ABSENT",
            ),
        ))
        db.session.commit()

        rows = _attendance_daily_without_absences(
            AttendanceDailySummary.query
        ).all()

        self.assertEqual([row.user_id for row in rows], [present.id])


if __name__ == "__main__":
    unittest.main()
