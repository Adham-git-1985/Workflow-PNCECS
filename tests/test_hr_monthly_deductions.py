import unittest
import json
from datetime import date, datetime, timedelta

from flask import Flask
from flask_login import LoginManager, login_user, logout_user
from unittest.mock import patch
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from werkzeug.exceptions import Forbidden

from extensions import db
from models import (
    AttendanceDailySummary,
    AttendanceEvent,
    EmployeeFile,
    HRAttendanceDeductionConfig,
    HRAttendanceDeductionItem,
    HRAttendanceDeductionRun,
    HRAttendanceScheduleDay,
    HRAttendanceSchedulePlan,
    HRAttendanceSpecialCase,
    HRLeaveBalance,
    HRLeaveBalanceAdjustment,
    HRLeaveRolloverDecision,
    HRLeaveRequest,
    HRLeaveType,
    HROfficialMission,
    HRPermissionRequest,
    HRPermissionType,
    Notification,
    SystemSetting,
    User,
    UserPermission,
    WorkAssignment,
    WorkPolicy,
    WorkSchedule,
)
from portal.routes import (
    HR_LEAVE_BALANCES_MANAGE,
    HR_REPORTS_VIEW,
    _compensatory_leave_balance_error,
    _activate_due_leave_rollover_decisions,
    _annual_bucket_rows,
    _leave_balance_display_values,
    _leave_balance_consumption_deduction_rows,
    _leave_balance_usage_by_year,
    _leave_entitlement_days,
    _leave_rollover_rows,
    _save_leave_rollover_decision,
    _leave_used_days_as_of,
    _deduction_live_departure_summary,
    _deduction_pending_approval_summary,
    _notify_deduction_pending_users,
    _monthly_attendance_deduction_breakdown,
    _leave_deduction_components,
    _leave_deduction_policy_comparison,
    _leave_deduction_policy_snapshot_from_config,
    _deduction_full_day_minutes,
    _leave_deduction_carry_flags,
    _has_manual_deduction_operation,
    run_automatic_leave_deduction_cycle,
    _one_time_leave_error,
    hr_deduction_approve,
    hr_deduction_refresh,
    hr_deduction_reverse,
    hr_deduction_item_reverse,
    hr_deductions_run,
    hr_leave_balances,
)
from portal import portal_bp
from migrations.versions import h9i0j1k2l3m4_add_hr_deduction_details_and_reversal as deduction_migration
from migrations.versions import zzi9e0f1a2b3_add_employee_deduction_reversal as item_reversal_migration
from migrations.versions import z4a5b6c7d8e9_add_leave_balance_renewal_policy as renewal_policy_migration
from migrations.versions import z5a6b7c8d9e0_add_leave_rollover_decisions as rollover_decision_migration
from migrations.versions import z7a8b9c0d1e2_add_leave_rollover_extensions as rollover_extension_migration


class MonthlyAttendanceDeductionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="monthly-deduction-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)
        LoginManager(cls.app)
        cls.app.register_blueprint(portal_bp)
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

        self.user = User(
            email="deduction-employee@example.test",
            name="Deduction Employee",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        self.schedule = WorkSchedule(
            name="Seven hours",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            is_active=True,
        )
        self.policy = WorkPolicy(
            name="Fixed hybrid",
            days_policy="HYBRID_WEEKLY_QUOTA",
            hybrid_office_days=3,
            hybrid_remote_days=2,
            hybrid_selection_mode="FIXED",
            hybrid_fixed_days_mask=7,
            location_policy="HYBRID",
            is_active=True,
        )
        db.session.add_all((self.user, self.schedule, self.policy))
        db.session.flush()
        self.employee_file = EmployeeFile(
            user_id=self.user.id,
            timeclock_code="D-100",
            hire_date="2026-03-01",
        )
        db.session.add_all((
            self.employee_file,
            WorkAssignment(
                name="Employee hybrid assignment",
                schedule_id=self.schedule.id,
                policy_id=self.policy.id,
                target_type="USER",
                target_user_id=self.user.id,
                is_active=True,
            ),
            SystemSetting(key="HR_WEEKLY_HOLIDAYS_MASK", value="48"),
            SystemSetting(key="HR_DEFAULT_SCHEDULE_ID", value=str(self.schedule.id)),
        ))
        db.session.commit()

    def _add_normal_office_summaries(self):
        skipped = {"2026-03-09", "2026-03-10", "2026-03-11"}
        current_day = date(2026, 3, 1)
        while current_day <= date(2026, 3, 31):
            day_str = current_day.isoformat()
            if current_day.weekday() in {0, 1, 2} and day_str not in skipped:
                db.session.add(AttendanceDailySummary(
                    user_id=self.user.id,
                    day=day_str,
                    first_in=datetime.combine(current_day, datetime.min.time()).replace(hour=8),
                    last_out=datetime.combine(current_day, datetime.min.time()).replace(hour=15),
                    late_minutes=30 if day_str == "2026-03-02" else 0,
                    early_leave_minutes=20 if day_str == "2026-03-03" else 0,
                    work_minutes=420,
                    status="OK",
                ))
            current_day += timedelta(days=1)

    def test_policy_comparison_detects_legacy_draft_against_current_settings(self):
        config = HRAttendanceDeductionConfig(
            deduction_style="LATE_EARLY",
            hours_per_day=6.5,
            source_selection_json=json.dumps(["DEPARTURES", "LATE", "EARLY"]),
            leave_type_selection_json=json.dumps([]),
            deduction_sequence="LEAVE_ONLY",
            carry_method="LATE_EARLY_ONLY",
            permission_allowance_hours=6.0,
        )
        db.session.add(config)
        db.session.commit()

        comparison = _leave_deduction_policy_comparison(
            {
                "deduction_style": "AGGREGATE",
                "hours_per_day": 7.0,
                "permission_allowance_hours": 6.0,
                "deduction_sequence": "LEAVE_THEN_SALARY",
                "carry_method": "CARRY_TO_NEXT",
            },
            config,
        )

        self.assertTrue(comparison["mismatch"])
        self.assertEqual(comparison["applied"]["hours_per_day"], 7.0)
        self.assertEqual(comparison["current"]["hours_per_day"], 6.5)
        self.assertIn("LATE_EARLY", comparison["current"]["style"])

    def test_current_policy_snapshot_matches_current_settings(self):
        config = HRAttendanceDeductionConfig(
            deduction_style="LATE_EARLY",
            hours_per_day=6.5,
            source_selection_json=json.dumps(["DEPARTURES", "LATE", "EARLY"]),
            leave_type_selection_json=json.dumps([]),
            deduction_sequence="LEAVE_ONLY",
            carry_method="LATE_EARLY_ONLY",
            permission_allowance_hours=6.0,
        )
        db.session.add(config)
        db.session.commit()
        snapshot = _leave_deduction_policy_snapshot_from_config(
            config,
            2026,
            9,
        )

        comparison = _leave_deduction_policy_comparison(snapshot, config)

        self.assertFalse(comparison["mismatch"])
        self.assertEqual(snapshot["hours_per_day"], 6.5)
        self.assertEqual(snapshot["selected_sources"], ["DEPARTURES", "LATE", "EARLY"])
        self.assertEqual(snapshot["carry_policy"], "LATE_EARLY_ONLY")

    def test_legacy_chargeable_minutes_display_only_complete_days(self):
        item = HRAttendanceDeductionItem(chargeable_minutes=979)

        self.assertEqual(
            _deduction_full_day_minutes(
                item,
                {"hours_per_day": 7.0, "minutes_per_day": 420},
            ),
            840,
        )

    def test_current_grouped_policy_produces_complete_days_and_source_remainder(self):
        raw = {
            "permission_minutes": 747,
            "late_minutes": 209,
            "early_leave_minutes": 383,
            "absent_days": 0,
            "excluded_minutes": 0,
            "details": {"days": [], "departures": []},
        }
        with patch("portal.routes._monthly_attendance_deduction_breakdown", return_value=raw):
            result = _leave_deduction_components(
                self.user.id,
                2026,
                9,
                390,
                ["DEPARTURES", "LATE", "EARLY"],
                "LATE_EARLY",
                carry_policy="LATE_EARLY_ONLY",
            )

        self.assertEqual(result["chargeable_minutes"], 780)
        self.assertEqual(result["deduction_days"], 2)
        self.assertEqual(result["remainder_minutes"], 202)
        self.assertEqual(result["carry_out"], {"DEPARTURES": 0, "LATE": 0, "EARLY": 202})

    def test_schedule_absence_review_finds_missing_published_work_day_without_auto_charging(self):
        plan = HRAttendanceSchedulePlan(
            user_id=self.user.id,
            period_start="2026-09-01",
            period_end="2026-09-07",
            version_no=1,
            status="FINAL_APPROVED",
            request_type="BASELINE",
        )
        db.session.add(plan)
        db.session.flush()
        for day_text, day_type in (
            ("2026-09-01", "WORK"),
            ("2026-09-03", "WORK"),
            ("2026-09-02", "OFF"),
            ("2026-09-04", "OFF"),
            ("2026-09-05", "OFF"),
            ("2026-09-06", "OFF"),
            ("2026-09-07", "OFF"),
        ):
            db.session.add(HRAttendanceScheduleDay(
                plan_id=plan.id,
                work_date=day_text,
                day_type=day_type,
                schedule_id=self.schedule.id if day_type == "WORK" else None,
                start_time="08:00" if day_type == "WORK" else None,
                end_time="15:00" if day_type == "WORK" else None,
            ))
        closing_plan = HRAttendanceSchedulePlan(
            user_id=self.user.id,
            period_start="2026-09-08",
            period_end="2026-09-14",
            version_no=1,
            status="FINAL_APPROVED",
            request_type="BASELINE",
        )
        db.session.add(closing_plan)
        db.session.flush()
        for offset in range(7):
            work_day = date(2026, 9, 8) + timedelta(days=offset)
            db.session.add(HRAttendanceScheduleDay(
                plan_id=closing_plan.id,
                work_date=work_day.isoformat(),
                day_type="OFF",
            ))
        db.session.add_all((
            AttendanceDailySummary(
                user_id=self.user.id,
                day="2026-09-01",
                first_in=datetime(2026, 9, 1, 8),
                last_out=datetime(2026, 9, 1, 15),
                status="OK",
            ),
        ))
        db.session.commit()

        raw = {
            "permission_minutes": 0,
            "late_minutes": 0,
            "early_leave_minutes": 0,
            "absent_days": 0,
            "excluded_minutes": 0,
            "details": {"days": [], "departures": []},
        }
        with patch("portal.routes._monthly_attendance_deduction_breakdown", return_value=raw):
            review = _leave_deduction_components(
                self.user.id,
                2026,
                9,
                390,
                ["DEPARTURES"],
                schedule_absence_review=True,
            )
            selected = _leave_deduction_components(
                self.user.id,
                2026,
                9,
                390,
                ["DEPARTURES"],
                schedule_absence_review=True,
                selected_schedule_absence_days=["2026-09-03"],
            )

        self.assertEqual(review["schedule_absence_summary"]["scheduled_work_days"], 2)
        self.assertEqual(review["schedule_absence_summary"]["attended_work_days"], 1)
        self.assertEqual(review["schedule_absence_summary"]["missing_candidate_days"], 1)
        self.assertEqual(review["schedule_absence_candidates"][0]["day"], "2026-09-03")
        self.assertEqual(review["deduction_days"], 0)
        self.assertEqual(selected["selected_schedule_absence_days"], ["2026-09-03"])
        self.assertEqual(selected["deduction_days"], 1)
        self.assertEqual(selected["chargeable_minutes"], 390)

    def test_schedule_absence_review_excludes_approved_leave(self):
        plan = HRAttendanceSchedulePlan(
            user_id=self.user.id,
            period_start="2026-09-01",
            period_end="2026-09-07",
            version_no=1,
            status="FINAL_APPROVED",
            request_type="BASELINE",
        )
        sick = HRLeaveType(code="SCHEDULE_SICK", name_ar="إجازة مرضية", is_active=True)
        db.session.add_all((plan, sick))
        db.session.flush()
        for day_text, day_type in (
            ("2026-09-01", "WORK"),
            ("2026-09-02", "OFF"),
            ("2026-09-03", "OFF"),
            ("2026-09-04", "OFF"),
            ("2026-09-05", "OFF"),
            ("2026-09-06", "OFF"),
            ("2026-09-07", "OFF"),
        ):
            db.session.add(HRAttendanceScheduleDay(
                plan_id=plan.id,
                work_date=day_text,
                day_type=day_type,
                schedule_id=self.schedule.id if day_type == "WORK" else None,
            ))
        closing_plan = HRAttendanceSchedulePlan(
            user_id=self.user.id,
            period_start="2026-09-08",
            period_end="2026-09-14",
            version_no=1,
            status="FINAL_APPROVED",
            request_type="BASELINE",
        )
        db.session.add(closing_plan)
        db.session.flush()
        for offset in range(7):
            work_day = date(2026, 9, 8) + timedelta(days=offset)
            db.session.add(HRAttendanceScheduleDay(
                plan_id=closing_plan.id,
                work_date=work_day.isoformat(),
                day_type="OFF",
            ))
        db.session.add(HRLeaveRequest(
            user_id=self.user.id,
            leave_type_id=sick.id,
            start_date="2026-09-01",
            end_date="2026-09-01",
            days=1,
            status="APPROVED",
        ))
        db.session.commit()

        raw = {
            "permission_minutes": 0,
            "late_minutes": 0,
            "early_leave_minutes": 0,
            "absent_days": 0,
            "excluded_minutes": 0,
            "details": {"days": [], "departures": []},
        }
        with patch("portal.routes._monthly_attendance_deduction_breakdown", return_value=raw):
            result = _leave_deduction_components(
                self.user.id,
                2026,
                9,
                390,
                ["DEPARTURES"],
                schedule_absence_review=True,
            )

        self.assertEqual(result["schedule_absence_candidates"], [])
        self.assertEqual(result["schedule_absence_summary"]["excused_work_days"], 1)

    def test_late_and_early_can_complete_a_day_without_combining_departures(self):
        raw = {
            "permission_minutes": 180,
            "late_minutes": 200,
            "early_leave_minutes": 300,
            "absent_days": 0,
            "excluded_minutes": 0,
            "details": {"days": [], "departures": []},
        }
        with patch("portal.routes._monthly_attendance_deduction_breakdown", return_value=raw):
            result = _leave_deduction_components(
                self.user.id,
                2026,
                3,
                420,
                ["DEPARTURES", "LATE", "EARLY"],
                "LATE_EARLY",
                carry_departures=True,
                carry_late=False,
                carry_early=True,
                carry_in={"DEPARTURES": 0, "LATE": 0, "EARLY": 0},
            )

        self.assertEqual(result["deduction_days"], 1)
        self.assertEqual(result["consumed"], {"DEPARTURES": 0, "LATE": 200, "EARLY": 220})
        self.assertEqual(result["carry_out"], {"DEPARTURES": 180, "LATE": 0, "EARLY": 80})
        self.assertEqual(result["details"]["deduction_style"], "LATE_EARLY")
        self.assertIn("التأخير + الخروج المبكر", result["details"]["formula"])

    def test_grouped_fraction_carry_policy_selects_requested_buckets(self):
        raw = {
            "permission_minutes": 180,
            "late_minutes": 200,
            "early_leave_minutes": 300,
            "absent_days": 0,
            "excluded_minutes": 0,
            "details": {"days": [], "departures": []},
        }
        expected = {
            "DEPARTURES_ONLY": {"DEPARTURES": 180, "LATE": 0, "EARLY": 0},
            "LATE_EARLY_ONLY": {"DEPARTURES": 0, "LATE": 0, "EARLY": 80},
            "ALL": {"DEPARTURES": 180, "LATE": 0, "EARLY": 80},
            "NONE": {"DEPARTURES": 0, "LATE": 0, "EARLY": 0},
        }
        for policy, expected_carry in expected.items():
            flags = _leave_deduction_carry_flags(policy)
            with patch("portal.routes._monthly_attendance_deduction_breakdown", return_value=raw):
                result = _leave_deduction_components(
                    self.user.id,
                    2026,
                    3,
                    420,
                    ["DEPARTURES", "LATE", "EARLY"],
                    "LATE_EARLY",
                    carry_departures=flags["DEPARTURES"],
                    carry_late=flags["LATE"],
                    carry_early=flags["EARLY"],
                    carry_in={"DEPARTURES": 0, "LATE": 0, "EARLY": 0},
                )

            self.assertEqual(result["deduction_days"], 1)
            self.assertEqual(result["carry_policy"], policy)
            self.assertEqual(result["details"]["carry_policy"], policy)
            self.assertEqual(result["carry_out"], expected_carry)

    def test_grouped_fraction_is_read_from_previous_final_cycle(self):
        previous_run = HRAttendanceDeductionRun(
            year=2026,
            month=2,
            status="FINAL",
            execution_mode="MANUAL",
        )
        db.session.add(previous_run)
        db.session.flush()
        db.session.add(HRAttendanceDeductionItem(
            run_id=previous_run.id,
            user_id=self.user.id,
            carry_departure_minutes=60,
            carry_late_minutes=0,
            carry_early_leave_minutes=0,
            details_json=json.dumps({
                "source_summary": {
                    "DEPARTURES": {"carry_out_minutes": 60},
                },
            }),
        ))
        db.session.commit()

        raw = {
            "permission_minutes": 360,
            "late_minutes": 0,
            "early_leave_minutes": 0,
            "absent_days": 0,
            "excluded_minutes": 0,
            "details": {"days": [], "departures": []},
        }
        with patch("portal.routes._monthly_attendance_deduction_breakdown", return_value=raw):
            result = _leave_deduction_components(
                self.user.id,
                2026,
                3,
                420,
                ["DEPARTURES", "LATE", "EARLY"],
                "LATE_EARLY",
                carry_policy="DEPARTURES_ONLY",
            )

        self.assertEqual(result["carry_in"], {"DEPARTURES": 60, "LATE": 0, "EARLY": 0})
        self.assertEqual(result["deduction_days"], 1)
        self.assertEqual(result["carry_out"], {"DEPARTURES": 0, "LATE": 0, "EARLY": 0})

    def test_automatic_cycle_cannot_run_before_a_manual_cycle(self):
        config = HRAttendanceDeductionConfig(automatic_enabled=True)
        db.session.add(config)
        db.session.commit()

        self.assertFalse(_has_manual_deduction_operation())
        self.assertEqual(run_automatic_leave_deduction_cycle(), 0)

        db.session.refresh(config)
        self.assertFalse(config.automatic_enabled)
        self.assertEqual(HRAttendanceDeductionRun.query.count(), 0)

    def test_automatic_cycle_waits_for_pending_permission_decision(self):
        config = HRAttendanceDeductionConfig(automatic_enabled=True)
        permission_type = HRPermissionType(
            code="AUTO_PENDING",
            name_ar="مغادرة بانتظار الاعتماد",
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        manual_run = HRAttendanceDeductionRun(
            year=2026,
            month=3,
            status="FINAL",
            execution_mode="MANUAL",
        )
        db.session.add_all((config, permission_type, manual_run))
        db.session.flush()
        db.session.add(HRPermissionRequest(
            user_id=self.user.id,
            permission_type_id=permission_type.id,
            day="2026-03-10",
            from_time="10:00",
            to_time="11:00",
            status="SUBMITTED",
        ))
        db.session.commit()

        with patch("portal.routes.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 4, 16)
            result = run_automatic_leave_deduction_cycle()

        self.assertEqual(result, 0)
        self.assertEqual(
            HRAttendanceDeductionRun.query.filter_by(execution_mode="AUTO").count(),
            0,
        )
        db.session.refresh(config)
        self.assertFalse(config.automatic_last_period)

    def test_monthly_breakdown_applies_remote_mission_sick_and_special_exclusions(self):
        self._add_normal_office_summaries()
        sick_leave_type = HRLeaveType(
            code="SICK",
            name_ar="إجازة مرضية",
            deduct_from_balance=False,
            is_active=True,
        )
        personal_permission = HRPermissionType(
            code="PERSONAL",
            name_ar="مغادرة شخصية",
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        sick_permission = HRPermissionType(
            code="SICK",
            name_ar="مغادرة مرضية",
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        official_permission = HRPermissionType(
            code="OFFICIAL",
            name_ar="مغادرة رسمية",
            counts_as_work=True,
            deduct_from_allowance=True,
        )
        db.session.add_all((sick_leave_type, personal_permission, sick_permission, official_permission))
        db.session.flush()
        db.session.add_all((
            HROfficialMission(
                user_id=self.user.id,
                title="مهمة الوزارة",
                start_day="2026-03-09",
                end_day="2026-03-09",
            ),
            HRLeaveRequest(
                user_id=self.user.id,
                leave_type_id=sick_leave_type.id,
                start_date="2026-03-10",
                end_date="2026-03-10",
                status="APPROVED",
            ),
            HRPermissionRequest(
                user_id=self.user.id,
                permission_type_id=personal_permission.id,
                day="2026-03-02",
                from_time="10:00",
                to_time="12:00",
                status="APPROVED",
            ),
            HRPermissionRequest(
                user_id=self.user.id,
                permission_type_id=sick_permission.id,
                day="2026-03-03",
                from_time="10:00",
                to_time="12:00",
                status="APPROVED",
            ),
            HRPermissionRequest(
                user_id=self.user.id,
                permission_type_id=official_permission.id,
                day="2026-03-04",
                from_time="10:00",
                to_time="11:00",
                status="APPROVED",
            ),
            HRAttendanceSpecialCase(
                user_id=self.user.id,
                day="2026-03-03",
                day_to="2026-03-03",
                kind="EXCEPTION",
                field="EARLY_EXIT",
                applied=True,
                approval_status="APPROVED",
            ),
        ))
        db.session.commit()

        result = _monthly_attendance_deduction_breakdown(
            self.user.id,
            2026,
            3,
            minutes_per_day=420,
            allowance_minutes=60,
        )

        self.assertEqual(result["late_minutes"], 30)
        self.assertEqual(result["early_leave_minutes"], 0)
        self.assertEqual(result["absent_days"], 1)
        self.assertEqual(result["permission_minutes"], 120)
        self.assertEqual(result["chargeable_minutes"], 510)
        self.assertGreater(result["details"]["summary"]["remote_days"], 0)
        self.assertEqual(result["details"]["summary"]["mission_days"], 1)
        self.assertEqual(result["details"]["summary"]["approved_leave_days"], 1)

        departure_reasons = {
            row["permission_name"]: row["exclusion_code"]
            for row in result["details"]["departures"]
        }
        self.assertEqual(departure_reasons["مغادرة مرضية"], "EXEMPT_PERMISSION_TYPE")
        self.assertEqual(departure_reasons["مغادرة رسمية"], "OFFICIAL_DEPARTURE")

    def test_attended_remote_day_uses_its_attendance_and_departure_sources(self):
        personal_permission = HRPermissionType(
            code="PERSONAL_REMOTE",
            name_ar="مغادرة شخصية",
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        db.session.add(personal_permission)
        db.session.flush()
        # Thursday is a remote day for the fixed Mon-Wed office mask in this
        # test. A real attendance result must still contribute its late,
        # early-leave, and approved-departure minutes to the deduction.
        db.session.add_all((
            AttendanceDailySummary(
                user_id=self.user.id,
                day="2026-03-05",
                first_in=datetime(2026, 3, 5, 8, 30),
                last_out=datetime(2026, 3, 5, 14, 40),
                late_minutes=30,
                early_leave_minutes=20,
                work_minutes=370,
                status="OK",
            ),
            HRPermissionRequest(
                user_id=self.user.id,
                permission_type_id=personal_permission.id,
                day="2026-03-05",
                from_time="10:00",
                to_time="11:00",
                status="APPROVED",
            ),
        ))
        db.session.commit()

        result = _monthly_attendance_deduction_breakdown(
            self.user.id,
            2026,
            3,
            minutes_per_day=420,
            allowance_minutes=0,
        )

        remote_day = next(row for row in result["details"]["days"] if row["day"] == "2026-03-05")
        remote_departure = next(row for row in result["details"]["departures"] if row["day"] == "2026-03-05")
        self.assertEqual(remote_day["classification"], "REMOTE")
        self.assertEqual(remote_day["exclusion_code"], "")
        self.assertEqual(remote_day["chargeable_minutes"], 50)
        self.assertEqual(remote_departure["exclusion_code"], "")
        self.assertEqual(remote_departure["chargeable_minutes"], 60)
        live = _deduction_live_departure_summary(
            [self.user.id],
            "2026-03-01",
            "2026-03-31",
        )
        self.assertEqual(live[self.user.id]["count"], 1)
        self.assertEqual(live[self.user.id]["minutes"], 60)

    def test_breakdown_recomputes_stale_summary_with_grace_as_threshold(self):
        self.schedule.grace_minutes = 15
        self.schedule.start_grace_minutes = 15
        self.schedule.end_grace_minutes = 15
        day = "2026-03-02"
        db.session.add_all((
            # This is the old cached result: 20 minutes early minus the
            # 15-minute grace period.
            AttendanceDailySummary(
                user_id=self.user.id,
                day=day,
                first_in=datetime(2026, 3, 2, 8, 12),
                last_out=datetime(2026, 3, 2, 14, 40),
                early_leave_minutes=5,
                work_minutes=388,
                status="OK",
            ),
            AttendanceEvent(
                user_id=self.user.id,
                event_dt=datetime(2026, 3, 2, 8, 12),
                event_type="IN",
            ),
            AttendanceEvent(
                user_id=self.user.id,
                event_dt=datetime(2026, 3, 2, 14, 40),
                event_type="OUT",
            ),
        ))
        db.session.commit()

        result = _monthly_attendance_deduction_breakdown(
            self.user.id,
            2026,
            3,
            minutes_per_day=420,
            allowance_minutes=0,
        )

        day_detail = next(row for row in result["details"]["days"] if row["day"] == day)
        self.assertEqual(day_detail["early_minutes"], 20)
        self.assertEqual(result["early_leave_minutes"], 20)
        self.assertEqual(result["details"]["attendance_calculation_version"], 2)

    def test_preview_reports_pending_permissions_separately_from_approved_sources(self):
        permission_type = HRPermissionType(
            code="PENDING_PREVIEW",
            name_ar="مغادرة قيد الاعتماد",
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        db.session.add(permission_type)
        db.session.flush()
        db.session.add(HRPermissionRequest(
            user_id=self.user.id,
            permission_type_id=permission_type.id,
            day="2026-03-10",
            from_time="10:00",
            to_time="11:30",
            status="SUBMITTED",
        ))
        db.session.commit()

        pending = _deduction_pending_approval_summary(
            [self.user.id],
            "2026-03-01",
            "2026-03-31",
        )
        self.assertEqual(pending[self.user.id]["permission_count"], 1)
        self.assertEqual(pending[self.user.id]["permission_minutes"], 90)
        self.assertEqual(pending[self.user.id]["requests"][0]["minutes"], 90)
        self.assertEqual(pending[self.user.id]["requests"][0]["status"], "SUBMITTED")
        breakdown = _monthly_attendance_deduction_breakdown(
            self.user.id,
            2026,
            3,
            minutes_per_day=390,
            allowance_minutes=0,
        )
        pending_departure = breakdown["details"]["departures"][0]
        self.assertEqual(pending_departure["approval_status"], "SUBMITTED")
        self.assertEqual(pending_departure["exclusion_code"], "PENDING_APPROVAL")
        self.assertEqual(pending_departure["eligible_minutes"], 0)
        self.assertEqual(breakdown["permission_minutes"], 0)
        self.assertNotIn(self.user.id, _deduction_live_departure_summary(
            [self.user.id],
            "2026-03-01",
            "2026-03-31",
        ))

    def test_manual_approval_is_blocked_until_pending_permission_is_resolved(self):
        permission_type = HRPermissionType(
            code="PENDING_BLOCK",
            name_ar="مغادرة معلقة",
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        admin = User(
            email="pending-block-admin@example.test",
            name="Pending Block Admin",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        run = HRAttendanceDeductionRun(
            year=2026,
            month=3,
            status="DRAFT",
            config_snapshot_json=json.dumps({
                "policy_version": 2,
                "hours_per_day": 6.5,
                "selected_sources": ["DEPARTURES"],
                "deduction_sequence": "LEAVE_ONLY",
            }),
        )
        db.session.add_all((permission_type, admin, run))
        db.session.flush()
        db.session.add_all((
            HRAttendanceDeductionItem(
                run_id=run.id,
                user_id=self.user.id,
                chargeable_minutes=90,
                details_json=json.dumps({}, ensure_ascii=False),
            ),
            HRPermissionRequest(
                user_id=self.user.id,
                permission_type_id=permission_type.id,
                day="2026-03-10",
                from_time="10:00",
                to_time="11:30",
                status="SUBMITTED",
            ),
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/deductions/{run.id}/approve",
            method="POST",
        ):
            login_user(admin)
            response = hr_deduction_approve(run.id)
            logout_user()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(run.status, "DRAFT")
        self.assertEqual(HRAttendanceDeductionRun.query.filter_by(status="FINAL").count(), 0)

    def test_manual_approval_processes_safe_employees_and_separates_pending_ones(self):
        second_user = User(
            email="deduction-safe@example.test",
            name="Safe Employee",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        permission_type = HRPermissionType(
            code="PENDING_PARTIAL",
            name_ar="Ù…ØºØ§Ø¯Ø±Ø© Ù…Ø¹Ù„Ù‚Ø©",
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        admin = User(
            email="partial-admin@example.test",
            name="Partial Admin",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        db.session.add_all((
            second_user,
            permission_type,
            admin,
        ))
        db.session.flush()
        db.session.add(EmployeeFile(
            user_id=second_user.id,
            timeclock_code="D-200",
            hire_date="2026-03-01",
        ))
        run = HRAttendanceDeductionRun(
            year=2026,
            month=3,
            status="DRAFT",
            config_snapshot_json=json.dumps({
                "policy_version": 2,
                "hours_per_day": 6.5,
                "selected_sources": ["DEPARTURES"],
                "deduction_sequence": "LEAVE_ONLY",
            }),
        )
        db.session.add(run)
        db.session.flush()
        db.session.add_all((
            HRAttendanceDeductionItem(
                run_id=run.id,
                user_id=self.user.id,
                chargeable_minutes=90,
                details_json=json.dumps({}, ensure_ascii=False),
            ),
            HRAttendanceDeductionItem(
                run_id=run.id,
                user_id=second_user.id,
                chargeable_minutes=90,
                details_json=json.dumps({}, ensure_ascii=False),
            ),
            HRPermissionRequest(
                user_id=self.user.id,
                permission_type_id=permission_type.id,
                day="2026-03-10",
                from_time="10:00",
                to_time="11:30",
                status="SUBMITTED",
            ),
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/deductions/{run.id}/approve",
            method="POST",
        ):
            login_user(admin)
            first_response = hr_deduction_approve(run.id)
            logout_user()

        self.assertEqual(first_response.status_code, 302)
        db.session.expire_all()
        original = db.session.get(HRAttendanceDeductionRun, run.id)
        blocked_runs = [
            row for row in HRAttendanceDeductionRun.query.all()
            if row.id != original.id
        ]
        self.assertEqual(original.status, "DRAFT")
        self.assertEqual(len(blocked_runs), 1)
        self.assertEqual({item.user_id for item in original.items}, {second_user.id})
        self.assertEqual({item.user_id for item in blocked_runs[0].items}, {self.user.id})
        self.assertEqual(blocked_runs[0].status, "DRAFT")

        with self.app.test_request_context(
            f"/portal/hr/deductions/{original.id}/approve",
            method="POST",
        ):
            login_user(admin)
            second_response = hr_deduction_approve(original.id)
            logout_user()

        self.assertEqual(second_response.status_code, 302)
        db.session.expire_all()
        self.assertEqual(
            db.session.get(HRAttendanceDeductionRun, original.id).status,
            "FINAL",
        )
        blocked = db.session.get(HRAttendanceDeductionRun, blocked_runs[0].id)
        self.assertEqual(blocked.status, "DRAFT")
        self.assertEqual(
            _deduction_pending_approval_summary(
                [self.user.id], "2026-03-01", "2026-03-31"
            )[self.user.id]["permission_count"],
            1,
        )

    def test_automatic_cycle_processes_safe_batch_then_appends_resolved_employee(self):
        second_user = User(
            email="automatic-safe@example.test",
            name="Automatic Safe Employee",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        hr_admin = User(
            email="automatic-hr@example.test",
            name="Automatic HR",
            password_hash="not-used",
            role="HR",
        )
        permission_type = HRPermissionType(
            code="AUTO_PARTIAL_PENDING",
            name_ar="Ù…ØºØ§Ø¯Ø±Ø© Ù…Ø¹Ù„Ù‚Ø©",
            counts_as_work=False,
            deduct_from_allowance=True,
        )
        config = HRAttendanceDeductionConfig(
            automatic_enabled=True,
            source_selection_json=json.dumps(["DEPARTURES"]),
        )
        manual_run = HRAttendanceDeductionRun(
            year=2026,
            month=2,
            status="FINAL",
            execution_mode="MANUAL",
        )
        db.session.add_all((
            second_user,
            hr_admin,
            permission_type,
            config,
            manual_run,
        ))
        db.session.flush()
        db.session.add_all((
            EmployeeFile(
                user_id=second_user.id,
                timeclock_code="D-201",
                hire_date="2026-03-01",
            ),
            HRPermissionRequest(
                user_id=self.user.id,
                permission_type_id=permission_type.id,
                day="2026-03-10",
                from_time="10:00",
                to_time="11:00",
                status="SUBMITTED",
            ),
        ))
        db.session.commit()

        with patch("portal.routes.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 4, 16)
            mocked_datetime.utcnow.return_value = datetime(2026, 4, 16)
            mocked_datetime.strptime.side_effect = datetime.strptime
            mocked_datetime.combine.side_effect = datetime.combine
            mocked_datetime.fromisoformat.side_effect = datetime.fromisoformat
            mocked_datetime.min = datetime.min
            first_result = run_automatic_leave_deduction_cycle()
        self.assertEqual(first_result, 1)
        auto_run = HRAttendanceDeductionRun.query.filter_by(execution_mode="AUTO").one()
        self.assertEqual({item.user_id for item in auto_run.items}, {second_user.id})
        db.session.refresh(config)
        self.assertFalse(config.automatic_last_period)
        first_pending_notice_count = Notification.query.filter_by(user_id=hr_admin.id).count()
        self.assertEqual(first_pending_notice_count, 1)
        self.assertEqual(
            Notification.query.filter_by(
                user_id=self.user.id,
                type="HR_DEDUCTION_FINAL",
            ).count(),
            0,
        )

        with patch("portal.routes.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 4, 16)
            mocked_datetime.utcnow.return_value = datetime(2026, 4, 16)
            mocked_datetime.strptime.side_effect = datetime.strptime
            mocked_datetime.combine.side_effect = datetime.combine
            mocked_datetime.fromisoformat.side_effect = datetime.fromisoformat
            mocked_datetime.min = datetime.min
            self.assertEqual(run_automatic_leave_deduction_cycle(), 0)
        self.assertEqual(
            Notification.query.filter_by(user_id=hr_admin.id).count(),
            first_pending_notice_count,
        )

        pending_request = HRPermissionRequest.query.filter_by(user_id=self.user.id).one()
        pending_request.status = "APPROVED"
        db.session.commit()
        with patch("portal.routes.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 4, 16)
            mocked_datetime.utcnow.return_value = datetime(2026, 4, 16)
            mocked_datetime.strptime.side_effect = datetime.strptime
            mocked_datetime.combine.side_effect = datetime.combine
            mocked_datetime.fromisoformat.side_effect = datetime.fromisoformat
            mocked_datetime.min = datetime.min
            second_result = run_automatic_leave_deduction_cycle()
        self.assertEqual(second_result, 1)
        db.session.expire_all()
        auto_run = HRAttendanceDeductionRun.query.filter_by(execution_mode="AUTO").one()
        self.assertEqual(auto_run.status, "FINAL")
        self.assertEqual(
            {item.user_id for item in auto_run.items},
            {self.user.id, second_user.id},
        )
        db.session.refresh(config)
        self.assertEqual(config.automatic_last_period, "2026-03")

    def test_balance_correction_and_reversal_recalculate_remaining_balance(self):
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            deduct_from_balance=True,
            is_active=True,
        )
        db.session.add(leave_type)
        db.session.flush()
        db.session.add(HRLeaveBalance(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
            year=2026,
            total_days=10,
        ))
        db.session.add(HRLeaveBalanceAdjustment(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
            year=2026,
            days_delta=2.0,
            reason="تصحيح قرار إداري",
            created_by_id=self.user.id,
        ))
        run = HRAttendanceDeductionRun(year=2026, month=3, status="FINAL")
        db.session.add(run)
        db.session.flush()
        db.session.add(HRAttendanceDeductionItem(
            run_id=run.id,
            user_id=self.user.id,
            deduction_leave_type_id=leave_type.id,
            leave_deduction_days=3.0,
        ))
        db.session.commit()

        entitlement = _leave_entitlement_days(self.user.id, leave_type, 2026)
        used = _leave_used_days_as_of(self.user.id, leave_type.id, 2026, date(2026, 12, 31))
        self.assertEqual(entitlement, 12.0)
        self.assertEqual(used, 3.0)
        self.assertEqual(entitlement - used, 9.0)

        run.status = "REVERSED"
        db.session.commit()
        used_after_reversal = _leave_used_days_as_of(
            self.user.id,
            leave_type.id,
            2026,
            date(2026, 12, 31),
        )
        self.assertEqual(used_after_reversal, 0.0)
        self.assertEqual(entitlement - used_after_reversal, 12.0)

    def test_consumption_details_include_final_attendance_deduction_days(self):
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="Ø¥Ø¬Ø§Ø²Ø© Ø³Ù†ÙˆÙŠØ©",
            deduct_from_balance=True,
            day_count_basis="CALENDAR_DAYS",
            is_active=True,
        )
        db.session.add(leave_type)
        db.session.flush()
        db.session.add(HRLeaveBalance(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
            year=2026,
            total_days=10,
        ))
        db.session.add(HRLeaveRequest(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
            start_date="2026-09-30",
            end_date="2026-09-30",
            days=1,
            status="APPROVED",
        ))
        run = HRAttendanceDeductionRun(year=2026, month=8, status="FINAL")
        db.session.add(run)
        db.session.flush()
        db.session.add(HRAttendanceDeductionItem(
            run_id=run.id,
            user_id=self.user.id,
            deduction_leave_type_id=leave_type.id,
            leave_deduction_days=5.0,
        ))
        db.session.commit()

        details = _leave_balance_consumption_deduction_rows(
            self.user.id,
            leave_type,
            2026,
        )
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0]["days"], 5.0)
        self.assertEqual(
            _leave_used_days_as_of(
                self.user.id,
                leave_type.id,
                2026,
                date(2026, 12, 31),
            ),
            6.0,
        )

    def test_reverse_action_requires_reason_and_restores_balance_effect(self):
        admin = User(
            email="deduction-admin@example.test",
            name="Deduction Admin",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            deduct_from_balance=True,
            is_active=True,
        )
        db.session.add_all((admin, leave_type))
        db.session.flush()
        db.session.add(HRLeaveBalance(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
            year=2026,
            total_days=10,
        ))
        run = HRAttendanceDeductionRun(year=2026, month=3, status="FINAL")
        db.session.add(run)
        db.session.flush()
        db.session.add(HRAttendanceDeductionItem(
            run_id=run.id,
            user_id=self.user.id,
            deduction_leave_type_id=leave_type.id,
            leave_deduction_days=2.0,
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/deductions/{run.id}/reverse",
            method="POST",
            data={"reversal_note": "إجازة معتمدة بأثر رجعي"},
        ):
            login_user(admin)
            response = hr_deduction_reverse(run.id)
            logout_user()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(run.status, "REVERSED")
        self.assertEqual(run.reversal_note, "إجازة معتمدة بأثر رجعي")
        self.assertEqual(
            _leave_used_days_as_of(self.user.id, leave_type.id, 2026, date(2026, 12, 31)),
            0.0,
        )

    def test_reverse_action_can_target_one_employee_without_reversing_the_run(self):
        second_user = User(
            email="deduction-second-employee@example.test",
            name="Second Deduction Employee",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        admin = User(
            email="partial-reversal-admin@example.test",
            name="Partial Reversal Admin",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            deduct_from_balance=True,
            is_active=True,
        )
        db.session.add_all((second_user, admin, leave_type))
        db.session.flush()
        db.session.add_all((
            HRLeaveBalance(
                user_id=self.user.id,
                leave_type_id=leave_type.id,
                year=2026,
                total_days=10,
            ),
            HRLeaveBalance(
                user_id=second_user.id,
                leave_type_id=leave_type.id,
                year=2026,
                total_days=10,
            ),
        ))
        run = HRAttendanceDeductionRun(year=2026, month=3, status="FINAL")
        db.session.add(run)
        db.session.flush()
        first_item = HRAttendanceDeductionItem(
            run_id=run.id,
            user_id=self.user.id,
            deduction_leave_type_id=leave_type.id,
            leave_deduction_days=2.0,
            salary_deduction_days=1.0,
            amount=1.0,
            chargeable_minutes=780,
        )
        second_item = HRAttendanceDeductionItem(
            run_id=run.id,
            user_id=second_user.id,
            deduction_leave_type_id=leave_type.id,
            leave_deduction_days=1.0,
            salary_deduction_days=0.0,
            chargeable_minutes=390,
        )
        db.session.add_all((first_item, second_item))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/deductions/{run.id}/items/{first_item.id}/reverse",
            method="POST",
            data={"reversal_note": "إجازة معتمدة للموظف الأول"},
        ):
            login_user(admin)
            response = hr_deduction_item_reverse(run.id, first_item.id)
            logout_user()

        self.assertEqual(response.status_code, 302)
        db.session.expire_all()
        original_run = db.session.get(HRAttendanceDeductionRun, run.id)
        reversed_item = db.session.get(HRAttendanceDeductionItem, first_item.id)
        remaining_item = db.session.get(HRAttendanceDeductionItem, second_item.id)
        self.assertEqual(original_run.status, "FINAL")
        self.assertIsNotNone(reversed_item.reversed_at)
        self.assertEqual(reversed_item.reversal_note, "إجازة معتمدة للموظف الأول")
        self.assertIsNone(remaining_item.reversed_at)
        self.assertEqual(
            _leave_used_days_as_of(self.user.id, leave_type.id, 2026, date(2026, 12, 31)),
            0.0,
        )
        self.assertEqual(
            _leave_used_days_as_of(second_user.id, leave_type.id, 2026, date(2026, 12, 31)),
            1.0,
        )
        item_reversal_runs = HRAttendanceDeductionRun.query.filter_by(
            reversal_of_run_id=run.id,
            operation_type="ITEM_REVERSAL",
        ).all()
        self.assertEqual(len(item_reversal_runs), 1)
        self.assertEqual(len(item_reversal_runs[0].items), 1)
        self.assertEqual(item_reversal_runs[0].items[0].user_id, self.user.id)
        self.assertEqual(item_reversal_runs[0].items[0].leave_deduction_days, -2.0)

        # Reversing the remaining cycle must not create a second reversal for
        # the employee that was already reversed individually.
        with self.app.test_request_context(
            f"/portal/hr/deductions/{run.id}/reverse",
            method="POST",
            data={"reversal_note": "تصحيح شامل لباقي الدورة"},
        ):
            login_user(admin)
            response = hr_deduction_reverse(run.id)
            logout_user()

        self.assertEqual(response.status_code, 302)
        db.session.expire_all()
        original_run = db.session.get(HRAttendanceDeductionRun, run.id)
        self.assertEqual(original_run.status, "REVERSED")
        full_reversal_runs = HRAttendanceDeductionRun.query.filter_by(
            reversal_of_run_id=run.id,
            operation_type="REVERSAL",
        ).all()
        self.assertEqual(len(full_reversal_runs), 1)
        self.assertEqual(
            {row.user_id for row in full_reversal_runs[0].items},
            {second_user.id},
        )
        self.assertEqual(
            _leave_used_days_as_of(second_user.id, leave_type.id, 2026, date(2026, 12, 31)),
            0.0,
        )

    def test_balance_correction_action_records_audited_adjustment(self):
        admin = User(
            email="balance-admin@example.test",
            name="Balance Admin",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            deduct_from_balance=True,
            is_active=True,
        )
        db.session.add_all((admin, leave_type))
        db.session.flush()
        db.session.add(HRLeaveBalance(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
            year=2026,
            total_days=10,
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            method="POST",
            data={
                "action": "SET_ANNUAL_CURRENT_YEAR_LIMIT",
                "user_id": str(self.user.id),
                "year": "2026",
                "annual_current_year_limit": "30",
            },
        ):
            login_user(admin)
            response = hr_leave_balances()
            logout_user()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            SystemSetting.query.filter_by(key="HR_ANNUAL_LEAVE_CURRENT_YEAR_LIMIT").one().value,
            "30",
        )

        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            method="POST",
            data={
                "action": "ADD_ADJUSTMENT",
                "user_id": str(self.user.id),
                "year": "2026",
                "leave_type_id": str(leave_type.id),
                "days_delta": "1.5",
                "reason": "تصحيح بعد اعتماد الخصم",
            },
        ):
            login_user(admin)
            response = hr_leave_balances()
            logout_user()

        adjustment = HRLeaveBalanceAdjustment.query.one()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(adjustment.days_delta, 1.5)
        self.assertEqual(adjustment.reason, "تصحيح بعد اعتماد الخصم")
        self.assertEqual(adjustment.created_by_id, admin.id)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2026), 11.5)

    def test_dedicated_permission_can_set_opening_leave_balance(self):
        manager = User(
            email="balance-manager@example.test",
            name="Balance Manager",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            deduct_from_balance=True,
            is_active=True,
        )
        db.session.add_all((manager, leave_type))
        db.session.flush()
        db.session.add(UserPermission(
            user_id=manager.id,
            key=HR_LEAVE_BALANCES_MANAGE,
            is_allowed=True,
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            method="POST",
            data={
                "user_id": str(self.user.id),
                "year": "2026",
                f"total_{leave_type.id}": "18",
            },
        ):
            login_user(manager)
            response = hr_leave_balances()
            logout_user()

        balance = HRLeaveBalance.query.one()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(balance.user_id, self.user.id)
        self.assertEqual(balance.leave_type_id, leave_type.id)
        self.assertEqual(balance.year, 2026)
        self.assertEqual(balance.total_days, 18)

    def test_compensatory_credit_is_audited_and_makes_balance_available(self):
        administrative_affairs = User(
            email="administrative-affairs@example.test",
            name="Administrative Affairs",
            password_hash="not-used",
            role="HR_MANAGER",
        )
        db.session.add(administrative_affairs)
        db.session.flush()
        db.session.add(UserPermission(
            user_id=administrative_affairs.id,
            key=HR_LEAVE_BALANCES_MANAGE,
            is_allowed=True,
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            method="POST",
            data={
                "action": "ADD_COMPENSATORY_CREDIT",
                "user_id": str(self.user.id),
                "year": "2026",
                "days_delta": "2.5",
                "reason": "عمل إضافي معتمد",
            },
        ):
            login_user(administrative_affairs)
            response = hr_leave_balances()
            logout_user()

        compensatory_type = HRLeaveType.query.filter_by(code="COMPENSATORY").one()
        adjustment = HRLeaveBalanceAdjustment.query.filter_by(
            user_id=self.user.id,
            leave_type_id=compensatory_type.id,
            year=2026,
        ).one()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(adjustment.days_delta, 2.5)
        self.assertEqual(adjustment.created_by_id, administrative_affairs.id)
        self.assertIn("إضافة رصيد تعويضي", adjustment.reason)
        self.assertEqual(_leave_entitlement_days(self.user.id, compensatory_type, 2026), 2.5)
        self.assertIsNone(_compensatory_leave_balance_error(
            self.user.id,
            compensatory_type,
            date(2026, 3, 1),
            date(2026, 3, 2),
        ))
        self.assertIn("غير كافٍ", _compensatory_leave_balance_error(
            self.user.id,
            compensatory_type,
            date(2026, 3, 1),
            date(2026, 3, 4),
        ) or "")

    def test_report_view_permission_cannot_change_opening_leave_balance(self):
        report_viewer = User(
            email="balance-viewer@example.test",
            name="Balance Viewer",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            deduct_from_balance=True,
            is_active=True,
        )
        db.session.add_all((report_viewer, leave_type))
        db.session.flush()
        db.session.add(UserPermission(
            user_id=report_viewer.id,
            key=HR_REPORTS_VIEW,
            is_allowed=True,
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            method="POST",
            data={
                "user_id": str(self.user.id),
                "year": "2026",
                f"total_{leave_type.id}": "18",
            },
        ):
            login_user(report_viewer)
            with self.assertRaises(Forbidden):
                hr_leave_balances()
            logout_user()

        self.assertEqual(HRLeaveBalance.query.count(), 0)

    def test_all_filtered_action_creates_items_for_every_matching_employee(self):
        admin = User(
            email="run-admin@example.test",
            name="Run Admin",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        second_user = User(
            email="second-employee@example.test",
            name="Second Employee",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        db.session.add_all((admin, second_user))
        db.session.flush()
        db.session.add(EmployeeFile(
            user_id=second_user.id,
            timeclock_code="D-200",
            hire_date="2026-03-01",
        ))
        db.session.commit()

        with self.app.test_request_context(
            "/portal/hr/deductions/run",
            method="POST",
            data={
                "year": "2099",
                "month": "1",
                "selection_scope": "ALL_FILTERED",
            },
        ):
            login_user(admin)
            response = hr_deductions_run()
            logout_user()

        run = HRAttendanceDeductionRun.query.one()
        self.assertEqual(response.status_code, 302)
        self.assertEqual({item.user_id for item in run.items}, {self.user.id, second_user.id})

    def test_approval_recalculates_when_leave_was_approved_after_preview(self):
        self._add_normal_office_summaries()
        for day_value in (date(2026, 3, 9), date(2026, 3, 10)):
            db.session.add(AttendanceDailySummary(
                user_id=self.user.id,
                day=day_value.isoformat(),
                first_in=datetime.combine(day_value, datetime.min.time()).replace(hour=8),
                last_out=datetime.combine(day_value, datetime.min.time()).replace(hour=15),
                work_minutes=420,
                status="OK",
            ))
        leave_type = HRLeaveType(
            code="SICK",
            name_ar="إجازة مرضية",
            deduct_from_balance=False,
            is_active=True,
        )
        admin = User(
            email="approval-admin@example.test",
            name="Approval Admin",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        db.session.add_all((leave_type, admin))
        db.session.commit()

        preview = _monthly_attendance_deduction_breakdown(
            self.user.id,
            2026,
            3,
            minutes_per_day=420,
            allowance_minutes=60,
        )
        self.assertEqual(preview["absent_days"], 1)
        run = HRAttendanceDeductionRun(
            year=2026,
            month=3,
            status="DRAFT",
            config_snapshot_json=json.dumps({
                "hours_per_day": 7,
                "deduction_sequence": "SALARY_ONLY",
            }),
        )
        db.session.add(run)
        db.session.flush()
        item = HRAttendanceDeductionItem(
            run_id=run.id,
            user_id=self.user.id,
            absent_days=preview["absent_days"],
            permission_allowance_minutes=60,
            chargeable_minutes=preview["chargeable_minutes"],
            salary_deduction_days=1.0,
            amount=1.0,
            details_json=json.dumps(preview["details"], ensure_ascii=False),
        )
        db.session.add_all((
            item,
            HRLeaveRequest(
                user_id=self.user.id,
                leave_type_id=leave_type.id,
                start_date="2026-03-11",
                end_date="2026-03-11",
                status="APPROVED",
            ),
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/deductions/{run.id}/approve",
            method="POST",
        ):
            login_user(admin)
            first_response = hr_deduction_approve(run.id)
            logout_user()
        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(run.status, "DRAFT")
        self.assertEqual(item.absent_days, 0)
        self.assertEqual(item.chargeable_minutes, 50)

        with self.app.test_request_context(
            f"/portal/hr/deductions/{run.id}/approve",
            method="POST",
        ):
            login_user(admin)
            second_response = hr_deduction_approve(run.id)
            logout_user()
        self.assertEqual(second_response.status_code, 302)
        self.assertEqual(run.status, "FINAL")

    def test_refresh_draft_rebuilds_current_sources_without_finalizing(self):
        self._add_normal_office_summaries()
        admin = User(
            email="refresh-admin@example.test",
            name="Refresh Admin",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        run = HRAttendanceDeductionRun(
            year=2026,
            month=3,
            status="DRAFT",
            config_snapshot_json=json.dumps({
                "hours_per_day": 7,
                "deduction_sequence": "SALARY_ONLY",
            }),
        )
        db.session.add_all((admin, run))
        db.session.flush()
        item = HRAttendanceDeductionItem(
            run_id=run.id,
            user_id=self.user.id,
            permission_allowance_minutes=0,
            chargeable_minutes=0,
            details_json=None,
        )
        db.session.add(item)
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/deductions/{run.id}/refresh",
            method="POST",
        ):
            login_user(admin)
            response = hr_deduction_refresh(run.id)
            logout_user()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(run.status, "DRAFT")
        self.assertEqual(item.late_minutes, 30)
        self.assertTrue(item.details_json)


    def test_refresh_can_apply_current_policy_to_a_legacy_draft(self):
        admin = User(
            email="policy-refresh-admin@example.test",
            name="Policy Refresh Admin",
            password_hash="not-used",
            role="SUPER_ADMIN",
        )
        config = HRAttendanceDeductionConfig(
            deduction_style="LATE_EARLY",
            hours_per_day=6.5,
            source_selection_json=json.dumps(["DEPARTURES", "LATE", "EARLY"]),
            leave_type_selection_json=json.dumps([]),
            deduction_sequence="LEAVE_ONLY",
            carry_method="LATE_EARLY_ONLY",
        )
        run = HRAttendanceDeductionRun(
            year=2026,
            month=3,
            status="DRAFT",
            execution_mode="MANUAL",
            config_snapshot_json=json.dumps({
                "deduction_style": "AGGREGATE",
                "hours_per_day": 7.0,
                "deduction_sequence": "LEAVE_THEN_SALARY",
            }),
        )
        db.session.add_all((admin, config, run))
        db.session.flush()
        db.session.add(HRAttendanceDeductionItem(
            run_id=run.id,
            user_id=self.user.id,
            chargeable_minutes=979,
            details_json=json.dumps({}, ensure_ascii=False),
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/deductions/{run.id}/refresh",
            method="POST",
            data={"sync_policy": "1"},
        ):
            login_user(admin)
            response = hr_deduction_refresh(run.id)
            logout_user()

        self.assertEqual(response.status_code, 302)
        snapshot = json.loads(run.config_snapshot_json)
        self.assertEqual(snapshot["policy_version"], 2)
        self.assertEqual(snapshot["hours_per_day"], 6.5)
        self.assertEqual(snapshot["selected_sources"], ["DEPARTURES", "LATE", "EARLY"])
        self.assertEqual(snapshot["carry_policy"], "LATE_EARLY_ONLY")
        self.assertTrue(run.carry_late)
        self.assertTrue(run.carry_early)
        self.assertFalse(run.carry_departures)
        self.assertEqual(run.status, "DRAFT")


    def test_annual_balance_splits_2026_then_approves_current_closing_balance_for_2027(self):
        admin = User(
            email="annual-rollover-admin@example.test",
            name="Annual Rollover Admin",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual leave",
            deduct_from_balance=True,
            default_balance_days=0,
            is_active=True,
        )
        db.session.add_all((admin, leave_type))
        db.session.flush()
        db.session.add_all((
            UserPermission(user_id=admin.id, key=HR_LEAVE_BALANCES_MANAGE, is_allowed=True),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=leave_type.id, year=2026, total_days=45),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=leave_type.id, year=2027, total_days=20),
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            method="POST",
            data={
                "action": "PREPARE_ANNUAL_BALANCE_BUCKETS",
                "user_id": str(self.user.id),
                "year": "2026",
            },
        ):
            login_user(admin)
            response = hr_leave_balances()
            logout_user()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2026), 30)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2025), 15)

        bucket_row = _annual_bucket_rows(self.user.id, 2026, [leave_type])[0]
        self.assertEqual(bucket_row["current_remaining"], 30)
        self.assertEqual(bucket_row["previous_year"], 2025)
        self.assertEqual(bucket_row["previous_remaining"], 15)

        split_adjustments = HRLeaveBalanceAdjustment.query.filter_by(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
        ).order_by(HRLeaveBalanceAdjustment.year.asc()).all()
        self.assertEqual([(row.year, row.days_delta) for row in split_adjustments], [
            (2025, 15),
            (2026, -15),
        ])

        decision, became_active, correction, error = _save_leave_rollover_decision(
            self.user.id,
            leave_type,
            2026,
            2027,
            decision_code="TRANSFER",
            transfer_days=7,
            note="approved exception",
            actor_id=admin.id,
            effective_day=date(2026, 12, 31),
        )
        self.assertIsNone(error)
        self.assertFalse(became_active)
        self.assertEqual(correction, 0)
        self.assertIsNotNone(decision)
        db.session.commit()

        saved_decision = HRLeaveRolloverDecision.query.one()
        self.assertEqual(saved_decision.decision, "TRANSFER")
        self.assertEqual(saved_decision.transfer_days, 7)
        self.assertIsNone(saved_decision.applied_at)

        # Saving early is purely a decision: it must not affect either year's
        # balance before the first day of its target year.
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2025), 15)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2026), 30)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2027), 20)

        planned_rows = _leave_rollover_rows(
            self.user.id,
            2027,
            [leave_type],
            as_of=date(2026, 12, 31),
        )
        planned_row = next(row for row in planned_rows if row["source_year"] == 2026)
        self.assertEqual(planned_row["source_year"], 2026)
        self.assertEqual(planned_row["remaining"], 30)
        self.assertEqual(planned_row["decision"], "TRANSFER")
        self.assertEqual(planned_row["transfer_days"], 7)
        self.assertTrue(planned_row["is_planned"])
        self.assertFalse(planned_row["is_active"])

        activated = _activate_due_leave_rollover_decisions(
            effective_day=date(2027, 1, 1),
        )
        self.assertEqual([item.id for item in activated], [saved_decision.id])
        db.session.commit()
        db.session.refresh(saved_decision)

        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2025), 15)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2026), 0)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2027), 27)

        active_rows = _leave_rollover_rows(
            self.user.id,
            2027,
            [leave_type],
            as_of=date(2027, 1, 1),
        )
        active_row = next(row for row in active_rows if row["source_year"] == 2026)
        self.assertTrue(active_row["is_active"])
        self.assertEqual(active_row["applied_transfer_days"], 7)
        self.assertEqual(active_row["deleted_days"], 23)

        # A later authorised change does not rewrite the activation entries;
        # it appends a correction to the target-year balance.
        revised, became_active, correction, error = _save_leave_rollover_decision(
            self.user.id,
            leave_type,
            2026,
            2027,
            decision_code="TRANSFER",
            transfer_days=10,
            note="expanded exception",
            actor_id=admin.id,
            effective_day=date(2027, 1, 2),
        )
        self.assertIsNone(error)
        self.assertTrue(became_active)
        self.assertEqual(correction, 3)
        self.assertEqual(revised.applied_transfer_days, 10)
        db.session.commit()
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2027), 30)
        self.assertTrue(HRLeaveBalanceAdjustment.query.filter(
            HRLeaveBalanceAdjustment.reason.contains("DECISION_REVISION=1")
        ).count())

        next_year_rows = _leave_rollover_rows(self.user.id, 2028, [leave_type])
        self.assertEqual(len(next_year_rows), 2)
        next_year_current = next(
            row for row in next_year_rows if row["source_year"] == 2027
        )
        next_year_expired = next(
            row for row in next_year_rows if row["source_year"] == 2026
        )
        self.assertEqual(next_year_current["remaining"], 30)
        self.assertEqual(next_year_expired["remaining"], 0)
        self.assertTrue(next_year_current["can_edit_closing"])

        # Replaying the activation job is safe and never duplicates the
        # transfer entries.
        self.assertEqual(
            _activate_due_leave_rollover_decisions(effective_day=date(2027, 1, 3)),
            [],
        )
        self.assertEqual(HRLeaveBalanceAdjustment.query.filter_by(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
        ).count(), 5)

    def test_annual_48_day_balance_consumes_old_bucket_before_2027_deletion(self):
        """A 2026 annual balance of 48 remains one declining balance.

        The screen must expose 30 days as the 2026 bucket and 18 as the 2025
        bucket.  Leave taken in 2026 uses the older 18 days first, and the
        balance still left in that old bucket is the only amount deleted in
        2027.
        """
        admin = User(
            email="annual-48-admin@example.test",
            name="Annual 48 Admin",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual leave",
            deduct_from_balance=True,
            default_balance_days=0,
            day_count_basis="CALENDAR_DAYS",
            is_active=True,
        )
        db.session.add_all((admin, leave_type))
        db.session.flush()
        db.session.add_all((
            UserPermission(user_id=admin.id, key=HR_LEAVE_BALANCES_MANAGE, is_allowed=True),
            HRLeaveBalance(
                user_id=self.user.id,
                leave_type_id=leave_type.id,
                year=2026,
                total_days=30,
            ),
            HRLeaveBalanceAdjustment(
                user_id=self.user.id,
                leave_type_id=leave_type.id,
                year=2026,
                days_delta=18,
                reason="رصيد مرحل مثبت قبل التقسيم",
                created_by_id=admin.id,
            ),
        ))
        db.session.commit()

        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            method="POST",
            data={
                "action": "PREPARE_ANNUAL_BALANCE_BUCKETS",
                "user_id": str(self.user.id),
                "year": "2026",
            },
        ):
            login_user(admin)
            response = hr_leave_balances()
            logout_user()
        self.assertEqual(response.status_code, 302)

        # 30 + 18 is the same actual 48-day balance shown before splitting.
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2026), 30)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2025), 18)
        before_leave = _annual_bucket_rows(self.user.id, 2026, [leave_type])[0]
        self.assertEqual(before_leave["current_remaining"], 30)
        self.assertEqual(before_leave["previous_remaining"], 18)

        # A five-day annual leave in 2026 uses the older bucket first.  The
        # employee's total therefore changes from 48 to 43, not from 48 to
        # 48 with an isolated 2026 balance.
        db.session.add(HRLeaveRequest(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
            start_date="2026-02-01",
            end_date="2026-02-05",
            status="APPROVED",
        ))
        db.session.commit()
        usage = _leave_balance_usage_by_year(
            self.user.id,
            leave_type,
            date(2026, 12, 31),
        )
        self.assertEqual(usage[2025], 5)
        self.assertEqual(usage.get(2026, 0), 0)

        after_leave = _annual_bucket_rows(self.user.id, 2026, [leave_type])[0]
        self.assertEqual(after_leave["current_remaining"], 30)
        self.assertEqual(after_leave["previous_remaining"], 13)
        self.assertEqual(
            after_leave["current_remaining"] + after_leave["previous_remaining"],
            43,
        )
        displayed = _leave_balance_display_values(self.user.id, leave_type, 2026)
        self.assertEqual(displayed["total"], 48)
        self.assertEqual(displayed["used"], 5)
        self.assertEqual(displayed["remaining"], 43)

        # The older 2025 bucket cannot be forged into a transfer decision.
        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026&rollover_year=2027",
            method="POST",
            data={
                "action": "SAVE_ROLLOVER_DECISION",
                "user_id": str(self.user.id),
                "year": "2026",
                "rollover_year": "2027",
                f"rollover_2026_{leave_type.id}": "TRANSFER",
                f"rollover_transfer_days_2026_{leave_type.id}": "30",
                f"rollover_2025_{leave_type.id}": "TRANSFER",
                f"rollover_transfer_days_2025_{leave_type.id}": "13",
            },
        ):
            login_user(admin)
            rejected_response = hr_leave_balances()
            logout_user()
        self.assertEqual(rejected_response.status_code, 302)
        self.assertEqual(HRLeaveRolloverDecision.query.count(), 0)

        # Saving the 2027 screen creates two policy-controlled decisions:
        # transfer only the 2026 bucket (30) and delete the older 2025
        # bucket (13 after the five-day leave).
        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026&rollover_year=2027",
            method="POST",
            data={
                "action": "SAVE_ROLLOVER_DECISION",
                "user_id": str(self.user.id),
                "year": "2026",
                "rollover_year": "2027",
                f"rollover_2026_{leave_type.id}": "TRANSFER",
                f"rollover_transfer_days_2026_{leave_type.id}": "24",
                f"rollover_2025_{leave_type.id}": "DELETE",
                f"rollover_reason_2025_{leave_type.id}": "حذف الرصيد الأقدم",
            },
        ):
            login_user(admin)
            response = hr_leave_balances()
            logout_user()
        self.assertEqual(response.status_code, 302)

        decisions = {
            row.source_year: row
            for row in HRLeaveRolloverDecision.query.order_by(
                HRLeaveRolloverDecision.source_year.asc()
            ).all()
        }
        self.assertEqual(decisions[2026].decision, "TRANSFER")
        self.assertEqual(decisions[2026].transfer_days, 24)
        self.assertEqual(decisions[2025].decision, "DELETE")
        self.assertEqual(decisions[2025].transfer_days, 0)

        planned_rows = _leave_rollover_rows(
            self.user.id,
            2027,
            [leave_type],
            as_of=date(2026, 12, 31),
        )
        current_row = next(row for row in planned_rows if row["source_year"] == 2026)
        expired_row = next(row for row in planned_rows if row["source_year"] == 2025)
        self.assertEqual(current_row["remaining"], 30)
        self.assertTrue(current_row["can_edit_closing"])
        self.assertEqual(current_row["suggested_transfer_days"], 24)
        self.assertTrue(current_row["is_planned"])
        self.assertEqual(expired_row["remaining"], 13)
        self.assertTrue(expired_row["can_decide"])
        self.assertTrue(expired_row["is_planned"])

        activated = _activate_due_leave_rollover_decisions(
            effective_day=date(2027, 1, 1),
        )
        self.assertEqual(
            {item.source_year for item in activated},
            {2025, 2026},
        )
        db.session.commit()

        active_rows = _leave_rollover_rows(
            self.user.id,
            2027,
            [leave_type],
            as_of=date(2027, 1, 1),
        )
        active_current = next(row for row in active_rows if row["source_year"] == 2026)
        active_expired = next(row for row in active_rows if row["source_year"] == 2025)
        self.assertTrue(active_current["is_active"])
        self.assertEqual(active_current["applied_transfer_days"], 24)
        self.assertTrue(active_expired["is_active"])
        self.assertEqual(active_expired["deleted_days"], 13)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2027), 24)

    def test_optional_old_balance_extension_remains_usable_then_deletes_automatically(self):
        admin = User(
            email="annual-extension-admin@example.test",
            name="Annual Extension Admin",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual leave",
            deduct_from_balance=True,
            default_balance_days=0,
            day_count_basis="CALENDAR_DAYS",
            is_active=True,
        )
        db.session.add_all((admin, leave_type))
        db.session.flush()
        db.session.add_all((
            UserPermission(user_id=admin.id, key=HR_LEAVE_BALANCES_MANAGE, is_allowed=True),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=leave_type.id, year=2026, total_days=30),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=leave_type.id, year=2025, total_days=18),
        ))
        db.session.commit()

        # The older row is optional.  Saving only the editable 2026 closing
        # balance must not silently schedule a deletion of 2025.
        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026&rollover_year=2027",
            method="POST",
            data={
                "action": "SAVE_ROLLOVER_DECISION",
                "user_id": str(self.user.id),
                "year": "2026",
                "rollover_year": "2027",
                f"rollover_transfer_days_2026_{leave_type.id}": "30",
            },
        ):
            login_user(admin)
            response = hr_leave_balances()
            logout_user()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            {item.source_year for item in HRLeaveRolloverDecision.query.all()},
            {2026},
        )

        # HR can later choose an extension period for 2025.  The record keeps
        # the duration; it never transfers the older balance into 2027.
        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026&rollover_year=2027",
            method="POST",
            data={
                "action": "SAVE_ROLLOVER_DECISION",
                "user_id": str(self.user.id),
                "year": "2026",
                "rollover_year": "2027",
                f"rollover_transfer_days_2026_{leave_type.id}": "30",
                f"rollover_2025_{leave_type.id}": "EXTEND",
                f"rollover_extension_days_2025_{leave_type.id}": "30",
            },
        ):
            login_user(admin)
            response = hr_leave_balances()
            logout_user()
        self.assertEqual(response.status_code, 302)

        decisions = {
            item.source_year: item
            for item in HRLeaveRolloverDecision.query.order_by(
                HRLeaveRolloverDecision.source_year.asc()
            ).all()
        }
        self.assertEqual(decisions[2026].decision, "TRANSFER")
        self.assertEqual(decisions[2026].transfer_days, 30)
        self.assertEqual(decisions[2025].decision, "EXTEND")
        self.assertEqual(decisions[2025].extension_days, 30)

        # 1 January activates only the current-year carryover.  The 2025
        # balance stays available for the full extension period.
        activated = _activate_due_leave_rollover_decisions(
            effective_day=date(2027, 1, 1),
        )
        self.assertEqual({item.source_year for item in activated}, {2026})
        db.session.commit()
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2025), 18)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2027), 30)
        self.assertIsNone(decisions[2025].applied_at)

        db.session.add(HRLeaveRequest(
            user_id=self.user.id,
            leave_type_id=leave_type.id,
            start_date="2027-01-10",
            end_date="2027-01-12",
            status="APPROVED",
        ))
        db.session.commit()
        usage = _leave_balance_usage_by_year(
            self.user.id,
            leave_type,
            date(2027, 1, 30),
        )
        self.assertEqual(usage[2025], 3)
        self.assertEqual(usage.get(2027, 0), 0)

        # A 30-day extension is deleted on 31 January, after the protected
        # period.  Only the 15 unused old days are removed.
        self.assertEqual(
            _activate_due_leave_rollover_decisions(effective_day=date(2027, 1, 30)),
            [],
        )
        activated = _activate_due_leave_rollover_decisions(
            effective_day=date(2027, 1, 31),
        )
        self.assertEqual({item.source_year for item in activated}, {2025})
        db.session.commit()
        db.session.refresh(decisions[2025])
        self.assertIsNotNone(decisions[2025].applied_at)
        # The entitlement ledger keeps the three days already used, but there
        # is no remaining 2025 balance after deleting the unused 15 days.
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2025), 3)
        self.assertEqual(_leave_entitlement_days(self.user.id, leave_type, 2027), 30)

        expired_row = next(
            row for row in _leave_rollover_rows(self.user.id, 2027, [leave_type])
            if row["source_year"] == 2025
        )
        self.assertTrue(expired_row["is_active"])
        self.assertEqual(expired_row["deleted_days"], 15)

    def test_rollover_defaults_to_next_year_and_shows_2025_and_2026_for_2027(self):
        admin = User(
            email="rollover-default-admin@example.test",
            name="Rollover Default Admin",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="Annual leave",
            deduct_from_balance=True,
            default_balance_days=0,
            is_active=True,
        )
        db.session.add_all((admin, leave_type))
        db.session.flush()
        db.session.add_all((
            UserPermission(user_id=admin.id, key=HR_LEAVE_BALANCES_MANAGE, is_allowed=True),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=leave_type.id, year=2026, total_days=30),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=leave_type.id, year=2025, total_days=18),
        ))
        db.session.commit()

        captured = {}

        def capture_template(*args, **kwargs):
            captured.update(kwargs)
            return ""

        with patch("portal.routes.render_template", side_effect=capture_template):
            with self.app.test_request_context(
                f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            ):
                login_user(admin)
                hr_leave_balances()
                logout_user()

        self.assertEqual(captured["year"], 2026)
        self.assertEqual(captured["rollover_target_year"], 2027)
        self.assertEqual(
            {row["source_year"] for row in captured["rollover_rows"]},
            {2025, 2026},
        )

    def test_cross_year_leave_uses_start_year_balance_before_new_year_balance(self):
        sick_type = HRLeaveType(
            code="SICK",
            name_ar="Sick leave",
            deduct_from_balance=True,
            default_balance_days=10,
            balance_renewal_policy="YEARLY",
            day_count_basis="CALENDAR_DAYS",
            is_active=True,
        )
        db.session.add(sick_type)
        db.session.flush()
        db.session.add_all((
            HRLeaveBalance(user_id=self.user.id, leave_type_id=sick_type.id, year=2026, total_days=2),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=sick_type.id, year=2027, total_days=10),
            HRLeaveRequest(
                user_id=self.user.id,
                leave_type_id=sick_type.id,
                start_date="2026-12-30",
                end_date="2027-01-03",
                status="APPROVED",
            ),
        ))
        db.session.commit()

        usage = _leave_balance_usage_by_year(
            self.user.id,
            sick_type,
            date(2027, 12, 31),
        )
        self.assertEqual(usage[2026], 2)
        self.assertEqual(usage[2027], 3)
        self.assertEqual(
            _leave_used_days_as_of(self.user.id, sick_type.id, 2026, date(2026, 12, 31)),
            2,
        )
        self.assertEqual(
            _leave_used_days_as_of(self.user.id, sick_type.id, 2027, date(2027, 12, 31)),
            3,
        )
        self.assertEqual(_leave_entitlement_days(self.user.id, sick_type, 2028), 10)

    def test_compensatory_balance_is_manual_but_can_fund_a_cross_year_request(self):
        compensatory_type = HRLeaveType(
            code="COMPENSATORY",
            name_ar="Compensatory leave",
            deduct_from_balance=True,
            default_balance_days=20,
            balance_renewal_policy="MANUAL",
            day_count_basis="CALENDAR_DAYS",
            is_active=True,
        )
        db.session.add(compensatory_type)
        db.session.flush()
        db.session.add_all((
            HRLeaveBalance(user_id=self.user.id, leave_type_id=compensatory_type.id, year=2026, total_days=2),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=compensatory_type.id, year=2027, total_days=3),
        ))
        db.session.commit()

        self.assertEqual(_leave_entitlement_days(self.user.id, compensatory_type, 2028), 0)
        self.assertIsNone(_compensatory_leave_balance_error(
            self.user.id,
            compensatory_type,
            date(2026, 12, 30),
            date(2027, 1, 3),
        ))
        self.assertIsNotNone(_compensatory_leave_balance_error(
            self.user.id,
            compensatory_type,
            date(2026, 12, 29),
            date(2027, 1, 3),
        ))

    def test_hajj_leave_is_rejected_after_an_approved_previous_request(self):
        hajj_type = HRLeaveType(
            code="H",
            name_ar="Hajj leave",
            deduct_from_balance=False,
            balance_renewal_policy="ONCE",
            is_active=True,
        )
        db.session.add(hajj_type)
        db.session.flush()
        db.session.add(HRLeaveRequest(
            user_id=self.user.id,
            leave_type_id=hajj_type.id,
            start_date="2024-06-10",
            end_date="2024-06-15",
            status="APPROVED",
        ))
        db.session.commit()

        self.assertIsNotNone(_one_time_leave_error(self.user.id, hajj_type))

    @unittest.skip("Superseded by the annual-bucket rollover policy test above.")
    def test_leave_rollover_records_transfer_and_no_transfer_once(self):
        admin = User(
            email="rollover-admin@example.test",
            name="Rollover Admin",
            password_hash="not-used",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(
            code="ANNUAL",
            name_ar="إجازة سنوية",
            deduct_from_balance=True,
            is_active=True,
        )
        db.session.add_all((admin, leave_type))
        db.session.flush()
        db.session.add_all((
            UserPermission(user_id=admin.id, key=HR_LEAVE_BALANCES_MANAGE, is_allowed=True),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=leave_type.id, year=2025, total_days=17),
            HRLeaveBalance(user_id=self.user.id, leave_type_id=leave_type.id, year=2024, total_days=22),
        ))
        db.session.commit()

        post_data = {
            "action": "ROLLOVER",
            "user_id": str(self.user.id),
            "year": "2026",
            f"rollover_2025_{leave_type.id}": "TRANSFER",
            f"rollover_reason_2025_{leave_type.id}": "تعذر منح الموظف إجازته بسبب حاجة العمل",
            f"rollover_2024_{leave_type.id}": "KEEP",
        }
        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            method="POST",
            data=post_data,
        ):
            login_user(admin)
            response = hr_leave_balances()
            logout_user()
        self.assertEqual(response.status_code, 302)

        source_adjustment = HRLeaveBalanceAdjustment.query.filter_by(
            user_id=self.user.id, leave_type_id=leave_type.id, year=2025
        ).one()
        self.assertEqual(source_adjustment.days_delta, -17)
        self.assertIn("DECISION=TRANSFER", source_adjustment.reason)
        target_adjustments = HRLeaveBalanceAdjustment.query.filter_by(
            user_id=self.user.id, leave_type_id=leave_type.id, year=2026
        ).all()
        self.assertEqual(sorted(row.days_delta for row in target_adjustments), [0, 17])
        self.assertTrue(any("DECISION=KEEP" in row.reason for row in target_adjustments))
        rollover_rows = _leave_rollover_rows(self.user.id, 2026, [leave_type])
        transferred_row = next(row for row in rollover_rows if row["source_year"] == 2025)
        self.assertEqual(transferred_row["total"], 17)
        self.assertEqual(transferred_row["remaining"], 17)
        self.assertEqual(transferred_row["decision"], "TRANSFER")

        with self.app.test_request_context(
            f"/portal/hr/leaves/balances?user_id={self.user.id}&year=2026",
            method="POST",
            data=post_data,
        ):
            login_user(admin)
            hr_leave_balances()
            logout_user()
        self.assertEqual(HRLeaveBalanceAdjustment.query.count(), 3)


