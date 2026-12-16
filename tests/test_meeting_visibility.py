import unittest
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from flask import Flask, g
from flask_login import LoginManager
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy import event

from extensions import db
from models import (
    AuditLog,
    Notification,
    NotificationEmailDelivery,
    PortalMeeting,
    PortalMeetingAgendaItem,
    PortalMeetingAttachment,
    PortalMeetingMinutesFile,
    PortalMeetingPermission,
    PortalMeetingParticipant,
    PortalMeetingTask,
    PortalMeetingTaskAssignee,
    User,
    UserPermission,
    WorkflowInstance,
    WorkflowRequest,
)
from portal import portal_bp
from portal.routes import _meeting_minutes_file_path, _meeting_notify_users


class MeetingVisibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        project_root = Path(__file__).resolve().parents[1]
        cls.app = Flask(
            __name__,
            template_folder=str(project_root / "templates"),
            static_folder=str(project_root / "static"),
        )
        cls.app.config.update(
            TESTING=True,
            SECRET_KEY="meeting-visibility-test",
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

        cls.app.register_blueprint(portal_bp)
        cls.app.jinja_loader = ChoiceLoader([
            DictLoader({"portal/layout.html": "{% block content %}{% endblock %}"}),
            cls.app.jinja_loader,
        ])
        cls.app.jinja_env.globals["csrf_token"] = lambda: "test-token"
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

        self.organizer = User(email="organizer@example.test", name="Organizer", password_hash="x")
        self.invitee = User(email="invitee@example.test", name="Invitee", password_hash="x")
        self.outsider = User(email="outsider@example.test", name="Outsider", password_hash="x")
        self.meetings_admin = User(email="meetings-admin@example.test", name="Meetings Admin", password_hash="x")
        self.admin = User(email="admin@example.test", name="Admin", password_hash="x", role="ADMIN")
        self.super_admin = User(email="super-admin@example.test", name="Super Admin", password_hash="x", role="SUPER_ADMIN")
        db.session.add_all((
            self.organizer,
            self.invitee,
            self.outsider,
            self.meetings_admin,
            self.admin,
            self.super_admin,
        ))
        db.session.flush()
        db.session.add_all([
            UserPermission(user_id=user.id, key="PORTAL_READ", is_allowed=True)
            for user in (
                self.organizer,
                self.invitee,
                self.outsider,
                self.meetings_admin,
                self.admin,
                self.super_admin,
            )
        ])
        db.session.add(UserPermission(
            user_id=self.organizer.id,
            key="PORTAL_MEETINGS_MANAGE",
            is_allowed=True,
        ))
        db.session.add(UserPermission(
            user_id=self.meetings_admin.id,
            key="PORTAL_MEETINGS_MANAGE",
            is_allowed=True,
        ))

        self.meeting = PortalMeeting(
            title="Private strategy meeting",
            start_at=datetime.utcnow() + timedelta(days=1),
            created_by_user_id=self.organizer.id,
        )
        db.session.add(self.meeting)
        db.session.flush()
        db.session.add(PortalMeetingParticipant(
            meeting_id=self.meeting.id,
            user_id=self.invitee.id,
            role="ATTENDEE",
            attendance_status="INVITED",
        ))
        # This legacy-style task must not grant an unrelated user access.
        self.outsider_task = PortalMeetingTask(
            meeting_id=self.meeting.id,
            title="Private follow-up",
            assignee_user_id=self.outsider.id,
            created_by_user_id=self.organizer.id,
        )
        db.session.add(self.outsider_task)
        db.session.commit()

    def _login(self, client, user_id):
        g.pop("_login_user", None)
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(user_id)
            session["_fresh"] = True

    def test_only_organizer_and_invitee_can_view_the_meeting(self):
        client = self.app.test_client()

        self._login(client, self.organizer.id)
        self.assertEqual(client.get(f"/portal/meetings/{self.meeting.id}").status_code, 200)

        self._login(client, self.invitee.id)
        invitation_view = client.get(f"/portal/meetings/{self.meeting.id}")
        self.assertEqual(invitation_view.status_code, 200)
        self.assertIn("منشئ الاجتماع".encode("utf-8"), invitation_view.data)
        self.assertIn(b">Organizer</div>", invitation_view.data)
        self.assertIn(self.meeting.title.encode("utf-8"), client.get("/portal/").data)

        for user in (self.outsider, self.meetings_admin):
            with self.subTest(user=user.email):
                self._login(client, user.id)
                self.assertEqual(client.get(f"/portal/meetings/{self.meeting.id}").status_code, 403)
                dashboard = client.get("/portal/meetings")
                self.assertEqual(dashboard.status_code, 200)
                self.assertNotIn(self.meeting.title.encode("utf-8"), dashboard.data)

        for user in (self.admin, self.super_admin):
            with self.subTest(administrator=user.email):
                self._login(client, user.id)
                self.assertEqual(client.get(f"/portal/meetings/{self.meeting.id}").status_code, 200)
                dashboard = client.get("/portal/meetings")
                self.assertEqual(dashboard.status_code, 200)
                self.assertIn(self.meeting.title.encode("utf-8"), dashboard.data)

    def test_filtered_meetings_do_not_run_reminder_delivery(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)

        with patch("portal.routes._send_due_meeting_reminders") as send_reminders:
            response = client.get(
                "/portal/meetings?date_from=2026-01-01&date_to=2026-12-31"
            )

        self.assertEqual(response.status_code, 200)
        send_reminders.assert_not_called()

    def test_participant_update_redirects_without_refreshing_expired_meeting(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)

        response = client.post(
            f"/portal/meetings/{self.meeting.id}/participants",
            data={"participant_ids": [str(self.invitee.id)]},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers["Location"],
            f"/portal/meetings/{self.meeting.id}",
        )
        participant_ids = {
            participant.user_id
            for participant in PortalMeetingParticipant.query.filter_by(
                meeting_id=self.meeting.id,
            ).all()
        }
        self.assertEqual(participant_ids, {self.organizer.id, self.invitee.id})

    def test_tasks_do_not_grant_access_or_notify_uninvited_users(self):
        client = self.app.test_client()

        self._login(client, self.outsider.id)
        self.assertEqual(
            client.post(
                f"/portal/meetings/{self.meeting.id}/tasks/{self.outsider_task.id}/status",
                data={"status": "DONE"},
            ).status_code,
            403,
        )

        self._login(client, self.organizer.id)
        response = client.post(
            f"/portal/meetings/{self.meeting.id}/tasks",
            data={
                "task_title": "Attempted external task",
                "task_assignee_user_id": str(self.outsider.id),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(PortalMeetingTask.query.filter_by(meeting_id=self.meeting.id).count(), 1)

    def test_task_status_get_redirects_to_task_view(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)

        response = client.get(
            f"/portal/meetings/{self.meeting.id}/tasks/{self.outsider_task.id}/status"
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers["Location"],
            f"/portal/meetings/{self.meeting.id}?task_id={self.outsider_task.id}",
        )
        self.assertEqual(
            db.session.get(PortalMeetingTask, self.outsider_task.id).status,
            "OPEN",
        )

    def test_post_meeting_task_supports_multiple_assignees_and_notifies_each(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)

        response = client.post(
            f"/portal/meetings/{self.meeting.id}/tasks",
            data={
                "task_title": "Shared follow-up",
                "task_assignee_user_ids": [
                    str(self.organizer.id),
                    str(self.invitee.id),
                ],
                "task_description": "Coordinate the next step.",
            },
        )
        self.assertEqual(response.status_code, 302)

        task = PortalMeetingTask.query.filter_by(
            meeting_id=self.meeting.id,
            title="Shared follow-up",
        ).one()
        self.assertEqual(
            response.headers["Location"],
            f"/portal/meetings/{self.meeting.id}?task_id={task.id}",
        )
        self.assertEqual(
            task.assigned_user_ids,
            [self.organizer.id, self.invitee.id],
        )
        self.assertEqual(
            PortalMeetingTaskAssignee.query.filter_by(task_id=task.id).count(),
            2,
        )
        for user in (self.organizer, self.invitee):
            notification = Notification.query.filter_by(
                user_id=user.id,
                type="TASK",
            ).filter(Notification.message.like("%Shared follow-up%")).one()
            self.assertEqual(notification.email_delivery_mode, "MEETING")
            self.assertEqual(
                notification.link_url,
                f"/portal/meetings/{self.meeting.id}?task_id={task.id}",
            )

    def test_task_focus_page_skips_expensive_workflow_picker(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)

        with patch("portal.routes._active_workflow_templates") as templates, patch(
            "portal.routes._meeting_linkable_workflows"
        ) as linkable:
            response = client.get(
                f"/portal/meetings/{self.meeting.id}?task_id={self.outsider_task.id}"
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'id="meeting-task-{self.outsider_task.id}"'.encode("utf-8"),
            response.data,
        )
        templates.assert_not_called()
        linkable.assert_not_called()

    def test_task_status_change_notifies_meeting_audience_and_queues_email(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)

        response = client.post(
            f"/portal/meetings/{self.meeting.id}/tasks",
            data={
                "task_title": "Status follow-up",
                "task_assignee_user_ids": [str(self.invitee.id)],
                "task_description": "Confirm the agreed action.",
            },
        )
        self.assertEqual(response.status_code, 302)
        task = PortalMeetingTask.query.filter_by(
            meeting_id=self.meeting.id,
            title="Status follow-up",
        ).one()

        self._login(client, self.invitee.id)
        response = client.post(
            f"/portal/meetings/{self.meeting.id}/tasks/{task.id}/status",
            data={"status": "DONE"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(db.session.get(PortalMeetingTask, task.id).status, "DONE")

        notification = Notification.query.filter_by(
            user_id=self.organizer.id,
            type="TASK",
            link_url=f"/portal/meetings/{self.meeting.id}?task_id={task.id}",
        ).filter(Notification.message.like("%Status follow-up%")).one()
        self.assertEqual(notification.email_delivery_mode, "MEETING")
        delivery = NotificationEmailDelivery.query.filter_by(
            notification_id=notification.id,
        ).one()
        self.assertEqual(delivery.user_id, self.organizer.id)
        self.assertEqual(delivery.status, "PENDING")

        # Re-submitting the same state is idempotent and does not notify the
        # audience again.
        before = Notification.query.filter_by(
            user_id=self.organizer.id,
            type="TASK",
        ).filter(Notification.message.like("%Status follow-up%")).count()
        response = client.post(
            f"/portal/meetings/{self.meeting.id}/tasks/{task.id}/status",
            data={"status": "DONE"},
        )
        self.assertEqual(response.status_code, 302)
        after = Notification.query.filter_by(
            user_id=self.organizer.id,
            type="TASK",
        ).filter(Notification.message.like("%Status follow-up%")).count()
        self.assertEqual(after, before)

    def test_invitee_can_add_agenda_proposal_and_other_participants_are_notified(self):
        second_invitee = User(
            email="second-invitee@example.test",
            name="Second Invitee",
            password_hash="x",
        )
        db.session.add(second_invitee)
        db.session.flush()
        db.session.add(PortalMeetingParticipant(
            meeting_id=self.meeting.id,
            user_id=second_invitee.id,
            role="ATTENDEE",
            attendance_status="INVITED",
        ))
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.invitee.id)

        view = client.get(f"/portal/meetings/{self.meeting.id}")
        self.assertEqual(view.status_code, 200)
        self.assertIn(b'name="agenda_notes"', view.data)

        response = client.post(
            f"/portal/meetings/{self.meeting.id}/agenda",
            data={
                "agenda_title": "Invitee proposal",
                "agenda_notes": "Please review the implementation timeline.",
            },
        )
        self.assertEqual(response.status_code, 302)

        proposal = PortalMeetingAgendaItem.query.filter_by(
            meeting_id=self.meeting.id,
            title="Invitee proposal",
        ).one()
        self.assertEqual(proposal.owner_user_id, self.invitee.id)
        self.assertEqual(proposal.notes, "Please review the implementation timeline.")
        notification = Notification.query.filter_by(
            user_id=self.organizer.id,
            link_url=f"/portal/meetings/{self.meeting.id}",
        ).filter(Notification.message.like("%Invitee proposal%")).one()
        self.assertIn("Invitee proposal", notification.message)
        second_notification = Notification.query.filter_by(
            user_id=second_invitee.id,
            link_url=f"/portal/meetings/{self.meeting.id}",
        ).filter(Notification.message.like("%Invitee proposal%")).one()
        self.assertEqual(second_notification.email_delivery_mode, "MEETING")
        delivery = NotificationEmailDelivery.query.filter_by(
            notification_id=second_notification.id,
        ).one()
        self.assertEqual(delivery.user_id, second_invitee.id)
        self.assertEqual(delivery.status, "PENDING")

    def test_manager_agenda_item_notifies_all_other_meeting_participants(self):
        second_invitee = User(
            email="second-invitee@example.test",
            name="Second Invitee",
            password_hash="x",
        )
        db.session.add(second_invitee)
        db.session.flush()
        db.session.add(PortalMeetingParticipant(
            meeting_id=self.meeting.id,
            user_id=second_invitee.id,
            role="ATTENDEE",
            attendance_status="INVITED",
        ))
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.organizer.id)
        response = client.post(
            f"/portal/meetings/{self.meeting.id}/agenda",
            data={"agenda_title": "Organizer agenda item"},
        )
        self.assertEqual(response.status_code, 302)

        for user in (self.invitee, second_invitee):
            with self.subTest(user=user.email):
                notification = Notification.query.filter_by(
                    user_id=user.id,
                    link_url=f"/portal/meetings/{self.meeting.id}",
                ).filter(Notification.message.like("%Organizer agenda item%")).one()
                self.assertEqual(notification.email_delivery_mode, "MEETING")
                delivery = NotificationEmailDelivery.query.filter_by(
                    notification_id=notification.id,
                ).one()
                self.assertEqual(delivery.user_id, user.id)
                self.assertEqual(delivery.status, "PENDING")

        self.assertEqual(
            Notification.query.filter_by(
                user_id=self.organizer.id,
            ).filter(Notification.message.like("%Organizer agenda item%")).count(),
            0,
        )

    def test_uninvited_user_cannot_add_agenda_proposal(self):
        client = self.app.test_client()
        self._login(client, self.outsider.id)

        response = client.post(
            f"/portal/meetings/{self.meeting.id}/agenda",
            data={"agenda_title": "Unauthorized proposal"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            PortalMeetingAgendaItem.query.filter_by(meeting_id=self.meeting.id).count(),
            0,
        )

    def test_only_super_admin_can_delete_a_meeting(self):
        client = self.app.test_client()
        delete_url = f"/portal/meetings/{self.meeting.id}/delete"

        self._login(client, self.admin.id)
        self.assertEqual(client.post(delete_url).status_code, 403)
        self.assertIsNotNone(db.session.get(PortalMeeting, self.meeting.id))

        self._login(client, self.super_admin.id)
        view = client.get(f"/portal/meetings/{self.meeting.id}")
        self.assertIn(delete_url.encode("utf-8"), view.data)
        self.assertEqual(client.post(delete_url).status_code, 302)
        self.assertIsNone(db.session.get(PortalMeeting, self.meeting.id))

    def test_organizer_can_edit_meeting_schedule_and_notify_participants(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)

        edit_url = f"/portal/meetings/{self.meeting.id}/edit"
        edit_form = client.get(edit_url)
        self.assertEqual(edit_form.status_code, 200)
        self.assertIn(b'name="start_at"', edit_form.data)
        self.assertIn(b"pencil-square", edit_form.data)

        new_start = datetime.utcnow() + timedelta(days=3, hours=2)
        new_end = new_start + timedelta(hours=1)
        response = client.post(
            edit_url,
            data={
                "title": "Private strategy meeting",
                "description": "Updated details",
                "location": "Conference room B",
                "start_at": new_start.strftime("%Y-%m-%dT%H:%M"),
                "end_at": new_end.strftime("%Y-%m-%dT%H:%M"),
                "reminder_minutes_before": "30",
            },
        )
        self.assertEqual(response.status_code, 302)

        updated = db.session.get(PortalMeeting, self.meeting.id)
        self.assertEqual(updated.start_at, new_start.replace(second=0, microsecond=0))
        self.assertEqual(updated.end_at, new_end.replace(second=0, microsecond=0))
        self.assertEqual(updated.location, "Conference room B")
        self.assertEqual(updated.reminder_minutes_before, 30)
        self.assertIsNone(updated.reminder_sent_at)

        notification = Notification.query.filter_by(
            user_id=self.invitee.id,
            link_url=f"/portal/meetings/{self.meeting.id}",
        ).filter(Notification.message.like("%Private strategy meeting%")).one()
        self.assertEqual(notification.email_delivery_mode, "MEETING")

    def test_only_the_organizer_can_edit_a_meeting(self):
        client = self.app.test_client()
        edit_url = f"/portal/meetings/{self.meeting.id}/edit"

        self._login(client, self.invitee.id)
        self.assertEqual(client.get(edit_url).status_code, 403)
        self.assertEqual(client.post(edit_url).status_code, 403)

        self._login(client, self.meetings_admin.id)
        self.assertEqual(client.get(edit_url).status_code, 403)

    def test_participant_picker_uses_searchable_checkboxes(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)

        new_form = client.get("/portal/meetings/new")
        self.assertEqual(new_form.status_code, 200)
        self.assertIn(b"newMeetingParticipantPickerSearch", new_form.data)
        self.assertIn(b'type="checkbox" name="participant_ids"', new_form.data)

        edit_view = client.get(f"/portal/meetings/{self.meeting.id}")
        self.assertEqual(edit_view.status_code, 200)
        self.assertIn(b"editMeetingParticipantPickerSearch", edit_view.data)
        self.assertIn(b"data-participant-search", edit_view.data)

    def test_new_meeting_post_does_not_load_the_user_directory(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)
        statements = []

        def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", capture_statement)
        try:
            response = client.post(
                "/portal/meetings/new",
                data={
                    "title": "Fast creation check",
                    "start_at": "2026-12-17T10:00",
                    "participant_ids": [str(self.organizer.id)],
                },
            )
        finally:
            event.remove(db.engine, "before_cursor_execute", capture_statement)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            any("ORDER BY coalesce(users.name, users.email)" in statement for statement in statements),
            "meeting creation should not load the complete participant directory",
        )

    def test_meeting_edit_permission_works_after_date_and_official_file_can_be_replaced(self):
        client = self.app.test_client()
        self.meeting.start_at = datetime.utcnow() - timedelta(days=2)
        self.meeting.status = "DONE"
        db.session.add(PortalMeetingPermission(
            meeting_id=self.meeting.id,
            user_id=self.outsider.id,
            permission="PORTAL_MEETING_EDIT",
            granted_by_user_id=self.organizer.id,
        ))
        db.session.commit()

        self._login(client, self.outsider.id)
        response = client.post(
            f"/portal/meetings/{self.meeting.id}/edit",
            data={
                "title": "Updated after meeting",
                "description": "Updated description",
                "location": "Room 2",
                "start_at": "2026-10-20T10:00",
                "end_at": "2026-10-20T11:00",
                "reminder_minutes_before": "30",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(db.session.get(PortalMeeting, self.meeting.id).title, "Updated after meeting")

        self._login(client, self.organizer.id)
        first_upload = client.post(
            f"/portal/meetings/{self.meeting.id}/minutes",
            data={
                "minutes_text": "minutes",
                "minutes_file": (BytesIO(b"official one"), "official.txt"),
                "minutes_files": (BytesIO(b"attachment one"), "attachment.txt"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(first_upload.status_code, 302)
        row = db.session.get(PortalMeeting, self.meeting.id)
        self.assertIsInstance(row.minutes_file, PortalMeetingMinutesFile)
        old_path = _meeting_minutes_file_path(row)
        self.assertTrue(old_path and old_path.is_file())
        attachment = PortalMeetingAttachment.query.filter_by(meeting_id=row.id).one()

        official_response = client.get(f"/portal/meetings/{row.id}/minutes/file")
        self.assertEqual(official_response.status_code, 200)
        self.assertEqual(official_response.data, b"official one")
        self.assertNotIn("attachment", official_response.headers.get("Content-Disposition", "").lower())
        official_response.close()

        attachment_response = client.get(
            f"/portal/meetings/{row.id}/minutes/attachments/{attachment.id}/download"
        )
        self.assertEqual(attachment_response.status_code, 200)
        self.assertEqual(attachment_response.data, b"attachment one")
        attachment_response.close()

        second_upload = client.post(
            f"/portal/meetings/{row.id}/minutes",
            data={"minutes_file": (BytesIO(b"official two"), "official-two.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(second_upload.status_code, 302)
        row = db.session.get(PortalMeeting, row.id)
        self.assertEqual(row.minutes_file.original_name, "official-two.txt")
        self.assertEqual(_meeting_minutes_file_path(row).read_bytes(), b"official two")
        self.assertFalse(old_path.exists())
        for stored_path in _meeting_minutes_file_path(row).parent.iterdir():
            stored_path.unlink(missing_ok=True)

    def test_global_meetings_manager_cannot_edit_without_meeting_permission(self):
        db.session.add(UserPermission(
            user_id=self.invitee.id,
            key="PORTAL_MEETINGS_MANAGE",
            is_allowed=True,
        ))
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.invitee.id)
        edit_url = f"/portal/meetings/{self.meeting.id}/edit"

        view = client.get(f"/portal/meetings/{self.meeting.id}")
        self.assertEqual(view.status_code, 200)
        self.assertNotIn(edit_url.encode("utf-8"), view.data)
        self.assertEqual(client.get(edit_url).status_code, 403)
        self.assertEqual(client.post(edit_url).status_code, 403)

    def test_meeting_notification_is_added_to_employee_email_queue(self):
        created = _meeting_notify_users(
            [self.invitee.id],
            "دعوة اجتماع: Private strategy meeting",
            subject="دعوة اجتماع: Private strategy meeting",
            body="تمت دعوتك إلى الاجتماع.",
            link_url=f"/portal/meetings/{self.meeting.id}",
        )
        db.session.commit()

        self.assertEqual(created, 1)
        notification = Notification.query.filter_by(
            user_id=self.invitee.id,
            link_url=f"/portal/meetings/{self.meeting.id}",
        ).one()
        self.assertEqual(notification.email_delivery_mode, "MEETING")
        delivery = NotificationEmailDelivery.query.filter_by(
            notification_id=notification.id,
        ).one()
        self.assertEqual(delivery.user_id, self.invitee.id)
        self.assertEqual(delivery.status, "PENDING")

    def test_meeting_links_existing_visible_workflow_without_creating_one(self):
        workflow_request = WorkflowRequest(
            title="Existing path",
            description="Path created elsewhere",
            status="IN_PROGRESS",
            requester_id=self.organizer.id,
        )
        db.session.add(workflow_request)
        db.session.flush()
        db.session.add(WorkflowInstance(
            request_id=workflow_request.id,
            current_step_order=1,
        ))
        db.session.commit()

        client = self.app.test_client()
        self._login(client, self.organizer.id)

        view = client.get(f"/portal/meetings/{self.meeting.id}")
        self.assertEqual(view.status_code, 200)
        self.assertIn("ربط الاجتماع بمسار قائم".encode("utf-8"), view.data)
        self.assertIn(f"#{workflow_request.id} — Existing path".encode("utf-8"), view.data)

        response = client.post(
            f"/portal/meetings/{self.meeting.id}/workflow/link",
            data={"workflow_request_id": str(workflow_request.id)},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(WorkflowRequest.query.count(), 1)

        link = AuditLog.query.filter_by(
            action="MEETING_WORKFLOW_LINK",
            target_type="PORTAL_MEETING",
            target_id=self.meeting.id,
        ).one()
        self.assertEqual(link.request_id, workflow_request.id)
        self.assertIn("تم ربط الاجتماع رقم", link.note)
        self.assertNotIn("MEETING_WORKFLOW_LINK", link.note)

    def test_meeting_letterhead_upload_is_available_only_in_central_settings(self):
        client = self.app.test_client()
        self._login(client, self.organizer.id)

        meeting_view = client.get(f"/portal/meetings/{self.meeting.id}")
        self.assertEqual(meeting_view.status_code, 200)
        self.assertNotIn(b'name="letterhead_file"', meeting_view.data)

        settings_view = client.get("/portal/meetings/settings")
        self.assertEqual(settings_view.status_code, 200)
        self.assertIn(b'name="letterhead_file"', settings_view.data)


if __name__ == "__main__":
    unittest.main()
