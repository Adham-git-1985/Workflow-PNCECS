import unittest
from unittest.mock import patch

from flask import Flask

from extensions import db
from models import (
    Notification,
    NotificationEmailDelivery,
    User,
    WorkflowInstance,
    WorkflowInstanceStep,
    WorkflowRequest,
    WorkflowStepTask,
)
from workflow.routes import (
    _workflow_closure_recipient_ids,
    close_request,
)


class WorkflowCloseNotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config.update(
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            SECRET_KEY="workflow-close-notification-test",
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

        self.requester = self._user("requester@example.test", "Requester")
        self.reached = self._user("reached@example.test", "Reached")
        self.future = self._user("future@example.test", "Future")

    @staticmethod
    def _user(email, name):
        user = User(
            email=email,
            name=name,
            password_hash="not-used",
            role="EMPLOYEE",
        )
        db.session.add(user)
        db.session.flush()
        return user

    def test_close_notifies_reached_steps_and_queues_their_emails_only(self):
        request_row = WorkflowRequest(
            requester_id=self.requester.id,
            title="Closed workflow",
            status="APPROVED",
        )
        db.session.add(request_row)
        db.session.flush()
        instance = WorkflowInstance(
            request_id=request_row.id,
            current_step_order=2,
            is_completed=True,
        )
        db.session.add(instance)
        db.session.flush()
        db.session.add_all((
            WorkflowInstanceStep(
                instance_id=instance.id,
                step_order=1,
                approver_kind="USER",
                approver_user_id=self.reached.id,
                status="APPROVED",
                decided_by_id=self.reached.id,
            ),
            WorkflowInstanceStep(
                instance_id=instance.id,
                step_order=2,
                approver_kind="USER",
                approver_user_id=self.future.id,
                status="PENDING",
            ),
        ))
        db.session.commit()

        with self.app.test_request_context(method="POST"):
            with patch("workflow.routes.current_user", self.requester), patch(
                "workflow.routes.url_for",
                return_value=f"/workflow/request/{request_row.id}",
            ):
                response = close_request.__wrapped__(request_row.id)

        self.assertEqual(response.status_code, 302)
        notifications = Notification.query.filter_by(
            target_type="WorkflowRequest",
            target_id=request_row.id,
            is_mirror=False,
        ).all()
        self.assertEqual(
            {notification.user_id for notification in notifications},
            {self.requester.id, self.reached.id},
        )
        self.assertNotIn(self.future.id, {notification.user_id for notification in notifications})
        self.assertEqual(
            {delivery.user_id for delivery in NotificationEmailDelivery.query.all()},
            {self.requester.id, self.reached.id},
        )

    def test_parallel_closure_uses_actual_tasks_not_template_candidates(self):
        request_row = WorkflowRequest(
            requester_id=self.requester.id,
            title="Parallel workflow",
            status="APPROVED",
        )
        db.session.add(request_row)
        db.session.flush()
        instance = WorkflowInstance(
            request_id=request_row.id,
            current_step_order=1,
            is_completed=True,
        )
        db.session.add(instance)
        db.session.flush()
        step = WorkflowInstanceStep(
            instance_id=instance.id,
            step_order=1,
            mode="PARALLEL_SYNC",
            approver_kind="USER",
            approver_user_id=self.future.id,
            status="APPROVED",
            decided_by_id=self.reached.id,
        )
        db.session.add(step)
        db.session.flush()
        db.session.add(WorkflowStepTask(
            instance_id=instance.id,
            request_id=request_row.id,
            step_order=1,
            assignee_user_id=self.reached.id,
            status="RESPONDED",
            response="APPROVE",
        ))
        db.session.commit()

        self.assertEqual(
            _workflow_closure_recipient_ids(request_row, instance),
            {self.requester.id, self.reached.id},
        )


if __name__ == "__main__":
    unittest.main()
