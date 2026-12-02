import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from flask_login import LoginManager, login_user
from flask_wtf.csrf import generate_csrf

from extensions import db
from models import AuditLog, HRAttendanceHRRecommendation, Notification, User
from portal import portal_bp


class HRAttendanceRecommendationsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(
            __name__,
            template_folder=str(Path(__file__).resolve().parents[1] / "templates"),
        )
        cls.app.config.update(
            SECRET_KEY="hr-attendance-recommendations-test",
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

        @cls.app.route("/_test/hr-recommendation-login/<int:user_id>")
        def _test_login(user_id):
            login_user(db.session.get(User, user_id))
            return "ok"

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
        self.client = self.app.test_client()
        self.hr = User(
            email="hr-recommendation-hr@example.test",
            name="HR User",
            password_hash="x",
            role="SUPER_ADMIN",
        )
        self.secretary = User(
            email="hr-recommendation-secretary@example.test",
            name="Secretary User",
            password_hash="x",
            role="GENERAL_SECRETARY",
        )
        self.employee = User(
            email="hr-recommendation-employee@example.test",
            name="Employee User",
            password_hash="x",
            role="EMPLOYEE",
        )
        db.session.add_all((self.hr, self.secretary, self.employee))
        db.session.commit()

    def _login(self, user):
        self.client.get(f"/_test/hr-recommendation-login/{user.id}")

    def _payload(self):
        return {
            "from_date": "2026-11-01",
            "to_date": "2026-11-30",
            "month_label": "تشرين الثاني 2026",
            "selected_user_id": self.employee.id,
            "filter_args": {"user_id": self.employee.id, "from_date": "2026-11-01", "to_date": "2026-11-30"},
            "analysis_rows": [],
            "groups": [
                {
                    "user_id": self.employee.id,
                    "name": "Employee User",
                    "employee_no": "E-1",
                    "rows": [{"day": "2026-11-03", "late_duration_text": "10 دقيقة"}],
                    "totals": {"late_duration_text": "10 دقيقة"},
                }
            ],
            "totals": {},
            "analysis": {
                "user_id": self.employee.id,
                "employee_name": "Employee User",
                "employee_no": "E-1",
                "workday_total": 23,
                "late_duration_text": "10 دقيقة",
            },
        }

    def test_transfer_snapshots_report_notifies_secretary_and_records_audit(self):
        self._login(self.hr)
        with patch("portal.routes._attendance_analysis_payload", return_value=self._payload()):
            response = self.client.post(
                f"/portal/hr/reports/attendance/hr-recommendations/create?user_id={self.employee.id}",
                data={"hr_recommendation": "يرجى اعتماد الإجراء المناسب."},
            )

        self.assertEqual(response.status_code, 302)
        row = HRAttendanceHRRecommendation.query.one()
        self.assertTrue(row.recommendation_number.startswith("HRA-"))
        self.assertEqual(row.analysis_snapshot()["workday_total"], 23)
        self.assertEqual(row.attendance_snapshot()["groups"][0]["rows"][0]["day"], "2026-11-03")
        self.assertEqual(row.status, "PENDING_SECRETARY")
        notification = Notification.query.filter_by(user_id=self.secretary.id).one()
        self.assertEqual(notification.target_type, "HRAttendanceHRRecommendation")
        self.assertIn(str(row.id), notification.link_url)
        self.assertTrue(
            AuditLog.query.filter_by(
                target_type="HRAttendanceHRRecommendation",
                target_id=row.id,
                action="HR_ATTENDANCE_RECOMMENDATION_CREATE",
            ).count()
        )

    def test_secretary_open_marks_viewed_and_direction_notifies_hr(self):
        row = HRAttendanceHRRecommendation(
            recommendation_number="HRA-2026-000001",
            employee_id=self.employee.id,
            initiated_by_id=self.hr.id,
            from_date="2026-11-01",
            to_date="2026-11-30",
            month_label="تشرين الثاني 2026",
            hr_recommendation="مراجعة الحالة.",
            attendance_snapshot_json='{"groups": []}',
            analysis_snapshot_json='{"employee_name": "Employee User"}',
        )
        db.session.add(row)
        db.session.commit()

        self._login(self.secretary)
        with patch("portal.routes.render_template", return_value="detail"):
            response = self.client.get(
                f"/portal/hr/reports/attendance/hr-recommendations/{row.id}"
            )
        self.assertEqual(response.status_code, 200)
        db.session.refresh(row)
        self.assertEqual(row.status, "VIEWED")
        self.assertEqual(row.viewed_by_id, self.secretary.id)

        directed = self.client.post(
            f"/portal/hr/reports/attendance/hr-recommendations/{row.id}/secretary-action",
            data={"secretary_direction": "تنفيذ اللازم وإبلاغ الشؤون البشرية."},
        )
        self.assertEqual(directed.status_code, 302)
        db.session.refresh(row)
        self.assertEqual(row.status, "DIRECTED")
        self.assertEqual(row.secretary_direction, "تنفيذ اللازم وإبلاغ الشؤون البشرية.")
        self.assertTrue(
            Notification.query.filter_by(
                user_id=self.hr.id,
                target_type="HRAttendanceHRRecommendation",
                target_id=row.id,
            ).count()
        )


if __name__ == "__main__":
    unittest.main()