class MonthlyDeductionMigrationTests(unittest.TestCase):
    def test_employee_reversal_upgrade_is_idempotent(self):
        engine = sa.create_engine("sqlite:///:memory:")
        metadata = sa.MetaData()
        sa.Table("users", metadata, sa.Column("id", sa.Integer, primary_key=True))
        sa.Table(
            "hr_att_deduction_item",
            metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("details_json", sa.Text),
        )
        metadata.create_all(engine)

        with engine.begin() as connection:
            operations = Operations(MigrationContext.configure(connection))
            original_operations = item_reversal_migration.op
            item_reversal_migration.op = operations
            try:
                item_reversal_migration.upgrade()
                item_reversal_migration.upgrade()
            finally:
                item_reversal_migration.op = original_operations

            inspector = sa.inspect(connection)
            columns = {
                column["name"]
                for column in inspector.get_columns("hr_att_deduction_item")
            }
            self.assertTrue({"reversed_at", "reversed_by_id", "reversal_note"}.issubset(columns))
            indexes = {
                index["name"]
                for index in inspector.get_indexes("hr_att_deduction_item")
            }
            self.assertIn("ix_hr_att_deduction_item_reversed_at", indexes)
            self.assertIn("ix_hr_att_deduction_item_reversed_by_id", indexes)

    def test_upgrade_is_safe_after_runtime_schema_creation(self):
        engine = sa.create_engine("sqlite:///:memory:")
        metadata = sa.MetaData()
        sa.Table("users", metadata, sa.Column("id", sa.Integer, primary_key=True))
        sa.Table("hr_leave_type", metadata, sa.Column("id", sa.Integer, primary_key=True))
        sa.Table(
            "hr_permission_type",
            metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("code", sa.String(50)),
            sa.Column("name_ar", sa.String(200)),
            sa.Column("deduct_from_allowance", sa.Boolean, nullable=False, default=True),
        )
        sa.Table(
            "hr_att_deduction_run",
            metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("reversed_at", sa.DateTime),
            sa.Column("reversed_by_id", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("reversal_note", sa.Text),
        )
        sa.Table(
            "hr_att_deduction_item",
            metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("details_json", sa.Text),
        )
        sa.Table(
            "hr_leave_balance_adjustment",
            metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), index=True),
            sa.Column("leave_type_id", sa.Integer, sa.ForeignKey("hr_leave_type.id"), index=True),
            sa.Column("year", sa.Integer, index=True),
            sa.Column("days_delta", sa.Float, nullable=False),
            sa.Column("reason", sa.Text, nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False, index=True),
            sa.Column("created_by_id", sa.Integer, sa.ForeignKey("users.id"), index=True),
            sa.Index(
                "ix_hr_leave_balance_adjustment_user_year_type",
                "user_id",
                "year",
                "leave_type_id",
            ),
        )
        metadata.create_all(engine)

        with engine.begin() as connection:
            operations = Operations(MigrationContext.configure(connection))
            original_operations = deduction_migration.op
            deduction_migration.op = operations
            try:
                deduction_migration.upgrade()
                deduction_migration.upgrade()
            finally:
                deduction_migration.op = original_operations

            inspector = sa.inspect(connection)
            self.assertIn("details_json", {
                column["name"] for column in inspector.get_columns("hr_att_deduction_item")
            })
            self.assertIn("reversal_note", {
                column["name"] for column in inspector.get_columns("hr_att_deduction_run")
            })
            self.assertIn("hr_leave_balance_adjustment", inspector.get_table_names())


