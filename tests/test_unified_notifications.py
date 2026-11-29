import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask, g
from flask_login import LoginManager
from jinja2 import ChoiceLoader, DictLoader

from extensions import db
from models import AuditLog, Notification, PortalCircular, TroubleTicket, User, UserPermission
from portal import portal_bp
from utils.events import emit_event
from utils.notification_links import notification_target_path, safe_local_notification_url
from workflow import workflow_bp


class UnifiedNotificationRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        project_root = Path(__file__).resolve().parents[1]
        cls.app = Flask(
            __name__,
            instance_path=cls.temp_dir.name,
            template_folder=str(project_root / "templates"),
            static_folder=str(project_root / "static"),
        )
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="unified-notification-test",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(cls.app)
        login_manager = LoginManager()
        login_manager.init_app(cls.app)

        @login_manager.user_loader
        def load_user(user_id):
            try:
                return db.session.get(User, int(user_id))
            except (TypeError, ValueError):
                return None

        cls.app.register_blueprint(workflow_bp)
        cls.app.register_blueprint(portal_bp)
        cls.app.jinja_loader = ChoiceLoader([
            DictLoader({
                "layout.html": "{% block content %}{% endblock %}",
                "portal/layout.html": "{% block content %}{% endblock %}",
            }),
            cls.app.jinja_loader,
        ])
        cls.app.jinja_env.filters["ui_label"] = lambda value: value
        cls.context = cls.app.app_context()
        cls.context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.context.pop()
        cls.temp_dir.cleanup()

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()
        self.user = User(
            email="notifications@example.test",
            name="Notifications User",
            password_hash="not-used-in-test",
            role="SUPER_ADMIN",
        )
        self.other_user = User(
            email="other-notifications@example.test",
            name="Other User",
            password_hash="not-used-in-test",
            role="EMPLOYEE",
        )
        db.session.add_all((self.user, self.other_user))
        db.session.commit()

    def _login(self, client, user_id):
        g.pop("_login_user", None)
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user_id)
            session["_fresh"] = True

    def test_masar_inbox_excludes_portal_notifications(self):
        workflow_notification = Notification(
            user_id=self.user.id,
            message="تحديث طلب مسار",
            source="workflow",
            link_url="/workflow/request/81",
            is_read=False,
        )
        portal_notification = Notification(
            user_id=self.user.id,
            message="تذكرة دعم جديدة #42",
            source="portal",
            type="PORTAL",
            link_url="/portal/trouble-tickets/42",
            is_read=False,
        )
        db.session.add_all((workflow_notification, portal_notification))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.get("/workflow/notifications")
            count_response = client.get("/workflow/notifications/unread-count")
            portal_response = client.get("/portal/notifications")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("تحديث طلب مسار", body)
        self.assertNotIn("تذكرة دعم جديدة #42", body)
        self.assertNotIn(f"/portal/notifications/{portal_notification.id}/open", body)
        self.assertEqual(count_response.get_json(), {"count": 1})
        self.assertEqual(portal_response.status_code, 200)
        portal_body = portal_response.get_data(as_text=True)
        self.assertIn("تذكرة دعم جديدة #42", portal_body)
        self.assertIn(f"/portal/notifications/{portal_notification.id}/open", portal_body)

    def test_admin_broadcast_is_visible_in_both_notification_inboxes(self):
        broadcast = Notification(
            user_id=self.user.id,
            message="تحديث نظامي جديد",
            source="portal",
            type="INFO",
            target_type="ADMIN_BROADCAST",
            link_url="/messages/view/123",
            is_read=False,
        )
        db.session.add(broadcast)
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            workflow_response = client.get("/workflow/notifications")
            workflow_count = client.get("/workflow/notifications/unread-count")
            portal_response = client.get("/portal/notifications")
            workflow_poll = client.get(
                "/workflow/notifications/poll?source=workflow&after_id=0"
            ).get_json()
            portal_poll = client.get(
                "/workflow/notifications/poll?source=portal&after_id=0"
            ).get_json()

        self.assertEqual(workflow_response.status_code, 200)
        self.assertIn("تحديث نظامي جديد", workflow_response.get_data(as_text=True))
        self.assertIn(
            f"/portal/notifications/{broadcast.id}/open",
            workflow_response.get_data(as_text=True),
        )
        self.assertEqual(workflow_count.get_json(), {"count": 1})
        self.assertEqual(portal_response.status_code, 200)
        self.assertIn("تحديث نظامي جديد", portal_response.get_data(as_text=True))
        self.assertEqual(
            [row["notification_id"] for row in workflow_poll["notifications"]],
            [broadcast.id],
        )
        self.assertEqual(workflow_poll["unread"], 1)
        self.assertEqual(
            [row["notification_id"] for row in portal_poll["notifications"]],
            [broadcast.id],
        )
        self.assertEqual(portal_poll["unread"], 1)

    def test_notification_poll_is_scoped_to_requested_source(self):
        workflow_notification = Notification(
            user_id=self.user.id,
            message="تحديث مسار",
            source="workflow",
            link_url="/workflow/request/82",
            is_read=False,
        )
        portal_notification = Notification(
            user_id=self.user.id,
            message="طلب حركة جديد",
            source="portal",
            link_url="/portal/transport/permits/17",
            is_read=False,
        )
        db.session.add_all((workflow_notification, portal_notification))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            workflow_payload = client.get(
                "/workflow/notifications/poll?source=workflow&after_id=0"
            ).get_json()
            portal_payload = client.get(
                "/workflow/notifications/poll?source=portal&after_id=0"
            ).get_json()

        self.assertEqual(
            [row["notification_id"] for row in workflow_payload["notifications"]],
            [workflow_notification.id],
        )
        self.assertEqual(
            [row["notification_id"] for row in portal_payload["notifications"]],
            [portal_notification.id],
        )
        self.assertEqual(workflow_payload["unread"], 1)
        self.assertEqual(portal_payload["unread"], 1)

    def test_open_notification_marks_portal_row_read_and_redirects_to_ticket(self):
        notification = Notification(
            user_id=self.user.id,
            message="تذكرة دعم جديدة #73",
            source="portal",
            type="PORTAL",
            link_url="/portal/trouble-tickets/73",
            is_read=False,
        )
        db.session.add(notification)
        db.session.commit()
        notification_id = notification.id

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.get(f"/portal/notifications/{notification_id}/open")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/portal/trouble-tickets/73")
        self.assertTrue(db.session.get(Notification, notification_id).is_read)

    def test_open_notification_without_a_destination_still_marks_it_read(self):
        notification = Notification(
            user_id=self.user.id,
            message="إشعار قديم بلا رابط",
            source="portal",
            type="PORTAL",
            is_read=False,
        )
        db.session.add(notification)
        db.session.commit()
        notification_id = notification.id

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.get(f"/portal/notifications/{notification_id}/open")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/portal/notifications")
        self.assertTrue(db.session.get(Notification, notification_id).is_read)

    def test_legacy_ticket_number_is_linked_without_matching_a_workflow_request(self):
        notification = Notification(
            user_id=self.user.id,
            message="تم تحديث تذكرة الدعم #19",
            source="portal",
            type="PORTAL",
            is_read=False,
        )
        db.session.add(notification)
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.get(f"/workflow/notifications/{notification.id}/open")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/portal/trouble-tickets/19")

    def test_workflow_open_continues_when_read_receipt_commit_fails(self):
        notification = Notification(
            user_id=self.user.id,
            message="ØªØ­Ø¯ÙŠØ« Ù…Ø³Ø§Ø±",
            source="workflow",
            link_url="/workflow/request/81",
            is_read=False,
        )
        db.session.add(notification)
        db.session.commit()
        notification_id = notification.id

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            with patch(
                "workflow.routes.db.session.commit",
                side_effect=RuntimeError("simulated SQLite write failure"),
            ):
                response = client.get(f"/workflow/notifications/{notification_id}/open")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/workflow/request/81")
        self.assertFalse(db.session.get(Notification, notification_id).is_read)

    def test_mark_all_read_is_limited_to_workflow_notifications(self):
        db.session.add_all((
            Notification(user_id=self.user.id, message="Workflow", source="workflow", is_read=False),
            Notification(user_id=self.user.id, message="Portal", source="portal", is_read=False),
            Notification(user_id=self.other_user.id, message="Other", source="portal", is_read=False),
        ))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.post("/workflow/notifications/mark-all-read")

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            Notification.query.filter_by(
                user_id=self.user.id,
                source="workflow",
            ).one().is_read
        )
        self.assertFalse(
            Notification.query.filter_by(
                user_id=self.user.id,
                source="portal",
            ).one().is_read
        )
        self.assertFalse(Notification.query.filter_by(user_id=self.other_user.id).one().is_read)

    def test_portal_user_can_delete_own_notification(self):
        notification = Notification(
            user_id=self.user.id,
            message="Portal notification to delete",
            source="portal",
            is_read=False,
        )
        other_notification = Notification(
            user_id=self.other_user.id,
            message="Other user's notification",
            source="portal",
            is_read=False,
        )
        db.session.add_all((notification, other_notification))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.post(
                "/portal/notifications",
                data={"action": "DELETE_ONE", "id": notification.id},
            )
            other_response = client.post(
                "/portal/notifications",
                data={"action": "DELETE_ONE", "id": other_notification.id},
            )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(db.session.get(Notification, notification.id).is_visible)
        self.assertTrue(db.session.get(Notification, notification.id).is_read)
        self.assertTrue(db.session.get(Notification, other_notification.id).is_visible)
        self.assertFalse(db.session.get(Notification, other_notification.id).is_read)
        self.assertEqual(other_response.status_code, 302)

    def test_super_admin_can_delete_a_selected_notification_for_an_employee(self):
        portal_notification = Notification(
            user_id=self.other_user.id,
            message="Portal notification to remove",
            source="portal",
            is_read=False,
        )
        workflow_notification = Notification(
            user_id=self.other_user.id,
            message="Workflow notification to remove",
            source="workflow",
            is_read=False,
        )
        sent_tracking_notification = Notification(
            user_id=self.other_user.id,
            message="Sent tracking notification",
            source="workflow",
            is_mirror=True,
            is_read=False,
        )
        own_notification = Notification(
            user_id=self.user.id,
            message="Super admin notification",
            source="portal",
            is_read=False,
        )
        db.session.add_all((
            portal_notification,
            workflow_notification,
            sent_tracking_notification,
            own_notification,
        ))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            page = client.get(f"/portal/admin/notifications?user_id={self.other_user.id}")
            response = client.post(
                "/portal/admin/notifications",
                data={
                    "target_user_id": str(self.other_user.id),
                    "notification_ids": [
                        str(portal_notification.id),
                        str(own_notification.id),
                    ],
                },
            )

        self.assertEqual(page.status_code, 200)
        self.assertIn(self.other_user.email.encode("utf-8"), page.data)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(db.session.get(Notification, portal_notification.id).is_visible)
        self.assertTrue(db.session.get(Notification, workflow_notification.id).is_visible)
        self.assertTrue(db.session.get(Notification, portal_notification.id).is_read)
        self.assertFalse(db.session.get(Notification, workflow_notification.id).is_read)
        self.assertTrue(db.session.get(Notification, sent_tracking_notification.id).is_visible)
        self.assertTrue(db.session.get(Notification, own_notification.id).is_visible)
        self.assertIsNotNone(AuditLog.query.filter_by(
            action="SUPER_ADMIN_NOTIFICATIONS_DELETE",
            user_id=self.user.id,
        ).first())

    def test_super_admin_can_view_portal_and_masar_notifications_in_one_screen(self):
        portal_notification = Notification(
            user_id=self.other_user.id,
            message="Merged portal notification",
            source="portal",
            is_read=False,
        )
        workflow_notification = Notification(
            user_id=self.other_user.id,
            message="Merged Masar notification",
            source="workflow",
            is_read=False,
        )
        db.session.add_all((portal_notification, workflow_notification))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            merged_response = client.get(
                "/portal/admin/notifications",
                query_string={"user_id": self.other_user.id, "source": "all"},
            )
            portal_response = client.get(
                "/portal/admin/notifications",
                query_string={"user_id": self.other_user.id, "source": "portal"},
            )
            workflow_response = client.get(
                "/portal/admin/notifications",
                query_string={"user_id": self.other_user.id, "source": "workflow"},
            )

        self.assertEqual(merged_response.status_code, 200)
        merged_body = merged_response.get_data(as_text=True)
        self.assertIn(portal_notification.message, merged_body)
        self.assertIn(workflow_notification.message, merged_body)
        self.assertIn("البوابة الإدارية", merged_body)
        self.assertIn("مسار", merged_body)

        self.assertEqual(portal_response.status_code, 200)
        portal_body = portal_response.get_data(as_text=True)
        self.assertIn(portal_notification.message, portal_body)
        self.assertNotIn(workflow_notification.message, portal_body)

        self.assertEqual(workflow_response.status_code, 200)
        workflow_body = workflow_response.get_data(as_text=True)
        self.assertIn(workflow_notification.message, workflow_body)
        self.assertNotIn(portal_notification.message, workflow_body)

    def test_non_super_admin_cannot_manage_employee_notifications(self):
        with self.app.test_client() as client:
            self._login(client, self.other_user.id)
            get_response = client.get("/portal/admin/notifications")
            post_response = client.post(
                "/portal/admin/notifications",
                data={"user_ids": str(self.user.id)},
            )

        self.assertEqual(get_response.status_code, 403)
        self.assertEqual(post_response.status_code, 403)

    def test_admin_notification_search_filters_selected_employee_notifications(self):
        matching_notification = Notification(
            user_id=self.other_user.id,
            message="HR request routing error for leave request 94",
            type="HR_REQUEST_ROUTING_ERROR",
            source="portal",
            is_read=False,
        )
        other_notification = Notification(
            user_id=self.other_user.id,
            message="A different portal notification",
            type="INFO",
            source="portal",
            is_read=False,
        )
        db.session.add_all((matching_notification, other_notification))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.get(
                "/portal/admin/notifications",
                query_string={
                    "q": self.other_user.name,
                    "user_id": self.other_user.id,
                    "notification_q": "ROUTING_ERROR",
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn(matching_notification.message, body)
        self.assertNotIn(other_notification.message, body)
        self.assertIn('name="notification_q"', body)
        self.assertIn("ROUTING_ERROR", body)

    def test_opening_circular_clears_its_portal_notification(self):
        circular = PortalCircular(
            title="تعميم موحد",
            body="محتوى التعميم",
            target_scope="ALL",
            is_active=True,
            created_by_user_id=self.user.id,
        )
        db.session.add(circular)
        db.session.flush()
        notification = Notification(
            user_id=self.user.id,
            message=f"تعميم جديد: {circular.title}",
            source="portal",
            type="INFO",
            link_url=f"/portal/circulars/{circular.id}",
            is_read=False,
        )
        db.session.add(notification)
        db.session.commit()
        notification_id = notification.id

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.get(f"/portal/circulars/{circular.id}")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(db.session.get(Notification, notification_id).is_read)

    def test_new_support_ticket_notifies_admin_with_a_direct_link(self):
        with self.app.test_client() as client:
            self._login(client, self.other_user.id)
            response = client.post(
                "/portal/trouble-tickets/new",
                data={
                    "subject": "مشكلة في الدخول",
                    "description": "لا أستطيع فتح النظام",
                    "category": "SYSTEM",
                    "priority": "HIGH",
                },
            )

        self.assertEqual(response.status_code, 302)
        ticket = TroubleTicket.query.one()
        notification = Notification.query.filter_by(user_id=self.user.id, source="portal").one()
        self.assertIn(f"#{ticket.id}", notification.message)
        self.assertEqual(notification.link_url, f"/portal/trouble-tickets/{ticket.id}")

    def test_assigned_user_can_follow_ticket_without_becoming_a_ticket_manager(self):
        admin = User(
            email="admin@example.test",
            name="Admin",
            password_hash="not-used-in-test",
            role="ADMIN",
        )
        support_agent = User(
            email="support-agent@example.test",
            name="Support Agent",
            password_hash="not-used-in-test",
            role="EMPLOYEE",
        )
        db.session.add_all((admin, support_agent))
        db.session.flush()
        db.session.add(UserPermission(
            user_id=support_agent.id,
            key="TROUBLE_TICKETS_MANAGE",
            is_allowed=True,
        ))
        ticket = TroubleTicket(
            requester_id=self.other_user.id,
            assigned_to_id=support_agent.id,
            subject="Restricted support ticket",
            description="Only the requester and administrators may view this.",
            category="SYSTEM",
            priority="HIGH",
            status="OPEN",
        )
        db.session.add(ticket)
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, support_agent.id)
            list_response = client.get("/portal/trouble-tickets?scope=all")
            detail_response = client.get(f"/portal/trouble-tickets/{ticket.id}")
            manage_response = client.get("/portal/trouble-tickets/manage")

        self.assertEqual(list_response.status_code, 200)
        self.assertIn("Restricted support ticket", list_response.get_data(as_text=True))
        self.assertEqual(detail_response.status_code, 200)
        self.assertEqual(manage_response.status_code, 403)

        with self.app.test_client() as client:
            self._login(client, admin.id)
            admin_detail_response = client.get(f"/portal/trouble-tickets/{ticket.id}")

        self.assertEqual(admin_detail_response.status_code, 200)

        with self.app.test_client() as client:
            self._login(client, self.other_user.id)
            response = client.post(
                f"/portal/trouble-tickets/{ticket.id}",
                data={"action": "comment", "body": "Please review the latest details."},
            )

        self.assertEqual(response.status_code, 302)
        comment_recipients = {
            notification.user_id
            for notification in Notification.query.filter_by(type="TROUBLE_TICKET").all()
        }
        self.assertEqual(comment_recipients, {self.user.id, admin.id, support_agent.id})

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.post(
                f"/portal/trouble-tickets/{ticket.id}",
                data={"action": "update", "status": "RESOLVED", "assigned_to_id": ""},
            )

        self.assertEqual(response.status_code, 302)
        update_recipients = {
            notification.user_id
            for notification in Notification.query.filter_by(type="TROUBLE_TICKET").all()
            if "تم تحديث تذكرة الدعم" in notification.message
        }
        self.assertEqual(update_recipients, {admin.id})
        requester_update_recipients = {
            notification.user_id
            for notification in Notification.query.filter_by(
                type="TROUBLE_TICKET_REQUESTER_UPDATE",
            ).all()
            if "تم تحديث تذكرة الدعم" in notification.message
        }
        self.assertEqual(requester_update_recipients, {self.other_user.id})

    def test_admin_can_assign_a_ticket_to_any_user_without_notifying_others(self):
        admin = User(
            email="admin-assignment@example.test",
            name="Admin Assignment",
            password_hash="not-used-in-test",
            role="ADMIN",
        )
        assignee = User(
            email="assignee@example.test",
            name="Assigned Employee",
            password_hash="not-used-in-test",
            role="EMPLOYEE",
        )
        unrelated_user = User(
            email="unrelated@example.test",
            name="Unrelated Employee",
            password_hash="not-used-in-test",
            role="EMPLOYEE",
        )
        ticket = TroubleTicket(
            requester_id=self.other_user.id,
            subject="Assign this ticket",
            description="Only the selected employee should receive it.",
            category="SYSTEM",
            priority="NORMAL",
            status="OPEN",
        )
        db.session.add_all((admin, assignee, unrelated_user, ticket))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.post(
                f"/portal/trouble-tickets/{ticket.id}",
                data={
                    "action": "update",
                    "status": "IN_PROGRESS",
                    "assigned_to_id": str(assignee.id),
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(db.session.get(TroubleTicket, ticket.id).assigned_to_id, assignee.id)
        assignment_recipients = {
            notification.user_id
            for notification in Notification.query.filter(Notification.message.contains("تم إسناد تذكرة الدعم")).all()
        }
        self.assertEqual(assignment_recipients, {assignee.id})
        all_update_recipients = {
            notification.user_id
            for notification in Notification.query.filter(
                Notification.link_url == f"/portal/trouble-tickets/{ticket.id}"
            ).all()
        }
        self.assertEqual(all_update_recipients, {admin.id, assignee.id, self.other_user.id})
        self.assertNotIn(unrelated_user.id, all_update_recipients)

        with self.app.test_client() as client:
            self._login(client, assignee.id)
            list_response = client.get("/portal/trouble-tickets")
            detail_response = client.get(f"/portal/trouble-tickets/{ticket.id}")

        self.assertEqual(list_response.status_code, 200)
        self.assertIn("Assign this ticket", list_response.get_data(as_text=True))
        self.assertEqual(detail_response.status_code, 200)

    def test_support_ticket_search_matches_requester_email(self):
        matching_ticket = TroubleTicket(
            requester_id=self.other_user.id,
            subject="Printer connection issue",
            description="The office printer is unavailable.",
            category="HARDWARE",
            priority="NORMAL",
            status="OPEN",
        )
        non_matching_ticket = TroubleTicket(
            requester_id=self.user.id,
            subject="Network access issue",
            description="The network connection is slow.",
            category="NETWORK",
            priority="NORMAL",
            status="OPEN",
        )
        db.session.add_all((matching_ticket, non_matching_ticket))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.get("/portal/trouble-tickets?scope=all&q=other-notifications%40example.test")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Printer connection issue", body)
        self.assertNotIn("Network access issue", body)

    def test_support_ticket_management_search_preserves_status_filter(self):
        matching_ticket = TroubleTicket(
            requester_id=self.other_user.id,
            subject="Scanner attachment is unavailable",
            description="The scanner cannot upload a PDF.",
            category="HARDWARE",
            priority="HIGH",
            status="OPEN",
        )
        non_matching_ticket = TroubleTicket(
            requester_id=self.other_user.id,
            subject="Scanner attachment is unavailable",
            description="The scanner cannot upload a PDF.",
            category="HARDWARE",
            priority="HIGH",
            status="CLOSED",
        )
        db.session.add_all((matching_ticket, non_matching_ticket))
        db.session.commit()

        with self.app.test_client() as client:
            self._login(client, self.user.id)
            response = client.get("/portal/trouble-tickets/manage?status=OPEN&q=scanner")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn(f"#{matching_ticket.id}", body)
        self.assertNotIn(f"#{non_matching_ticket.id}", body)

    def test_workflow_events_store_the_request_destination(self):
        emit_event(
            actor_id=self.user.id,
            action="REQUEST_UPDATE",
            message="تم تحديث الطلب #33",
            target_type="WorkflowRequest",
            target_id=33,
            notify_user_id=self.other_user.id,
            auto_commit=False,
        )
        db.session.commit()

        notification = Notification.query.filter_by(user_id=self.other_user.id).one()
        self.assertEqual(notification.link_url, "/workflow/request/33")


class NotificationLinkHelperTests(unittest.TestCase):
    def test_target_paths_cover_workflow_ticket_and_portal_requests(self):
        self.assertEqual(notification_target_path("WorkflowRequest", 5), "/workflow/request/5")
        self.assertEqual(notification_target_path("TROUBLE_TICKET", 7), "/portal/trouble-tickets/7")
        self.assertEqual(
            notification_target_path("HR_SS_REQUEST", 9),
            "/portal/hr/self-service/requests/9",
        )

    def test_external_notification_links_are_rejected(self):
        self.assertIsNone(safe_local_notification_url("https://example.test/request/1"))
        self.assertIsNone(safe_local_notification_url("//example.test/request/1"))
        self.assertEqual(safe_local_notification_url("/portal/request/1"), "/portal/request/1")


if __name__ == "__main__":
    unittest.main()
