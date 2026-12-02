import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from flask import Flask
from sqlalchemy import event

from extensions import db
from models import (
    HRLeaveRequest,
    HRLeaveType,
    HRRequestApprovalStep,
    Notification,
    NotificationEmailDelivery,
    SystemSetting,
    User,
)
from services.notification_email import (
    ATTENDANCE_SCHEDULE_EMAIL_MODE,
    HR_DEDUCTION_EMAIL_MODE,
    HR_REQUEST_EMAIL_MODE,
    MEETING_EMAIL_MODE,
    PORTAL_APPROVAL_EMAIL_MODE,
    HR_REQUEST_RECIPIENT_CANCELLED_REASON,
    NOTIFICATION_EMAILS_DISABLED_REASON,
    enqueue_notification_email,
    send_pending_notification_emails,
)
from utils.events import emit_event


class NotificationEmailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            SECRET_KEY="notification-email-test",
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
        db.drop_all()
        db.create_all()
        self.user = User(
            email="recipient@example.test",
            name="Recipient",
            password_hash="unused",
            role="EMPLOYEE",
        )
        db.session.add_all((
            self.user,
            SystemSetting(key="EMAIL_CIRCULAR_ENABLED", value="1"),
            SystemSetting(key="EMAIL_CIRCULAR_SMTP_HOST", value="smtp.example.test"),
            SystemSetting(key="EMAIL_CIRCULAR_SMTP_PORT", value="25"),
            SystemSetting(key="EMAIL_CIRCULAR_SECURITY", value="none"),
            SystemSetting(key="EMAIL_CIRCULAR_FROM_EMAIL", value="masar.pncecs@gmail.com"),
        ))
        db.session.commit()

    def test_new_notification_stays_in_the_system_without_an_email_outbox_row(self):
        notification = Notification(
            user_id=self.user.id,
            message="In-app notification only",
            source="portal",
            is_read=False,
        )
        db.session.add(notification)
        db.session.commit()

        self.assertTrue(db.session.get(Notification, notification.id).is_visible)
        self.assertEqual(NotificationEmailDelivery.query.count(), 0)
        with patch("services.notification_email._send_email") as send_email:
            self.assertEqual(send_pending_notification_emails(), 0)
        send_email.assert_not_called()

    def test_legacy_pending_notification_email_is_cancelled_without_sending(self):
        notification = Notification(
            user_id=self.user.id,
            message="Old queued notification",
            source="portal",
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()
        delivery = NotificationEmailDelivery(
            notification_id=notification.id,
            user_id=self.user.id,
            status="PENDING",
            attempt_count=0,
        )
        db.session.add(delivery)
        db.session.commit()

        with patch("services.notification_email._send_email") as send_email:
            self.assertEqual(send_pending_notification_emails(), 0)
        send_email.assert_not_called()

        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.status, "CANCELLED")
        self.assertEqual(delivery.attempt_count, 0)
        self.assertEqual(delivery.last_error, NOTIFICATION_EMAILS_DISABLED_REASON)

    def test_attendance_schedule_notification_is_queued_and_sent(self):
        notification = Notification(
            user_id=self.user.id,
            message="Attendance schedule approved",
            source="portal",
            link_url="/portal/hr/attendance/work-schedule",
            email_delivery_mode=ATTENDANCE_SCHEDULE_EMAIL_MODE,
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()

        self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.status, "PENDING")
        with patch("services.notification_email._send_email") as send_email:
            self.assertEqual(send_pending_notification_emails(), 1)
        send_email.assert_called_once()

        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.status, "SENT")
        self.assertIsNotNone(delivery.sent_at)

    def test_meeting_notification_is_queued_and_sent(self):
        notification = Notification(
            user_id=self.user.id,
            message="دعوة اجتماع: مراجعة خطة العمل",
            source="portal",
            link_url="/portal/meetings/42",
            email_delivery_mode=MEETING_EMAIL_MODE,
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()

        self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.status, "PENDING")
        with patch("services.workflow_task_email.smtplib.SMTP") as smtp_class:
            self.assertEqual(send_pending_notification_emails(), 1)

        message = smtp_class.return_value.send_message.call_args.args[0]
        self.assertEqual(message["To"], self.user.email)
        self.assertIn("إشعار اجتماع", message["Subject"])
        html_body = message.get_body(preferencelist=("html",)).get_content()
        self.assertIn("فتح الاجتماع", html_body)
        self.assertEqual(NotificationEmailDelivery.query.one().status, "SENT")

    def test_emit_event_with_email_mode_queues_recipient_delivery(self):
        emit_event(
            actor_id=self.user.id,
            action="PAYSLIP_SENT",
            message="Payslip available",
            target_type="PAYSLIP",
            target_id=42,
            notify_user_id=self.user.id,
            source="portal",
            email_delivery_mode=PORTAL_APPROVAL_EMAIL_MODE,
            auto_commit=False,
        )
        db.session.commit()

        notification = Notification.query.one()
        self.assertEqual(notification.email_delivery_mode, PORTAL_APPROVAL_EMAIL_MODE)
        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.notification_id, notification.id)
        self.assertEqual(delivery.status, "PENDING")

    def test_leave_deduction_email_is_queued_only_for_the_employee(self):
        other_user = User(
            email="other@example.test",
            name="Other",
            password_hash="unused",
            role="EMPLOYEE",
        )
        db.session.add(other_user)
        db.session.flush()
        notification = Notification(
            user_id=self.user.id,
            message="تم اعتماد خصم الإجازة",
            type="HR_DEDUCTION_FINAL",
            source="portal",
            link_url="/portal/hr/me/balances-deductions?year=2026#myDeduction1",
            email_delivery_mode=HR_DEDUCTION_EMAIL_MODE,
            event_key="hr-deduction:final:1:1",
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()

        self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()
        self.assertEqual(NotificationEmailDelivery.query.count(), 1)
        self.assertEqual(NotificationEmailDelivery.query.one().user_id, self.user.id)

        with patch("services.notification_email._send_email") as send_email:
            self.assertEqual(send_pending_notification_emails(), 1)
        send_email.assert_called_once()
        self.assertEqual(send_email.call_args.args[1], self.user.email)

    def test_invalid_leave_deduction_email_shape_is_not_queued(self):
        notification = Notification(
            user_id=self.user.id,
            message="خصم",
            type="HR_DEDUCTION_FINAL",
            source="portal",
            link_url="/portal/hr/deductions/1",
            email_delivery_mode=HR_DEDUCTION_EMAIL_MODE,
            event_key="hr-deduction:final:1:1",
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()
        self.assertFalse(enqueue_notification_email(notification))
        db.session.commit()
        self.assertEqual(NotificationEmailDelivery.query.count(), 0)

    def test_non_hr_email_with_hr_shaped_link_is_not_subject_to_hr_guard(self):
        notification = Notification(
            user_id=self.user.id,
            message="Attendance schedule approved",
            source="portal",
            link_url="/portal/hr/approvals/leaves/999999",
            email_delivery_mode=ATTENDANCE_SCHEDULE_EMAIL_MODE,
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()
        self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        with patch("services.notification_email._send_email") as send_email:
            self.assertEqual(send_pending_notification_emails(), 1)
        send_email.assert_called_once()

        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.status, "SENT")

    def test_hr_request_notification_for_missing_request_is_cancelled(self):
        notification = Notification(
            user_id=self.user.id,
            message="Leave request is waiting for your approval",
            source="portal",
            link_url="/portal/hr/approvals/leaves/123",
            email_delivery_mode=HR_REQUEST_EMAIL_MODE,
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()

        self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        with patch("services.notification_email._send_email") as send_email:
            self.assertEqual(send_pending_notification_emails(), 0)
        send_email.assert_not_called()

        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.user_id, self.user.id)
        self.assertEqual(delivery.status, "CANCELLED")
        self.assertEqual(delivery.attempt_count, 0)
        self.assertEqual(
            delivery.last_error,
            HR_REQUEST_RECIPIENT_CANCELLED_REASON,
        )

    def test_hr_request_email_without_a_valid_request_link_is_cancelled(self):
        notification = Notification(
            user_id=self.user.id,
            message="Leave request update",
            source="portal",
            link_url=None,
            email_delivery_mode=HR_REQUEST_EMAIL_MODE,
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()
        self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        with patch("services.notification_email._send_email") as send_email:
            self.assertEqual(send_pending_notification_emails(), 0)
        send_email.assert_not_called()

        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.status, "CANCELLED")
        self.assertEqual(delivery.attempt_count, 0)
        self.assertEqual(
            delivery.last_error,
            HR_REQUEST_RECIPIENT_CANCELLED_REASON,
        )

    def test_hr_request_email_allows_requester_and_current_approver(self):
        requester = User(
            email="requester@example.test",
            name="Requester",
            password_hash="unused",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(code="ANNUAL", name_ar="Annual")
        db.session.add_all((requester, leave_type))
        db.session.flush()
        leave_request = HRLeaveRequest(
            user_id=requester.id,
            leave_type_id=leave_type.id,
            start_date="2026-10-10",
            end_date="2026-10-10",
            status="SUBMITTED",
        )
        db.session.add(leave_request)
        db.session.flush()
        db.session.add(HRRequestApprovalStep(
            request_kind="LEAVE",
            request_id=leave_request.id,
            flow_revision=1,
            step_order=1,
            stage_code="DIRECT_MANAGER",
            approver_scope="USER",
            approver_user_id=self.user.id,
            # Legacy/damaged snapshots can contain JSON null. The scalar
            # approver column remains the same fallback used by Workflow.
            approver_user_ids="null",
            status="PENDING",
        ))
        notifications = (
            Notification(
                user_id=requester.id,
                message="Your leave request was submitted",
                source="portal",
                link_url=f"/portal/hr/approvals/leaves/{leave_request.id}",
                email_delivery_mode=HR_REQUEST_EMAIL_MODE,
                is_read=False,
            ),
            Notification(
                user_id=self.user.id,
                message="Leave request is waiting for your approval",
                source="portal",
                link_url=f"/portal/hr/approvals/leaves/{leave_request.id}",
                email_delivery_mode=HR_REQUEST_EMAIL_MODE,
                is_read=False,
            ),
        )
        db.session.add_all(notifications)
        db.session.flush()
        for notification in notifications:
            self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        authorization_queries = []

        def capture_authorization_query(_conn, _cursor, statement, _params, _context, _many):
            normalized = " ".join(statement.lower().split())
            if "hr_leave_request" in normalized and "hr_request_approval_step" in normalized:
                authorization_queries.append(normalized)

        event.listen(db.engine, "before_cursor_execute", capture_authorization_query)
        try:
            with patch("services.notification_email._send_email") as send_email:
                self.assertEqual(send_pending_notification_emails(), 2)
        finally:
            event.remove(db.engine, "before_cursor_execute", capture_authorization_query)

        self.assertEqual(send_email.call_count, 2)
        self.assertEqual(len(authorization_queries), 2)
        self.assertTrue(all("left outer join hr_request_approval_step" in sql for sql in authorization_queries))
        self.assertEqual(
            {delivery.status for delivery in NotificationEmailDelivery.query.all()},
            {"SENT"},
        )

    def test_hr_request_recipient_is_rechecked_between_deliveries(self):
        requester = User(
            email="requester-live-check@example.test",
            name="Requester",
            password_hash="unused",
            role="EMPLOYEE",
        )
        replacement = User(
            email="replacement-approver@example.test",
            name="Replacement",
            password_hash="unused",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(code="ANNUAL", name_ar="Annual")
        db.session.add_all((requester, replacement, leave_type))
        db.session.flush()
        leave_request = HRLeaveRequest(
            user_id=requester.id,
            leave_type_id=leave_type.id,
            start_date="2026-10-10",
            end_date="2026-10-10",
            status="SUBMITTED",
        )
        db.session.add(leave_request)
        db.session.flush()
        approval_step = HRRequestApprovalStep(
            request_kind="LEAVE",
            request_id=leave_request.id,
            flow_revision=1,
            step_order=1,
            stage_code="DIRECT_MANAGER",
            approver_scope="USER",
            approver_user_id=self.user.id,
            approver_user_ids=f"[{self.user.id}]",
            status="PENDING",
        )
        db.session.add(approval_step)
        notifications = (
            Notification(
                user_id=requester.id,
                message="Your leave request was submitted",
                source="portal",
                link_url=f"/portal/hr/approvals/leaves/{leave_request.id}",
                email_delivery_mode=HR_REQUEST_EMAIL_MODE,
                is_read=False,
            ),
            Notification(
                user_id=self.user.id,
                message="Old approval assignment",
                source="portal",
                link_url=f"/portal/hr/approvals/leaves/{leave_request.id}",
                email_delivery_mode=HR_REQUEST_EMAIL_MODE,
                is_read=False,
            ),
        )
        db.session.add_all(notifications)
        db.session.flush()
        for notification in notifications:
            self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        def reassign_after_first_send(*_args, **_kwargs):
            step = db.session.get(HRRequestApprovalStep, approval_step.id)
            step.approver_user_id = replacement.id
            step.approver_user_ids = f"[{replacement.id}]"
            db.session.commit()

        with patch(
            "services.notification_email._send_email",
            side_effect=reassign_after_first_send,
        ) as send_email:
            self.assertEqual(send_pending_notification_emails(), 1)

        self.assertEqual(send_email.call_count, 1)
        statuses = {
            delivery.user_id: delivery.status
            for delivery in NotificationEmailDelivery.query.all()
        }
        self.assertEqual(statuses[requester.id], "SENT")
        self.assertEqual(statuses[self.user.id], "CANCELLED")

    def test_hr_request_email_cancels_unrelated_or_stale_recipient(self):
        requester = User(
            email="requester@example.test",
            name="Requester",
            password_hash="unused",
            role="EMPLOYEE",
        )
        current_approver = User(
            email="current-approver@example.test",
            name="Current approver",
            password_hash="unused",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(code="ANNUAL", name_ar="Annual")
        db.session.add_all((requester, current_approver, leave_type))
        db.session.flush()
        leave_request = HRLeaveRequest(
            user_id=requester.id,
            leave_type_id=leave_type.id,
            start_date="2026-10-10",
            end_date="2026-10-10",
            status="SUBMITTED",
        )
        db.session.add(leave_request)
        db.session.flush()
        db.session.add(HRRequestApprovalStep(
            request_kind="LEAVE",
            request_id=leave_request.id,
            flow_revision=1,
            step_order=1,
            stage_code="DIRECT_MANAGER",
            approver_scope="USER",
            approver_user_id=current_approver.id,
            approver_user_ids=f"[{current_approver.id}]",
            status="PENDING",
        ))
        notification = Notification(
            user_id=self.user.id,
            message="Old leave approval assignment",
            source="portal",
            link_url=f"/portal/hr/approvals/leaves/{leave_request.id}",
            email_delivery_mode=HR_REQUEST_EMAIL_MODE,
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()
        self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        with patch("services.notification_email._send_email") as send_email:
            self.assertEqual(send_pending_notification_emails(), 0)
        send_email.assert_not_called()

        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.status, "CANCELLED")
        self.assertEqual(delivery.attempt_count, 0)
        self.assertEqual(
            delivery.last_error,
            HR_REQUEST_RECIPIENT_CANCELLED_REASON,
        )

    def test_hr_request_decision_email_allows_the_decision_actor(self):
        requester = User(
            email="requester@example.test",
            name="Requester",
            password_hash="unused",
            role="EMPLOYEE",
        )
        leave_type = HRLeaveType(code="ANNUAL", name_ar="Annual")
        db.session.add_all((requester, leave_type))
        db.session.flush()
        leave_request = HRLeaveRequest(
            user_id=requester.id,
            leave_type_id=leave_type.id,
            start_date="2026-10-10",
            end_date="2026-10-10",
            status="APPROVED",
            decided_by_id=self.user.id,
        )
        db.session.add(leave_request)
        db.session.flush()
        notification = Notification(
            user_id=self.user.id,
            actor_id=self.user.id,
            type="HR_REQUEST_APPROVED",
            message="Leave request approved",
            source="portal",
            link_url=f"/portal/hr/approvals/leaves/{leave_request.id}",
            email_delivery_mode=HR_REQUEST_EMAIL_MODE,
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()
        self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        with patch("services.notification_email._send_email") as send_email:
            self.assertEqual(send_pending_notification_emails(), 1)
        send_email.assert_called_once()

        delivery = NotificationEmailDelivery.query.one()
        self.assertEqual(delivery.status, "SENT")

    def test_notification_email_is_retried_once_and_then_stops(self):
        notification = Notification(
            user_id=self.user.id,
            message="Attendance schedule approved",
            source="portal",
            email_delivery_mode=ATTENDANCE_SCHEDULE_EMAIL_MODE,
            is_read=False,
        )
        db.session.add(notification)
        db.session.flush()
        self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()
        first_attempt = datetime(2026, 8, 28, 8, 0)

        with patch(
            "services.notification_email._send_email",
            side_effect=RuntimeError("mailbox unavailable"),
        ) as send_email:
            self.assertEqual(
                send_pending_notification_emails(now=first_attempt),
                0,
            )
            delivery = NotificationEmailDelivery.query.one()
            self.assertEqual(delivery.status, "PENDING")
            self.assertEqual(delivery.attempt_count, 1)

            self.assertEqual(
                send_pending_notification_emails(
                    now=first_attempt + timedelta(minutes=3),
                ),
                0,
            )
            delivery = NotificationEmailDelivery.query.one()
            self.assertEqual(delivery.status, "FAILED")
            self.assertEqual(delivery.attempt_count, 2)

            self.assertEqual(
                send_pending_notification_emails(
                    now=first_attempt + timedelta(minutes=10),
                ),
                0,
            )

        self.assertEqual(send_email.call_count, 2)

    def test_email_worker_applies_the_delivery_limit_in_sql(self):
        for index in range(12):
            notification = Notification(
                user_id=self.user.id,
                message=f"Bounded delivery {index}",
                source="portal",
                email_delivery_mode=ATTENDANCE_SCHEDULE_EMAIL_MODE,
                is_read=False,
            )
            db.session.add(notification)
            db.session.flush()
            self.assertTrue(enqueue_notification_email(notification))
        db.session.commit()

        statements = []

        def capture_queries(_conn, _cursor, statement, _params, _context, _many):
            normalized = " ".join(statement.lower().split())
            if normalized.startswith("select") and "notification_email_deliveries" in normalized:
                statements.append(normalized)

        event.listen(db.engine, "before_cursor_execute", capture_queries)
        try:
            with patch("services.notification_email._send_email") as send_email:
                self.assertEqual(send_pending_notification_emails(limit=3), 3)
        finally:
            event.remove(db.engine, "before_cursor_execute", capture_queries)

        self.assertEqual(send_email.call_count, 3)
        self.assertEqual(NotificationEmailDelivery.query.filter_by(status="SENT").count(), 3)
        self.assertEqual(NotificationEmailDelivery.query.filter_by(status="PENDING").count(), 9)
        bounded_selects = [
            sql for sql in statements
            if "order by notification_email_deliveries.created_at asc" in sql
        ]
        self.assertEqual(len(bounded_selects), 1)
        self.assertIn(" limit ", bounded_selects[0])
        self.assertIn("exists (select notification.id", bounded_selects[0])
        self.assertIn(
            "notification.id = notification_email_deliveries.notification_id",
            bounded_selects[0],
        )


if __name__ == "__main__":
    unittest.main()