class LeaveBalanceRenewalPolicyMigrationTests(unittest.TestCase):
    def test_upgrade_adds_policy_and_normalizes_configured_leave_types(self):
        engine = sa.create_engine("sqlite:///:memory:")
        metadata = sa.MetaData()
        leave_type = sa.Table(
            "hr_leave_type",
            metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("code", sa.String(50)),
            sa.Column("deduct_from_balance", sa.Boolean, nullable=False, default=False),
        )
        metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(leave_type.insert(), [
                {"code": "SICK", "deduct_from_balance": False},
                {"code": "M", "deduct_from_balance": False},
                {"code": "Y", "deduct_from_balance": False},
                {"code": "COMPENSATORY", "deduct_from_balance": True},
                {"code": "H", "deduct_from_balance": False},
            ])
            operations = Operations(MigrationContext.configure(connection))
            original_operations = renewal_policy_migration.op
            renewal_policy_migration.op = operations
            try:
                renewal_policy_migration.upgrade()
                renewal_policy_migration.upgrade()
            finally:
                renewal_policy_migration.op = original_operations

            inspector = sa.inspect(connection)
            self.assertIn("balance_renewal_policy", {
                column["name"] for column in inspector.get_columns("hr_leave_type")
            })
            rows = connection.execute(sa.text(
                "SELECT code, deduct_from_balance, balance_renewal_policy "
                "FROM hr_leave_type ORDER BY id"
            )).mappings().all()
            self.assertEqual(rows[0]["balance_renewal_policy"], "YEARLY")
            self.assertTrue(rows[0]["deduct_from_balance"])
            self.assertEqual(rows[1]["balance_renewal_policy"], "YEARLY")
            self.assertTrue(rows[1]["deduct_from_balance"])
            self.assertEqual(rows[2]["balance_renewal_policy"], "YEARLY")
            self.assertTrue(rows[2]["deduct_from_balance"])
            self.assertEqual(rows[3]["balance_renewal_policy"], "MANUAL")
            self.assertEqual(rows[4]["balance_renewal_policy"], "ONCE")


