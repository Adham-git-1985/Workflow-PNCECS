import unittest
from datetime import date, datetime, timedelta

from flask import Flask

from extensions import db
from models import (
    AttendanceEvent,
    AttendanceReportAssignment,
    EmployeeFile,
    HRAttendanceScheduleDay,
    HRAttendanceSchedulePlan,
    HRLeaveRequest,
    HRLeaveType,
    User,
)
from workflow.attendance_reports import (
    REPORT_HIDDEN_GROUP_KEY,
    build_actual_attendance_report,
)


class ActualAttendancePrintReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask("actual-attendance-print-report-tests")
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="actual-attendance-print-report-tests",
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

    def _add_user(self, name):
        user = User(
            email=f"{name.replace(' ', '.').lower()}@example.test",
            name=name,
            password_hash="not-used-in-test",
            role="EMPLOYEE",
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(EmployeeFile(user_id=user.id, full_name_quad=name))
        return user

    def _add_plan(self, user, start_day, *, off_offsets=()):
        plan = HRAttendanceSchedulePlan(
            user_id=user.id,
            period_start=start_day.isoformat(),
            period_end=(start_day + timedelta(days=6)).isoformat(),
            version_no=1,
            status="FINAL_APPROVED",
            request_type="BASELINE",
            change_scope="PERMANENT",
        )
        db.session.add(plan)
        db.session.flush()
        for offset in range(7):
            db.session.add(
                HRAttendanceScheduleDay(
                    plan_id=plan.id,
                    work_date=(start_day + timedelta(days=offset)).isoformat(),
                    day_type="OFF" if offset in off_offsets else "WORK",
                )
            )

    def test_print_report_uses_actual_statuses_and_unique_totals(self):
        report_day = date(2026, 12, 13)
        present = self._add_user("Present Employee")
        absent = self._add_user("Absent Employee")
        on_leave = self._add_user("Leave Employee")
        for user in (present, absent, on_leave):
            self._add_plan(user, report_day)

        db.session.add(
            AttendanceEvent(
                user_id=present.id,
                event_dt=datetime(2026, 12, 13, 8, 2),
                event_type="I",
            )
        )
        leave_type = HRLeaveType(code="ANNUAL", name_ar="إجازة سنوية")
        db.session.add(leave_type)
        db.session.flush()
        db.session.add(
            HRLeaveRequest(
                user_id=on_leave.id,
                leave_type_id=leave_type.id,
                start_date=report_day.isoformat(),
                end_date=report_day.isoformat(),
                status="APPROVED",
            )
        )
        # The same employee is intentionally assigned to two report groups.
        db.session.add_all(
            [
                AttendanceReportAssignment(user_id=present.id, group_key="secretariat"),
                AttendanceReportAssignment(user_id=present.id, group_key="public_relations"),
                AttendanceReportAssignment(user_id=absent.id, group_key="legal_unit"),
                AttendanceReportAssignment(user_id=on_leave.id, group_key="gender_unit"),
            ]
        )
        db.session.commit()

        report = build_actual_attendance_report(
            report_day.isoformat(),
            today=date(2026, 12, 14),
        )
        summary = report["display_day_summaries"][0]
        self.assertEqual(summary["expected"], 3)
        self.assertEqual(summary["present"], 1)
        self.assertEqual(summary["leave"], 1)
        self.assertEqual(summary["absent"], 1)
        self.assertEqual(len(summary["mismatches"]), 2)

        relations = next(
            group for group in report["display_groups"] if group["key"] == "public_relations"
        )
        self.assertEqual(relations["days"][0]["entries"][0]["status"], "PRESENT")
        self.assertEqual(report["display_total_counts"][0], 3)

    def test_print_report_excludes_people_marked_hidden(self):
        report_day = date(2026, 12, 13)
        visible = self._add_user("Visible Employee")
        hidden = self._add_user("Hidden Employee")
        self._add_plan(visible, report_day)
        self._add_plan(hidden, report_day)
        db.session.add_all(
            [
                AttendanceReportAssignment(user_id=visible.id, group_key="secretariat"),
                AttendanceReportAssignment(user_id=hidden.id, group_key=REPORT_HIDDEN_GROUP_KEY),
            ]
        )
        db.session.commit()

        report = build_actual_attendance_report(
            report_day.isoformat(),
            today=date(2026, 12, 14),
        )
        summary = report["display_day_summaries"][0]
        self.assertEqual(summary["expected"], 1)
        self.assertEqual(summary["absent"], 1)
        self.assertFalse(any("Hidden Employee" in item["name"] for item in summary["mismatches"]))
        secretariat = next(
            group for group in report["display_groups"] if group["key"] == "secretariat"
        )
        self.assertEqual(secretariat["days"][0]["names"], ["Visible Employee"])

    def test_print_report_keeps_each_person_on_the_same_row_across_days(self):
        report_day = date(2026, 12, 13)
        first = self._add_user("Alpha Employee")
        second = self._add_user("Zeta Employee")
        self._add_plan(first, report_day)
        self._add_plan(second, report_day, off_offsets=(1,))
        db.session.add_all(
            [
                AttendanceReportAssignment(user_id=first.id, group_key="secretariat"),
                AttendanceReportAssignment(user_id=second.id, group_key="secretariat"),
            ]
        )
        db.session.commit()

        report = build_actual_attendance_report(
            report_day.isoformat(),
            today=date(2026, 12, 14),
        )
        secretariat = next(
            group for group in report["display_groups"] if group["key"] == "secretariat"
        )

        self.assertEqual(secretariat["row_count"], 2)
        self.assertEqual(
            [
                entry["name"] if entry else None
                for entry in secretariat["rows"][0]["cells"]
            ],
            ["Alpha Employee"] * 5,
        )
        self.assertEqual(
            [
                entry["name"] if entry else None
                for entry in secretariat["rows"][1]["cells"]
            ],
            ["Zeta Employee", None, "Zeta Employee", "Zeta Employee", "Zeta Employee"],
        )


if __name__ == "__main__":
    unittest.main()
