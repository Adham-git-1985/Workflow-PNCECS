import unittest
from datetime import date, timedelta

from flask import Flask

from extensions import db
from models import (
    Directorate,
    EmployeeFile,
    HRAttendanceScheduleDay,
    HRAttendanceSchedulePlan,
    Organization,
    TransportDriver,
    User,
)
from workflow.attendance_reports import (
    _classify_group_from_context,
    build_actual_attendance_report,
)


class ActualAttendanceScheduleReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask("actual-attendance-schedule-report-tests")
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="actual-attendance-schedule-report-tests",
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

    def _add_user(self, name="Schedule Employee"):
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

    def _add_plan(
        self,
        user,
        start_day,
        *,
        off_offsets=(),
        day_types=None,
        status="FINAL_APPROVED",
        request_type="BASELINE",
        change_scope="PERMANENT",
    ):
        day_types = day_types or {}
        plan = HRAttendanceSchedulePlan(
            user_id=user.id,
            period_start=start_day.isoformat(),
            period_end=(start_day + timedelta(days=6)).isoformat(),
            version_no=1,
            status=status,
            request_type=request_type,
            change_scope=change_scope,
        )
        db.session.add(plan)
        db.session.flush()
        for offset in range(7):
            work_day = start_day + timedelta(days=offset)
            db.session.add(
                HRAttendanceScheduleDay(
                    plan_id=plan.id,
                    work_date=work_day.isoformat(),
                    day_type=day_types.get(
                        offset,
                        "OFF" if offset in off_offsets else "WORK",
                    ),
                )
            )
        return plan

    def test_future_days_use_the_published_schedule_without_daily_attendance_rows(self):
        user = self._add_user()
        self._add_plan(user, date(2026, 10, 18))
        db.session.commit()

        report = build_actual_attendance_report("2026-10-18")

        self.assertEqual(report["total_counts"], [1, 1, 1, 1, 1])
        self.assertTrue(report["has_data"])
        self.assertEqual(
            report["groups"][-1]["days"][3]["names"],
            ["Schedule Employee"],
        )

    def test_remote_days_do_not_appear_as_in_office_attendance(self):
        user = self._add_user()
        self._add_plan(
            user,
            date(2026, 10, 18),
            day_types={1: "REMOTE", 3: "REMOTE"},
        )
        db.session.commit()

        report = build_actual_attendance_report("2026-10-18")

        self.assertEqual(report["total_counts"], [1, 0, 1, 0, 1])

    def test_plan_continues_after_period_end_until_a_later_plan_starts(self):
        user = self._add_user()
        self._add_plan(user, date(2026, 10, 18))
        db.session.commit()

        continuing_report = build_actual_attendance_report("2026-10-25")
        self.assertEqual(continuing_report["total_counts"], [1, 1, 1, 1, 1])

        replacement = self._add_plan(user, date(2026, 11, 1), off_offsets=(2,))
        replacement.version_no = 1
        db.session.commit()

        replaced_report = build_actual_attendance_report("2026-11-01")
        self.assertEqual(replaced_report["total_counts"], [1, 1, 0, 1, 1])

    def test_finally_approved_weekly_change_matches_schedule_effective_dates(self):
        user = self._add_user()
        self._add_plan(user, date(2026, 10, 18))
        self._add_plan(
            user,
            date(2026, 10, 20),
            off_offsets=(0, 6),
            request_type="CHANGE_REQUEST",
            change_scope="WEEKLY",
        )
        db.session.commit()

        report = build_actual_attendance_report("2026-10-18")
        self.assertEqual(report["total_counts"], [1, 1, 0, 1, 1])

        following_report = build_actual_attendance_report("2026-11-01")
        self.assertEqual(following_report["total_counts"], [1, 1, 1, 1, 1])

    def test_administratively_approved_change_request_is_not_effective(self):
        user = self._add_user()
        self._add_plan(user, date(2026, 10, 18))
        self._add_plan(
            user,
            date(2026, 10, 20),
            off_offsets=(0,),
            status="ADMIN_APPROVED",
            request_type="CHANGE_REQUEST",
            change_scope="PERMANENT",
        )
        db.session.commit()

        report = build_actual_attendance_report("2026-10-18")
        self.assertEqual(report["total_counts"], [1, 1, 1, 1, 1])

    def test_users_without_employee_files_are_not_in_the_schedule_roster(self):
        user = User(
            email="without-file@example.test",
            name="Without Employee File",
            password_hash="not-used-in-test",
            role="EMPLOYEE",
        )
        db.session.add(user)
        db.session.flush()
        self._add_plan(user, date(2026, 10, 18))
        db.session.commit()

        report = build_actual_attendance_report("2026-10-18")
        self.assertEqual(report["total_counts"], [0, 0, 0, 0, 0])

    def test_current_hierarchy_labels_map_the_report_groups(self):
        self.assertEqual(
            _classify_group_from_context(
                org_context=("قسم الشؤون الادارية", "دائرة الموارد البشرية", "الإدارة العامة للشؤون الإدارية والمالية"),
            ),
            "finance",
        )
        self.assertEqual(
            _classify_group_from_context(
                org_context=("مستشار لشؤون 48", "الامين العام"),
            ),
            "advisor_48",
        )
        self.assertEqual(
            _classify_group_from_context(
                org_context=("دائرة التدقيق والمتابعة من منظور النوع الاجتماعي",),
            ),
            "social",
        )
        self.assertEqual(
            _classify_group_from_context(
                directorate="الإدارة العامة المتخصصة",
                job_title="مبرمج",
                admin_title="ق. أ. مدير دائرة المعلومات",
            ),
            "organizations",
        )
        self.assertEqual(
            _classify_group_from_context(
                org_context=(
                    "قسم تكنولوجيا الرقمية",
                    "دائرة الاتصالات وتكنولوجيا المعلومات",
                    "الادارة العامة للدوائر المتخصصة",
                    "مساعد الامين العام للمنظمات والبرامج والمشاريع (الادارات التخصصية)",
                ),
            ),
            "projects",
        )
        self.assertEqual(
            _classify_group_from_context(
                job_title="مساعد الأمين العام للمنظمات والبرامج والمشاريع والإدارات التخصصية",
                org_context=(
                    "مدير عام الإدارة العامة للمنظمات",
                    "الإدارة العامة للمنظمات",
                    "الأمين العام",
                ),
            ),
            "organizations",
        )
        self.assertEqual(
            _classify_group_from_context(
                directorate="الإدارة العامة للشؤون الإدارية والمالية",
                org_context=("مكتب الأمين العام",),
            ),
            "finance",
        )

    def test_current_user_directorate_assignment_is_used_when_employee_file_is_stale(self):
        organization = Organization(name_ar="Test Organization")
        db.session.add(organization)
        db.session.flush()
        directorate = Directorate(
            organization_id=organization.id,
            name_ar="الإدارة العامة للشؤون الإدارية والمالية",
        )
        db.session.add(directorate)
        user = self._add_user("شروق زياد شله")
        user.directorate_id = directorate.id
        self._add_plan(user, date(2026, 10, 18))
        db.session.commit()

        report = build_actual_attendance_report("2026-10-18")

        finance = next(group for group in report["groups"] if group["key"] == "finance")
        self.assertIn("شروق شله", finance["days"][0]["names"])

    def test_active_transport_driver_name_matches_an_unlinked_user(self):
        user = self._add_user("إياد مراد جميل دار صافي")
        self._add_plan(user, date(2026, 10, 18))
        db.session.add(TransportDriver(name="اياد صافي", status="ACTIVE"))
        db.session.commit()

        report = build_actual_attendance_report("2026-10-18")

        drivers = next(group for group in report["groups"] if group["key"] == "drivers")
        self.assertIn("إياد صافي", drivers["days"][0]["names"])

    def test_leadership_footer_prioritizes_raef_then_khaloud(self):
        raef = self._add_user("رائف عزات زهدي سلامة")
        raef.role = "ASSISTANT_SECRETARY_GENERAL"
        khaloud = self._add_user("خلود احمد يوسف حنتش")
        khaloud.role = "DIRECTORATE_HEAD"
        director = self._add_user("رائد سامي احمد عصبة")
        director.role = "DIRECTORATE_HEAD"
        for user in (raef, khaloud, director):
            self._add_plan(user, date(2026, 10, 18))
        db.session.commit()

        report = build_actual_attendance_report("2026-10-18")

        self.assertEqual(
            [row["names"][0] for row in report["leadership_rows"]],
            ["رائف سلامة", "خلود حنتش", "رائد عصبة"],
        )
        self.assertEqual(report["leadership_counts"], [3, 3, 3, 3, 3])

    def test_leadership_footer_keeps_rows_aligned_when_a_manager_is_off(self):
        raef = self._add_user("رائف عزات زهدي سلامة")
        raef.role = "ASSISTANT_SECRETARY_GENERAL"
        director = self._add_user("رائد سامي احمد عصبة")
        director.role = "DIRECTORATE_HEAD"
        report_day = date(2026, 10, 18)
        self._add_plan(raef, report_day)
        self._add_plan(director, report_day, off_offsets=(1,))
        db.session.commit()

        report = build_actual_attendance_report(report_day.isoformat())

        self.assertEqual(
            [row["names"] for row in report["leadership_rows"]],
            [
                ["رائف سلامة"] * 5,
                ["رائد عصبة", "", "رائد عصبة", "رائد عصبة", "رائد عصبة"],
            ],
        )
        self.assertEqual(report["leadership_counts"], [2, 1, 2, 2, 2])

    def test_confirmed_current_placements_override_ambiguous_legacy_titles(self):
        office_user = self._add_user("دعاء عبد الله أحمد سلامة")
        organizations_users = [
            self._add_user("نور نبيل فهمي برغوثي"),
            self._add_user("بيان حسين موسى كحله"),
            self._add_user("رحيق داوود صادق شتية"),
            self._add_user("شوكت ياسين شوكت بركات"),
        ]
        for user in [office_user, *organizations_users]:
            self._add_plan(user, date(2026, 10, 18))
        db.session.commit()

        report = build_actual_attendance_report("2026-10-18")

        office = next(group for group in report["groups"] if group["key"] == "office")
        organizations = next(
            group for group in report["groups"] if group["key"] == "organizations"
        )
        projects = next(group for group in report["groups"] if group["key"] == "projects")
        self.assertEqual(office["days"][0]["names"], ["دعاء سلامة"])
        self.assertEqual(
            organizations["days"][0]["names"],
            ["بيان كحله", "رحيق شتية", "شوكت بركات", "نور برغوثي"],
        )
        self.assertEqual(projects["days"][0]["names"], [])


if __name__ == "__main__":
    unittest.main()
