import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

from flask import Flask
from werkzeug.datastructures import MultiDict

from extensions import db
from models import (
    HRAttendanceScheduleDay,
    HRAttendanceSchedulePlan,
    User,
    SystemSetting,
    WorkSchedule,
    WorkflowRequest,
)
from services.attendance_schedule import attendance_schedule_cycle_days, attendance_schedule_cycle_start
from services.attendance_schedule_change_workflow import (
    build_schedule_change_payload,
    create_schedule_change_record,
    ensure_schedule_change_workflow_template,
    schedule_change_form_context,
    schedule_change_request_title,
)
from workflow.engine import decide_step, start_workflow_for_request


class AttendanceScheduleChangeWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="schedule-change-test",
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
        self.employee = self._user("employee@test", "Employee", "EMPLOYEE")
        self.manager = self._user("manager@test", "Manager", "MANAGER")
        self.director = self._user("director@test", "Director", "GENERAL_DIRECTOR")
        self.hr = self._user("hr@test", "HR", "HR_GENERAL_DIRECTOR")
        self.secretary = self._user("secretary@test", "Secretary", "GENERAL_SECRETARY")
        self.current_schedule = WorkSchedule(
            name="Office",
            kind="FIXED",
            start_time="08:00",
            end_time="15:00",
            is_active=True,
        )
        self.requested_schedule = WorkSchedule(
            name="Late",
            kind="FIXED",
            start_time="09:00",
            end_time="16:00",
            is_active=True,
        )
        db.session.add_all([self.current_schedule, self.requested_schedule])
        db.session.flush()
        db.session.add(SystemSetting(
            key="HR_DEFAULT_SCHEDULE_ID",
            value=str(self.current_schedule.id),
        ))
        start = attendance_schedule_cycle_start(date.today())
        plan = HRAttendanceSchedulePlan(
            user_id=self.employee.id,
            period_start=start.isoformat(),
            period_end=(start + timedelta(days=6)).isoformat(),
            version_no=1,
            status="FINAL_APPROVED",
            request_type="BASELINE",
            change_scope="PERMANENT",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.session.add(plan)
        db.session.flush()
        for work_day in attendance_schedule_cycle_days(start):
            db.session.add(HRAttendanceScheduleDay(
                plan_id=plan.id,
                work_date=work_day.isoformat(),
                day_type="WORK",
                schedule_id=self.current_schedule.id,
                start_time="08:00",
                end_time="15:00",
                edit_source="HR",
            ))
        db.session.commit()

    @staticmethod
    def _user(email, name, role):
        user = User(email=email, name=name, password_hash="x", role=role)
        db.session.add(user)
        db.session.flush()
        return user

    def _payload(self):
        start = attendance_schedule_cycle_start(date.today())
        context = schedule_change_form_context(self.employee, start)
        values = {
            "schedule_change_period_start": context["period_start"],
            "schedule_change_scope": "PERMANENT",
            "schedule_change_reason": "اختبار تغيير الدوام",
        }
        for index, row in enumerate(context["current_rows"]):
            values[f"schedule_change_requested_type_{index}"] = "WORK"
            values[f"schedule_change_requested_schedule_{index}"] = str(
                self.requested_schedule.id if index == 0 else self.current_schedule.id
            )
            values[f"schedule_change_requested_start_{index}"] = "09:00" if index == 0 else "08:00"
            values[f"schedule_change_requested_end_{index}"] = "16:00" if index == 0 else "15:00"
        with patch(
            "services.attendance_schedule_change_workflow.resolve_direct_manager",
            return_value=self.manager,
        ), patch(
            "services.attendance_schedule_change_workflow.resolve_general_director",
            return_value=self.director,
        ), patch(
            "services.attendance_delay_workflow.attendance_delay_hr_general_director_user_ids",
            return_value=[self.hr.id],
        ), patch(
            "services.attendance_schedule_change_workflow.secretary_general_user_ids",
            return_value=[self.secretary.id],
        ):
            return build_schedule_change_payload(self.employee, MultiDict(values))

    def _start_request(self):
        payload = self._payload()
        req = WorkflowRequest(
            requester_id=self.employee.id,
            status="DRAFT",
            title="تعديل جدول الدوام",
            description=payload["comparison_text"],
        )
        db.session.add(req)
        db.session.flush()
        record = create_schedule_change_record(req, payload)
        start_workflow_for_request(
            req,
            None,
            created_by_user_id=self.employee.id,
            runtime_steps=payload["runtime_steps"],
            workflow_label="تعديل جدول الدوام",
        )
        db.session.commit()
        return req, record

    def test_schedule_is_not_written_before_secretary_general_approval(self):
        req, record = self._start_request()
        self.assertEqual(record.status, "PENDING")
        self.assertEqual(HRAttendanceSchedulePlan.query.filter_by(request_type="WORKFLOW_CHANGE").count(), 0)
        with self.assertRaises(ValueError):
            decide_step(req.id, 4, self.secretary.id, "APPROVED", auto_commit=False)

        with patch(
            "services.attendance_schedule_change_workflow.notify_attendance_schedule_stakeholders"
        ) as notify:
            for order, actor in enumerate((self.manager, self.director, self.hr, self.secretary), start=1):
                decide_step(req.id, order, actor.id, "APPROVED", auto_commit=False)
                db.session.commit()

        db.session.refresh(record)
        self.assertEqual(req.status, "APPROVED")
        self.assertEqual(record.status, "ACTIVE")
        applied = HRAttendanceSchedulePlan.query.filter_by(request_type="WORKFLOW_CHANGE").one()
        self.assertEqual(applied.status, "FINAL_APPROVED")
        self.assertEqual(applied.days[0].schedule_id, self.requested_schedule.id)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0].id, self.employee.id)
        self.assertIn("اعتماد", notify.call_args.args[1])
        self.assertIn("جدول دوامك", notify.call_args.args[1])
        self.assertEqual(
            notify.call_args.kwargs["event_key"],
            f"attendance-schedule-change-approved:{record.id}",
        )
        self.assertEqual(notify.call_args.kwargs["level"], "SUCCESS")

    def test_rejection_keeps_the_current_schedule(self):
        req, record = self._start_request()
        decide_step(req.id, 1, self.manager.id, "REJECTED", auto_commit=False)
        db.session.commit()

        db.session.refresh(record)
        self.assertEqual(req.status, "REJECTED")
        self.assertEqual(record.status, "REJECTED")
        self.assertEqual(HRAttendanceSchedulePlan.query.filter_by(request_type="WORKFLOW_CHANGE").count(), 0)

    def test_predefined_template_is_available_to_all_employees(self):
        template = ensure_schedule_change_workflow_template()
        db.session.commit()
        self.assertEqual(template.start_access_mode, "ALL")
        self.assertEqual(len(template.steps), 4)
        self.assertEqual(
            [step.approver_role for step in template.steps],
            ["DIRECT_MANAGER", "GENERAL_DIRECTOR", "HR_SCHEDULE_CHANGE", "SECRETARY_GENERAL"],
        )

    def test_schedule_change_request_title_includes_employee_name(self):
        self.assertEqual(
            schedule_change_request_title(self.employee),
            "تعديل جدول الدوام - Employee",
        )


if __name__ == "__main__":
    unittest.main()