class LeaveRolloverDecisionMigrationTests(unittest.TestCase):
    def test_upgrade_creates_planned_rollover_decision_table(self):
        engine = sa.create_engine("sqlite:///:memory:")
        metadata = sa.MetaData()
        sa.Table("users", metadata, sa.Column("id", sa.Integer, primary_key=True))
        sa.Table("hr_leave_type", metadata, sa.Column("id", sa.Integer, primary_key=True))
        metadata.create_all(engine)

        with engine.begin() as connection:
            operations = Operations(MigrationContext.configure(connection))
            original_operations = rollover_decision_migration.op
            original_extension_operations = rollover_extension_migration.op
            rollover_decision_migration.op = operations
            rollover_extension_migration.op = operations
            try:
                # It may run after a runtime schema upgrade, so it is safe to
                # invoke more than once.
                rollover_decision_migration.upgrade()
                rollover_decision_migration.upgrade()
                rollover_extension_migration.upgrade()
                rollover_extension_migration.upgrade()
            finally:
                rollover_decision_migration.op = original_operations
                rollover_extension_migration.op = original_extension_operations

            inspector = sa.inspect(connection)
            self.assertIn("hr_leave_rollover_decision", inspector.get_table_names())
            columns = {
                column["name"]
                for column in inspector.get_columns("hr_leave_rollover_decision")
            }
            self.assertTrue({
                "source_year",
                "target_year",
                "decision",
                "transfer_days",
                "extension_days",
                "applied_at",
                "created_by_id",
                "updated_by_id",
            }.issubset(columns))


if __name__ == "__main__":
    unittest.main()
