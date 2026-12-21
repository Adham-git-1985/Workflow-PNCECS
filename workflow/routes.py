# workflow/routes.py

import os
import re
import uuid
import json
import time
import logging
import mimetypes
import math
from types import SimpleNamespace
from io import BytesIO
from datetime import date, datetime, timedelta
from urllib.parse import quote

from flask import (
    send_file, abort, render_template,
    request, redirect, url_for, g,
    flash, jsonify, Response, stream_with_context, current_app
)
from flask_login import login_required, current_user
from werkzeug.routing import BuildError
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph,
    Spacer, Table, TableStyle
)
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from sqlalchemy import and_, case, func, update, or_, exists
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import joinedload

from . import workflow_bp
from extensions import db
from utils.perms import perm_required
from utils.role_codes import role_storage_variants, roles_equivalent
from utils.permissions import can_access_request, get_effective_user, get_active_delegation, get_active_delegations
from utils.acting_authorization import (
    AuthorizationError,
    authorize_action,
    can_execute_action,
    get_execution_context,
    notify_principal_of_execution,
    record_execution_audit,
)
from utils.audit_helpers import delegation_audit_fields
from utils.events import emit_event
from utils.notification_links import notification_target_path, safe_local_notification_url
from utils.file_uploads import (
    is_allowed_attachment,
    is_safe_inline_mimetype,
    random_storage_name,
)
from utils.office_preview import (
    OfficePreviewError,
    convert_office_bytes_to_pdf,
    convert_office_to_pdf,
    is_office_previewable,
    office_pdf_filename,
)
from utils.ui_labels import ui_label, ui_text, workflow_status_label
from utils.delegation_privacy import (
    audit_display_actor,
    audit_display_actor_id,
    audit_display_note,
    audit_principal,
    can_view_delegation_details,
)
from utils.timezone import app_timezone, local_day_start_utc, to_local_time
from services.user_calendar import CALENDAR_REMINDER_OPTIONS, parse_calendar_event_input
from utils.committee_display import build_committee_summaries
from services.workflow_confidentiality import (
    can_user_pass_confidential_workflow_gate,
    filter_confidential_workflow_user_ids,
    is_confidential_workflow,
)
from services.workflow_request_views import (
    invalidate_workflow_request_views,
    mark_workflow_request_viewed,
    unopened_workflow_request_ids,
    workflow_request_can_be_new,
)
from services.correspondence_workflow import (
    bulk_correspondence_target_user_ids,
    correspondence_competence_targets,
    correspondence_actor_target_keys,
    correspondence_workflow_actor_assignments,
    correspondence_context,
    sync_correspondence_from_workflow,
)
from services.workflow_cycles import (
    attach_cycle_display,
    cycle_root,
    cycle_color,
    cycle_participant_ids,
    cycles_for,
    grant_previous_cycle_view_access,
    next_cycle_number,
    WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION,
    workflow_request_participant_ids,
)
from services.attendance_schedule_change_workflow import (
    SCHEDULE_CHANGE_REQUEST_TYPE,
    SCHEDULE_CHANGE_TEMPLATE_NAME,
    build_schedule_change_payload,
    create_schedule_change_record,
    add_initial_schedule_change_comment,
    ensure_schedule_change_workflow_template,
    is_schedule_change_template,
    schedule_change_form_context,
    schedule_change_request_title,
    schedule_change_view_context,
)
from services.correspondence_procedure import (
    ACTION_LABELS as CORR_ACTION_LABELS,
    STATUS_LABELS as CORR_STATUS_LABELS,
    due_state as corr_due_state,
)
from services.circulars import (
    can_user_view_circular,
    visible_circulars_query,
)
from services.correspondence_intake import (
    CorrespondenceIntakeError,
    OcrConfig,
    analyze_workflow_attachment,
    extract_eml_attachments,
    get_eml_attachment,
    preview_eml,
    read_limited_upload,
)
from filters.request_filters import get_sla_days

from models import (
    WorkflowRequest,
    UserCalendarEvent,
    HRAttendanceDelayRequest,
    ArchivedFile,
    AuditLog,
    Notification,
    PortalCircular,
    User,
    EmployeeFile,
    Message,
    MessageRecipient,
    WorkflowTemplate,
    WorkflowTemplateStep,
    UserDynamicWorkflowPreset,
    WorkflowInstance,
    WorkflowInstanceStep,
    WorkflowStepTask,
    WorkflowReportEmailDelivery,
    WorkflowQuickEndorsement,
    AttendanceReportAssignment,
    RequestEscalation,
    RequestAttachment,
    Approval,
    RequestType,
    WorkflowRoutingRule,
    Role,
    Department,
    Directorate,
    Unit,
    Section,
    Division,
    Organization,
    Committee,
    CommitteeAssignee,
    HREmployeeAchievement,
    HRAttendanceScheduleChangeRequest,

    OrgUnitManager,

    OrgNode,
    OrgNodeAssignment,
    OrgNodeManager,

    InboundMail,
    OutboundMail,
    CorrMovement,
    PortalMeeting,

)

from utils.org_dynamic import (
    get_node_ancestor_ids,
    resolve_user_org_node_id,
)
from workflow.dynamic_paths import (
    DYNAMIC_DELIVERY_MODE_DIRECT,
    DYNAMIC_DELIVERY_MODE_HIERARCHICAL,
    DYNAMIC_DIRECT_DELIVERY_REF,
    FINAL_SECRETARY_GENERAL_REF,
    build_dynamic_target_path,
    can_use_direct_dynamic_delivery,
    dynamic_committee_choices,
    dynamic_org_browser_nodes,
    dynamic_user_choices,
    hierarchy_position_label,
    node_path_label,
    org_node_approver_names,
    requester_dynamic_manager_options,
)
from workflow.project_workflows import PROJECT_WORKFLOW_METADATA_BY_TEMPLATE_NAME
from workflow.template_access import (
    can_user_start_template,
    filter_startable_templates,
)
from workflow.read_models import (
    load_dashboard_correspondence_contexts,
    load_workflow_access_snapshot,
)
from workflow.temporary_delete import (
    can_delete_workflow_request,
    can_permanently_delete_workflow,
    is_super_admin,
)

from workflow.engine import (
    _notify_users,
    start_workflow_for_request,
    decide_step,
    bypass_parallel_task,
    bypass_all_parallel_tasks,
    ensure_parallel_tasks,
    authorize_parallel_step,
    resolve_parallel_candidate_user_ids,
    resolve_dynamic_branch_steps,
    resolve_hierarchy_bypass_step,
    resolve_step_approver_user_ids,
    reopen_workflow_to_step,
    is_sla_suspended,
    can_committee_chair_bypass_parallel_step,
    HIERARCHY_BYPASS_FOLLOWER_ACTION,
    ASSISTANT_SECRETARY_REDIRECT_FOLLOWER_ACTION,
    WORKFLOW_CYCLE_FOLLOWER_ACTION,
)
from workflow.reports import build_employee_workflow_report
from workflow.approval_reports import build_open_approval_report
from workflow.attendance_reports import (
    DISPLAY_REPORT_GROUPS,
    REPORT_HIDDEN_GROUP_KEY,
    build_actual_attendance_report,
    ensure_actual_attendance_report_mapping,
    ensure_actual_attendance_report_mapping_tables,
)
from services.workflow_report_email import (
    get_report_email_config,
    save_report_email_config,
    send_workflow_report_email_now,
)
from services.attendance_delay_workflow import (
    ATTENDANCE_DELAY_RESPONSE_LABEL,
    attendance_delay_admin_finance_user_ids,
    attendance_delay_participant_user_ids,
    attendance_delay_secretary_user_ids,
    archive_delay_workflow_snapshot,
    can_user_reopen_attendance_delay_workflow,
    get_delay_case_for_request,
    is_attendance_delay_workflow,
)
from services.notification_email import (
    WORKFLOW_CLOSED_EMAIL_MODE,
    enqueue_notification_email,
)
from services.hr_request_workflow import (
    administrative_affairs_manager_user_ids,
    resolve_responsible_managers,
    secretary_general_user_ids,
)
from services.workflow_delay_summary import (
    get_overdue_workflow_rows,
    is_workflow_delay_summary_viewer,
    is_workflow_request_overdue,
)
from services.employee_achievements import (
    ACHIEVEMENT_STATUSES,
    ACHIEVEMENT_TYPES,
)

logger = logging.getLogger(__name__)


def _predefined_template_steps_data(templates) -> dict[str, list[dict]]:
    """Build concise, readable step summaries for the new-request picker."""
    template_ids = [int(template.id) for template in (templates or []) if template.id]
    result = {str(template_id): [] for template_id in template_ids}
    template_names = {
        int(template.id): (template.name or "")
        for template in (templates or [])
        if template.id
    }
    if not template_ids:
        return result

    steps = (
        WorkflowTemplateStep.query
        .filter(WorkflowTemplateStep.template_id.in_(template_ids))
        .order_by(
            WorkflowTemplateStep.template_id.asc(),
            WorkflowTemplateStep.step_order.asc(),
        )
        .all()
    )
    user_ids = {
        int(step.approver_user_id)
        for step in steps
        if getattr(step, "approver_user_id", None)
    }
    node_ids = {
        int(step.approver_org_node_id)
        for step in steps
        if getattr(step, "approver_org_node_id", None)
    }
    users_map = {
        int(user.id): user
        for user in (User.query.filter(User.id.in_(user_ids)).all() if user_ids else [])
    }
    nodes_map = {
        int(node.id): node
        for node in (OrgNode.query.filter(OrgNode.id.in_(node_ids)).all() if node_ids else [])
    }
    node_approvers = org_node_approver_names(node_ids)
    departments_map = {int(row.id): row for row in Department.query.all()}
    directorates_map = {int(row.id): row for row in Directorate.query.all()}
    units_map = {int(row.id): row for row in Unit.query.all()}
    sections_map = {int(row.id): row for row in Section.query.all()}
    divisions_map = {int(row.id): row for row in Division.query.all()}
    committees_map = {int(row.id): row for row in Committee.query.all()}
    committee_summaries = build_committee_summaries(
        committee_ids=(
            step.approver_committee_id
            for step in steps
            if (getattr(step, "approver_kind", "") or "").strip().upper() == "COMMITTEE"
        )
    )

    for step in steps:
        kind = (getattr(step, "approver_kind", "") or "").strip().upper()
        label = "وجهة غير محددة"
        if template_names.get(int(step.template_id)) == SCHEDULE_CHANGE_TEMPLATE_NAME:
            label = {
                1: "المدير المباشر",
                2: "المدير العام",
                3: "الشؤون البشرية",
                4: "الأمين العام",
            }.get(int(step.step_order), "معتمد المسار")
        elif kind == "USER":
            user = users_map.get(int(step.approver_user_id or 0))
            label = user.full_name if user else f"مستخدم #{step.approver_user_id}"
        elif kind == "ROLE":
            label = ui_label(step.approver_role or "دور وظيفي")
        elif kind == "ORG_NODE":
            node_id = int(step.approver_org_node_id or 0)
            node = nodes_map.get(node_id)
            node_name = node.name_ar if node else f"عنصر هيكلي #{node_id}"
            approver_name = node_approvers.get(node_id)
            label = f"{node_name} → {approver_name or 'لا يوجد مدير/نائب معيّن'}"
        elif kind == "DIRECTORATE":
            row = directorates_map.get(int(step.approver_directorate_id or 0))
            label = row.name_ar if row else f"إدارة #{step.approver_directorate_id}"
        elif kind == "DEPARTMENT" or not kind:
            row = departments_map.get(int(step.approver_department_id or 0))
            label = row.name_ar if row else f"دائرة #{step.approver_department_id}"
        elif kind == "UNIT":
            row = units_map.get(int(step.approver_unit_id or 0))
            label = row.name_ar if row else f"وحدة #{step.approver_unit_id}"
        elif kind == "SECTION":
            row = sections_map.get(int(step.approver_section_id or 0))
            label = row.name_ar if row else f"قسم #{step.approver_section_id}"
        elif kind == "DIVISION":
            row = divisions_map.get(int(step.approver_division_id or 0))
            label = row.name_ar if row else f"شعبة #{step.approver_division_id}"
        elif kind == "COMMITTEE":
            row = committees_map.get(int(step.approver_committee_id or 0))
            label = row.name_ar if row else f"لجنة #{step.approver_committee_id}"

        result.setdefault(str(step.template_id), []).append({
            "order": int(step.step_order),
            "label": label,
            "committee_summary": (
                committee_summaries.get(int(step.approver_committee_id))
                if kind == "COMMITTEE" and step.approver_committee_id
                else None
            ),
        })
    return result


# =========================
# Role normalization helpers
# =========================
def _norm_role(value: str | None) -> str:
    """Normalize role codes to a stable comparison form.

    We use this to tolerate minor differences between stored template values
    and the user's role (spaces, hyphens, case).
    """
    s = (value or "").strip().lower()
    if not s:
        return ""
    s = s.replace("-", "_").replace(" ", "_")
    while "__" in s:
        s = s.replace("__", "_")
    return s.strip("_")


def _role_variants(role: str | None) -> list[str]:
    """Generate a small set of acceptable string variants for SQL filters."""
    return sorted(role_storage_variants(role))


MENTION_ACCESS_ACTION = "WORKFLOW_MENTION_ACCESS"
MENTION_ACCESS_REVOKED_ACTION = "WORKFLOW_MENTION_ACCESS_REVOKED"
MENTION_TASK_COMPLETED_ACTION = "WORKFLOW_MENTION_TASK_COMPLETED"
SECRETARY_ENDORSEMENTS_PERMISSION = "WORKFLOW_SECRETARY_ENDORSEMENTS"
EMPLOYEE_ENDORSEMENTS_PERMISSION = "WORKFLOW_EMPLOYEE_ENDORSEMENTS"
ENDORSEMENT_AUDIENCE_SECRETARY = "SECRETARY"
ENDORSEMENT_AUDIENCE_EMPLOYEE = "EMPLOYEE"
_ENDORSEMENT_AUDIENCES = frozenset(
    (ENDORSEMENT_AUDIENCE_SECRETARY, ENDORSEMENT_AUDIENCE_EMPLOYEE)
)
_DEFAULT_SECRETARY_ENDORSEMENTS = (
    "لاتخاذ اللازم",
    "للمتابعة",
    "للدراسة وإبداء الرأي",
    "للاعتماد",
)
# Store a stable marker on the runtime task. The task is kept separate from
# the template's candidate list, while the user-facing label is rendered by
# the UI as "بالمنشن".
MENTION_TASK_NOTE = "MENTION_TASK"
MENTION_TASK_NOTES = (MENTION_TASK_NOTE, "تمت الإضافة عبر المنشن")
MENTION_HIERARCHY_DENIED = "لا تسمح صلاحية المنشن بالتوجيه إلى مستوى إداري أعلى"


def _is_mention_task(task: WorkflowStepTask | None) -> bool:
    return bool(
        task
        and (
            (getattr(task, "note", None) or "").strip() in MENTION_TASK_NOTES
            or (getattr(task, "note", None) or "").strip().startswith(MENTION_TASK_NOTE)
        )
    )


def _mention_task_note_filter():
    """SQL filter that also recognizes mention tasks that contain a response."""
    return or_(
        WorkflowStepTask.note.in_(MENTION_TASK_NOTES),
        WorkflowStepTask.note.like(f"{MENTION_TASK_NOTE}%"),
    )


def _mention_task_user_ids(
    instance_id: int | None,
    *,
    step_order: int | None = None,
    pending_only: bool = False,
) -> set[int]:
    """Return users added to an instance step through a comment mention."""
    if not instance_id:
        return set()

    query = WorkflowStepTask.query.filter(
        WorkflowStepTask.instance_id == int(instance_id),
        _mention_task_note_filter(),
    )
    if step_order is not None:
        query = query.filter(WorkflowStepTask.step_order == int(step_order))
    if pending_only:
        query = query.filter(WorkflowStepTask.status == "PENDING")

    return {
        int(user_id)
        for (user_id,) in query.with_entities(WorkflowStepTask.assignee_user_id).all()
        if user_id
    }


def _can_use_secretary_endorsements(user: User | None) -> bool:
    """The Secretary General and legacy authorized users may use this tool."""
    if not user:
        return False
    try:
        return bool(
            user.has_perm(SECRETARY_ENDORSEMENTS_PERMISSION)
            or user.has_role("GENERAL-SECRETARY")
            or user.has_role("GENERAL_SECRETARY")
        )
    except Exception:
        return False


def _can_use_employee_endorsements(user: User | None) -> bool:
    """Only explicitly authorized user accounts may add employee endorsements."""
    if not user:
        return False
    try:
        # ``User.has_perm`` grants all permissions to administrators.  The
        # employee list is intentionally a user-only capability, while admins
        # and super admins remain its managers.
        if _can_manage_quick_endorsements(user):
            return False
        return any(
            bool(getattr(permission, "is_allowed", False))
            and (getattr(permission, "key", "") or "").strip().upper()
            == EMPLOYEE_ENDORSEMENTS_PERMISSION
            for permission in (getattr(user, "permissions", None) or ())
        )
    except Exception:
        return False


def _can_use_quick_endorsements(user: User | None) -> bool:
    """Keep the existing secretary feature while allowing the employee grant."""
    return _can_use_secretary_endorsements(user) or _can_use_employee_endorsements(user)


def _can_manage_quick_endorsements(user: User | None) -> bool:
    """Allow the Secretary-General and administrators to maintain shared lists."""
    if not user:
        return False
    try:
        # User.has_role("ADMIN") intentionally includes SUPER_ADMIN.  The
        # Secretary-General owns the list used on the delay-justification
        # response screen, so the same account may add, edit, restore, or
        # remove its prepared endorsements.
        return bool(user.has_role("ADMIN") or _can_use_secretary_endorsements(user))
    except Exception:
        return False


def _normalize_endorsement_audience(value: str | None) -> str | None:
    audience = (value or "").strip().upper()
    return audience if audience in _ENDORSEMENT_AUDIENCES else None


def _get_quick_endorsements(
    audience: str,
    *,
    seed_defaults: bool = False,
    seeded_by: User | None = None,
) -> list[WorkflowQuickEndorsement]:
    """Return active prepared comments for one independent audience only."""
    audience = _normalize_endorsement_audience(audience)
    if not audience:
        return []

    try:
        if (
            audience == ENDORSEMENT_AUDIENCE_SECRETARY
            and seed_defaults
            and _can_manage_quick_endorsements(seeded_by)
            and WorkflowQuickEndorsement.query.filter_by(audience=audience).count() == 0
        ):
            db.session.add_all(
                WorkflowQuickEndorsement(
                    audience=audience,
                    text=text,
                    sort_order=index,
                    created_by_id=seeded_by.id,
                )
                for index, text in enumerate(_DEFAULT_SECRETARY_ENDORSEMENTS, start=1)
            )
            db.session.commit()
        return (
            WorkflowQuickEndorsement.query
            .filter_by(audience=audience, is_active=True)
            .order_by(WorkflowQuickEndorsement.sort_order.asc(), WorkflowQuickEndorsement.id.asc())
            .all()
        )
    except Exception:
        db.session.rollback()
        return []


def _get_secretary_endorsements(
    *,
    seed_defaults: bool = False,
    seeded_by: User | None = None,
) -> list[WorkflowQuickEndorsement]:
    """Return only the prepared comments intended for the Secretary General."""
    return _get_quick_endorsements(
        ENDORSEMENT_AUDIENCE_SECRETARY,
        seed_defaults=seed_defaults,
        seeded_by=seeded_by,
    )


def _get_employee_endorsements() -> list[WorkflowQuickEndorsement]:
    """Return only the shared list prepared for employees with the permission."""
    return _get_quick_endorsements(ENDORSEMENT_AUDIENCE_EMPLOYEE)


def _secretary_endorsement_note(endorsement_id: str | int | None) -> str | None:
    """Return an active Secretary-General endorsement by its trusted ID."""
    notes = _quick_endorsement_notes([endorsement_id], ENDORSEMENT_AUDIENCE_SECRETARY)
    return notes[0] if notes else None


def _quick_endorsement_notes(
    endorsement_ids: list[str | int | None],
    audience: str,
) -> list[str] | None:
    """Return active configured endorsements for the submitted audience only."""
    audience = _normalize_endorsement_audience(audience)
    if not audience:
        return None

    identifiers = []
    seen_identifiers = set()
    for endorsement_id in endorsement_ids:
        try:
            identifier = int(endorsement_id)
        except (TypeError, ValueError):
            return None
        if identifier not in seen_identifiers:
            identifiers.append(identifier)
            seen_identifiers.add(identifier)

    if not identifiers:
        return []

    rows = WorkflowQuickEndorsement.query.filter(
        WorkflowQuickEndorsement.id.in_(identifiers),
        WorkflowQuickEndorsement.audience == audience,
        WorkflowQuickEndorsement.is_active.is_(True),
    ).all()
    notes_by_id = {
        row.id: (row.text or "").strip()
        for row in rows
        if (row.text or "").strip()
    }
    if len(notes_by_id) != len(identifiers):
        return None
    return [notes_by_id[identifier] for identifier in identifiers]


def _secretary_endorsement_notes(
    endorsement_ids: list[str | int | None],
) -> list[str] | None:
    """Backward-compatible Secretary-General-only lookup helper."""
    return _quick_endorsement_notes(
        endorsement_ids,
        ENDORSEMENT_AUDIENCE_SECRETARY,
    )


def _employee_endorsement_notes(
    endorsement_ids: list[str | int | None],
) -> list[str] | None:
    """Return active employee endorsements in the submitted order."""
    return _quick_endorsement_notes(
        endorsement_ids,
        ENDORSEMENT_AUDIENCE_EMPLOYEE,
    )


def _endorsement_redirect(
    request_id: str | int | None,
    delay_case_id: str | int | None = None,
):
    if delay_case_id is not None:
        try:
            return redirect(
                url_for(
                    "portal.hr_attendance_delay_case",
                    case_id=int(delay_case_id),
                )
            )
        except (TypeError, ValueError, BuildError):
            pass
    try:
        return redirect(url_for("workflow.view_request", request_id=int(request_id)))
    except (TypeError, ValueError):
        return redirect(url_for("workflow.dashboard"))


def _complete_mention_task_after_contribution(
    req: WorkflowRequest,
    inst: WorkflowInstance | None,
    *,
    user_id: int | None,
    step_order: int | None,
    contribution: str,
) -> bool:
    """Complete only the actor's active mention task after contributing.

    Mention tasks are a lightweight inbox prompt, not an approval action.  A
    comment or attachment moves the actor to the request's follow-up list
    while leaving the request and its current workflow step unchanged.
    """
    if not inst or not user_id:
        return False

    task_query = (
        WorkflowStepTask.query
        .filter(
            WorkflowStepTask.instance_id == int(inst.id),
            WorkflowStepTask.assignee_user_id == int(user_id),
            WorkflowStepTask.status == "PENDING",
            _mention_task_note_filter(),
        )
    )
    task = None
    if step_order is not None:
        task = task_query.filter(
            WorkflowStepTask.step_order == int(step_order),
        ).first()
    if not task:
        task = task_query.order_by(
            WorkflowStepTask.step_order.desc(),
            WorkflowStepTask.id.desc(),
        ).first()
    if not task:
        return False

    now = datetime.utcnow()
    task.status = "RESPONDED"
    # The user contributed a comment or file; this is deliberately not an
    # approval/rejection and therefore must not change the workflow route.
    task.response = "NONE"
    task.responded_at = now
    task.bypassed_by_id = None
    task.bypass_reason = None
    task.bypassed_at = None

    db.session.add(AuditLog(
        request_id=req.id,
        user_id=int(user_id),
        action=MENTION_TASK_COMPLETED_ACTION,
        old_status=req.status,
        new_status=req.status,
        note=f"الخطوة={task.step_order} | تمت المتابعة عبر المنشن بعد إضافة {contribution}",
        target_type="WorkflowRequest",
        target_id=req.id,
        created_at=now,
    ))
    return True


def _can_mention_user_by_hierarchy(actor: User, target: User) -> bool:
    """Return whether a user can be added to a workflow comment.

    Administrators are deliberately outside the mention cycle.  They retain
    their normal administrative visibility and controls, but an ordinary
    workflow participant must not be able to add an Admin or Super Admin as a
    mention task/participant.  Confidential workflows still use their
    separate gate in ``_grant_mention_access``.
    """
    try:
        if not (int(actor.id) and int(target.id)):
            return False

        # ``has_role("ADMIN")`` intentionally includes SUPER_ADMIN and also
        # understands the legacy role aliases.  Check only the target: an
        # administrator may still mention an ordinary employee when needed.
        if target.has_role("ADMIN") or target.has_role("SUPER_ADMIN"):
            return False
        return True
    except (AttributeError, TypeError, ValueError):
        return False


def _filter_mention_users_by_hierarchy(actor: User, users: list[User]) -> tuple[list[User], list[User]]:
    """Return permitted and blocked mention targets for an actor."""
    allowed: list[User] = []
    blocked: list[User] = []
    actor_id = int(getattr(actor, "id", 0) or 0)

    for user in users or []:
        if not user or not getattr(user, "id", None):
            continue
        if int(user.id) == actor_id:
            continue
        if _can_mention_user_by_hierarchy(actor, user):
            allowed.append(user)
        else:
            blocked.append(user)
    return allowed, blocked


def _mention_tokens(text: str | None) -> list[str]:
    """Extract user/role mentions from workflow comments.

    Supported forms:
      - @email@example.com
      - @username or @display-name
      - @[display name with spaces]
      - @role:ROLE_CODE or @دور:ROLE_CODE
    """
    text = (text or "").strip()
    if not text:
        return []

    tokens: list[str] = []

    for m in re.finditer(r"@\[(.{1,160}?)\]", text):
        token = (m.group(1) or "").strip()
        if token:
            tokens.append(token)

    for m in re.finditer(r"(?<![\w@])@([^\s<>\[\]{}()\"']{1,160})", text):
        token = (m.group(1) or "").strip()
        token = token.strip(".,،؛;!?؟")
        if token:
            tokens.append(token)

    seen = set()
    out = []
    for token in tokens:
        key = token.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(token)
    return out


def _role_from_mention_token(token: str) -> str | None:
    token = (token or "").strip()
    low = token.casefold()
    prefixes = ("role:", "role=", "r:", "دور:", "دور=")
    for prefix in prefixes:
        if low.startswith(prefix):
            raw = token[len(prefix):].strip()
            return raw or None
    return None


def _resolve_role_mention_users(role_token: str) -> list[User]:
    role_raw = (role_token or "").strip()
    if not role_raw:
        return []

    role_code = role_raw
    try:
        low = role_raw.casefold()
        role_row = (
            Role.query
            .filter(or_(
                func.lower(Role.code) == low,
                func.lower(Role.name_en) == low,
                Role.name_ar == role_raw,
            ))
            .first()
        )
        if role_row and getattr(role_row, "code", None):
            role_code = role_row.code
    except Exception:
        role_code = role_raw

    variants = _role_variants(role_code) + _role_variants(role_raw)
    variants = [v for v in {str(v).strip() for v in variants} if v]
    if not variants:
        return []

    return (
        User.query
        .filter(or_(*[User.role.ilike(v) for v in variants]))
        .order_by(User.email.asc())
        .all()
    )


def _resolve_user_mention_users(token: str) -> list[User]:
    raw = (token or "").strip()
    if not raw:
        return []

    for prefix in ("user:", "user=", "u:", "مستخدم:", "مستخدم="):
        if raw.casefold().startswith(prefix):
            raw = raw[len(prefix):].strip()
            break

    if not raw:
        return []

    if raw.isdigit():
        u = User.query.get(int(raw))
        return [u] if u else []

    low = raw.casefold()
    exact = (
        User.query
        .filter(or_(
            func.lower(User.email) == low,
            func.lower(User.username) == low,
            func.lower(User.name) == low,
        ))
        .first()
    )
    if exact:
        return [exact]

    # If the user mentioned the email local part, resolve it conservatively.
    local_part_matches = []
    if "@" not in raw and len(raw) >= 3:
        local_part_matches = (
            User.query
            .filter(func.lower(User.email).like(f"{low}@%"))
            .order_by(User.email.asc())
            .limit(10)
            .all()
        )
        if len(local_part_matches) == 1:
            return local_part_matches

    # Bracketed names often contain spaces. Keep this bounded to avoid surprises.
    if len(raw) >= 3:
        return (
            User.query
            .filter(or_(
                User.name.ilike(f"%{raw}%"),
                User.email.ilike(f"%{raw}%"),
            ))
            .order_by(User.email.asc())
            .limit(10)
            .all()
        )

    return []


def _resolve_workflow_mentions(text: str | None) -> tuple[list[User], list[str]]:
    users_by_id: dict[int, User] = {}
    unresolved: list[str] = []

    for token in _mention_tokens(text):
        role_token = _role_from_mention_token(token)
        found = _resolve_role_mention_users(role_token) if role_token else _resolve_user_mention_users(token)
        found = [u for u in (found or []) if u and getattr(u, "id", None)]
        if not found:
            unresolved.append(token)
            continue
        for u in found:
            users_by_id[int(u.id)] = u

    return list(users_by_id.values()), unresolved


@workflow_bp.route("/mentions/search")
@login_required
def mention_search():
    q = (request.args.get("q") or "").strip()
    limit = request.args.get("limit", 8, type=int) or 8
    limit = max(1, min(limit, 12))
    working_user = _workflow_actor()

    role_query = q
    q_low = q.casefold()
    for prefix in ("role:", "role=", "r:", "دور:", "دور="):
        if q_low.startswith(prefix):
            role_query = q[len(prefix):].strip()
            break
    else:
        if q_low in {"role", "roles", "r", "دور", "ادوار", "أدوار"}:
            role_query = ""

    results = []

    try:
        user_query = User.query
        if q:
            like = f"%{q}%"
            user_query = user_query.filter(or_(
                User.email.ilike(like),
                User.username.ilike(like),
                User.name.ilike(like),
                User.role.ilike(like),
                User.job_title.ilike(like),
            ))
        users = user_query.order_by(User.name.asc(), User.email.asc()).limit(limit * 10).all()
        allowed_users, _blocked_users = _filter_mention_users_by_hierarchy(working_user, users)
        for u in allowed_users[:limit]:
            email = (u.email or "").strip()
            label = (u.full_name or email or f"User #{u.id}").strip()
            results.append({
                "type": "user",
                "label": label,
                "detail": " · ".join([v for v in [email, (u.role or "").strip()] if v]),
                "insert": f"@{email} " if email else f"@user:{u.id} ",
            })
    except Exception:
        pass

    try:
        role_query_obj = Role.query.filter(Role.is_active.is_(True))
        if role_query:
            like = f"%{role_query}%"
            role_query_obj = role_query_obj.filter(or_(
                Role.code.ilike(like),
                Role.name_ar.ilike(like),
                Role.name_en.ilike(like),
            ))
        roles = role_query_obj.order_by(Role.name_ar.asc(), Role.code.asc()).limit(limit).all()
        for r in roles:
            code = (r.code or "").strip()
            if not code:
                continue
            allowed_users, _blocked_users = _filter_mention_users_by_hierarchy(
                working_user,
                _resolve_role_mention_users(code),
            )
            if not allowed_users:
                continue
            label = (r.name_ar or r.name_en or code).strip()
            results.append({
                "type": "role",
                "label": label,
                "detail": f"{code} · {len(allowed_users)} مستخدم مسموح",
                "insert": f"@role:{code} ",
            })
    except Exception:
        pass

    return jsonify({"q": q, "results": results[: limit * 2]})


def _active_mention_access_logs(req_id: int) -> dict[int, AuditLog]:
    """Return the latest active mention grant for each user on a request.

    Mentions are audit-backed.  A removal is therefore written as a separate
    event instead of deleting the original grant, allowing the same user to be
    added again later with a clean pending task.
    """
    rows = (
        AuditLog.query
        .filter(
            AuditLog.request_id == int(req_id),
            AuditLog.action.in_((MENTION_ACCESS_ACTION, MENTION_ACCESS_REVOKED_ACTION)),
            AuditLog.target_type == "USER",
            AuditLog.target_id.isnot(None),
        )
        .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        .all()
    )
    active: dict[int, AuditLog] = {}
    for log in rows:
        try:
            uid = int(log.target_id)
        except Exception:
            continue
        if log.action == MENTION_ACCESS_ACTION:
            active[uid] = log
        else:
            active.pop(uid, None)
    return active


def _mentioned_user_ids_for_request(req_id: int) -> set[int]:
    return set(_active_mention_access_logs(req_id))


def _send_mention_internal_message(req: WorkflowRequest, user: User, note: str | None, *, step_order: int | None) -> None:
    uid = int(getattr(user, "id", 0) or 0)
    if not uid:
        return

    link = _build_absolute_url(url_for("workflow.view_request", request_id=req.id))
    working_user = _workflow_actor()
    actor_id = int(getattr(working_user, "id", 0) or 0)
    actor_label = (
        getattr(working_user, "full_name", None)
        or getattr(working_user, "email", None)
        or f"#{actor_id}"
    )
    note_text = (note or "").strip()
    if len(note_text) > 1200:
        note_text = note_text[:1200].rstrip() + "..."

    body_lines = [
        f"قام {actor_label} بإضافتك إلى متابعة مسار الطلب #{req.id} عبر المنشن.",
        "",
        f"العنوان: {req.title or '-'}",
        f"الحالة: {workflow_status_label(req.status) or req.status or '-'}",
    ]
    if step_order:
        body_lines.append(f"الخطوة الحالية: {step_order}")
    if note_text:
        body_lines.extend(["", "نص التعليق:", note_text])
    body_lines.extend(["", "رابط فتح المسار:", link])

    msg = Message(
        sender_id=actor_id,
        subject=f"تمت إضافتك إلى مسار الطلب #{req.id}",
        body="\n".join(body_lines),
        target_kind="USER",
        target_id=uid,
        created_at=datetime.utcnow(),
        reply_to_id=None,
        is_system_generated=True,
    )
    db.session.add(msg)
    db.session.flush()
    db.session.add(MessageRecipient(
        message_id=msg.id,
        recipient_user_id=uid,
        is_read=False,
        read_at=None,
        is_deleted=False,
        deleted_at=None,
    ))


def _grant_mention_access(
    req: WorkflowRequest,
    inst: WorkflowInstance | None,
    note: str,
    *,
    step_order: int | None,
    send_notifications: bool = True,
) -> tuple[list[User], list[str]]:
    """Grant request visibility to users mentioned in a comment.

    Mentions are intentionally modeled as audit-backed participants instead of
    changing the template. Mentioned users also get a pending task on the
    current step so the request appears in "مهامي".
    """
    mentioned_users, unresolved = _resolve_workflow_mentions(note)
    if not mentioned_users:
        return [], unresolved

    working_user = _workflow_actor()
    actor_id = int(getattr(working_user, "id", 0) or 0)
    mentioned_users, blocked_users = _filter_mention_users_by_hierarchy(
        working_user,
        mentioned_users,
    )
    for user in blocked_users:
        label = user.full_name or user.email or f"مستخدم #{user.id}"
        unresolved.append(f"{label} ({MENTION_HIERARCHY_DENIED})")
    if not mentioned_users:
        return [], unresolved

    if is_confidential_workflow(req):
        authorized_mentions = []
        for user in mentioned_users:
            if can_user_pass_confidential_workflow_gate(user, req):
                authorized_mentions.append(user)
            else:
                label = user.full_name or user.email or f"مستخدم #{user.id}"
                unresolved.append(f"{label} (غير مخول للاطلاع على المعاملة السرية)")
        mentioned_users = authorized_mentions
        if not mentioned_users:
            return [], unresolved

    existing_ids = _mentioned_user_ids_for_request(req.id)
    added: list[User] = []

    current_step = None
    if inst and step_order:
        try:
            current_step = WorkflowInstanceStep.query.filter_by(
                instance_id=inst.id,
                step_order=int(step_order),
            ).first()
        except Exception:
            current_step = None

    add_current_step_task = bool(
        current_step
        and getattr(current_step, "status", None) == "PENDING"
        and inst
        and not getattr(inst, "is_completed", False)
    )

    now = datetime.utcnow()
    for user in mentioned_users:
        uid = int(user.id)
        if uid == actor_id:
            continue

        if uid not in existing_ids:
            db.session.add(AuditLog(
                request_id=req.id,
                user_id=actor_id,
                action=MENTION_ACCESS_ACTION,
                old_status=req.status,
                new_status=req.status,
                note=f"step={step_order or ''} | المستخدم المشار إليه={user.full_name}",
                target_type="USER",
                target_id=uid,
                created_at=now,
            ))
            existing_ids.add(uid)
            added.append(user)

        task_created = False
        if add_current_step_task and current_step:
            task = WorkflowStepTask.query.filter_by(
                instance_id=inst.id,
                step_order=current_step.step_order,
                assignee_user_id=uid,
            ).first()
            if not task:
                db.session.add(WorkflowStepTask(
                    instance_id=inst.id,
                    request_id=req.id,
                    step_order=current_step.step_order,
                    assignee_user_id=uid,
                    status="PENDING",
                    response="NONE",
                    note=MENTION_TASK_NOTE,
                    created_at=now,
                ))
                task_created = True
            elif _is_mention_task(task):
                # The user may have been removed from a previous mention on
                # this same step. Re-adding them must make the task pending
                # again instead of retaining its old bypassed state.
                task.status = "PENDING"
                task.response = "NONE"
                task.note = MENTION_TASK_NOTE
                task.responded_at = None
                task.bypassed_by_id = None
                task.bypass_reason = None
                task.bypassed_at = None
                task_created = True

        if send_notifications:
            _send_mention_internal_message(req, user, note, step_order=step_order)

            emit_event(
                actor_id=actor_id,
                action=MENTION_ACCESS_ACTION,
                message=f"تمت إضافتك إلى متابعة المسار #{req.id} بواسطة {working_user.full_name or working_user.email}.",
                target_type="WorkflowRequest",
                target_id=req.id,
                notify_user_id=uid,
                level="WORKFLOW",
                track_for_actor=True,
                auto_commit=False,
            )

        if task_created:
            invalidate_workflow_request_views(req.id, user_ids=[uid])

        if task_created and user not in added:
            added.append(user)

    return added, unresolved


def _workflow_update_recipient_ids(
    req: WorkflowRequest,
    inst: WorkflowInstance | None,
) -> set[int]:
    """Return every active participant who must receive a step update.

    The regular next-step resolver covers users, roles and organisation nodes;
    pending step tasks cover selected parallel assignees; audit-backed mentions
    cover people explicitly added from a comment.  This keeps a note and its
    attachments visible regardless of how that participant entered the path.
    """
    recipient_ids: set[int] = set()
    if getattr(req, "requester_id", None):
        recipient_ids.add(int(req.requester_id))

    recipient_ids.update(_mentioned_user_ids_for_request(req.id))
    recipient_ids.update(_get_request_followers_user_ids(req.id))

    if inst and not getattr(inst, "is_completed", False):
        current_step = WorkflowInstanceStep.query.filter_by(
            instance_id=inst.id,
            step_order=inst.current_step_order,
        ).first()
        if current_step and current_step.status == "PENDING":
            pending_task_ids = (
                db.session.query(WorkflowStepTask.assignee_user_id)
                .filter(
                    WorkflowStepTask.instance_id == inst.id,
                    WorkflowStepTask.step_order == current_step.step_order,
                    WorkflowStepTask.status == "PENDING",
                    WorkflowStepTask.assignee_user_id.isnot(None),
                )
                .all()
            )
            pending_ids = {
                int(user_id)
                for (user_id,) in pending_task_ids
                if user_id
            }
            if (getattr(current_step, "mode", "") or "").strip().upper() == "PARALLEL_SYNC":
                # A parallel step is authorized to a concrete subset of its
                # candidate pool.  Re-resolving the template target here can
                # reintroduce an aggregate "all directorates" audience and
                # notify managers who have no task on this request.
                recipient_ids.update(pending_ids)
            else:
                recipient_ids.update(resolve_step_approver_user_ids(current_step))
                recipient_ids.update(pending_ids)

    recipient_ids = filter_confidential_workflow_user_ids(req, recipient_ids)
    if not recipient_ids:
        return set()

    return {
        int(user_id)
        for (user_id,) in (
            db.session.query(User.id)
            .filter(User.id.in_(recipient_ids))
            .all()
        )
        if user_id
    }
_WORKFLOW_REACHED_STEP_STATUSES = frozenset({"APPROVED", "REJECTED"})


def _workflow_closure_recipient_ids(
    req: WorkflowRequest,
    inst: WorkflowInstance | None,
) -> set[int]:
    """Return users who actually received or participated in this path.

    A workflow instance contains future steps as ``PENDING`` rows from the
    moment it is created.  Resolving every instance step at close time would
    therefore notify users whose step was never reached.  Sequential steps
    are included only after a terminal decision; parallel steps use their
    concrete runtime tasks, which preserves the selected subset instead of
    re-expanding the template candidate pool.
    """
    recipient_ids: set[int] = set()
    if getattr(req, "requester_id", None):
        recipient_ids.add(int(req.requester_id))

    if not inst:
        return filter_confidential_workflow_user_ids(req, recipient_ids)

    # Keep users who already acted, were retained as followers, or were
    # explicitly added through a live mention.  These sources represent
    # actual access/participation rather than merely being configured in a
    # template.
    recipient_ids.update(_get_request_followers_user_ids(req.id))
    recipient_ids.update(_mentioned_user_ids_for_request(req.id))

    steps = (
        WorkflowInstanceStep.query
        .filter_by(instance_id=inst.id)
        .order_by(WorkflowInstanceStep.step_order.asc())
        .all()
    )
    for step in steps:
        status = (getattr(step, "status", None) or "").strip().upper()
        if status not in _WORKFLOW_REACHED_STEP_STATUSES:
            # ``SKIPPED`` means the route did not arrive at this target.  Any
            # intentionally retained hierarchy follower was already added by
            # _get_request_followers_user_ids above.
            continue

        if getattr(step, "decided_by_id", None):
            recipient_ids.add(int(step.decided_by_id))

        if (getattr(step, "mode", None) or "").strip().upper() == "PARALLEL_SYNC":
            # Parallel authorization creates one task per actual recipient;
            # do not call the broad candidate resolver here.
            task_rows = (
                WorkflowStepTask.query
                .filter_by(instance_id=inst.id, step_order=step.step_order)
                .all()
            )
            active_mentions = _mentioned_user_ids_for_request(req.id)
            for task in task_rows:
                user_id = getattr(task, "assignee_user_id", None)
                if not user_id:
                    continue
                if _is_mention_task(task) and int(user_id) not in active_mentions:
                    continue
                recipient_ids.add(int(user_id))
            continue

        # The sequential assignment notification is sent to the users
        # resolved for the reached runtime step.  Future ``PENDING`` steps
        # never enter this branch.
        recipient_ids.update(resolve_step_approver_user_ids(step))

    # The notification history is an additional exact record for legacy or
    # dynamic routes whose current resolver may no longer reproduce the users
    # who received the assignment at the time the step was active.
    historical_recipient_rows = (
        db.session.query(Notification.user_id)
        .filter(
            Notification.source == "workflow",
            Notification.is_mirror.is_(False),
            Notification.target_type == "WorkflowRequest",
            Notification.target_id == req.id,
            Notification.user_id.isnot(None),
        )
        .distinct()
        .all()
    )
    recipient_ids.update(
        int(user_id)
        for (user_id,) in historical_recipient_rows
        if user_id
    )

    recipient_ids = filter_confidential_workflow_user_ids(req, recipient_ids)
    if not recipient_ids:
        return set()
    return {
        int(user_id)
        for (user_id,) in (
            db.session.query(User.id)
            .filter(User.id.in_(recipient_ids))
            .all()
        )
        if user_id
    }


def _send_workflow_closed_notifications(
    req: WorkflowRequest,
    inst: WorkflowInstance | None,
    *,
    actor_id: int | None,
) -> list[int]:
    """Notify reached workflow participants and queue one email per user."""
    recipient_ids = _workflow_closure_recipient_ids(req, inst)
    if not recipient_ids:
        return []

    message = f"تم إغلاق مسار الطلب #{req.id}."
    if (req.title or "").strip():
        message += f" العنوان: {(req.title or '').strip()[:120]}"
    link_url = safe_local_notification_url(
        url_for("workflow.view_request", request_id=req.id)
    ) or notification_target_path("WorkflowRequest", req.id)
    event_key = uuid.uuid4().hex
    notifications = [
        Notification(
            user_id=int(user_id),
            type="WORKFLOW",
            message=message,
            is_read=False,
            created_at=datetime.utcnow(),
            actor_id=actor_id,
            event_key=event_key,
            is_mirror=False,
            source="workflow",
            link_url=link_url,
            target_type="WorkflowRequest",
            target_id=req.id,
            email_delivery_mode=WORKFLOW_CLOSED_EMAIL_MODE,
        )
        for user_id in sorted(recipient_ids)
    ]
    db.session.add_all(notifications)
    db.session.flush()
    for notification in notifications:
        enqueue_notification_email(notification)
    return sorted(recipient_ids)


def _send_workflow_step_update(
    req: WorkflowRequest,
    inst: WorkflowInstance | None,
    *,
    note: str | None,
    attached_count: int,
    decision: str,
    actor_id: int,
    excluded_user_ids=None,
) -> list[int]:
    """Deliver a decision note and attachment summary to all participants.

    This is intentionally in-app only: each recipient gets an inbox message
    and a workflow notification, while task-email delivery remains unchanged.
    """
    note_text = (note or "").strip()
    if not note_text and not attached_count:
        return []

    excluded_ids = {
        int(user_id)
        for user_id in (excluded_user_ids or [])
        if user_id
    }
    excluded_ids.add(int(actor_id))
    recipient_ids = _workflow_update_recipient_ids(req, inst).difference(excluded_ids)
    if not recipient_ids:
        return []

    actor = db.session.get(User, int(actor_id))
    actor_label = (
        getattr(actor, "full_name", None)
        or getattr(actor, "username", None)
        or getattr(actor, "email", None)
        or f"#{actor_id}"
    )
    action_label = "تابع الطلب" if decision == "APPROVED" else "أوقف المسار"
    display_note = note_text
    if len(display_note) > 1200:
        display_note = display_note[:1200].rstrip() + "..."

    step_order = getattr(inst, "current_step_order", None) if inst else None
    link = _build_absolute_url(url_for("workflow.view_request", request_id=req.id))
    body_lines = [
        f"قام {actor_label} بـ{action_label} في الطلب #{req.id}.",
        "",
        f"العنوان: {req.title or '-'}",
    ]
    if display_note:
        body_lines.extend(["", "التعليق:", display_note])
    if attached_count:
        body_lines.extend(["", f"📎 تمت إضافة {attached_count} مرفق/مرفقات مع هذا التحديث."])
    body_lines.extend(["", "رابط فتح المسار:", link])
    body = "\n".join(body_lines)

    notification_parts = [f"تحديث على الطلب #{req.id} من {actor_label}"]
    if display_note:
        notification_parts.append(display_note)
    if attached_count:
        notification_parts.append(f"📎 مرفقات جديدة: {attached_count}")
    notification_message = " | ".join(notification_parts)
    if len(notification_message) > 1500:
        notification_message = notification_message[:1497].rstrip() + "..."

    for user_id in sorted(recipient_ids):
        message = Message(
            sender_id=int(actor_id),
            subject=f"تحديث على مسار الطلب #{req.id}",
            body=body,
            target_kind="USER",
            target_id=int(user_id),
            created_at=datetime.utcnow(),
            reply_to_id=None,
            is_system_generated=True,
        )
        db.session.add(message)
        db.session.flush()
        db.session.add(MessageRecipient(
            message_id=message.id,
            recipient_user_id=int(user_id),
            is_read=False,
            read_at=None,
            is_deleted=False,
            deleted_at=None,
        ))
        emit_event(
            actor_id=int(actor_id),
            action="WORKFLOW_STEP_UPDATE",
            message=notification_message,
            target_type="WorkflowRequest",
            target_id=req.id,
            notify_user_id=int(user_id),
            level="WORKFLOW",
            auto_commit=False,
        )

    return sorted(recipient_ids)


def _get_effective_directorate_id(user) -> int | None:
    """Return user's directorate id.

    Priority:
      1) user.directorate_id (explicit assignment)
      2) derived from user's department_id
    """
    try:
        uid = getattr(user, "directorate_id", None)
        if uid is not None and str(uid).isdigit():
            return int(uid)
    except Exception:
        pass

    try:
        dept_id = getattr(user, "department_id", None)
        if dept_id is not None and str(dept_id).isdigit():
            dept = Department.query.get(int(dept_id))
            if dept and getattr(dept, "directorate_id", None) is not None:
                return int(dept.directorate_id)
    except Exception:
        pass
    return None



# =========================
# Escalation helpers
# =========================

def _build_absolute_url(path_: str) -> str:
    """Build an absolute URL for the current host (best-effort)."""
    try:
        root = (request.url_root or "").rstrip("/")
        return root + path_
    except Exception:
        return path_


def _step_target_label(step, users_map=None, depts_map=None, dirs_map=None, units_map=None, sections_map=None, divisions_map=None, committees_map=None) -> str:
    """Human readable label for where the step is routed."""
    try:
        kind = (getattr(step, 'approver_kind', None) or '').upper()
    except Exception:
        kind = ''

    if kind == 'USER':
        uid = getattr(step, 'approver_user_id', None)
        try:
            uid_int = int(uid) if uid is not None else None
        except Exception:
            uid_int = None
        u = users_map.get(uid_int) if (users_map and uid_int) else None
        display_name = (
            getattr(step, 'routing_label', None)
            or (getattr(u, 'full_name', None) if u else None)
            or (getattr(u, 'email', None) if u else None)
            or ('#' + str(uid_int))
        )
        job_title = (
            getattr(step, 'routing_job_title', None)
            or (getattr(u, 'job_title', None) if u else None)
        )
        return f"{display_name}{' — ' + job_title if job_title else ''}"

    if kind == 'ROLE':
        return f"دور: {getattr(step, 'approver_role', '-') or '-'}"

    if kind == 'DIRECTORATE':
        did = getattr(step, 'approver_directorate_id', None)
        try:
            did_int = int(did) if did is not None else None
        except Exception:
            did_int = None
        d = dirs_map.get(did_int) if (dirs_map and did_int) else None
        name = getattr(d, 'name_ar', None) if d else (f"#{did_int}" if did_int else '-')
        return f"إدارة: {name} (directorate_head)"

    if kind == 'UNIT':
        uid = getattr(step, 'approver_unit_id', None)
        try:
            uid_int = int(uid) if uid is not None else None
        except Exception:
            uid_int = None
        uo = units_map.get(uid_int) if (units_map and uid_int) else None
        name = getattr(uo, 'name_ar', None) if uo else (f"#{uid_int}" if uid_int else '-')
        return f"وحدة: {name} (manager)"

    if kind == 'SECTION':
        sid = getattr(step, 'approver_section_id', None)
        try:
            sid_int = int(sid) if sid is not None else None
        except Exception:
            sid_int = None
        so = sections_map.get(sid_int) if (sections_map and sid_int) else None
        name = getattr(so, 'name_ar', None) if so else (f"#{sid_int}" if sid_int else '-')
        return f"قسم: {name} (manager)"

    if kind == 'DIVISION':
        vid = getattr(step, 'approver_division_id', None)
        try:
            vid_int = int(vid) if vid is not None else None
        except Exception:
            vid_int = None
        vo = divisions_map.get(vid_int) if (divisions_map and vid_int) else None
        name = getattr(vo, 'name_ar', None) if vo else (f"#{vid_int}" if vid_int else '-')
        return f"شعبة: {name} (manager)"

    if kind == 'ORG_NODE':
        node_id = getattr(step, 'approver_org_node_id', None)
        try:
            node_id = int(node_id) if node_id is not None else None
        except Exception:
            node_id = None
        node = OrgNode.query.get(node_id) if node_id else None
        name = getattr(node, 'name_ar', None) if node else (f"#{node_id}" if node_id else '-')
        return f"عنصر هيكلي: {name} (المدير/النائب)"

    if kind == 'COMMITTEE':
        cid = getattr(step, 'approver_committee_id', None)
        try:
            cid_int = int(cid) if cid is not None else None
        except Exception:
            cid_int = None
        co = committees_map.get(cid_int) if (committees_map and cid_int) else None
        name = getattr(co, 'name_ar', None) if co else (f"#{cid_int}" if cid_int else '-')
        return f"لجنة: {name}"


    # DEPARTMENT (default)
    depid = getattr(step, 'approver_department_id', None)
    try:
        depid_int = int(depid) if depid is not None else None
    except Exception:
        depid_int = None
    dep = depts_map.get(depid_int) if (depts_map and depid_int) else None
    name = getattr(dep, 'name_ar', None) if dep else (f"#{depid_int}" if depid_int else '-')
    return f"دائرة: {name} (dept_head)"


def _infer_directorate_id_for_step(req, step) -> int | None:
    """Infer directorate id for escalation CC (best-effort)."""
    try:
        if (getattr(step, 'approver_kind', '') or '').upper() == 'DIRECTORATE' and getattr(step, 'approver_directorate_id', None):
            return int(step.approver_directorate_id)
    except Exception:
        pass

    try:
        if (getattr(step, 'approver_kind', '') or '').upper() == 'DEPARTMENT' and getattr(step, 'approver_department_id', None):
            dept = Department.query.get(int(step.approver_department_id))
            if dept and getattr(dept, 'directorate_id', None) is not None:
                return int(dept.directorate_id)
    except Exception:
        pass

    try:
        if (getattr(step, 'approver_kind', '') or '').upper() == 'USER' and getattr(step, 'approver_user_id', None):
            u = User.query.get(int(step.approver_user_id))
            if u:
                did = _get_effective_directorate_id(u)
                if did:
                    return int(did)
    except Exception:
        pass

    try:
        if req and getattr(req, 'requester', None):
            did = _get_effective_directorate_id(req.requester)
            if did:
                return int(did)
    except Exception:
        pass

    return None


def _directorate_head_user_ids(directorate_id: int | None) -> list[int]:
    """Return directorate_head users for a directorate id."""
    if not directorate_id:
        return []

    role_vars = _role_variants('directorate_head')

    # departments belonging to this directorate (for users without explicit directorate_id)
    dept_ids: list[int] = []
    try:
        dept_ids = [int(did) for (did,) in (
            db.session.query(Department.id)
            .filter(Department.directorate_id == int(directorate_id))
            .all()
        )]
    except Exception:
        dept_ids = []

    q = User.query
    if role_vars:
        q = q.filter(or_(*[User.role.ilike(v) for v in role_vars]))
    else:
        q = q.filter(User.role.ilike('directorate_head'))

    if dept_ids:
        q = q.filter(or_(User.directorate_id == int(directorate_id), User.department_id.in_(dept_ids)))
    else:
        q = q.filter(User.directorate_id == int(directorate_id))

    users = q.all()
    return sorted({int(u.id) for u in users if u and getattr(u, 'id', None)})


def _normalized_org_lookup_text(value: str | None) -> str:
    text = (value or "").strip().lower()
    for source, replacement in (
        ("أ", "ا"), ("إ", "ا"), ("آ", "ا"),
        ("ى", "ي"), ("ة", "ه"), ("ؤ", "و"), ("ئ", "ي"),
    ):
        text = text.replace(source, replacement)
    return "".join(character for character in text if character.isalnum())


ASSISTANT_SECRETARY_STEP_REDIRECT_ACTION = "ASSISTANT_SECRETARY_STEP_REDIRECTED"
_ASSISTANT_SECRETARY_ROLE_CODES = {
    "ASSISTANT_SECRETARY_GENERAL",
    "ASSISTANT_TO_SECRETARY_GENERAL",
    "SECRETARY_GENERAL_ASSISTANT",
}
_GENERAL_MANAGER_NODE_TYPE_CODES = {
    "GENERAL_DIRECTOR",
    "GENERAL_ADMINISTRATION",
    "GENERAL_DIRECTORATE",
}


def _node_is_assistant_secretary_general(node: OrgNode | None) -> bool:
    if not node:
        return False
    node_type_code = (getattr(getattr(node, "type", None), "code", "") or "").strip().upper()
    node_text = _normalized_org_lookup_text(
        " ".join(filter(None, (getattr(node, "name_ar", None), getattr(node, "name_en", None))))
    )
    return node_type_code == "SEC_GEN_ASSIST" or "مساعدالامينالعام" in node_text


def _node_is_general_manager_target(node: OrgNode | None) -> bool:
    if not node:
        return False
    node_type_code = (getattr(getattr(node, "type", None), "code", "") or "").strip().upper()
    node_text = _normalized_org_lookup_text(
        " ".join(filter(None, (getattr(node, "name_ar", None), getattr(node, "name_en", None))))
    )
    return (
        node_type_code in _GENERAL_MANAGER_NODE_TYPE_CODES
        or "مديرعام" in node_text
        or "الادارهالعامه" in node_text
    )


def _assistant_secretary_general_node_ids(user: User, step: WorkflowInstanceStep | None) -> set[int]:
    node_ids: set[int] = set()
    user_id = int(getattr(user, "id", 0) or 0)
    if not user_id:
        return node_ids

    manager_rows = OrgNodeManager.query.filter(
        or_(
            OrgNodeManager.manager_user_id == user_id,
            OrgNodeManager.deputy_user_id == user_id,
        )
    ).all()
    for manager_row in manager_rows:
        node = db.session.get(OrgNode, manager_row.node_id)
        if _node_is_assistant_secretary_general(node):
            node_ids.add(int(node.id))

    assigned_node_id = resolve_user_org_node_id(user)
    assigned_node = db.session.get(OrgNode, assigned_node_id) if assigned_node_id else None
    if _node_is_assistant_secretary_general(assigned_node):
        node_ids.add(int(assigned_node.id))

    step_node_id = getattr(step, "approver_org_node_id", None) if step else None
    step_node = db.session.get(OrgNode, step_node_id) if step_node_id else None
    if _node_is_assistant_secretary_general(step_node):
        node_ids.add(int(step_node.id))
    return node_ids


def _is_assistant_secretary_general(user: User, step: WorkflowInstanceStep | None) -> bool:
    role = (getattr(user, "role", "") or "").strip().upper()
    return role in _ASSISTANT_SECRETARY_ROLE_CODES or bool(
        _assistant_secretary_general_node_ids(user, step)
    )


def _assistant_secretary_redirect_targets(
    user: User,
    step: WorkflowInstanceStep,
) -> list[dict]:
    if not _is_assistant_secretary_general(user, step):
        return []

    assistant_node_ids = _assistant_secretary_general_node_ids(user, step)
    nodes = OrgNode.query.filter(OrgNode.is_active.is_(True)).order_by(OrgNode.name_ar.asc(), OrgNode.id.asc()).all()
    general_nodes = [node for node in nodes if _node_is_general_manager_target(node)]
    if assistant_node_ids:
        general_nodes = [
            node for node in general_nodes
            if assistant_node_ids.intersection(
                {int(node.id), *get_node_ancestor_ids(int(node.id))}
            )
        ]

    manager_rows = {
        int(row.node_id): row
        for row in OrgNodeManager.query.filter(
            OrgNodeManager.node_id.in_([int(node.id) for node in general_nodes])
        ).all()
    } if general_nodes else {}
    manager_user_ids = {
        int(user_id)
        for row in manager_rows.values()
        for user_id in (row.manager_user_id, row.deputy_user_id)
        if user_id
    }
    users_by_id = {
        int(candidate.id): candidate
        for candidate in User.query.filter(User.id.in_(manager_user_ids)).all()
    } if manager_user_ids else {}

    targets = []
    for node in general_nodes:
        manager_row = manager_rows.get(int(node.id))
        if not manager_row:
            continue
        target_user_ids = [
            int(user_id)
            for user_id in (manager_row.manager_user_id, manager_row.deputy_user_id)
            if user_id and int(user_id) in users_by_id
        ]
        if not target_user_ids:
            continue
        manager_names = [
            users_by_id[user_id].full_name or users_by_id[user_id].email or f"#{user_id}"
            for user_id in target_user_ids
        ]
        targets.append({
            "node_id": int(node.id),
            "label": f"مدير عام {node.name_ar}",
            "node_label": node_path_label(node),
            "manager_names": manager_names,
        })
    return targets


def _canonical_node_for_legacy_target(kind: str, legacy_id: int | None) -> OrgNode | None:
    """Match a legacy workflow target to the approved hierarchy by identity or name."""
    if not legacy_id:
        return None

    mapped = (
        OrgNode.query
        .filter_by(legacy_type=kind, legacy_id=int(legacy_id), is_active=True)
        .order_by(OrgNode.id.asc())
        .first()
    )
    if mapped:
        return mapped

    # Approved hierarchy imports use their own stable legacy identifiers, so
    # older predefined workflow steps cannot always match by legacy_id.  Use a
    # unique normalized name match as a safe bridge for those existing steps.
    legacy_models = {
        "DIRECTORATE": Directorate,
        "DEPARTMENT": Department,
        "UNIT": Unit,
        "SECTION": Section,
        "DIVISION": Division,
    }
    legacy_model = legacy_models.get(kind)
    legacy_row = db.session.get(legacy_model, int(legacy_id)) if legacy_model else None
    if not legacy_row:
        return None

    legacy_names = {
        _normalized_org_lookup_text(value)
        for value in (
            getattr(legacy_row, "name_ar", None),
            getattr(legacy_row, "name_en", None),
            getattr(legacy_row, "code", None),
        )
        if _normalized_org_lookup_text(value)
    }
    if not legacy_names:
        return None

    candidates = (
        OrgNode.query
        .filter(OrgNode.is_active.is_(True), OrgNode.type.has(code=kind))
        .order_by(OrgNode.id.asc())
        .all()
    )
    matches = [
        node
        for node in candidates
        if legacy_names.intersection({
            _normalized_org_lookup_text(getattr(node, "name_ar", None)),
            _normalized_org_lookup_text(getattr(node, "name_en", None)),
            _normalized_org_lookup_text(getattr(node, "code", None)),
        })
    ]
    return matches[0] if len(matches) == 1 else None


def _step_context_org_node_ids(req, step) -> list[int]:
    """Resolve hierarchy starting points for predefined and dynamic routes."""
    node_ids: list[int] = []

    def add_node_id(value):
        try:
            value = int(value)
        except (TypeError, ValueError):
            return
        if value > 0 and value not in node_ids:
            node_ids.append(value)

    kind = (getattr(step, "approver_kind", None) or "").strip().upper()
    if kind == "ORG_NODE":
        add_node_id(getattr(step, "approver_org_node_id", None))

    # Legacy predefined targets may still map to a canonical dynamic node.
    legacy_fields = {
        "DIRECTORATE": "approver_directorate_id",
        "DEPARTMENT": "approver_department_id",
        "UNIT": "approver_unit_id",
        "SECTION": "approver_section_id",
        "DIVISION": "approver_division_id",
    }
    legacy_field = legacy_fields.get(kind)
    legacy_id = getattr(step, legacy_field, None) if legacy_field else None
    if legacy_id:
        mapped = _canonical_node_for_legacy_target(kind, legacy_id)
        if mapped:
            add_node_id(mapped.id)

    if kind == "USER" and getattr(step, "approver_user_id", None):
        target_user = db.session.get(User, int(step.approver_user_id))
        if target_user:
            add_node_id(resolve_user_org_node_id(target_user))

    # Group targets can resolve to one or more concrete users at runtime.
    for user_id in _step_actor_user_ids(step):
        target_user = db.session.get(User, int(user_id))
        if target_user:
            add_node_id(resolve_user_org_node_id(target_user))

    # The requester's branch is only a fallback when the active target itself
    # has no resolvable hierarchy context (for example, a legacy role target).
    requester = getattr(req, "requester", None) if req else None
    if not node_ids and requester:
        add_node_id(resolve_user_org_node_id(requester))
    return node_ids


def _hierarchy_manager_user_ids(req, step, type_codes) -> list[int]:
    """Return the nearest manager for the requested ancestor type(s)."""
    wanted = {str(code).strip().upper() for code in type_codes if str(code).strip()}
    recipients: set[int] = set()

    for start_node_id in _step_context_org_node_ids(req, step):
        node = db.session.get(OrgNode, int(start_node_id))
        seen: set[int] = set()
        while node and int(node.id) not in seen:
            seen.add(int(node.id))
            node_type = getattr(node, "type", None)
            type_code = (getattr(node_type, "code", None) or "").strip().upper()
            if type_code in wanted:
                manager_row = OrgNodeManager.query.filter_by(node_id=node.id).first()
                manager_id = getattr(manager_row, "manager_user_id", None) if manager_row else None
                # If the position is temporarily vacant, use its formally
                # assigned deputy rather than dropping the alert entirely.
                manager_id = manager_id or (
                    getattr(manager_row, "deputy_user_id", None) if manager_row else None
                )
                if manager_id:
                    recipients.add(int(manager_id))
                break
            node = db.session.get(OrgNode, int(node.parent_id)) if node.parent_id else None

    return sorted(recipients)


def _step_actor_user_ids(step) -> list[int]:
    """Return the actual runtime assignees for every supported step kind."""
    try:
        return resolve_step_approver_user_ids(step)
    except Exception:
        return []
# =========================
# Storage (same as archive)
# =========================
BASE_STORAGE = os.path.join(os.getcwd(), "storage", "archive")


def allowed_file(filename: str) -> bool:
    """Generic workflow attachments accept every file extension."""
    return is_allowed_attachment(filename)


def _uploaded_files_from_request(*field_names: str) -> list:
    """Collect standard and scanner-selected attachments from the current request."""
    if not request.files:
        return []

    files = []
    for field_name in field_names:
        files.extend(request.files.getlist(field_name) or [])

    if not files:
        legacy_file = request.files.get("file")
        if legacy_file:
            files = [legacy_file]

    return [file for file in files if file and getattr(file, "filename", "")]


# =========================
# Helpers
# =========================
def _sanitize_original_name(name: str) -> str:
    """Best-effort sanitize for display name (keep Arabic, remove path traversal/nulls)."""
    if not name:
        return ""
    name = (name or "").strip()
    name = os.path.basename(name).replace("\x00", "")
    return name.strip()


def _save_upload_to_archive(file_storage, *, owner_id: int, visibility: str = "workflow", description: str | None = None):
    """Save a Werkzeug FileStorage into storage/archive and return (ArchivedFile, saved_path)."""
    if not file_storage or not getattr(file_storage, "filename", None):
        raise ValueError("No file selected")

    original_name = _sanitize_original_name(file_storage.filename)
    if not original_name:
        raise ValueError("Invalid file name")

    if not allowed_file(original_name):
        raise ValueError("Invalid file name")

    stored_name = random_storage_name(uuid.uuid4().hex, original_name)
    os.makedirs(BASE_STORAGE, exist_ok=True)
    saved_path = os.path.join(BASE_STORAGE, stored_name)

    file_storage.save(saved_path)

    archived = ArchivedFile(
        original_name=original_name,
        stored_name=stored_name,
        description=description,
        file_path=saved_path,
        mime_type=getattr(file_storage, "mimetype", None),
        file_size=os.path.getsize(saved_path),
        owner_id=owner_id,
        visibility=visibility,
    )
    return archived, saved_path


def _save_bytes_to_archive(
    payload: bytes,
    filename: str,
    *,
    owner_id: int,
    visibility: str = "workflow",
    description: str | None = None,
    mimetype: str | None = None,
):
    """Save generated or embedded attachment bytes using archive upload rules."""
    original_name = _sanitize_original_name(filename)
    if not original_name or not allowed_file(original_name):
        raise ValueError("Invalid file name")

    stored_name = random_storage_name(uuid.uuid4().hex, original_name)
    os.makedirs(BASE_STORAGE, exist_ok=True)
    saved_path = os.path.join(BASE_STORAGE, stored_name)
    with open(saved_path, "wb") as attachment_file:
        attachment_file.write(payload)

    archived = ArchivedFile(
        original_name=original_name,
        stored_name=stored_name,
        description=description,
        file_path=saved_path,
        mime_type=mimetype or mimetypes.guess_type(original_name)[0],
        file_size=len(payload),
        owner_id=owner_id,
        visibility=visibility,
    )
    return archived, saved_path


def _workflow_email_attachment_limits() -> tuple[int, int, int]:
    def configured_limit(name: str, default: int) -> int:
        try:
            return max(1, int(current_app.config.get(name, default)))
        except (TypeError, ValueError):
            return default

    return (
        configured_limit("CORR_EMAIL_MAX_ATTACHMENTS", 50),
        configured_limit("CORR_EMAIL_MAX_TOTAL_BYTES", 50 * 1024 * 1024),
        configured_limit("CORR_EMAIL_MAX_ATTACHMENT_BYTES", 50 * 1024 * 1024),
    )


def _save_upload_with_embedded_email_attachments(
    file_storage,
    *,
    owner_id: int,
    visibility: str = "workflow",
    description: str | None = None,
) -> list[tuple[ArchivedFile, str]]:
    """Keep an uploaded EML and add its bounded embedded attachments."""
    archived, saved_path = _save_upload_to_archive(
        file_storage,
        owner_id=owner_id,
        visibility=visibility,
        description=description,
    )
    saved_uploads = [(archived, saved_path)]
    if os.path.splitext(archived.original_name)[1].lower() != ".eml":
        return saved_uploads

    max_attachments, max_total_bytes, max_attachment_bytes = _workflow_email_attachment_limits()
    try:
        with open(saved_path, "rb") as email_file:
            extraction = extract_eml_attachments(
                email_file.read(),
                max_attachments=max_attachments,
                max_total_bytes=max_total_bytes,
                max_attachment_bytes=max_attachment_bytes,
            )
    except CorrespondenceIntakeError as exc:
        current_app.logger.warning("Could not extract workflow EML attachments: %s", exc.code)
        return saved_uploads
    except OSError:
        current_app.logger.exception("Could not read saved workflow EML for attachment extraction")
        return saved_uploads

    for warning in extraction.warnings:
        current_app.logger.warning("Workflow EML attachment extraction: %s", warning)

    for embedded in extraction.attachments:
        saved_uploads.append(
            _save_bytes_to_archive(
                embedded.payload,
                embedded.filename,
                owner_id=owner_id,
                visibility=visibility,
                description=description,
                mimetype=embedded.mimetype,
            )
        )
    return saved_uploads


def _parse_attachment_meta(note: str | None):
    """Parse meta from AuditLog.note, expecting tokens like 'step=3' and 'source=COMMENT'."""
    step = None
    source = None
    if not note:
        return step, source
    try:
        parts = [p.strip() for p in str(note).split("|")]
        for p in parts:
            if p.lower().startswith("step="):
                v = p.split("=", 1)[1].strip()
                if v and v.isdigit():
                    step = int(v)
            elif p.lower().startswith("source="):
                source = p.split("=", 1)[1].strip() or None
    except Exception:
        return None, None
    return step, source


def _audit_attachment(
    *,
    req_id: int,
    file_id: int,
    step_order: int | None,
    source: str,
    original_name: str,
    uploaded_by_id: int,
    batch_id: str | None = None,
):
    """Write a consistent audit log line for an attachment so we can group by step without DB changes."""
    meta = f"file_id={file_id} | step={step_order if step_order is not None else ''} | source={source}"
    if batch_id:
        meta += f" | batch={batch_id}"
    db.session.add(AuditLog(
        request_id=req_id,
        user_id=uploaded_by_id,
        action="WORKFLOW_ATTACHMENT_UPLOADED",
        old_status=None,
        new_status=None,
        note=f"Attachment: {original_name} | {meta}",
        target_type="ARCHIVE_FILE",
        target_id=file_id,
        created_at=datetime.utcnow(),
            **delegation_audit_fields()
        ))


def _guess_mime_for_file(f: ArchivedFile) -> str:
    """Best-effort MIME type for preview/headers."""
    mt = (getattr(f, "mime_type", None) or "").strip()
    if mt:
        return mt

    name = (getattr(f, "original_name", None) or getattr(f, "stored_name", None) or "").strip()
    guess, _ = mimetypes.guess_type(name)
    return guess or "application/octet-stream"


def _is_inline_previewable(mime: str) -> bool:
    return is_safe_inline_mimetype(mime)


def _is_eml_attachment(file: ArchivedFile, mime: str) -> bool:
    """Return whether an archived attachment is an RFC 822 email message."""
    name = (getattr(file, "original_name", None) or getattr(file, "stored_name", None) or "").lower()
    normalized_mime = (mime or "").split(";", 1)[0].strip().lower()
    return name.endswith(".eml") or normalized_mime == "message/rfc822"

def _get_user_hierarchy(user):
    """Return (organization_id, directorate_id, department_id) for user, best-effort."""
    dept_id = getattr(user, "department_id", None)
    org_id = None

    # Prefer explicit directorate assignment on the user (helps directorate heads)
    dir_id = getattr(user, "directorate_id", None)
    try:
        if dir_id is not None and str(dir_id).isdigit():
            dir_id = int(dir_id)
        else:
            dir_id = None
    except Exception:
        dir_id = None

    # Fallback: derive from department
    if dir_id is None and dept_id:
        try:
            dept = Department.query.get(int(dept_id))
            if dept:
                dir_id = int(getattr(dept, "directorate_id", None) or 0) or None
        except Exception:
            dir_id = None

    # Derive organization from directorate if possible
    if dir_id:
        try:
            d = Directorate.query.get(int(dir_id))
            if d:
                org_id = d.organization_id
        except Exception:
            org_id = None

    return org_id, dir_id, dept_id


def _select_template_for(user, request_type_id: int):
    """Pick best WorkflowTemplate by routing rules for this user + request_type."""
    org_id, dir_id, dept_id = _get_user_hierarchy(user)

    user_node_id = None
    user_node_anc = set()
    try:
        user_node_id = resolve_user_org_node_id(user)
        if user_node_id:
            user_node_anc = get_node_ancestor_ids(int(user_node_id))
    except Exception:
        user_node_id = None
        user_node_anc = set()

    rules = (
        WorkflowRoutingRule.query
        .filter_by(request_type_id=request_type_id, is_active=True)
        .all()
    )

    candidates = []
    for r in rules:
        # Dynamic org node targeting (exact or subtree)
        if getattr(r, "org_node_id", None) is not None:
            if not user_node_id:
                continue
            if getattr(r, "match_subtree", False):
                if int(r.org_node_id) not in user_node_anc:
                    continue
            else:
                if int(r.org_node_id) != int(user_node_id):
                    continue

        if r.organization_id is not None and r.organization_id != org_id:
            continue
        if r.directorate_id is not None and r.directorate_id != dir_id:
            continue
        if r.department_id is not None and r.department_id != dept_id:
            continue
        candidates.append(r)

    if not candidates:
        return None, None

    # specificity DESC, priority ASC, id DESC
    candidates.sort(key=lambda x: (-x.specificity_score(), int(x.priority or 100), -int(x.id or 0)))
    best = candidates[0]
    return best.template, best


def _find_or_create_request_type(request_type_name: str) -> RequestType:
    """Resolve a user-entered request type without using it to select a route."""
    normalized_name = " ".join((request_type_name or "").split()).strip()
    if not normalized_name:
        raise ValueError("يرجى كتابة نوع الطلب.")
    if len(normalized_name) > 200:
        raise ValueError("نوع الطلب يجب ألا يتجاوز 200 حرف.")

    normalized_key = normalized_name.casefold()
    for row in RequestType.query.order_by(RequestType.id.asc()).all():
        candidates = (row.name_ar, row.name_en, row.code)
        if any(
            " ".join((value or "").split()).strip().casefold() == normalized_key
            for value in candidates
            if value
        ):
            return row

    # User-created types are reusable labels only; their generated code has no
    # routing meaning and does not change the route selected in the form.
    row = RequestType(
        code=f"USR_{uuid.uuid4().hex[:12].upper()}",
        name_ar=normalized_name,
        is_active=True,
    )
    db.session.add(row)
    db.session.flush()
    return row


def _is_admin(user) -> bool:
    role = (getattr(user, "role", "") or "").strip().upper()
    return role in ("ADMIN", "SUPER_ADMIN")


def _is_secretary_general_audit_user(user) -> bool:
    """Identify the Secretary General for audit presentation purposes.

    The account may also carry ``SUPER_ADMIN`` for operational access, so the
    audit view cannot rely on ``User.role`` alone.  Prefer the explicit role or
    job title, then fall back to the shared Secretary-General resolver which
    also knows about organizational-node assignments.
    """
    if not user or not getattr(user, "id", None):
        return False

    try:
        if user.has_role("GENERAL_SECRETARY") or user.has_role("GENERAL-SECRETARY"):
            return True
    except Exception:
        pass

    for value in (getattr(user, "job_title", None), getattr(user, "role", None)):
        normalized = "".join(
            character
            for character in str(value or "").strip().upper()
            if character.isalnum()
        )
        if normalized.startswith((
            "GENERALSECRETARY",
            "SECRETARYGENERAL",
            "أمينعام",
            "امينعام",
            "الأمينالعام",
            "الامينالعام",
        )):
            return True

    try:
        return int(user.id) in set(secretary_general_user_ids())
    except Exception:
        return False


def _should_show_detailed_workflow_audit(user, template, can_delete_workflow_comments) -> bool:
    """Keep the Secretary General's activity feed in the normal user format."""
    if _is_secretary_general_audit_user(user):
        return False
    return bool(
        can_delete_workflow_comments
        or (bool(template) and user.has_role("ADMIN"))
    )


def _user_can_reopen_workflow_request(req: WorkflowRequest, user: User | None) -> bool:
    """Resolve the normal reopen permission plus delay-path participation.

    The automatic grant is deliberately limited to attendance-delay requests;
    all other workflow types keep the existing explicit permission boundary.
    """
    if not user:
        return False
    try:
        if _is_admin(user) or user.has_perm("WORKFLOW_REOPEN_TO_STEP"):
            return True
    except Exception:
        pass
    return can_user_reopen_attendance_delay_workflow(req, user)


def _user_can_act_on_step(user, step: WorkflowInstanceStep) -> bool:
    # PARALLEL_SYNC: allow response only for assignees who still have a PENDING task
    try:
        if (getattr(step, "mode", "") or "").strip().upper() == "PARALLEL_SYNC":
            return (
                WorkflowStepTask.query
                .filter_by(
                    instance_id=step.instance_id,
                    step_order=step.step_order,
                    assignee_user_id=user.id,
                    status="PENDING",
                )
                .first()
                is not None
            )
    except Exception:
        pass

    if _is_admin(user):
        return True

    kind = (step.approver_kind or "").upper()

    if kind == "USER" and step.approver_user_id:
        return step.approver_user_id == user.id

    if kind == "ROLE" and step.approver_role:
        return roles_equivalent(user.role, step.approver_role)

    if kind == "DEPARTMENT" and step.approver_department_id:
        return (
            user.department_id == step.approver_department_id
            and (user.role or "").strip().lower() == "dept_head"
        )

    if kind == "DIRECTORATE" and getattr(step, "approver_directorate_id", None):
        dir_id = _get_effective_directorate_id(user)
        if not dir_id:
            return False
        return (
            int(dir_id) == int(step.approver_directorate_id)
            and (user.role or "").strip().lower() in ("directorate_head", "directorate_deputy")
        )

    return False



def _get_request_files(req: WorkflowRequest):
    """
    Returns a list of ArchivedFile linked to the request.
    Supports RequestAttachment table and (optionally) legacy workflow_request_id on ArchivedFile.
    """
    files = []

    # Preferred: RequestAttachment linking table
    try:
        atts = (
            RequestAttachment.query
            .options(joinedload(RequestAttachment.archived_file))
            .filter_by(request_id=req.id)
            .all()
        )
        for a in atts:
            f = getattr(a, "archived_file", None)
            if f and not getattr(f, "is_deleted", False):
                files.append(f)
        if files:
            return files
    except Exception:
        pass

    # Optional legacy: ArchivedFile.workflow_request_id
    try:
        if hasattr(ArchivedFile, "workflow_request_id"):
            files = (
                ArchivedFile.query
                .filter(
                    ArchivedFile.is_deleted.is_(False),
                    ArchivedFile.workflow_request_id == req.id
                )
                .order_by(ArchivedFile.upload_date.desc())
                .all()
            )
            return files
    except Exception:
        pass

    return []


def _can_delete_workflow_attachment(user, req: WorkflowRequest, file: ArchivedFile) -> bool:
    """Whether a user may remove one attachment link from a workflow request."""
    if not user or not req or not file:
        return False

    if is_super_admin(user) or _is_admin(user):
        return True

    try:
        user_id = int(user.id)
    except (AttributeError, TypeError, ValueError):
        return False

    return user_id in {
        int(owner_id)
        for owner_id in (
            getattr(req, "requester_id", None),
            getattr(file, "owner_id", None),
        )
        if owner_id
    }


# =========================
# PDF Report
# =========================
def _register_workflow_pdf_fonts() -> tuple[str, str]:
    regular_name = "WorkflowArabic"
    bold_name = "WorkflowArabicBold"
    regular_candidates = [
        os.path.join(current_app.root_path, "assets", "fonts", "DejaVuSans.ttf"),
        r"C:\Windows\Fonts\arial.ttf",
    ]
    bold_candidates = [
        os.path.join(current_app.root_path, "assets", "fonts", "DejaVuSans-Bold.ttf"),
        r"C:\Windows\Fonts\arialbd.ttf",
    ]

    registered = set(pdfmetrics.getRegisteredFontNames())
    if regular_name not in registered:
        regular_path = next((path for path in regular_candidates if os.path.exists(path)), None)
        if regular_path:
            pdfmetrics.registerFont(TTFont(regular_name, regular_path))
    if bold_name not in registered:
        bold_path = next((path for path in bold_candidates if os.path.exists(path)), None)
        if bold_path:
            pdfmetrics.registerFont(TTFont(bold_name, bold_path))

    registered = set(pdfmetrics.getRegisteredFontNames())
    return (
        regular_name if regular_name in registered else "Helvetica",
        bold_name if bold_name in registered else "Helvetica-Bold",
    )


def _workflow_pdf_text(value) -> str:
    """Escape and shape Arabic text for ReportLab's paragraph renderer."""
    import html
    import arabic_reshaper
    from bidi.algorithm import get_display

    text = "" if value is None else str(value)
    shaped_lines = []
    for line in text.splitlines() or [""]:
        candidate = line
        if re.search(r"[\u0600-\u06FF]", candidate):
            try:
                candidate = get_display(arabic_reshaper.reshape(candidate))
            except Exception:
                candidate = line
        shaped_lines.append(html.escape(candidate))
    return "<br/>".join(shaped_lines)


def _workflow_pdf_step_target(step, maps: dict) -> str:
    kind = (step.approver_kind or "").strip().upper()
    if kind == "USER":
        user = maps["users"].get(step.approver_user_id)
        name = (
            step.routing_label
            or (user.full_name if user else "")
            or (user.email if user else "")
            or "مستخدم"
        )
        job_title = step.routing_job_title or (getattr(user, "job_title", "") if user else "")
        return f"{name} — {job_title}" if job_title else name
    if kind == "ROLE":
        return f"الدور الوظيفي: {ui_label(step.approver_role) or step.approver_role or '—'}"
    if kind == "DIRECTORATE":
        row = maps["directorates"].get(step.approver_directorate_id)
        return f"{row.name_ar if row else 'إدارة'} — مدير عام الإدارة"
    if kind == "UNIT":
        row = maps["units"].get(step.approver_unit_id)
        return f"{row.name_ar if row else 'وحدة'} — المدير أو النائب"
    if kind == "SECTION":
        row = maps["sections"].get(step.approver_section_id)
        return f"{row.name_ar if row else 'قسم'} — المدير أو النائب"
    if kind == "DIVISION":
        row = maps["divisions"].get(step.approver_division_id)
        return f"{row.name_ar if row else 'شعبة'} — المدير أو النائب"
    if kind == "ORG_NODE":
        row = maps["org_nodes"].get(step.approver_org_node_id)
        label = step.routing_label or (row.name_ar if row else "جهة هيكلية")
        return f"{label} — {step.routing_job_title}" if step.routing_job_title else label
    if kind == "COMMITTEE":
        row = maps["committees"].get(step.approver_committee_id)
        return f"اللجنة: {row.name_ar if row else '—'}"

    row = maps["departments"].get(step.approver_department_id)
    return f"{row.name_ar if row else 'دائرة'} — رئيس الدائرة"


def _workflow_pdf_step_action(step) -> str:
    if step.routing_reason:
        return step.routing_reason
    if (step.mode or "").strip().upper() == "PARALLEL_SYNC":
        return "مراجعة الطلب وإضافة الرد أو الملاحظة للتوثيق"
    return "مراجعة الطلب واتخاذ الإجراء أو قرار الاعتماد المناسب"


@workflow_bp.route("/<int:request_id>/pdf")
@login_required
def request_pdf(request_id):
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    if execution.get("execution_context") == "SELF":
        if not _actor_context_can_view_request(req, _workflow_actor_users()):
            abort(403)
    else:
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            abort(403)
        if not _actor_context_can_view_request(
            req,
            _workflow_actor_users(),
        ):
            abort(403)

    inst = req.workflow_instance
    steps = list(inst.steps or []) if inst else []
    template = (
        db.session.get(WorkflowTemplate, inst.template_id)
        if inst and inst.template_id else None
    )

    def rows_map(model, values):
        ids = {int(value) for value in values if value}
        return {
            int(row.id): row
            for row in (model.query.filter(model.id.in_(ids)).all() if ids else [])
        }

    maps = {
        "users": rows_map(User, (step.approver_user_id for step in steps)),
        "departments": rows_map(Department, (step.approver_department_id for step in steps)),
        "directorates": rows_map(Directorate, (step.approver_directorate_id for step in steps)),
        "units": rows_map(Unit, (step.approver_unit_id for step in steps)),
        "sections": rows_map(Section, (step.approver_section_id for step in steps)),
        "divisions": rows_map(Division, (step.approver_division_id for step in steps)),
        "org_nodes": rows_map(OrgNode, (step.approver_org_node_id for step in steps)),
        "committees": rows_map(Committee, (step.approver_committee_id for step in steps)),
    }

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=40,
        leftMargin=40,
        topMargin=40,
        bottomMargin=40
    )

    font_regular, font_bold = _register_workflow_pdf_fonts()
    title_style = ParagraphStyle(
        "WorkflowPrintTitle",
        fontName=font_bold,
        fontSize=16,
        leading=22,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#17375E"),
        wordWrap="RTL",
        spaceAfter=10,
    )
    heading_style = ParagraphStyle(
        "WorkflowPrintHeading",
        fontName=font_bold,
        fontSize=12,
        leading=18,
        alignment=TA_RIGHT,
        textColor=colors.HexColor("#17375E"),
        wordWrap="RTL",
        spaceBefore=8,
        spaceAfter=6,
    )
    body_style = ParagraphStyle(
        "WorkflowPrintBody",
        fontName=font_regular,
        fontSize=10,
        leading=17,
        alignment=TA_RIGHT,
        wordWrap="RTL",
        spaceAfter=4,
    )
    step_title_style = ParagraphStyle(
        "WorkflowPrintStepTitle",
        parent=body_style,
        fontName=font_bold,
        textColor=colors.HexColor("#17375E"),
    )
    note_style = ParagraphStyle(
        "WorkflowPrintNote",
        parent=body_style,
        textColor=colors.HexColor("#7A4E00"),
    )

    def p(value, style=body_style):
        return Paragraph(_workflow_pdf_text(value), style)

    elements = []
    elements.append(p(f"تفاصيل الطلب رقم {req.id}", title_style))
    elements.append(p(f"الحالة: {workflow_status_label(req.status) or req.status or '—'}"))
    elements.append(p(
        "تاريخ الإنشاء: " + (
            req.created_at.strftime("%Y-%m-%d %H:%M") if req.created_at else "—"
        )
    ))
    requester_name = req.requester.full_name if req.requester else "—"
    elements.append(p(f"مقدم الطلب: {requester_name}"))
    elements.append(Spacer(1, 8))

    elements.append(p("بيانات الطلب", heading_style))
    elements.append(p(f"عنوان الطلب: {req.title or '—'}"))
    elements.append(p(f"نوع الطلب: {req.request_type.label if req.request_type else '—'}"))
    elements.append(p(f"الأولوية: {ui_label(req.priority) or req.priority or 'عادي'}"))
    elements.append(p("الوصف:"))
    elements.append(p(req.description or "لا يوجد وصف."))
    elements.append(Spacer(1, 8))

    elements.append(p("المسار المختصر", heading_style))
    route_name = template.name if template else "مسار ديناميكي حسب الهيكلية"
    elements.append(p(f"المسار: {route_name}"))

    if steps:
        for step in steps:
            target = _workflow_pdf_step_target(step, maps)
            action = _workflow_pdf_step_action(step)
            content = [
                p(f"الخطوة {step.step_order}: عند {target}", step_title_style),
                p(f"المطلوب: {action}"),
                p(f"الحالة: {workflow_status_label(step.status) or step.status or '—'}"),
            ]
            if step.note:
                content.append(p(f"التعليق: {step.note}", note_style))
            elements.append(Table(
                [[content]],
                colWidths=[515],
                style=TableStyle([
                    ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#B8C6D9")),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F7F9FC")),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                    ("LEFTPADDING", (0, 0), (-1, -1), 10),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]),
                spaceAfter=7,
            ))
    else:
        elements.append(p("لا توجد خطوات منشأة لهذا الطلب."))

    doc.build(elements)
    buffer.seek(0)

    return send_file(
        buffer,
        as_attachment=False,
        download_name=f"workflow_request_{req.id}.pdf",
        mimetype="application/pdf"
    )


# =========================
# Upload attachment to request
# =========================
@workflow_bp.route("/<int:request_id>/upload-attachment", methods=["POST"])
@login_required
def upload_attachment(request_id):
    """Upload one or more attachments to an existing request (manual upload)."""
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    working_user = _workflow_actor()
    explicit_decision = None

    if execution.get("execution_context") == "SELF":
        if not _actor_context_can_view_request(req, _workflow_actor_users()):
            abort(403)
    else:
        try:
            explicit_decision = authorize_action(
                "EDIT",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
            )
        except AuthorizationError:
            abort(403)
        if not _actor_context_can_view_request(
            req,
            _workflow_actor_users(),
        ):
            abort(403)

    description = request.form.get("description")

    files = _uploaded_files_from_request("files", "scanned_files")
    if not files:
        abort(400)

    # best-effort step association
    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    step_order = 0
    if inst and getattr(inst, "current_step_order", None):
        try:
            step_order = int(inst.current_step_order)
        except Exception:
            step_order = 0

    attachment_batch_id = _new_attachment_batch_id()
    saved_paths = []
    try:
        for fs in files:
            for archived, saved_path in _save_upload_with_embedded_email_attachments(
                fs, owner_id=working_user.id, visibility="workflow", description=description
            ):
                if hasattr(archived, "workflow_request_id"):
                    setattr(archived, "workflow_request_id", req.id)

                db.session.add(archived)
                db.session.flush()
                saved_paths.append(saved_path)

                db.session.add(RequestAttachment(request_id=req.id, archived_file_id=archived.id))

                _audit_attachment(
                    req_id=req.id,
                    file_id=archived.id,
                    step_order=step_order,
                    source="MANUAL_UPLOAD",
                    original_name=archived.original_name,
                    uploaded_by_id=working_user.id,
                    batch_id=attachment_batch_id,
                )

        _complete_mention_task_after_contribution(
            req,
            inst,
            user_id=working_user.id,
            step_order=step_order,
            contribution="مرفق",
        )

        # optional admin notification
        try:
            emit_event(
                actor_id=working_user.id,
                action="WORKFLOW_ATTACHMENT_UPLOADED",
                message=f"تم رفع {len(files)} مرفق/مرفقات على الطلب #{req.id}",
                target_type="WorkflowRequest",
                target_id=req.id,
                notify_role="ADMIN",
                level="WORKFLOW",
                auto_commit=False,
            )
        except Exception:
            pass

        if explicit_decision:
            notify_principal_of_execution(
                explicit_decision,
                action="EDIT",
                target_label=f"مرفقات الطلب #{req.id}",
                target_type="WorkflowRequest",
                target_id=req.id,
                link_url=url_for("workflow.view_request", request_id=req.id),
                source="workflow",
                sensitive=False,
            )

        db.session.commit()
        flash("تم رفع المرفقات بنجاح", "success")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    except Exception as e:
        db.session.rollback()
        for sp in saved_paths:
            try:
                if sp and os.path.exists(sp):
                    os.remove(sp)
            except Exception:
                pass

        flash(f"حدث خطأ أثناء رفع المرفقات: {e}", "danger")
        return redirect(url_for("workflow.view_request", request_id=req.id))


# =========================
# Download workflow attachment
# =========================
def _workflow_attachment_context(file_id: int) -> tuple[ArchivedFile, WorkflowRequest]:
    file = ArchivedFile.query.filter(
        ArchivedFile.id == file_id,
        ArchivedFile.is_deleted.is_(False),
    ).first_or_404()

    req = None
    if hasattr(file, "workflow_request_id") and getattr(file, "workflow_request_id", None):
        req = WorkflowRequest.query.get_or_404(file.workflow_request_id)
    else:
        att = RequestAttachment.query.filter_by(archived_file_id=file.id).first()
        if att:
            req = WorkflowRequest.query.get_or_404(att.request_id)

    if not req:
        abort(403)
    execution = get_execution_context()
    if execution.get("execution_context") == "SELF":
        if not _actor_context_can_view_request(req, _workflow_actor_users()):
            abort(403)
    else:
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            abort(403)
        if not _actor_context_can_view_request(
            req,
            _workflow_actor_users(),
        ):
            abort(403)
    return file, req


def _refresh_attendance_delay_justification(
    file: ArchivedFile,
    req: WorkflowRequest,
) -> ArchivedFile:
    """Regenerate the current justification before it is opened or downloaded."""
    case = get_delay_case_for_request(getattr(req, "id", None))
    if not case:
        return file
    justification_ids = {
        int(file_id)
        for file_id in (
            case.blank_justification_archived_file_id,
            case.completed_justification_archived_file_id,
        )
        if file_id
    }
    generated_justification = (
        AuditLog.query
        .filter_by(
            request_id=req.id,
            action="WORKFLOW_ATTACHMENT_UPLOADED",
            target_type="ARCHIVE_FILE",
            target_id=file.id,
        )
        .filter(
            or_(
                AuditLog.note.contains("source=ATTENDANCE_DELAY_BLANK_JUSTIFICATION"),
                AuditLog.note.contains("source=ATTENDANCE_DELAY_WORKFLOW_SNAPSHOT"),
            )
        )
        .first()
        is not None
    )
    filename = (getattr(file, "original_name", None) or "").strip()
    filename_looks_like_justification = (
        filename.lower().endswith(".docx")
        and "تبرير" in filename
        and ("تأخير" in filename or "غياب" in filename)
    )
    if (
        int(file.id) not in justification_ids
        and not generated_justification
        and not filename_looks_like_justification
    ):
        return file
    refreshed = archive_delay_workflow_snapshot(req, owner_id=current_user.id)
    if not refreshed:
        return file
    refreshed_file, _ = refreshed
    db.session.commit()
    return refreshed_file


@workflow_bp.route(
    "/request/<int:request_id>/attachments/<int:attachment_id>/delete",
    methods=["POST"],
)
@login_required
def delete_workflow_attachment(request_id: int, attachment_id: int):
    """Remove one attachment link from a workflow request.

    When this is the last workflow link, the archived file is soft-deleted so
    it leaves the active archive and remains recoverable from the recycle bin.
    """
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    delete_user = _workflow_actor()
    explicit_decision = None
    if execution.get("execution_context") == "SELF":
        if not _actor_context_can_view_request(req, _workflow_actor_users()):
            abort(403)
    else:
        try:
            authorize_action(
                "EDIT",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
            )
        except AuthorizationError:
            abort(403)
        delete_user = _workflow_actor()
        if not _actor_context_can_view_request(req, _workflow_actor_users()):
            abort(403)

    attachment = (
        RequestAttachment.query
        .filter_by(id=attachment_id, request_id=req.id)
        .first_or_404()
    )
    file = ArchivedFile.query.filter(
        ArchivedFile.id == attachment.archived_file_id,
        ArchivedFile.is_deleted.is_(False),
    ).first_or_404()

    if not _can_delete_workflow_attachment(delete_user, req, file):
        abort(403)

    other_attachment = (
        RequestAttachment.query
        .filter(
            RequestAttachment.archived_file_id == file.id,
            RequestAttachment.id != attachment.id,
        )
        .first()
    )
    archive_removed = other_attachment is None

    try:
        db.session.delete(attachment)
        if archive_removed:
            file.is_deleted = True
            file.deleted_at = datetime.utcnow()
            file.deleted_by = delete_user.id

        db.session.add(AuditLog(
            request_id=req.id,
            user_id=delete_user.id,
            action="WORKFLOW_ATTACHMENT_DELETED",
            old_status=req.status,
            new_status=req.status,
            note=(
                f"Attachment: {file.original_name} | file_id={file.id} | "
                f"removed_from_workflow=True | removed_from_archive={archive_removed}"
            ),
            target_type="ARCHIVE_FILE",
            target_id=file.id,
            created_at=datetime.utcnow(),
        ))
        if execution.get("execution_context") != "SELF":
            notify_principal_of_execution(
                explicit_decision,
                action="EDIT",
                target_label=f"حذف مرفق من الطلب #{req.id}",
                target_type="WorkflowRequest",
                target_id=req.id,
                link_url=url_for("workflow.view_request", request_id=req.id),
                source="workflow",
                sensitive=False,
            )
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception(
            "Failed to remove workflow attachment %s from request %s",
            attachment_id,
            request_id,
        )
        flash("تعذر حذف المرفق من المسار.", "danger")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    if archive_removed:
        flash("تم حذف المرفق من المسار وإزالته من الأرشيف ونقله إلى سلة المحذوفات.", "success")
    else:
        flash("تم حذف المرفق من هذا المسار، وبقي في الأرشيف لارتباطه بمسار طلب آخر.", "success")
    return redirect(url_for("workflow.view_request", request_id=req.id))


@workflow_bp.route("/attachment/<int:file_id>/download")
@login_required
def download_workflow_attachment(file_id):
    file, req = _workflow_attachment_context(file_id)
    file = _refresh_attendance_delay_justification(file, req)

    return send_file(
        file.file_path,
        as_attachment=True,
        download_name=file.original_name
    )


def _workflow_eml_attachment_response(
    file_id: int,
    attachment_index: int,
    *,
    force_download: bool,
):
    file, req = _workflow_attachment_context(file_id)
    if not _is_eml_attachment(file, _guess_mime_for_file(file)):
        abort(404)

    try:
        if os.path.getsize(file.file_path) > 15 * 1024 * 1024:
            abort(413)
        _, _, max_attachment_bytes = _workflow_email_attachment_limits()
        with open(file.file_path, "rb") as email_file:
            embedded = get_eml_attachment(
                email_file.read(),
                attachment_index,
                max_attachment_bytes=max_attachment_bytes,
            )
    except CorrespondenceIntakeError as exc:
        abort(exc.status_code)
    except OSError:
        abort(404)

    mimetype = embedded.mimetype or mimetypes.guess_type(embedded.filename)[0]
    mimetype = mimetype or "application/octet-stream"

    if not force_download and is_office_previewable(embedded.filename, mimetype):
        try:
            pdf_bytes = convert_office_bytes_to_pdf(
                embedded.payload,
                original_name=embedded.filename,
            )
        except (OfficePreviewError, OSError) as exc:
            current_app.logger.warning(
                "Office preview failed for embedded workflow attachment %s/%s: %s",
                file.id,
                attachment_index,
                exc,
            )
            return render_template(
                "workflow/attachment_preview.html",
                file=file,
                mime=mimetype,
                request_obj=req,
                preview_name=embedded.filename,
                preview_mime=mimetype,
                preview_error="تعذر إنشاء معاينة PDF لهذا الملف. يمكنك تنزيل الملف الأصلي.",
                download_url=url_for(
                    "workflow.download_workflow_eml_attachment",
                    file_id=file.id,
                    attachment_index=attachment_index,
                ),
                back_url=url_for("workflow.request_attachments", request_id=req.id),
            )
        else:
            pdf_name = office_pdf_filename(embedded.filename)
            response = send_file(
                BytesIO(pdf_bytes),
                mimetype="application/pdf",
                as_attachment=False,
                download_name=pdf_name,
                conditional=False,
            )
            response.headers["Content-Disposition"] = (
                f"inline; filename*=UTF-8''{quote(pdf_name)}"
            )
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response

    as_attachment = force_download or not is_safe_inline_mimetype(mimetype)
    response = send_file(
        BytesIO(embedded.payload),
        mimetype=mimetype,
        as_attachment=as_attachment,
        download_name=embedded.filename,
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@workflow_bp.route(
    "/attachment/<int:file_id>/eml-attachment/<int:attachment_index>/preview"
)
@login_required
def preview_workflow_eml_attachment(file_id, attachment_index):
    return _workflow_eml_attachment_response(
        file_id,
        attachment_index,
        force_download=False,
    )


@workflow_bp.route(
    "/attachment/<int:file_id>/eml-attachment/<int:attachment_index>/download"
)
@login_required
def download_workflow_eml_attachment(file_id, attachment_index):
    return _workflow_eml_attachment_response(
        file_id,
        attachment_index,
        force_download=True,
    )


@workflow_bp.route("/attachment/<int:file_id>/preview")
@login_required
def preview_workflow_attachment(file_id):
    """Preview workflow attachment.

    - For previewable types (PDF/images/text): streams inline.
    - Word and Excel files are converted to an inline PDF preview.
    - Other non-previewable types show a safe HTML page with a download button.

    This prevents the UX confusion where "Preview" triggers a download for unsupported types.
    """
    file, req = _workflow_attachment_context(file_id)
    file = _refresh_attendance_delay_justification(file, req)

    mime = _guess_mime_for_file(file)

    # EML messages are rendered as cleaned HTML inside a sandboxed iframe.
    # External images stay blocked unless the viewer explicitly requests them.
    if _is_eml_attachment(file, mime):
        max_preview_bytes = 15 * 1024 * 1024
        show_external_images = request.args.get("external_images") == "1"
        try:
            if os.path.getsize(file.file_path) > max_preview_bytes:
                return render_template(
                    "workflow/attachment_preview.html",
                    file=file,
                    mime=mime,
                    request_obj=req,
                    preview_error="ملف البريد أكبر من الحد المسموح للمعاينة. يمكنك تنزيله وفتحه ببرنامج البريد.",
                    download_url=url_for("workflow.download_workflow_attachment", file_id=file.id),
                    back_url=url_for("workflow.request_attachments", request_id=req.id),
                )

            with open(file.file_path, "rb") as email_file:
                preview = preview_eml(
                    email_file.read(),
                    allow_external_images=show_external_images,
                )
        except (OSError, CorrespondenceIntakeError):
            return render_template(
                "workflow/attachment_preview.html",
                file=file,
                mime=mime,
                request_obj=req,
                preview_error="تعذرت قراءة ملف البريد الإلكتروني للمعاينة. يمكنك تنزيل الملف الأصلي.",
                download_url=url_for("workflow.download_workflow_attachment", file_id=file.id),
                back_url=url_for("workflow.request_attachments", request_id=req.id),
            )

        eml_attachments = [
            {
                "filename": item.filename,
                "mimetype": item.mimetype,
                "size_bytes": item.size_bytes,
                "preview_url": url_for(
                    "workflow.preview_workflow_eml_attachment",
                    file_id=file.id,
                    attachment_index=index,
                ),
                "download_url": url_for(
                    "workflow.download_workflow_eml_attachment",
                    file_id=file.id,
                    attachment_index=index,
                ),
            }
            for index, item in enumerate(preview.attachments, start=1)
        ]
        return render_template(
            "workflow/eml_preview.html",
            file=file,
            preview=preview,
            eml_attachments=eml_attachments,
            request_obj=req,
            download_url=url_for("workflow.download_workflow_attachment", file_id=file.id),
            back_url=url_for("workflow.request_attachments", request_id=req.id),
        )

    # Word/Excel files are not consistently renderable by browsers.  Convert
    # them server-side and keep the generated PDF inline so the user can
    # inspect it before choosing to download the original Office file.
    preview_error = None
    if is_office_previewable(file.original_name, mime):
        try:
            pdf_bytes = convert_office_to_pdf(
                file.file_path,
                original_name=file.original_name,
            )
        except (OfficePreviewError, OSError) as exc:
            preview_error = "تعذر إنشاء معاينة PDF لهذا الملف. يمكنك تنزيل الملف الأصلي."
            current_app.logger.warning(
                "Office preview failed for workflow attachment %s: %s",
                file.id,
                exc,
            )
        else:
            pdf_name = office_pdf_filename(file.original_name)
            response = send_file(
                BytesIO(pdf_bytes),
                mimetype="application/pdf",
                as_attachment=False,
                download_name=pdf_name,
                conditional=False,
            )
            response.headers["Content-Disposition"] = (
                f"inline; filename*=UTF-8''{quote(pdf_name)}"
            )
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response

    # Stream inline for types browsers usually can render
    if _is_inline_previewable(mime):
        resp = send_file(
            file.file_path,
            mimetype=mime,
            as_attachment=False,
            conditional=True,
        )
        # Force inline disposition with UTF-8 filename (best-effort)
        fname = file.original_name or f"file_{file.id}"
        resp.headers["Content-Disposition"] = f"inline; filename*=UTF-8''{quote(fname)}"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    # Otherwise show a preview page (no auto-download)
    return render_template(
        "workflow/attachment_preview.html",
        file=file,
        mime=mime,
        request_obj=req,
        download_url=url_for("workflow.download_workflow_attachment", file_id=file.id),
        back_url=url_for("workflow.request_attachments", request_id=req.id),
        preview_error=preview_error,
    )





# =========================
# Notifications
# =========================
_NOTIFICATION_REQUEST_NUMBER_RE = re.compile(r"#\s*(\d+)")
_NOTIFICATION_TICKET_NUMBER_RE = re.compile(r"تذكرة(?:\s+دعم)?[^#]{0,80}#\s*(\d+)", re.IGNORECASE)
ADMIN_BROADCAST_NOTIFICATION_TARGET_TYPES = (
    "ADMIN_BROADCAST",
    "ADMIN_BROADCAST_CORR_INBOUND",
    "ADMIN_BROADCAST_CORR_OUTBOUND",
)


def _notification_source(value: str | None, default: str = "workflow") -> str:
    """Normalize the notification stream scope used by the UI."""
    source = (value or default or "workflow").strip().lower()
    return source if source in {"workflow", "portal", "all"} else default


def _admin_broadcast_notification_filter():
    """Return portal updates that must also be visible in the Masar shell."""
    return and_(
        Notification.source == "portal",
        Notification.target_type.in_(ADMIN_BROADCAST_NOTIFICATION_TARGET_TYPES),
    )


def _notification_source_filter(source: str):
    """Return the SQL filter for one notification source.

    Existing rows created before ``Notification.source`` was introduced have
    a NULL source.  They are legacy Masar notifications and therefore belong
    to the workflow inbox. Administrator system-update broadcasts are created
    by the portal, but must be visible from either shell because their target
    is the shared internal inbox.
    """
    source = _notification_source(source)
    if source == "portal":
        return Notification.source == "portal"
    if source == "all":
        return None
    return or_(
        Notification.source.is_(None),
        Notification.source == "workflow",
        _admin_broadcast_notification_filter(),
    )


def _notification_target_url(notification: Notification) -> str | None:
    """Resolve a safe destination for new and legacy notification rows."""
    direct_url = safe_local_notification_url(getattr(notification, "link_url", None))
    if direct_url:
        return direct_url

    message = str(getattr(notification, "message", "") or "")
    ticket_match = _NOTIFICATION_TICKET_NUMBER_RE.search(message)
    if ticket_match:
        return notification_target_path("TROUBLE_TICKET", ticket_match.group(1))

    # A bare #number in a portal message can refer to many unrelated tables.
    # Only apply the legacy workflow fallback to workflow-origin notifications.
    source = (getattr(notification, "source", None) or "workflow").strip().lower()
    if source != "workflow":
        return None
    request_match = _NOTIFICATION_REQUEST_NUMBER_RE.search(message)
    if not request_match:
        return None
    request_id = int(request_match.group(1))
    workflow_request = db.session.get(WorkflowRequest, request_id)
    if not workflow_request or not _user_can_view_request(current_user, workflow_request):
        return None
    return notification_target_path("WorkflowRequest", request_id)


def _notification_open_url(notification: Notification) -> str | None:
    # Always pass through the open endpoint: legacy rows can have no safe
    # destination, but opening them must still clear their unread state.
    endpoint = (
        "portal.portal_open_notification"
        if (getattr(notification, "source", None) or "workflow").strip().lower() == "portal"
        else "workflow.open_notification"
    )
    return url_for(endpoint, notif_id=notification.id)


@workflow_bp.route("/notifications")
@login_required
def notifications():
    page = request.args.get("page", 1, type=int)
    per_page = 20

    scope = (request.args.get("scope") or "inbox").strip().lower()
    if scope not in {"inbox", "sent"}:
        scope = "inbox"

    notif_type = request.args.get("type")
    read_state = request.args.get("read")
    role = request.args.get("role")

    date_from = request.args.get("from")   # YYYY-MM-DD
    date_to = request.args.get("to")       # YYYY-MM-DD

    query = (
        Notification.query
        .filter(Notification.user_id == current_user.id)
        .filter(Notification.is_mirror.is_(scope == "sent"))
        .filter(Notification.is_visible.is_(True))
    )
    # The Masar inbox must never list administrative-portal notifications.
    # Keep NULL as workflow for rows created before source separation existed.
    query = query.filter(_notification_source_filter("workflow"))

    if notif_type:
        query = query.filter(Notification.type == notif_type)

    if read_state == "unread":
        query = query.filter(Notification.is_read.is_(False))
    elif read_state == "read":
        query = query.filter(Notification.is_read.is_(True))

    if role:
        query = query.filter(Notification.role == role)

    if date_from:
        start = local_day_start_utc(datetime.strptime(date_from, "%Y-%m-%d").date())
        query = query.filter(Notification.created_at >= start)

    if date_to:
        end = local_day_start_utc(
            datetime.strptime(date_to, "%Y-%m-%d").date() + timedelta(days=1)
        )
        query = query.filter(Notification.created_at < end)

    pagination = query.order_by(Notification.created_at.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    # Counts shown in header
    unread_count = (
        Notification.query
        .filter_by(user_id=current_user.id, is_mirror=False, is_read=False, is_visible=True)
        .filter(_notification_source_filter("workflow"))
        .count()
    )
    pending_sent_count = (
        Notification.query
        .filter_by(user_id=current_user.id, is_mirror=True, is_read=False, is_visible=True)
        .filter(_notification_source_filter("workflow"))
        .count()
    )
    notification_links = {
        notification.id: _notification_open_url(notification)
        for notification in pagination.items
    }

    return render_template(
        "workflow/notifications.html",
        notifications=pagination.items,
        pagination=pagination,
        unread_count=unread_count,
        pending_sent_count=pending_sent_count,
        notification_links=notification_links,
        scope=scope,
        filters={
            "type": notif_type,
            "read": read_state,
            "role": role,
            "from": date_from,
            "to": date_to,
            "scope": scope,
        }
    )


@workflow_bp.route("/notifications/unread-count")
@login_required
def unread_notifications_count():
    count = (Notification.query.filter_by(
        user_id=current_user.id,
        is_mirror=False,
        is_read=False,
        is_visible=True,
    ).filter(_notification_source_filter("workflow")).count())
    return jsonify({"count": count})


def _sync_mirror_for_event(event_key: str):
    """Auto-mark sender mirror notification as read when all recipients have read."""
    if not event_key:
        return

    pending = (
        db.session.query(func.count(Notification.id))
        .filter(
            Notification.event_key == event_key,
            Notification.is_mirror.is_(False),
            Notification.is_read.is_(False),
            Notification.is_visible.is_(True),
            _notification_source_filter("workflow")
        )
        .scalar()
    ) or 0

    if int(pending) == 0:
        db.session.execute(
            update(Notification)
            .where(
                Notification.event_key == event_key,
                Notification.is_mirror.is_(True),
                Notification.is_read.is_(False),
                Notification.is_visible.is_(True),
                _notification_source_filter("workflow")
            )
            .values(is_read=True)
        )


@workflow_bp.route("/notifications/mark-all-read", methods=["POST"])
@login_required
def mark_all_notifications_read():
    start = time.perf_counter()
    try:
        # Collect event_keys to sync mirrors after bulk update
        event_keys = [
            ek for (ek,) in (
                db.session.query(Notification.event_key)
                .filter(
                    Notification.user_id == current_user.id,
                    Notification.is_mirror.is_(False),
                    Notification.is_read.is_(False),
                    Notification.is_visible.is_(True),
                    _notification_source_filter("workflow"),
                    Notification.event_key.isnot(None)
                )
                .distinct()
                .all()
            )
            if ek
        ]

        result = (
            db.session.execute(
                update(Notification)
                .where(
                    Notification.user_id == current_user.id,
                    Notification.is_mirror.is_(False),
                    Notification.is_read.is_(False),
                    Notification.is_visible.is_(True),
                    _notification_source_filter("workflow"),
                )
                .values(is_read=True)
            )
        )

        for ek in event_keys:
            _sync_mirror_for_event(ek)

        db.session.commit()

        elapsed = time.perf_counter() - start
        logger.info(
            "Marked %s notifications as read for user_id=%s in %.2fs",
            getattr(result, "rowcount", None),
            current_user.id,
            elapsed
        )
        flash("تم تعليم جميع الإشعارات كمقروءة", "success")
    except Exception:
        db.session.rollback()
        logger.exception("Failed to mark notifications as read for user_id=%s", current_user.id)
        flash("حدث خطأ أثناء تحديث الإشعارات", "danger")

    return redirect(url_for("workflow.notifications"))


def _mark_notification_read_on_open(notification: Notification) -> None:
    """Best-effort read receipt for notification navigation links.

    Opening a notification must not fail just because another request or a
    background worker temporarily owns SQLite's write lock. The destination
    is still safe to open when the read receipt has to be retried later.
    """
    if getattr(notification, "is_mirror", False) or getattr(notification, "is_read", False):
        return

    try:
        notification.is_read = True
        if getattr(notification, "event_key", None):
            _sync_mirror_for_event(notification.event_key)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception(
            "Unable to mark workflow notification %s as read while opening; continuing to target",
            getattr(notification, "id", None),
        )


@workflow_bp.route("/notifications/<int:notif_id>/read", methods=["POST"])
@login_required
def mark_notification_read(notif_id):
    n = (Notification.query
         .filter(Notification.id == notif_id)
         .filter(Notification.user_id == current_user.id)
         .filter(Notification.is_visible.is_(True))
         .filter(_notification_source_filter("workflow"))
         .first_or_404())

    # Mirror (sent-tracking) notifications are read-only (auto-updated)
    if getattr(n, "is_mirror", False):
        return "", 204

    if not n.is_read:
        n.is_read = True
        if getattr(n, "event_key", None):
            _sync_mirror_for_event(n.event_key)
        db.session.commit()

    return "", 204


@workflow_bp.route("/notifications/<int:notif_id>/open")
@login_required
def open_notification(notif_id):
    notification = (
        Notification.query
        .filter(Notification.id == notif_id)
        .filter(Notification.user_id == current_user.id)
        .filter(Notification.is_visible.is_(True))
        .first_or_404()
    )

    source = (getattr(notification, "source", None) or "workflow").strip().lower()

    # Resolve the destination before the best-effort write. If SQLite is
    # locked, rollback expires ORM attributes; keeping the URL in a local
    # value lets navigation continue without another database read.
    try:
        target_url = _notification_target_url(notification)
    except Exception:
        db.session.rollback()
        logger.exception(
            "Unable to resolve target for workflow notification %s; returning to inbox",
            notif_id,
        )
        target_url = None

    _mark_notification_read_on_open(notification)

    if not target_url:
        fallback_endpoint = (
            "portal.portal_notifications"
            if source == "portal"
            else "workflow.notifications"
        )
        return redirect(url_for(fallback_endpoint))
    return redirect(target_url)


def _notification_state_for_user(user_id: int, source: str = "all") -> dict:
    """Return unread counts and the latest id for a notification scope."""
    source = _notification_source(source, default="all")
    scoped_filter = _notification_source_filter(source)
    unread_by_source: dict[str, int] = {}
    for row_source, count in (
        db.session.query(
            Notification.source,
            func.count(Notification.id),
        )
        .filter(
            Notification.user_id == int(user_id),
            Notification.is_mirror.is_(False),
            Notification.is_read.is_(False),
            Notification.is_visible.is_(True),
        )
        .group_by(Notification.source)
        .all()
    ):
        key = (row_source or "workflow").strip().lower()
        unread_by_source[key] = unread_by_source.get(key, 0) + int(count or 0)

    workflow_native_unread = unread_by_source.get("workflow", 0)
    portal_unread = unread_by_source.get("portal", 0)
    broadcast_unread = (
        db.session.query(func.count(Notification.id))
        .filter(
            Notification.user_id == int(user_id),
            Notification.is_mirror.is_(False),
            Notification.is_read.is_(False),
            Notification.is_visible.is_(True),
            _admin_broadcast_notification_filter(),
        )
        .scalar()
    ) or 0
    # A broadcast remains a portal notification too, while being deliberately
    # surfaced in the shared Masar inbox and its bell badge.
    workflow_unread = workflow_native_unread + int(broadcast_unread)
    all_unread = sum(unread_by_source.values())
    latest_query = (
        db.session.query(func.max(Notification.id))
        .filter(
            Notification.user_id == int(user_id),
            Notification.is_mirror.is_(False),
            Notification.is_visible.is_(True),
        )
    )
    if scoped_filter is not None:
        latest_query = latest_query.filter(scoped_filter)
    latest_id = latest_query.scalar()
    scoped_unread = (
        all_unread
        if source == "all"
        else (portal_unread if source == "portal" else workflow_unread)
    )

    return {
        "unread": scoped_unread,
        "workflow_unread": workflow_unread,
        "portal_unread": portal_unread,
        "latest_id": int(latest_id) if latest_id is not None else None,
        "source": source,
    }


def _notification_payload(notification: Notification, state: dict) -> dict:
    open_url = _notification_open_url(notification)
    return {
        **state,
        "has_new": True,
        "notification_id": int(notification.id),
        "message": notification.message or "وصل تنبيه جديد",
        "type": notification.type or "INFO",
        "source": (notification.source or "workflow").strip().lower(),
        "link_url": open_url,
        "target_type": notification.target_type,
        "target_id": notification.target_id,
        # Notifications predate an action column.  Keep the transport payload
        # backwards compatible instead of failing the live stream for every
        # newly emitted notification.
        "action": getattr(notification, "action", None),
    }


@workflow_bp.route("/notifications/poll")
@login_required
def poll_notifications():
    """JSON fallback for browsers or proxies that cannot use EventSource."""
    after_id = request.args.get("after_id", type=int)
    source = _notification_source(request.args.get("source"), default="workflow")
    state = _notification_state_for_user(current_user.id, source=source)
    notifications = []

    if after_id is not None and int(state.get("latest_id") or 0) > max(after_id, 0):
        source_filter = _notification_source_filter(source)
        rows_query = (
            Notification.query
            .filter(
                Notification.user_id == current_user.id,
                Notification.is_mirror.is_(False),
                Notification.is_visible.is_(True),
                Notification.id > max(after_id, 0),
            )
        )
        if source_filter is not None:
            rows_query = rows_query.filter(source_filter)
        rows = rows_query.order_by(Notification.id.asc()).limit(50).all()
        notifications = [_notification_payload(row, state) for row in rows]

    return jsonify({**state, "notifications": notifications})



@workflow_bp.route("/notifications/stream")
@login_required
def event_stream():
    source = _notification_source(request.args.get("source"), default="workflow")

    @stream_with_context
    def gen():
        # Each shell watches only its own notification source.  This prevents
        # portal activity from appearing in Masar and vice versa.
        initialized = False
        last_seen_id = 0
        last_count_signature = None
        while True:
            try:
                base_payload = _notification_state_for_user(current_user.id, source=source)
                latest_id = base_payload["latest_id"]
                count_signature = (
                    base_payload["unread"],
                    base_payload["workflow_unread"],
                    base_payload["portal_unread"],
                )

                if not initialized:
                    # Establish a baseline without replaying old notifications.
                    last_seen_id = int(latest_id or 0)
                    initialized = True
                    yield f"data: {json.dumps({**base_payload, 'has_new': False}, ensure_ascii=False)}\n\n"
                else:
                    new_notifications = []
                    if latest_id is not None and latest_id > int(last_seen_id or 0):
                        source_filter = _notification_source_filter(source)
                        notifications_query = (
                            Notification.query
                            .filter(
                                Notification.user_id == current_user.id,
                                Notification.is_mirror.is_(False),
                                Notification.is_visible.is_(True),
                                Notification.id > int(last_seen_id or 0),
                            )
                        )
                        if source_filter is not None:
                            notifications_query = notifications_query.filter(source_filter)
                        new_notifications = notifications_query.order_by(Notification.id.asc()).limit(50).all()

                    if new_notifications:
                        for notification in new_notifications:
                            payload = _notification_payload(notification, base_payload)
                            yield f"id: {notification.id}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                            last_seen_id = int(notification.id)
                    elif count_signature != last_count_signature:
                        yield f"data: {json.dumps({**base_payload, 'has_new': False}, ensure_ascii=False)}\n\n"
                    else:
                        # Named heartbeat events keep proxies from closing the
                        # stream without triggering the browser's onmessage.
                        yield "event: ping\ndata: {}\n\n"

                last_count_signature = count_signature

            except Exception:
                yield "event: ping\ndata: {}\n\n"
            finally:
                db.session.remove()

            time.sleep(6)

    headers = {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    return Response(gen(), headers=headers)


@workflow_bp.route("/notifications/dashboard")
@login_required
@perm_required("WORKFLOW_NOTIFICATIONS_DASHBOARD_READ")
def notifications_dashboard():
    total = Notification.query.filter(
        Notification.is_visible.is_(True),
        _notification_source_filter("workflow"),
    ).count()
    unread = Notification.query.filter_by(is_read=False, is_visible=True).filter(
        _notification_source_filter("workflow")
    ).count()

    top_users = (
        db.session.query(
            User.email,
            func.count(Notification.id).label("count")
        )
        .join(Notification, Notification.user_id == User.id)
        .filter(
            Notification.is_visible.is_(True),
            _notification_source_filter("workflow"),
        )
        .group_by(User.email)
        .order_by(func.count(Notification.id).desc())
        .limit(5)
        .all()
    )

    by_type = (
        db.session.query(
            Notification.type,
            func.count(Notification.id)
        )
        .filter(
            Notification.is_visible.is_(True),
            _notification_source_filter("workflow"),
        )
        .group_by(Notification.type)
        .all()
    )

    return render_template(
        "notifications/dashboard.html",
        total=total,
        unread=unread,
        top_users=top_users,
        by_type=by_type
    )


# =========================
# Helpers: Who can view/act
# =========================
def _user_can_act_on_step(user, step: WorkflowInstanceStep) -> bool:
    """Return True if the user can respond on this step."""

    # PARALLEL_SYNC: allow response only for assignees who still have a PENDING task
    try:
        if (getattr(step, "mode", "") or "").strip().upper() == "PARALLEL_SYNC":
            return (
                WorkflowStepTask.query
                .filter_by(
                    instance_id=step.instance_id,
                    step_order=step.step_order,
                    assignee_user_id=user.id,
                    status="PENDING",
                )
                .first()
                is not None
            )
    except Exception:
        pass

    if _is_admin(user):
        return True

    # Delegation: treat delegated-from users as actors too
    actor_users = [user]
    try:
        base = get_effective_user(user)
        actor_users = [base] + get_delegated_from_users(base)
    except Exception:
        pass

    kind = (step.approver_kind or "").strip().upper()

    def _is_org_manager(unit_type: str, unit_id_val, actor: User) -> bool:
        """Check OrgUnitManager (manager/deputy) for a given unit type/id."""
        try:
            uid = int(unit_id_val) if unit_id_val is not None else None
        except Exception:
            uid = None
        if not uid:
            return False
        try:
            row = OrgUnitManager.query.filter_by(
                unit_type=(unit_type or "").strip().upper(),
                unit_id=uid,
            ).first()
        except Exception:
            row = None
        if not row:
            return False
        try:
            if getattr(row, "manager_user_id", None) and int(row.manager_user_id) == int(actor.id):
                return True
            if getattr(row, "deputy_user_id", None) and int(row.deputy_user_id) == int(actor.id):
                return True
        except Exception:
            return False
        return False

    for u in actor_users:
        if kind == "USER" and step.approver_user_id:
            if step.approver_user_id == u.id:
                return True

        elif kind == "ROLE" and step.approver_role:
            if roles_equivalent(u.role, step.approver_role):
                return True

        elif kind == "DEPARTMENT" and step.approver_department_id:
            # Prefer OrgUnitManager (DEPARTMENT) if configured
            if _is_org_manager("DEPARTMENT", step.approver_department_id, u):
                return True
            # Fallback: legacy role-based
            if (u.department_id == step.approver_department_id) and ((u.role or "").strip().lower() == "dept_head"):
                return True

        elif kind == "DIRECTORATE" and getattr(step, "approver_directorate_id", None):
            # Prefer OrgUnitManager (DIRECTORATE) if configured
            if _is_org_manager("DIRECTORATE", getattr(step, "approver_directorate_id", None), u):
                return True
            dir_id = _get_effective_directorate_id(u)
            if not dir_id:
                continue
            if (
                int(dir_id) == int(step.approver_directorate_id)
                and (u.role or "").strip().lower() in ("directorate_head", "directorate_deputy")
            ):
                return True

        elif kind == "UNIT" and getattr(step, "approver_unit_id", None):
            if _is_org_manager("UNIT", getattr(step, "approver_unit_id", None), u):
                return True

        elif kind == "SECTION" and getattr(step, "approver_section_id", None):
            if _is_org_manager("SECTION", getattr(step, "approver_section_id", None), u):
                return True

        elif kind == "DIVISION" and getattr(step, "approver_division_id", None):
            if _is_org_manager("DIVISION", getattr(step, "approver_division_id", None), u):
                return True

        elif kind == "ORG_NODE" and getattr(step, "approver_org_node_id", None):
            mgr = OrgNodeManager.query.filter_by(node_id=int(step.approver_org_node_id)).first()
            if mgr and u.id in (mgr.manager_user_id, mgr.deputy_user_id):
                return True

        elif kind == "COMMITTEE" and getattr(step, "approver_committee_id", None):
            cmode = (getattr(step, "committee_delivery_mode", None) or "Committee_ALL")
            cmode_up = cmode.strip().upper()

            q = CommitteeAssignee.query.filter_by(
                committee_id=int(step.approver_committee_id),
                is_active=True,
            )

            role_vars = _role_variants(getattr(u, "role", "") or "")
            role_clause = (
                db.or_(*[CommitteeAssignee.role.ilike(v) for v in role_vars])
                if role_vars else CommitteeAssignee.role.ilike(getattr(u, "role", "") or "")
            )

            q = q.filter(
                db.or_(
                    db.and_(CommitteeAssignee.kind == "USER", CommitteeAssignee.user_id == u.id),
                    db.and_(CommitteeAssignee.kind == "ROLE", role_clause),
                )
            )

            # Delivery mode filter
            if "CHAIR" in cmode_up:
                q = q.filter(CommitteeAssignee.member_role.ilike("CHAIR"))
            elif "SECRETARY" in cmode_up:
                q = q.filter(CommitteeAssignee.member_role.ilike("SECRETARY"))
            elif "MEMBERS" in cmode_up:
                q = q.filter(db.or_(
                    CommitteeAssignee.member_role.is_(None),
                    ~CommitteeAssignee.member_role.ilike("CHAIR"),
                ))

            if q.first() is not None:
                return True

    return False
def _user_can_view_request(user, req: WorkflowRequest) -> bool:
    if not user or not getattr(user, "id", None) or not req:
        return False
    # Confidential correspondence is a mandatory outer gate.  Passing it does
    # not grant workflow visibility by itself; the normal owner/participant
    # rules below must still pass as well.
    if not can_user_pass_confidential_workflow_gate(user, req):
        return False

    # Owner can always view
    if req.requester_id == user.id:
        return True

    # SUPER_ADMIN can view everything
    if user.has_role("SUPER_ADMIN"):
        return True

    try:
        user_id = int(user.id)
    except (TypeError, ValueError, AttributeError):
        return False

    # Standalone attendance-delay notices do not create a WorkflowInstance,
    # but they are still protected workflow requests.  Resolve their frozen
    # participants before the generic instance-only branch so the configured
    # Secretary-General, assigned responders, employee, and initiator can all
    # open the linked conversation.
    try:
        if user_id in attendance_delay_participant_user_ids(req):
            return True
    except Exception:
        pass

    # Administrative Affairs receives the final outcome for review and needs
    # read access to the linked delay record even when it was not assigned an
    # earlier workflow step.
    try:
        if is_attendance_delay_workflow(req) and user_id in {
            int(value)
            for value in (
                *attendance_delay_admin_finance_user_ids(),
                *administrative_affairs_manager_user_ids(),
            )
            if value
        }:
            return True
    except Exception:
        pass

    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    if not inst:
        return False

    steps = WorkflowInstanceStep.query.filter_by(instance_id=inst.id).all()

    # Anyone who can act on (any) step can view
    if any(_user_can_act_on_step(user, s) for s in steps):
        return True

    # ✅ Followers: anyone who has already decided at least one step can keep viewing
    try:
        if any(getattr(s, 'decided_by_id', None) == user.id for s in steps):
            return True
    except Exception:
        pass

    # A lower-level approver bypassed by a valid higher-level action remains a
    # read-only follower for the lifetime of the request.
    try:
        if (
            AuditLog.query
            .filter_by(
                request_id=req.id,
                target_type="USER",
                target_id=user.id,
            )
            .filter(AuditLog.action.in_(
                (
                    HIERARCHY_BYPASS_FOLLOWER_ACTION,
                    ASSISTANT_SECRETARY_REDIRECT_FOLLOWER_ACTION,
                    WORKFLOW_CYCLE_FOLLOWER_ACTION,
                    WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION,
                )
            ))
            .first()
            is not None
        ):
            return True
    except Exception:
        pass

    # ✅ PARALLEL_SYNC followers: anyone who has a StepTask (responded/bypassed/pending) can keep viewing
    try:
        if (
            WorkflowStepTask.query
            .filter(
                WorkflowStepTask.instance_id == inst.id,
                WorkflowStepTask.assignee_user_id == user.id,
                # Mention-only tasks should not preserve access after the
                # corresponding mention has been removed.
                or_(WorkflowStepTask.note.is_(None), ~_mention_task_note_filter()),
            )
            .first()
            is not None
        ):
            return True
    except Exception:
        pass

    # Attendance-delay paths are a fixed administrative procedure.  Every
    # frozen participant may inspect the path even before a later sequential
    # stage becomes active; this is what makes the request-scoped reopen grant
    # reachable by all parties in the path.  The employee remains a viewer,
    # but the reopen helper applies the separate employee exception.
    try:
        if int(user.id) in attendance_delay_participant_user_ids(req):
            return True
    except Exception:
        pass

    # Mention-added participants have access only while their most recent
    # mention grant is active. A later removal event revokes this source of
    # access while retaining the audit history.
    try:
        if int(user.id) in _mentioned_user_ids_for_request(req.id):
            return True
    except Exception:
        pass

    return False


def _workflow_actor_users() -> list[User]:
    """Return the single identity selected for the current work session.

    A delegate used to see the union of their own inbox and every delegator's
    inbox.  That made the selected identity ambiguous and allowed an action
    from the delegate's personal work to be recorded as the principal.  Once
    a delegation/acting context is selected, workflow navigation is scoped to
    that principal only.  ``current_user`` remains the real signed-in account
    for authorization auditing and for the confidentiality outer gate below.
    """
    try:
        selected = get_effective_user()
        if selected and getattr(selected, "id", None):
            return [selected]
    except Exception:
        pass
    return [current_user] if getattr(current_user, "id", None) else []


def _workflow_actor() -> User:
    """Convenience counterpart of :func:`_workflow_actor_users`."""
    actors = _workflow_actor_users()
    return actors[0] if actors else current_user


def _actor_context_can_view_request(req: WorkflowRequest, users) -> bool:
    """Delegation must not silently transfer access to a secret request."""
    if is_confidential_workflow(req):
        return _user_can_view_request(current_user, req)
    return any(_user_can_view_request(user, req) for user in (users or []) if user)


def _workflow_authorization_module(req: WorkflowRequest | None = None) -> str:
    """Return the stable subsystem code used by scoped acting grants."""
    if req is not None and getattr(req, "source_corr_kind", None):
        return "CORR"
    return "WORKFLOW"


def _actor_context_can_view_request_from_snapshot(
    req: WorkflowRequest,
    users,
    access_snapshot,
    super_admin_user_ids: set[int],
) -> bool:
    """Apply the same visibility rules using a set-based access snapshot."""
    visible_users = list(users or [])
    if is_confidential_workflow(req):
        if not can_user_pass_confidential_workflow_gate(current_user, req):
            return False
        visible_users = [current_user]
    return any(
        access_snapshot.can_view(
            user,
            req,
            is_super_admin=int(user.id) in super_admin_user_ids,
        )
        for user in visible_users
        if getattr(user, "id", None)
    )


def _get_request_followers_user_ids(req_id: int) -> set[int]:
    """Users who decided at least one step (followers)."""
    ids: set[int] = set()
    inst = WorkflowInstance.query.filter_by(request_id=req_id).first()
    if not inst:
        return ids

    # From sequential steps
    rows = (
        db.session.query(WorkflowInstanceStep.decided_by_id)
        .filter(WorkflowInstanceStep.instance_id == inst.id)
        .filter(WorkflowInstanceStep.decided_by_id.isnot(None))
        .all()
    )
    for (uid,) in rows:
        try:
            if uid:
                ids.add(int(uid))
        except Exception:
            pass

    # ✅ Include PARALLEL_SYNC responders/bypassed users as followers
    try:
        rows2 = (
            db.session.query(WorkflowStepTask.assignee_user_id)
            .filter(WorkflowStepTask.instance_id == inst.id)
            .filter(WorkflowStepTask.status.in_(["RESPONDED", "BYPASSED"]))
            # Mention tasks are included separately only while their grant is
            # active, so a removed mention stops receiving follow-up alerts.
            .filter(or_(WorkflowStepTask.note.is_(None), ~_mention_task_note_filter()))
            .all()
        )
        for (uid2,) in rows2:
            try:
                if uid2:
                    ids.add(int(uid2))
            except Exception:
                pass
    except Exception:
        pass

    try:
        retained_followers = (
            db.session.query(AuditLog.target_id)
            .filter(
                AuditLog.request_id == req_id,
                AuditLog.action.in_(
                    (
                        HIERARCHY_BYPASS_FOLLOWER_ACTION,
                        ASSISTANT_SECRETARY_REDIRECT_FOLLOWER_ACTION,
                        WORKFLOW_CYCLE_FOLLOWER_ACTION,
                    )
                ),
                AuditLog.target_type == "USER",
                AuditLog.target_id.isnot(None),
            )
            .all()
        )
        ids.update(int(user_id) for (user_id,) in retained_followers if user_id)
    except Exception:
        pass

    # ✅ Include users brought into the workflow through comment mentions.
    try:
        ids.update(_mentioned_user_ids_for_request(req_id))
    except Exception:
        pass

    return ids

    rows = (
        db.session.query(WorkflowInstanceStep.decided_by_id)
        .filter(WorkflowInstanceStep.instance_id == inst.id)
        .filter(WorkflowInstanceStep.decided_by_id.isnot(None))
        .all()
    )
    for (uid,) in rows:
        try:
            if uid:
                ids.add(int(uid))
        except Exception:
            pass
    return ids



# =========================
# View request
# =========================
@workflow_bp.route("/new/analyze-attachment", methods=["POST"])
@login_required
def analyze_new_request_attachment():
    """Extract local, reviewable workflow fields from one selected file."""
    upload = request.files.get("file")
    try:
        max_bytes = int(
            current_app.config.get("CORR_INTAKE_MAX_BYTES", 25 * 1024 * 1024)
        )
        max_text_chars = int(
            current_app.config.get("CORR_INTAKE_MAX_TEXT_CHARS", 20_000)
        )
        max_pdf_pages = int(
            current_app.config.get("CORR_INTAKE_MAX_PDF_PAGES", 40)
        )
        ocr_enabled_value = current_app.config.get("CORR_INTAKE_OCR_ENABLED", True)
        ocr_config = OcrConfig(
            enabled=str(ocr_enabled_value).strip().lower() in {"1", "true", "yes", "on"},
            command=str(current_app.config.get("CORR_INTAKE_TESSERACT_CMD", "tesseract")),
            languages=str(current_app.config.get("CORR_INTAKE_OCR_LANGUAGES", "ara+eng")),
            max_pages=int(current_app.config.get("CORR_INTAKE_OCR_MAX_PAGES", 10)),
            dpi=int(current_app.config.get("CORR_INTAKE_OCR_DPI", 200)),
            timeout_seconds=float(
                current_app.config.get("CORR_INTAKE_OCR_TIMEOUT_SECONDS", 45)
            ),
            max_image_pixels=int(
                current_app.config.get("CORR_INTAKE_OCR_MAX_IMAGE_PIXELS", 40_000_000)
            ),
        )
        payload = read_limited_upload(upload, max_bytes)
        request_types = (
            RequestType.query
            .filter_by(is_active=True)
            .order_by(RequestType.name_ar.asc())
            .all()
        )
        templates = (
            WorkflowTemplate.query
            .filter_by(is_active=True)
            .order_by(WorkflowTemplate.name.asc())
            .all()
        )
        templates = filter_startable_templates(_workflow_actor(), templates)
        analysis = analyze_workflow_attachment(
            payload,
            getattr(upload, "filename", "") or "attachment",
            request_type_choices=[
                {
                    "value": str(row.id),
                    "label": row.label,
                    "match_text": " ".join(
                        value
                        for value in (row.label, row.name_en, row.code)
                        if value
                    ),
                }
                for row in request_types
            ],
            workflow_choices=[
                {"value": str(template.id), "label": template.name}
                for template in templates
            ],
            max_text_chars=max_text_chars,
            max_pdf_pages=max_pdf_pages,
            ocr_config=ocr_config,
        )

        return jsonify({"ok": True, "analysis": analysis})
    except CorrespondenceIntakeError as exc:
        return jsonify({
            "ok": False,
            "error": {"code": exc.code, "message": exc.message},
        }), exc.status_code
    except Exception:
        current_app.logger.exception("Failed to analyze a new workflow attachment")
        return jsonify({
            "ok": False,
            "error": {
                "code": "ANALYSIS_FAILED",
                "message": "تعذر تحليل المرفق حالياً. يمكنك متابعة إنشاء المسار يدوياً.",
            },
        }), 500


def _dynamic_secretary_general_requested() -> bool:
    return (request.form.get("dynamic_add_secretary_general") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _requested_dynamic_delivery_mode() -> str:
    """Read the route-delivery choice; authorization stays in the path builder."""
    return (
        request.form.get("dynamic_delivery_mode")
        or DYNAMIC_DELIVERY_MODE_HIERARCHICAL
    ).strip().upper()


def _requested_dynamic_sla_days(default=None) -> int | None:
    raw = request.form.get("dynamic_sla_days")
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if 1 <= value <= 365 else None


def _requested_dynamic_manager_user_ids() -> list[str] | None:
    """Keep an omitted field distinct from an explicit empty selection."""
    if "dynamic_manager_user_ids" not in request.form:
        return None
    return [
        value.strip()
        for value in (request.form.get("dynamic_manager_user_ids") or "").split(",")
        if value.strip()
    ]


@workflow_bp.route("/new/dynamic-path/preview", methods=["POST"])
@login_required
def preview_dynamic_request_path():
    working_user = _workflow_actor()
    selected_values = [
        value.strip()
        for value in (
            request.form.get("dynamic_target_refs")
            or request.form.get("dynamic_user_ids")
            or ""
        ).split(",")
        if value.strip()
    ]
    result = build_dynamic_target_path(
        working_user,
        selected_values,
        include_secretary_general=_dynamic_secretary_general_requested(),
        sla_days=_requested_dynamic_sla_days(default=get_sla_days()),
        selected_manager_user_ids=_requested_dynamic_manager_user_ids(),
        delivery_mode=_requested_dynamic_delivery_mode(),
    )
    return jsonify({
        "ok": not result["errors"],
        "origin": result.get("origin"),
        "steps": result["steps"],
        "segments": result["segments"],
        "warnings": result["warnings"],
        "errors": result["errors"],
        "delivery_mode": result.get("delivery_mode"),
    })


@workflow_bp.route("/new/dynamic-path/presets/save", methods=["POST"])
@login_required
def save_dynamic_path_preset():
    working_user = _workflow_actor()
    name = (request.form.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "errors": ["اكتب اسمًا للمسار قبل الحفظ."]}), 400
    if len(name) > 160:
        return jsonify({"ok": False, "errors": ["اسم المسار يجب ألا يتجاوز 160 حرفًا."]}), 400

    selected_values = [
        value.strip()
        for value in (request.form.get("dynamic_target_refs") or "").split(",")
        if value.strip()
    ]
    include_secretary_general = _dynamic_secretary_general_requested()
    result = build_dynamic_target_path(
        working_user,
        selected_values,
        include_secretary_general=include_secretary_general,
        selected_manager_user_ids=_requested_dynamic_manager_user_ids(),
        delivery_mode=_requested_dynamic_delivery_mode(),
    )
    if result["errors"]:
        return jsonify({"ok": False, "errors": result["errors"]}), 400

    normalized_refs = (
        [DYNAMIC_DIRECT_DELIVERY_REF]
        if result.get("delivery_mode") == DYNAMIC_DELIVERY_MODE_DIRECT
        else []
    ) + [
        f"MANAGER:{user_id}"
        for user_id in result.get("selected_manager_user_ids", [])
    ] + [
        segment.get("target_ref")
        or f"{segment['target_kind']}:{segment['target_id']}"
        for segment in result["segments"]
    ]
    if include_secretary_general:
        normalized_refs.append(FINAL_SECRETARY_GENERAL_REF)
    preset = (
        UserDynamicWorkflowPreset.query
        .filter(
            UserDynamicWorkflowPreset.user_id == working_user.id,
            func.lower(UserDynamicWorkflowPreset.name) == name.lower(),
        )
        .first()
    )
    created = preset is None
    if not preset:
        preset = UserDynamicWorkflowPreset(user_id=working_user.id, name=name)
        db.session.add(preset)
    else:
        preset.name = name
    preset.set_target_refs(normalized_refs)
    preset.updated_at = datetime.utcnow()
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Unable to save personal dynamic workflow preset")
        return jsonify({"ok": False, "errors": ["تعذر حفظ المسار في ملف المستخدم."]}), 500
    return jsonify({
        "ok": True,
        "created": created,
        "preset": preset.as_dict(),
        "message": "تم حفظ المسار في ملفك الشخصي." if created else "تم تحديث المسار المحفوظ في ملفك الشخصي.",
    })


@workflow_bp.route("/new/dynamic-path/presets/delete", methods=["POST"])
@login_required
def delete_dynamic_path_preset():
    working_user = _workflow_actor()
    preset_id = request.form.get("preset_id", type=int)
    preset = (
        UserDynamicWorkflowPreset.query
        .filter_by(id=preset_id, user_id=working_user.id)
        .first()
        if preset_id else None
    )
    if not preset:
        return jsonify({"ok": False, "errors": ["المسار المحفوظ غير موجود في ملفك."]}), 404
    db.session.delete(preset)
    db.session.commit()
    return jsonify({"ok": True, "message": "تم حذف المسار من ملفك الشخصي."})


@workflow_bp.route("/new/old-workflow-search")
@login_required
def workflow_cycle_search():
    """Return visible workflow path groups for the new-request picker."""
    term = (request.args.get("q") or "").strip()
    page = max(request.args.get("page", type=int, default=0), 0)
    page_size = min(max(request.args.get("limit", type=int, default=20), 1), 20)

    query = WorkflowRequest.query
    if term:
        like = f"%{term}%"
        term_key = term.casefold()
        conditions = [
            WorkflowRequest.title.ilike(like),
            WorkflowRequest.description.ilike(like),
            WorkflowRequest.requester.has(or_(
                User.name.ilike(like),
                User.email.ilike(like),
            )),
            WorkflowRequest.request_type.has(or_(
                RequestType.name_ar.ilike(like),
                RequestType.name_en.ilike(like),
                RequestType.code.ilike(like),
            )),
            exists().where(and_(
                InboundMail.id == WorkflowRequest.source_corr_id,
                WorkflowRequest.source_corr_kind.in_(["IN", "INBOUND"]),
                or_(
                    InboundMail.ref_no.ilike(like),
                    InboundMail.subject.ilike(like),
                    InboundMail.sender.ilike(like),
                    InboundMail.competence_label.ilike(like),
                    InboundMail.competence_targets_json.ilike(like),
                ),
            )),
            exists().where(and_(
                OutboundMail.id == WorkflowRequest.source_corr_id,
                WorkflowRequest.source_corr_kind.in_(["OUT", "OUTBOUND"]),
                or_(
                    OutboundMail.ref_no.ilike(like),
                    OutboundMail.subject.ilike(like),
                    OutboundMail.recipient.ilike(like),
                    OutboundMail.competence_label.ilike(like),
                    OutboundMail.competence_targets_json.ilike(like),
                ),
            )),
            exists().where(and_(
                WorkflowInstance.request_id == WorkflowRequest.id,
                WorkflowInstance.template_id == WorkflowTemplate.id,
                WorkflowTemplate.name.ilike(like),
            )),
        ]
        if term.isdigit():
            conditions.append(WorkflowRequest.id == int(term))
        if "وارد" in term_key or term_key in {"in", "inbound"}:
            conditions.append(WorkflowRequest.source_corr_kind.in_(["IN", "INBOUND"]))
        if "صادر" in term_key or term_key in {"out", "outbound"}:
            conditions.append(WorkflowRequest.source_corr_kind.in_(["OUT", "OUTBOUND"]))
        if "غير مرتبط" in term_key or "مسار عام" in term_key:
            conditions.append(WorkflowRequest.source_corr_kind.is_(None))
        if "دينام" in term_key:
            conditions.append(~exists().where(and_(
                WorkflowInstance.request_id == WorkflowRequest.id,
                WorkflowInstance.template_id.isnot(None),
            )))
        if "محفوظ" in term_key or "قالب" in term_key or term_key in {"template", "predefined"}:
            conditions.append(exists().where(and_(
                WorkflowInstance.request_id == WorkflowRequest.id,
                WorkflowInstance.template_id.isnot(None),
            )))
        query = query.filter(or_(*conditions))

    group_root = func.coalesce(
        WorkflowRequest.parent_request_id,
        WorkflowRequest.id,
    )
    grouped_rows = (
        query
        .with_entities(
            group_root.label("root_id"),
            func.max(WorkflowRequest.created_at).label("latest_created_at"),
        )
        .group_by(group_root)
        .order_by(
            func.max(WorkflowRequest.created_at).desc(),
            group_root.desc(),
        )
        .offset(page * page_size)
        .limit(page_size + 1)
        .all()
    )
    has_more = len(grouped_rows) > page_size
    grouped_rows = grouped_rows[:page_size]
    working_user = _workflow_actor()
    status_labels = {
        "DRAFT": "مسودة",
        "IN_PROGRESS": "مفتوحة",
        "APPROVED": "مكتملة",
        "REJECTED": "موقوفة",
        "CLOSED": "مغلقة",
    }

    results = []
    for grouped_row in grouped_rows:
        root = db.session.get(WorkflowRequest, int(grouped_row.root_id))
        if not root:
            continue
        cycles = cycles_for(root)
        visible_cycles = [
            cycle
            for cycle in cycles
            if _actor_context_can_view_request(cycle, [working_user])
        ]
        if not visible_cycles:
            continue
        visible_cycles.sort(
            key=lambda cycle: (
                int(getattr(cycle, "cycle_number", None) or 1),
                getattr(cycle, "created_at", None) or datetime.min,
                int(getattr(cycle, "id", 0) or 0),
            )
        )
        latest = visible_cycles[-1]
        latest_instance = WorkflowInstance.query.filter_by(
            request_id=latest.id
        ).first()
        source_kind = (getattr(latest, "source_corr_kind", None) or "").strip().upper()
        source_id = getattr(latest, "source_corr_id", None)
        source_model = (
            InboundMail
            if source_kind in {"IN", "INBOUND"}
            else OutboundMail
            if source_kind in {"OUT", "OUTBOUND"}
            else None
        )
        source = (
            db.session.get(source_model, int(source_id))
            if source_model and source_id
            else None
        )
        requester = getattr(latest, "requester", None) or getattr(root, "requester", None)
        status = (getattr(latest, "status", None) or "").strip().upper()
        selected_id = int(latest.id)
        source_kind_label = {
            "IN": "وارد",
            "INBOUND": "وارد",
            "OUT": "صادر",
            "OUTBOUND": "صادر",
        }.get(source_kind, "مسار عام")
        results.append({
            "id": selected_id,
            "title": (getattr(latest, "title", None) or getattr(root, "title", None) or f"المسار #{selected_id}").strip(),
            "cycle_count": len(visible_cycles),
            "latest_cycle": int(getattr(latest, "cycle_number", None) or len(visible_cycles)),
            "latest_status": status,
            "latest_status_label": status_labels.get(status, status or "غير محددة"),
            "template_id": (
                int(latest_instance.template_id)
                if latest_instance and latest_instance.template_id
                else None
            ),
            "route_label": (
                "مسار محفوظ"
                if latest_instance and latest_instance.template_id
                else "مسار ديناميكي"
            ),
            "kind": source_kind or "WORKFLOW",
            "source_kind_label": source_kind_label,
            "ref_no": getattr(source, "ref_no", None) if source else None,
            "subject": getattr(source, "subject", None) if source else None,
            "party": (
                (
                    getattr(source, "sender", None)
                    if source_kind in {"IN", "INBOUND"}
                    else getattr(source, "recipient", None)
                )
                if source
                else (
                    getattr(requester, "full_name", None)
                    or getattr(requester, "email", None)
                    if requester else None
                )
            ),
            "request_type": (
                getattr(getattr(latest, "request_type", None), "label", None)
                or getattr(getattr(latest, "request_type", None), "name_ar", None)
            ),
            "url": url_for("workflow.view_request", request_id=selected_id),
        })

    return jsonify({
        "results": results,
        "page": page,
        "has_more": has_more,
    })


@workflow_bp.route("/new", methods=["GET", "POST"])
@login_required
def new_request():
    # A selected delegation is a real work persona: requests, paths and
    # attached files must belong to the principal in public workflow data.
    # AuditLog still records the signed-in account as the technical executor.
    working_user = _workflow_actor()
    intake_max_bytes = max(
        1,
        int(current_app.config.get("CORR_INTAKE_MAX_BYTES", 25 * 1024 * 1024)),
    )
    # The schedule-change route is a separate predefined workflow.  Seed only
    # this new entry here so the existing attendance-schedule screens keep
    # their current lifecycle untouched.
    schedule_change_template = None
    try:
        schedule_change_template = ensure_schedule_change_workflow_template()
        if request.method == "GET":
            db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Unable to ensure attendance schedule change workflow template")

    schedule_change_form = None
    try:
        schedule_change_form = schedule_change_form_context(working_user)
    except Exception:
        current_app.logger.exception(
            "Unable to build attendance schedule change form for user %s",
            getattr(working_user, "id", None),
        )
    # load request types (may be empty)
    request_types = (
        RequestType.query
        .filter_by(is_active=True)
        .order_by(RequestType.name_ar.asc())
        .all()
    )

    # templates always available as manual fallback
    active_templates = (
        WorkflowTemplate.query
        .filter_by(is_active=True)
        .order_by(WorkflowTemplate.name.asc())
        .all()
    )
    predefined_templates_exist = bool(active_templates)
    templates = filter_startable_templates(working_user, active_templates)
    predefined_template_steps = _predefined_template_steps_data(templates)

    selected_rt_id = request.args.get("request_type_id")
    selected_request_type_name = ""
    if selected_rt_id and str(selected_rt_id).isdigit():
        selected_request_type = db.session.get(RequestType, int(selected_rt_id))
        selected_request_type_name = selected_request_type.label if selected_request_type else ""
    dynamic_direct_routing_allowed = can_use_direct_dynamic_delivery(working_user)
    dynamic_choices = dynamic_user_choices(
        working_user,
        include_unassigned=dynamic_direct_routing_allowed,
    )
    dynamic_org_nodes = dynamic_org_browser_nodes(dynamic_choices, working_user)
    dynamic_committees = dynamic_committee_choices()
    dynamic_manager_options = requester_dynamic_manager_options(working_user)
    dynamic_presets = (
        UserDynamicWorkflowPreset.query
        .filter_by(user_id=working_user.id)
        .order_by(UserDynamicWorkflowPreset.updated_at.desc(), UserDynamicWorkflowPreset.id.desc())
        .all()
    )
    requester_org_node_id = resolve_user_org_node_id(working_user)
    dynamic_route_available = bool(
        requester_org_node_id
        or (dynamic_direct_routing_allowed and dynamic_choices)
        or any(committee.get("can_select") for committee in dynamic_committees)
    )

    if request.method == "POST":
        title = (request.form.get("title") or "").strip() or "طلب جديد"
        description = (request.form.get("description") or "").strip()
        priority = (request.form.get("priority") or "NORMAL").strip().upper()
        if priority not in {"NORMAL", "LOW", "HIGH", "URGENT"}:
            priority = "NORMAL"

        request_type_name = " ".join(
            (request.form.get("request_type_name") or "").split()
        ).strip()
        template_id = (request.form.get("template_id") or "").strip()
        route_mode = (request.form.get("route_mode") or "PREDEFINED").strip().upper()
        if route_mode not in {"PREDEFINED", "DYNAMIC"}:
            route_mode = "PREDEFINED"

        parent_request = None
        link_old_workflow = (request.form.get("link_old_workflow") or "").strip().lower() in {
            "1", "true", "on", "yes"
        }
        allow_previous_cycle_view = (
            request.form.get("allow_previous_cycle_view") or ""
        ).strip().lower() in {"1", "true", "on", "yes"}
        if link_old_workflow and (request.form.get("parent_workflow_id") or "").strip():
            try:
                selected_parent_id = int(request.form.get("parent_workflow_id"))
            except (TypeError, ValueError):
                selected_parent_id = 0
            selected_parent = (
                db.session.get(WorkflowRequest, selected_parent_id)
                if selected_parent_id > 0
                else None
            )
            if not selected_parent or not _actor_context_can_view_request(
                selected_parent,
                [working_user],
            ):
                flash("المسار القديم المختار غير موجود أو غير متاح لك.", "danger")
                return redirect(request.url)
            parent_request = cycle_root(selected_parent) or selected_parent

        cycle_number = (
            next_cycle_number(int(parent_request.id))
            if parent_request
            else 1
        )
        cycle_opened_at = datetime.utcnow() if parent_request else None

        # Route selection is independent from the user-entered request type.
        template = None
        dynamic_path = None
        schedule_change_payload = None
        workflow_label = ""
        if route_mode == "DYNAMIC":
            dynamic_sla_days = _requested_dynamic_sla_days()
            if dynamic_sla_days is None:
                flash("حدد مدة SLA للمسار الديناميكي من 1 إلى 365 يومًا لكل خطوة.", "danger")
                return redirect(request.url)
            selected_values = [
                value.strip()
                for value in (
                    request.form.get("dynamic_target_refs")
                    or request.form.get("dynamic_user_ids")
                    or ""
                ).split(",")
                if value.strip()
            ]
            dynamic_path = build_dynamic_target_path(
                working_user,
                selected_values,
                include_secretary_general=_dynamic_secretary_general_requested(),
                sla_days=dynamic_sla_days,
                selected_manager_user_ids=_requested_dynamic_manager_user_ids(),
                delivery_mode=_requested_dynamic_delivery_mode(),
            )
            if dynamic_path["errors"]:
                for error in dynamic_path["errors"]:
                    flash(error, "danger")
                return redirect(request.url)
            workflow_label = "مسار ديناميكي"
        else:
            if template_id.isdigit():
                template = WorkflowTemplate.query.get_or_404(int(template_id))

            if not template:
                flash("لا يوجد مسار مناسب. اختر مساراً محفوظاً أو استخدم البناء الديناميكي حسب الهيكل.", "danger")
                return redirect(request.url)
            if not can_user_start_template(working_user, template):
                flash("لا تملك صلاحية بدء هذا المسار. اختر مسارًا مسموحًا لك أو راجع الإدارة.", "danger")
                return redirect(request.url)
            workflow_label = template.name

            if is_schedule_change_template(template):
                try:
                    schedule_change_payload = build_schedule_change_payload(
                        working_user,
                        request.form,
                    )
                except ValueError as exc:
                    flash(str(exc), "danger")
                    return redirect(request.url)
                # The new workflow owns these values; the generic free-text
                # fields must not be able to change its title or request type.
                title = schedule_change_request_title(working_user)
                description = schedule_change_payload["comparison_text"]
                request_type_name = SCHEDULE_CHANGE_REQUEST_TYPE

        if not request_type_name:
            flash("يرجى كتابة نوع الطلب.", "danger")
            return redirect(request.url)
        if len(request_type_name) > 200:
            flash("نوع الطلب يجب ألا يتجاوز 200 حرف.", "danger")
            return redirect(request.url)

        try:
            request_type = _find_or_create_request_type(request_type_name)
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(request.url)

        req = WorkflowRequest(
            requester_id=working_user.id,
            status="DRAFT",
            title=title,
            description=description,
            priority=priority,
            request_type_id=request_type.id,
            parent_request_id=(parent_request.id if parent_request else None),
            cycle_number=cycle_number,
            cycle_color=cycle_color(cycle_number),
            cycle_opened_at=cycle_opened_at,
        )
        db.session.add(req)
        db.session.flush()

        if schedule_change_payload:
            schedule_change_record = create_schedule_change_record(
                req,
                schedule_change_payload,
            )
            add_initial_schedule_change_comment(
                schedule_change_record,
                user_id=working_user.id,
            )

        if parent_request:
            db.session.add(AuditLog(
                request_id=req.id,
                user_id=working_user.id,
                action="WORKFLOW_CYCLE_OPENED",
                note=(
                    f"تم إنشاء طلب جديد وفتح الدورة {cycle_number} ضمن المسار الرئيسي "
                    f"#{parent_request.id}. الدورة السابقة محفوظة كما هي، وبدأت هذه الدورة من الخطوة الأولى."
                ),
                target_type="WORKFLOW_CYCLE",
                target_id=req.id,
                created_at=cycle_opened_at or datetime.utcnow(),
            ))
            db.session.add(AuditLog(
                request_id=req.id,
                user_id=working_user.id,
                action="WORKFLOW_CYCLE_LINKED",
                note=(
                    f"تم ربط الطلب الجديد بالمسار الرئيسي #{parent_request.id} "
                    f"كالدورة رقم {cycle_number}."
                ),
                target_type="WORKFLOW",
                target_id=parent_request.id,
                created_at=datetime.utcnow(),
            ))

        # IMPORTANT: single commit per route (engine does not commit)
        start_workflow_for_request(
            req,
            template,
            created_by_user_id=working_user.id,
            auto_commit=False,
            runtime_steps=(
                schedule_change_payload["runtime_steps"]
                if schedule_change_payload
                else (dynamic_path["steps"] if dynamic_path else None)
            ),
            workflow_label=workflow_label,
        )

        if parent_request:
            if allow_previous_cycle_view:
                try:
                    grant_previous_cycle_view_access(
                        parent_request,
                        req,
                        workflow_request_participant_ids(int(req.id)),
                        actor_user_id=working_user.id,
                    )
                except Exception:
                    current_app.logger.exception(
                        "Unable to grant previous-cycle view access for request %s",
                        req.id,
                    )
            new_instance = WorkflowInstance.query.filter_by(request_id=req.id).first()
            first_step_user_ids = {
                int(step.approver_user_id)
                for step in (
                    WorkflowInstanceStep.query.filter_by(
                        instance_id=new_instance.id,
                        step_order=1,
                    ).all()
                    if new_instance
                    else []
                )
                if getattr(step, "approver_user_id", None)
            }
            try:
                cycle_followers = cycle_participant_ids(int(parent_request.id))
            except Exception:
                current_app.logger.exception(
                    "Unable to collect workflow cycle followers for request %s",
                    req.id,
                )
                cycle_followers = set()
            cycle_followers.discard(int(working_user.id))
            for follower_id in sorted(cycle_followers):
                db.session.add(AuditLog(
                    request_id=req.id,
                    user_id=working_user.id,
                    action="WORKFLOW_CYCLE_FOLLOWER",
                    note=(
                        f"تم منح المستخدم #{follower_id} حق متابعة الدورة الجديدة "
                        f"{cycle_number} المرتبطة بالمسار #{parent_request.id}."
                    ),
                    target_type="USER",
                    target_id=follower_id,
                    created_at=datetime.utcnow(),
                ))
            cycle_recipients = cycle_followers.difference(first_step_user_ids)
            if cycle_recipients:
                _notify_users(
                    sorted(cycle_recipients),
                    (
                        f"تم إنشاء طلب جديد وفتح الدورة {cycle_number} في المسار "
                        f"#{parent_request.id}. الدورة السابقة محفوظة كما هي، وبدأت الدورة الجديدة من الخطوة الأولى. "
                        f"الطلب الجديد: #{req.id}."
                    ),
                    ntype="WORKFLOW",
                    req=req,
                )


        # ✅ Attach files (multiple) with the request creation
        uploaded_files = _uploaded_files_from_request("files", "scanned_files")

        attachment_batch_id = _new_attachment_batch_id()
        saved_paths = []
        try:
            for fs in uploaded_files:
                for archived, saved_path in _save_upload_with_embedded_email_attachments(
                    fs, owner_id=working_user.id, visibility="workflow", description=None
                ):
                    if hasattr(archived, "workflow_request_id"):
                        setattr(archived, "workflow_request_id", req.id)

                    db.session.add(archived)
                    db.session.flush()
                    saved_paths.append(saved_path)

                    db.session.add(RequestAttachment(request_id=req.id, archived_file_id=archived.id))
                    _audit_attachment(
                        req_id=req.id,
                        file_id=archived.id,
                        step_order=0,
                        source="CREATE",
                        original_name=archived.original_name,
                        uploaded_by_id=working_user.id,
                        batch_id=attachment_batch_id,
                    )
        except Exception as e:
            db.session.rollback()
            for sp in saved_paths:
                try:
                    if os.path.exists(sp):
                        os.remove(sp)
                except Exception:
                    pass
            flash(f"تعذر رفع المرفقات: {e}", "danger")
            return redirect(request.url)

        # ✅ Notification for requester: request created and workflow started
        try:
            emit_event(
                actor_id=working_user.id,
                action='REQUEST_CREATED',
                message=f"تم إنشاء طلب جديد #{req.id} وبدء المسار: {workflow_label}",
                target_type='WorkflowRequest',
                target_id=req.id,
                notify_user_id=working_user.id,
                level='WORKFLOW',
                auto_commit=False,
            )
        except Exception:
            # do not block request creation if notification fails
            pass

        db.session.commit()
        flash(
            "تم إنشاء الطلب وبناء مساره الديناميكي."
            if dynamic_path
            else "تم إنشاء الطلب وبدء مسار العمل المحفوظ.",
            "success",
        )
        return redirect(url_for("workflow.view_request", request_id=req.id))

    return render_template(
        "workflow/new_request.html",
        request_types=request_types,
        templates=templates,
        predefined_templates_exist=predefined_templates_exist,
        predefined_template_steps=predefined_template_steps,
        project_workflow_metadata=PROJECT_WORKFLOW_METADATA_BY_TEMPLATE_NAME,
        selected_request_type_name=selected_request_type_name,
        dynamic_choices=dynamic_choices,
        dynamic_org_nodes=dynamic_org_nodes,
        dynamic_committees=dynamic_committees,
        dynamic_manager_options=dynamic_manager_options,
        dynamic_presets=[preset.as_dict() for preset in dynamic_presets],
        requester_org_node_id=requester_org_node_id,
        dynamic_direct_routing_allowed=dynamic_direct_routing_allowed,
        dynamic_route_available=dynamic_route_available,
        dynamic_sla_days_default=get_sla_days(),
        intake_max_bytes=intake_max_bytes,
        intake_max_megabytes=f"{intake_max_bytes / (1024 * 1024):g}",
        schedule_change_template_id=(
            int(schedule_change_template.id) if schedule_change_template else None
        ),
        schedule_change_template_name=SCHEDULE_CHANGE_TEMPLATE_NAME,
        schedule_change_form=schedule_change_form,
    )




# =========================
# Inbox: pending steps for me
# =========================
_CORR_TASK_TERMINAL_STATUSES = {"APPROVED", "COMPLETED", "CLOSED", "ARCHIVED"}


def _correspondence_inbox_tasks(actor_users, search: str = "") -> list[dict]:
    """Return live correspondence assignments for the Workflow task inbox."""
    actor_ids = {
        int(user.id) for user in (actor_users or [])
        if getattr(user, "id", None)
    }
    if not actor_ids:
        return []

    search_normalized = (search or "").strip().casefold()
    assignment_actions = [
        "FORWARD", "SUBMIT_APPROVAL", "RETURN", "REQUEST_INFO", "REPLY",
    ]
    expected_by_status = {
        "WAITING_APPROVAL": "مراجعة المعاملة ثم اعتمادها أو إعادتها",
        "WAITING_INFO": "استكمال المعلومات أو المرفقات المطلوبة ثم الرد",
        "RETURNED": "معالجة أسباب الإعادة وإعادة توجيه المعاملة",
        "FORWARDED": "معالجة المعاملة المحولة واتخاذ الإجراء المناسب",
        "DRAFT": "استكمال مسودة المعاملة واتخاذ الإجراء المناسب",
    }

    def chunks(values, size=400):
        normalized_values = list(values)
        for offset in range(0, len(normalized_values), size):
            yield normalized_values[offset:offset + size]

    actor_target_keys = sorted(correspondence_actor_target_keys(actor_ids))

    tasks: list[dict] = []
    for kind, model, date_attr, party_attr in (
        ("IN", InboundMail, "received_date", "sender"),
        ("OUT", OutboundMail, "sent_date", "recipient"),
    ):
        # Preserve the legacy newest-1500 boundary, but keep those rows as a
        # scalar subquery.  Only assignments represented by the current actor
        # are hydrated as ORM objects below.
        recent_ids = (
            db.session.query(model.id.label("item_id"))
            .filter(~func.upper(model.status).in_(_CORR_TASK_TERMINAL_STATUSES))
            .order_by(model.created_at.desc(), model.id.desc())
            .limit(1500)
            .subquery()
        )

        effective_target_kind = func.upper(func.trim(case(
            (
                and_(
                    model.current_target_kind.isnot(None),
                    model.current_target_kind != "",
                ),
                model.current_target_kind,
            ),
            else_=model.competence_kind,
        )))
        effective_target_id = case(
            (
                and_(
                    model.current_target_id.isnot(None),
                    model.current_target_id != 0,
                ),
                model.current_target_id,
            ),
            else_=model.competence_id,
        )

        matched_item_ids: set[int] = set()
        for actor_id_chunk in chunks(sorted(actor_ids)):
            matched_item_ids.update(
                int(item_id)
                for (item_id,) in (
                    db.session.query(model.id)
                    .join(recent_ids, recent_ids.c.item_id == model.id)
                    .filter(model.current_assignee_id.in_(actor_id_chunk))
                    .all()
                )
            )

        # Chunk the inverse target identities so SQLite never receives an
        # oversized parameter list even for actors with many assignments.
        for target_key_chunk in chunks(actor_target_keys, size=300):
            target_ids_by_kind: dict[str, set[int]] = {}
            for target_kind, target_id in target_key_chunk:
                target_ids_by_kind.setdefault(target_kind, set()).add(int(target_id))
            target_clauses = [
                and_(
                    effective_target_kind == target_kind,
                    effective_target_id.in_(sorted(target_ids)),
                )
                for target_kind, target_ids in target_ids_by_kind.items()
                if target_ids
            ]
            competence_json_clauses = [
                model.competence_targets_json.ilike(
                    f'%"value": "{target_kind}:{target_id}"%'
                )
                for target_kind, target_id in target_key_chunk
            ]
            if not target_clauses and not competence_json_clauses:
                continue
            matched_item_ids.update(
                int(item_id)
                for (item_id,) in (
                    db.session.query(model.id)
                    .join(recent_ids, recent_ids.c.item_id == model.id)
                    .filter(or_(*target_clauses, *competence_json_clauses))
                    .all()
                )
            )

        candidates = []
        for item_id_chunk in chunks(sorted(matched_item_ids)):
            candidate_rows = (
                db.session.query(
                    model.id,
                    model.ref_no,
                    model.competence_kind,
                    model.competence_id,
                    model.competence_label,
                    model.current_target_kind,
                    model.current_target_id,
                    model.current_target_label,
                    model.current_assignee_id,
                    model.status,
                    model.subject,
                    model.body,
                    getattr(model, party_attr),
                    getattr(model, date_attr),
                    model.created_at,
                    model.due_date,
                    model.confidentiality,
                    model.competence_targets_json,
                )
                .filter(model.id.in_(item_id_chunk))
                .all()
            )
            for row in candidate_rows:
                item = SimpleNamespace(
                    id=row[0],
                    ref_no=row[1],
                    competence_kind=row[2],
                    competence_id=row[3],
                    competence_label=row[4],
                    current_target_kind=row[5],
                    current_target_id=row[6],
                    current_target_label=row[7],
                    current_assignee_id=row[8],
                    status=row[9],
                    subject=row[10],
                    body=row[11],
                    created_at=row[14],
                    due_date=row[15],
                    confidentiality=row[16],
                    competence_targets_json=row[17],
                )
                setattr(item, party_attr, row[12])
                setattr(item, date_attr, row[13])
                candidates.append(item)
        candidates.sort(
            key=lambda item: (item.created_at or datetime.min, int(item.id)),
            reverse=True,
        )

        workflow_active_ids, workflow_actor_ids = (
            correspondence_workflow_actor_assignments(
                kind,
                [int(item.id) for item in candidates],
                actor_users,
            )
        )

        targets = []
        item_target_keys: dict[int, set[tuple[str, int]]] = {}
        for item in candidates:
            all_targets = correspondence_competence_targets(item)
            all_targets.append({
                "kind": (
                    getattr(item, "current_target_kind", None)
                    or getattr(item, "competence_kind", None)
                ),
                "id": (
                    getattr(item, "current_target_id", None)
                    or getattr(item, "competence_id", None)
                ),
            })
            item_keys = set()
            for target in all_targets:
                target_kind = str(target.get("kind") or "").strip().upper()
                try:
                    target_id = int(target.get("id"))
                except (TypeError, ValueError):
                    continue
                if not target_kind or target_id <= 0:
                    continue
                key = (target_kind, target_id)
                item_keys.add(key)
                targets.append({"kind": target_kind, "id": target_id})
            item_target_keys[int(item.id)] = item_keys
        resolved_target_user_ids = bulk_correspondence_target_user_ids(targets)

        visible_candidates = []
        for item in candidates:
            target = {
                "kind": getattr(item, "current_target_kind", None) or getattr(item, "competence_kind", None),
                "id": getattr(item, "current_target_id", None) or getattr(item, "competence_id", None),
                "label": getattr(item, "current_target_label", None) or getattr(item, "competence_label", None),
            }
            direct_assignment = bool(
                getattr(item, "current_assignee_id", None)
                and int(item.current_assignee_id) in actor_ids
            )
            target_assignment = any(
                actor_ids.intersection(resolved_target_user_ids.get(key, ()))
                for key in item_target_keys.get(int(item.id), set())
            )
            item_id = int(item.id)
            if item_id in workflow_active_ids:
                # A live workflow owns the action audience.  Do not fall back
                # to the correspondence target, which may represent an
                # entire directorate/department rather than the concrete
                # runtime task assignees.
                if item_id not in workflow_actor_ids:
                    continue
            elif not (direct_assignment or target_assignment):
                continue

            haystack = " ".join(str(value or "") for value in (
                item.id,
                item.ref_no,
                item.subject,
                item.body,
                getattr(item, party_attr, None),
                "; ".join(
                    str(competence.get("label") or "")
                    for competence in correspondence_competence_targets(item)
                ),
                target.get("label"),
            )).casefold()
            if search_normalized and search_normalized not in haystack:
                continue

            visible_candidates.append((item, target))

        latest_movements = {}
        visible_item_ids = [int(item.id) for item, _target in visible_candidates]
        movement_parent_column = (
            CorrMovement.inbound_id if kind == "IN" else CorrMovement.outbound_id
        )
        for item_id_chunk in chunks(visible_item_ids):
            movement_rows = (
                db.session.query(
                    movement_parent_column,
                    CorrMovement.actor_user_id,
                    CorrMovement.note,
                    CorrMovement.created_at,
                    CorrMovement.id,
                )
                .filter(
                    movement_parent_column.in_(item_id_chunk),
                    CorrMovement.action.in_(assignment_actions),
                )
                .order_by(
                    movement_parent_column.asc(),
                    CorrMovement.created_at.desc(),
                    CorrMovement.id.desc(),
                )
                .all()
            )
            for parent_id, actor_user_id, note, created_at, movement_id in movement_rows:
                latest_movements.setdefault(
                    int(parent_id),
                    (actor_user_id, note, created_at, movement_id),
                )

        movement_actor_ids = sorted({
            int(movement[0])
            for movement in latest_movements.values()
            if movement[0]
        })
        movement_actors = {}
        for actor_id_chunk in chunks(movement_actor_ids):
            for actor_id, name, username, email in (
                db.session.query(User.id, User.name, User.username, User.email)
                .filter(User.id.in_(actor_id_chunk))
                .all()
            ):
                movement_actors[int(actor_id)] = SimpleNamespace(
                    id=int(actor_id),
                    name=name,
                    username=username,
                    email=email,
                    full_name=(name or "").strip() or username or email or f"User #{actor_id}",
                )

        for item, target in visible_candidates:
            movement = latest_movements.get(int(item.id))
            movement_actor_id = movement[0] if movement else None
            movement_note = movement[1] if movement else None
            movement_created_at = movement[2] if movement else None

            status = (getattr(item, "status", None) or ("RECEIVED" if kind == "IN" else "DRAFT")).upper()
            tasks.append({
                "kind": kind,
                "kind_label": "وارد" if kind == "IN" else "صادر",
                "item": item,
                "ref_no": item.ref_no or item.id,
                "subject": item.subject or "",
                "party": getattr(item, party_attr, None) or "-",
                "date": getattr(item, date_attr, None) or "-",
                "status": status,
                "status_label": CORR_STATUS_LABELS.get(status, status),
                "expected": expected_by_status.get(status, "متابعة المعاملة واتخاذ الإجراء المناسب"),
                "note": movement_note,
                "assigned_by": movement_actors.get(int(movement_actor_id)) if movement_actor_id else None,
                "assigned_at": movement_created_at or item.created_at,
                "due_date": getattr(item, "due_date", None),
                "due_state": corr_due_state(getattr(item, "due_date", None)),
                "confidentiality": (getattr(item, "confidentiality", None) or "NORMAL").upper(),
                "url": url_for(
                    "portal.inbound_view" if kind == "IN" else "portal.outbound_view",
                    **(
                        {
                            "inbound_id": item.id,
                            "focus": "action",
                            "_anchor": "corrActionForm",
                        }
                        if kind == "IN"
                        else {
                            "outbound_id": item.id,
                            "focus": "action",
                            "_anchor": "corrActionForm",
                        }
                    ),
                ),
            })

    tasks.sort(
        key=lambda row: row.get("assigned_at") or datetime.min,
        reverse=True,
    )
    return tasks


def _workflow_user_summary(req, step, audit_rows=None):
    """Small, non-technical status summary for request owners and assignees."""
    if audit_rows is None:
        log = (AuditLog.query.filter_by(request_id=req.id)
               .filter(~AuditLog.action.in_(("PAGE_VIEW", "VIEW_PAGE", "REQUEST_VIEWED", "USER_ACTION")))
               .order_by(AuditLog.created_at.desc()).first())
    else:
        log = next(
            (
                row for row in audit_rows
                if (row.action or "") not in {"PAGE_VIEW", "VIEW_PAGE", "REQUEST_VIEWED", "USER_ACTION"}
            ),
            None,
        )
    display_actor = audit_display_actor(log) if log else None
    actor = (
        display_actor.full_name
        if display_actor and getattr(display_actor, "full_name", None)
        else "النظام"
    )
    action = (log.action or "").upper() if log else ""
    if action == "WORKFLOW_COMMENT":
        last_action = f"تمت إضافة تعليق من {actor}"
    elif action == "WORKFLOW_REPLY":
        last_action = f"تمت إضافة رد من {actor}"
    elif action in {"APPROVE", "WORKFLOW_APPROVE", "STEP_APPROVED"}:
        last_action = f"تمت المتابعة من {actor}"
    elif action in {"REJECT", "WORKFLOW_REJECT", "STEP_REJECTED"}:
        last_action = f"تم توقيف المسار بواسطة {actor}"
    elif log:
        last_action = f"آخر إجراء: {ui_label(log.action)} بواسطة {actor}"
    else:
        last_action = "لم يُتخذ إجراء بعد"

    waiting_for = "لا يوجد إجراء معلّق"
    if step and (step.status or "").upper() == "PENDING":
        kind = (step.approver_kind or "").upper()
        if kind == "USER" and step.approver_user_id:
            user = User.query.get(step.approver_user_id)
            waiting_for = f"بانتظار {user.full_name if user else 'مستخدم محدد'}"
        elif kind == "DEPARTMENT" and step.approver_department_id:
            department = Department.query.get(step.approver_department_id)
            waiting_for = f"بانتظار إدارة {department.name_ar if department else 'محددة'}"
        elif kind == "DIRECTORATE" and step.approver_directorate_id:
            directorate = Directorate.query.get(step.approver_directorate_id)
            waiting_for = f"بانتظار {directorate.name_ar if directorate else 'إدارة محددة'}"
        elif kind == "COMMITTEE" and step.approver_committee_id:
            committee = Committee.query.get(step.approver_committee_id)
            waiting_for = f"بانتظار لجنة {committee.name_ar if committee else 'محددة'}"
        elif kind == "ROLE":
            waiting_for = "بانتظار الجهة المسؤولة"
    return {"last_action": last_action, "waiting_for": waiting_for}


def _workflow_user_summaries(rows) -> dict[int, dict]:
    """Build inbox summaries in batches instead of querying once per row."""
    workflow_rows = list(rows or [])
    request_ids = sorted({int(req.id) for req, _inst, _step in workflow_rows})
    if not request_ids:
        return {}

    def id_chunks(values, size=400):
        normalized_values = sorted({int(value) for value in values if value})
        for offset in range(0, len(normalized_values), size):
            yield normalized_values[offset:offset + size]

    latest_logs = []
    for request_id_chunk in id_chunks(request_ids):
        ranked_logs = (
            db.session.query(
                AuditLog.request_id.label("request_id"),
                AuditLog.user_id.label("user_id"),
                AuditLog.actual_user_id.label("actual_user_id"),
                AuditLog.acting_for_user_id.label("acting_for_user_id"),
                AuditLog.on_behalf_of_id.label("on_behalf_of_id"),
                AuditLog.action.label("action"),
                func.row_number().over(
                    partition_by=AuditLog.request_id,
                    order_by=(AuditLog.created_at.desc(), AuditLog.id.desc()),
                ).label("row_number"),
            )
            .filter(
                AuditLog.request_id.in_(request_id_chunk),
                ~AuditLog.action.in_(("PAGE_VIEW", "VIEW_PAGE", "REQUEST_VIEWED", "USER_ACTION")),
            )
            .subquery()
        )
        latest_logs.extend(
            db.session.query(
                ranked_logs.c.request_id,
                ranked_logs.c.user_id,
                ranked_logs.c.actual_user_id,
                ranked_logs.c.acting_for_user_id,
                ranked_logs.c.on_behalf_of_id,
                ranked_logs.c.action,
            )
            .filter(ranked_logs.c.row_number == 1)
            .all()
        )
    latest_log_by_request = {int(row.request_id): row for row in latest_logs}

    user_ids = {
        int(row.user_id) for row in latest_logs if row.user_id
    }
    user_ids.update(
        int(value)
        for row in latest_logs
        for value in (getattr(row, "actual_user_id", None), getattr(row, "acting_for_user_id", None), getattr(row, "on_behalf_of_id", None))
        if value
    )
    user_ids.update(
        int(step.approver_user_id)
        for _req, _inst, step in workflow_rows
        if step and step.approver_user_id
    )
    users_map = {}
    for user_id_chunk in id_chunks(user_ids):
        users_map.update({
            int(user.id): user
            for user in User.query.filter(User.id.in_(user_id_chunk)).all()
        })
    department_ids = {
        int(step.approver_department_id)
        for _req, _inst, step in workflow_rows
        if step and step.approver_department_id
    }
    departments_map = {}
    for department_id_chunk in id_chunks(department_ids):
        departments_map.update({
            int(row.id): row
            for row in Department.query.filter(Department.id.in_(department_id_chunk)).all()
        })
    directorate_ids = {
        int(step.approver_directorate_id)
        for _req, _inst, step in workflow_rows
        if step and step.approver_directorate_id
    }
    directorates_map = {}
    for directorate_id_chunk in id_chunks(directorate_ids):
        directorates_map.update({
            int(row.id): row
            for row in Directorate.query.filter(Directorate.id.in_(directorate_id_chunk)).all()
        })
    committee_ids = {
        int(step.approver_committee_id)
        for _req, _inst, step in workflow_rows
        if step and step.approver_committee_id
    }
    committees_map = {}
    for committee_id_chunk in id_chunks(committee_ids):
        committees_map.update({
            int(row.id): row
            for row in Committee.query.filter(Committee.id.in_(committee_id_chunk)).all()
        })

    summaries = {}
    for req, _inst, step in workflow_rows:
        log = latest_log_by_request.get(int(req.id))
        actor_user = users_map.get(int(audit_display_actor_id(log) or 0)) if log else None
        actor = actor_user.full_name if actor_user else "النظام"
        action = (log.action or "").upper() if log else ""
        if action == "WORKFLOW_COMMENT":
            last_action = f"تمت إضافة تعليق من {actor}"
        elif action == "WORKFLOW_REPLY":
            last_action = f"تمت إضافة رد من {actor}"
        elif action in {"APPROVE", "WORKFLOW_APPROVE", "STEP_APPROVED"}:
            last_action = f"تمت المتابعة من {actor}"
        elif action in {"REJECT", "WORKFLOW_REJECT", "STEP_REJECTED"}:
            last_action = f"تم توقيف المسار بواسطة {actor}"
        elif log:
            last_action = f"آخر إجراء: {ui_label(log.action)} بواسطة {actor}"
        else:
            last_action = "لم يُتخذ إجراء بعد"

        waiting_for = "لا يوجد إجراء معلّق"
        if step and (step.status or "").upper() == "PENDING":
            kind = (step.approver_kind or "").upper()
            if kind == "USER" and step.approver_user_id:
                target_user = users_map.get(int(step.approver_user_id))
                waiting_for = f"بانتظار {target_user.full_name if target_user else 'مستخدم محدد'}"
            elif kind == "DEPARTMENT" and step.approver_department_id:
                department = departments_map.get(int(step.approver_department_id))
                waiting_for = f"بانتظار إدارة {department.name_ar if department else 'محددة'}"
            elif kind == "DIRECTORATE" and step.approver_directorate_id:
                directorate = directorates_map.get(int(step.approver_directorate_id))
                waiting_for = f"بانتظار {directorate.name_ar if directorate else 'إدارة محددة'}"
            elif kind == "COMMITTEE" and step.approver_committee_id:
                committee = committees_map.get(int(step.approver_committee_id))
                waiting_for = f"بانتظار لجنة {committee.name_ar if committee else 'محددة'}"
            elif kind == "ROLE":
                waiting_for = "بانتظار الجهة المسؤولة"
        summaries[int(req.id)] = {
            "last_action": last_action,
            "waiting_for": waiting_for,
        }
    return summaries


_WORKFLOW_OPERATION_SOURCE_RE = re.compile(
    r"(?im)^[ \t]*مصدر[ \t]+العملية[ \t]*:[^\r\n]*(?:\r?\n|$)"
)


def _strip_workflow_operation_source(note: str | None) -> str:
    """Remove the internal operation-source line from a user comment."""
    return _WORKFLOW_OPERATION_SOURCE_RE.sub("", str(note or "")).strip()


def _clean_workflow_note(note: str | None) -> str:
    """Return a user-facing workflow comment without internal metadata."""
    cleaned = _strip_workflow_operation_source(note)
    return cleaned.replace("موافق عليه", "تم الاطلاع والمتابعة").replace("مرفوض", "تم توقيف المسار")


def _meeting_workflow_audit_details(log) -> dict:
    """Return Arabic, linkable details for a meeting-to-workflow audit row."""
    action = str(getattr(log, "action", "") or "").strip().upper()
    target_type = str(getattr(log, "target_type", "") or "").strip().upper()
    if action != "MEETING_WORKFLOW_LINK" or target_type != "PORTAL_MEETING":
        return {}

    try:
        meeting_id = int(getattr(log, "target_id", 0) or 0)
    except (TypeError, ValueError):
        meeting_id = 0
    if meeting_id <= 0:
        return {}

    # Only the title and id are needed for the audit card.  ``db.session.get``
    # would load every eager meeting collection while rendering a workflow
    # page, including participants, files, tasks, permissions and agenda.
    meeting_cache = getattr(g, "_workflow_meeting_audit_cache", None)
    if meeting_cache is None:
        meeting_cache = {}
        g._workflow_meeting_audit_cache = meeting_cache
    if meeting_id not in meeting_cache:
        meeting_cache[meeting_id] = (
            db.session.query(PortalMeeting.id, PortalMeeting.title)
            .filter(PortalMeeting.id == meeting_id)
            .first()
        )
    meeting = meeting_cache[meeting_id]
    title = str(getattr(meeting, "title", "") or "").strip() if meeting else ""
    note = f"تم ربط الاجتماع رقم {meeting_id} بالمسار"
    if title:
        note += f" بعنوان: {title}"

    meeting_url = None
    if meeting:
        try:
            meeting_url = url_for("portal.meeting_view", meeting_id=meeting_id)
        except Exception:
            # Some isolated workflow test/app contexts do not register the
            # portal blueprint. Keep the Arabic note available there.
            meeting_url = None

    return {
        "meeting_id": meeting_id,
        "meeting_title": title or f"الاجتماع رقم {meeting_id}",
        "meeting_url": meeting_url,
        "note": note,
    }


_AUDIT_ATTACHMENT_NAME_RE = re.compile(r"(?:^|\|)\s*(?:attachment|المرفق)\s*:\s*([^|]+)", re.IGNORECASE)
_AUDIT_MENTION_NAME_RE = re.compile(r"المستخدم\s+المشار\s+إليه\s*=\s*([^|]+)")
_AUDIT_ATTACHMENT_BATCH_RE = re.compile(
    r"(?:^|\|)\s*(?:attachment_batch|batch)\s*=\s*([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)


def _new_attachment_batch_id() -> str:
    """Return an opaque identifier shared by all files in one upload action."""
    return uuid.uuid4().hex


def _attachment_audit_batch_id(note: str | None) -> str | None:
    """Read the optional batch marker from an attachment audit note."""
    match = _AUDIT_ATTACHMENT_BATCH_RE.search(str(note or ""))
    return match.group(1).strip() if match else None


def _attachment_activity_group_key(log: AuditLog):
    """Return a stable display-only key for one multi-file upload.

    New rows carry an explicit batch marker.  Older rows do not, so use the
    second-level timestamp as a backwards-compatible fallback; attachment
    rows generated by one request are written consecutively and share that
    timestamp in the existing data.
    """
    note = audit_display_note(log)
    batch_id = _attachment_audit_batch_id(note)
    action = str(getattr(log, "action", "") or "").strip().upper()
    actor_id = audit_display_actor_id(log) or getattr(log, "user_id", None)
    request_id = getattr(log, "request_id", None)
    if batch_id:
        return ("batch", request_id, actor_id, action, batch_id)

    created_at = getattr(log, "created_at", None)
    if created_at is None:
        return ("legacy", action, getattr(log, "id", None))
    try:
        # The fallback is intentionally limited to the second.  It merges the
        # historical bulk-upload rows while avoiding unrelated uploads made
        # minutes apart; future rows use the explicit marker above.
        created_at = created_at.replace(microsecond=0)
    except (AttributeError, TypeError, ValueError):
        pass
    return ("legacy", request_id, actor_id, action, created_at)


def _collapse_attachment_activity_entries(entries: list[dict]) -> list[dict]:
    """Combine attachment activity cards from one upload into one card."""
    collapsed: list[dict] = []
    grouped: dict[tuple, dict] = {}

    for entry in entries:
        if not entry.get("_is_attachment_activity"):
            collapsed.append(entry)
            continue

        key = entry.get("_attachment_group_key")
        current = grouped.get(key)
        if current is None:
            current = dict(entry)
            current["_attachment_names"] = []
            name = entry.get("_attachment_name") or ""
            if name:
                current["_attachment_names"].append(name)
            grouped[key] = current
            collapsed.append(current)
            continue

        name = entry.get("_attachment_name") or ""
        if name:
            # The activity query is newest-first; prepend subsequent names so
            # the combined card follows the original upload order.
            current["_attachment_names"].insert(0, name)

    for entry in collapsed:
        names = entry.pop("_attachment_names", [])
        attachment_action = entry.pop("_attachment_action_code", "WORKFLOW_ATTACHMENT_UPLOADED")
        entry.pop("_is_attachment_activity", None)
        entry.pop("_attachment_group_key", None)
        entry.pop("_attachment_name", None)
        if len(names) > 1:
            if attachment_action == "WORKFLOW_ATTACHMENT_DELETED":
                entry["action"] = f"تم حذف {len(names)} مرفق/مرفقات من المسار"
            else:
                entry["action"] = f"تمت إضافة {len(names)} مرفق/مرفقات"
            entry["note"] = "أسماء المرفقات:\n" + "\n".join(
                f"• {name}" for name in names
            )
        elif names:
            entry["note"] = f"اسم المرفق: {names[0]}"

    return collapsed


def _user_facing_audit_note(
    log: AuditLog,
    action: str,
    files_map: dict[int, ArchivedFile],
    *,
    viewer=None,
) -> str:
    """Return the useful, non-technical detail for the request activity feed."""
    raw_note = audit_display_note(log, viewer).strip()

    if action in {"WORKFLOW_ATTACHMENT_UPLOADED", "WORKFLOW_ATTACHMENT_DELETED"}:
        file_item = files_map.get(int(getattr(log, "target_id", 0) or 0))
        filename = (
            getattr(file_item, "original_name", None)
            or getattr(file_item, "stored_name", None)
            or ""
        ).strip()
        if not filename:
            match = _AUDIT_ATTACHMENT_NAME_RE.search(raw_note)
            filename = (match.group(1).strip() if match else "")
        return f"اسم المرفق: {filename}" if filename else ""

    if action in {MENTION_ACCESS_ACTION, MENTION_ACCESS_REVOKED_ACTION}:
        match = _AUDIT_MENTION_NAME_RE.search(raw_note)
        mentioned_name = (match.group(1).strip() if match else "")
        return f"المستخدم المذكور: {mentioned_name}" if mentioned_name else ""

    note_actions = {
        "WORKFLOW_COMMENT",
        "WORKFLOW_REPLY",
        "DYNAMIC_BRANCH_SELECTED",
        # The note entered with an approval/rejection is stored on the
        # corresponding audit row.  Keep it in the activity feed as well;
        # otherwise users can see that a step was completed but not what was
        # written while completing it.
        "STEP_APPROVED",
        "STEP_REJECTED",
        "PARALLEL_SYNC_RESPONDED",
        "PARALLEL_SYNC_AUTHORIZED",
        "WORKFLOW_REOPENED_TO_STEP",
    }
    return _clean_workflow_note(raw_note) if action in note_actions else ""


@workflow_bp.route("/inbox")
@login_required
def inbox():
    """Pending steps for current user (task inbox), including delegated tasks."""
    search = (request.args.get("q") or "").strip()
    hierarchy_bypass_instance_ids: set[int] = set()

    execution = get_execution_context()

    # Work in one deliberately selected persona, never the union of the
    # delegate's and delegator's inboxes.
    actor_users = _workflow_actor_users()
    explicit_context_actor = execution.get("acting_for_user")
    actor_ids = {int(user.id) for user in actor_users if getattr(user, "id", None)}

    # SUPER_ADMIN sees all pending current steps
    q = (
        db.session.query(WorkflowRequest, WorkflowInstance, WorkflowInstanceStep)
        .join(WorkflowInstance, WorkflowInstance.request_id == WorkflowRequest.id)
        .join(WorkflowInstanceStep, WorkflowInstanceStep.instance_id == WorkflowInstance.id)
        .filter(WorkflowInstance.is_completed.is_(False))
        .filter(WorkflowInstanceStep.status == "PENDING")
        .filter(WorkflowInstanceStep.step_order == WorkflowInstance.current_step_order)
        # Attendance-delay notices have their own notification/assignment
        # screen; legacy rows must not continue to surface as generic paths.
        .filter(~_portal_workflow_scope_clause())
    )

    # Search (by id/title/description/requester email)
    if search:
        like = f"%{search}%"
        q = q.join(User, User.id == WorkflowRequest.requester_id)
        conds = [
            WorkflowRequest.title.ilike(like),
            WorkflowRequest.description.ilike(like),
            User.email.ilike(like),
        ]
        if search.isdigit():
            try:
                conds.insert(0, WorkflowRequest.id == int(search))
            except Exception:
                pass
        q = q.filter(or_(*conds))

    # The selected persona determines the inbox scope.  A super-admin account
    # working under another user's delegation must not retain its own global
    # inbox visibility in that delegated session.
    is_super = any(
        getattr(user, "has_role", lambda _role: False)("SUPER_ADMIN")
        for user in actor_users
    )
    if not is_super:
        all_clauses = []

        for u in actor_users:
            user_role_norm = _norm_role(getattr(u, 'role', '') or '')
            role_variants = _role_variants(getattr(u, 'role', '') or '')

            clauses = [
                # USER
                db.and_(
                    WorkflowInstanceStep.approver_kind == "USER",
                    WorkflowInstanceStep.approver_user_id == u.id,
                ),
                # ROLE
                db.and_(
                    WorkflowInstanceStep.approver_kind == "ROLE",
                    or_(*[WorkflowInstanceStep.approver_role.ilike(v) for v in role_variants]) if role_variants else WorkflowInstanceStep.approver_role.ilike(u.role),
                ),
                # DEPARTMENT (رئيس دائرة)
                db.and_(
                    WorkflowInstanceStep.approver_kind == "DEPARTMENT",
                    WorkflowInstanceStep.approver_department_id == u.department_id,
                    user_role_norm == "dept_head",
                ),
            ]

            # DIRECTORATE (رئيس إدارة)
            if user_role_norm in ("directorate_head", "directorate_deputy"):
                dir_id = _get_effective_directorate_id(u)
                if dir_id:
                    clauses.append(
                        db.and_(
                            WorkflowInstanceStep.approver_kind == "DIRECTORATE",
                            WorkflowInstanceStep.approver_directorate_id == int(dir_id),
                        )
                    )



            org_node_manager_exists = (
                db.session.query(OrgNodeManager.id)
                .filter(
                    OrgNodeManager.node_id == WorkflowInstanceStep.approver_org_node_id,
                    or_(
                        OrgNodeManager.manager_user_id == u.id,
                        OrgNodeManager.deputy_user_id == u.id,
                    ),
                )
                .exists()
            )
            clauses.append(
                db.and_(
                    WorkflowInstanceStep.approver_kind == "ORG_NODE",
                    org_node_manager_exists,
                )
            )

            # COMMITTEE (sequential steps): show request if user is a member of the committee for this step.
            # Note: PARALLEL_SYNC committee steps are already covered by WorkflowStepTask exists-clause below.
            try:
                cm_role_vars = role_variants
                committee_member_exists = (
                    db.session.query(CommitteeAssignee.id)
                    .filter(
                        CommitteeAssignee.committee_id == WorkflowInstanceStep.approver_committee_id,
                        CommitteeAssignee.is_active.is_(True),
                        db.or_(
                            db.and_(CommitteeAssignee.kind == "USER", CommitteeAssignee.user_id == u.id),
                            db.and_(
                                CommitteeAssignee.kind == "ROLE",
                                db.or_(*[CommitteeAssignee.role.ilike(v) for v in (cm_role_vars or [])]) if (cm_role_vars or []) else CommitteeAssignee.role.ilike(getattr(u, "role", "")),
                            ),
                        ),
                        db.or_(
                            WorkflowInstanceStep.committee_delivery_mode.is_(None),
                            WorkflowInstanceStep.committee_delivery_mode.in_(["Committee_ALL", "COMMITTEE_ALL"]),
                            db.and_(
                                WorkflowInstanceStep.committee_delivery_mode.in_(["Committee_CHAIR", "COMMITTEE_CHAIR"]),
                                CommitteeAssignee.member_role.ilike("CHAIR"),
                            ),
                            db.and_(
                                WorkflowInstanceStep.committee_delivery_mode.in_(["Committee_SECRETARY", "COMMITTEE_SECRETARY"]),
                                CommitteeAssignee.member_role.ilike("SECRETARY"),
                            ),
                            db.and_(
                                WorkflowInstanceStep.committee_delivery_mode.in_(["Committee_MEMBERS", "COMMITTEE_MEMBERS"]),
                                db.or_(
                                    CommitteeAssignee.member_role.is_(None),
                                    ~CommitteeAssignee.member_role.ilike("CHAIR"),
                                ),
                            ),
                        ),
                    )
                    .exists()
                )
                clauses.append(
                    db.and_(
                        WorkflowInstanceStep.approver_kind == "COMMITTEE",
                        committee_member_exists,
                    )
                )
            except Exception:
                pass
            all_clauses.extend(clauses)
        # ✅ PARALLEL_SYNC tasks: if I am one of the parallel assignees (StepTask PENDING),
        # show the request in my inbox even if I'm not the primary approver target.
        try:
            actor_ids = [int(getattr(u, "id", 0)) for u in (actor_users or []) if getattr(u, "id", None)]
            if actor_ids:
                pending_parallel_exists = (
                    db.session.query(WorkflowStepTask.id)
                    .filter(
                        WorkflowStepTask.instance_id == WorkflowInstance.id,
                        WorkflowStepTask.step_order == WorkflowInstance.current_step_order,
                        WorkflowStepTask.assignee_user_id.in_(actor_ids),
                        WorkflowStepTask.status == "PENDING",
                    )
                    .exists()
                )
                all_clauses.append(pending_parallel_exists)
        except Exception:
            pass

        if all_clauses:
            q = q.filter(or_(*all_clauses))
        else:
            # No clauses -> no results
            q = q.filter(db.text("1=0"))

    requested_inbox_page = max(1, request.args.get("page", type=int, default=1))
    try:
        inbox_per_page = max(
            10,
            min(int(current_app.config.get("WORKFLOW_INBOX_PAGE_SIZE", 25)), 100),
        )
    except (TypeError, ValueError):
        inbox_per_page = 25

    # The super-admin query already represents the complete Workflow inbox:
    # unlike personal inboxes it needs neither mention expansion nor dynamic
    # hierarchy-bypass discovery.  Paginate that result in SQL so loading page
    # 2 does not hydrate and permission-snapshot every pending request first.
    database_paginated = bool(
        is_super
        and execution.get("execution_context") == "SELF"
        and _is_admin(_workflow_actor())
    )
    if database_paginated:
        workflow_total = int(q.order_by(None).count())
        inbox_pages = max(1, (workflow_total + inbox_per_page - 1) // inbox_per_page)
        inbox_page = min(requested_inbox_page, inbox_pages)
        inbox_start = (inbox_page - 1) * inbox_per_page
        rows = (
            q.order_by(WorkflowRequest.id.desc())
            .offset(inbox_start)
            .limit(inbox_per_page)
            .all()
        )
    else:
        rows = q.order_by(WorkflowRequest.id.desc()).all()

    if actor_ids and not database_paginated:
        pending_mention_rows = (
            db.session.query(WorkflowRequest, WorkflowInstance, WorkflowInstanceStep)
            .join(WorkflowInstance, WorkflowInstance.request_id == WorkflowRequest.id)
            .join(WorkflowInstanceStep, WorkflowInstanceStep.instance_id == WorkflowInstance.id)
            .join(
                WorkflowStepTask,
                db.and_(
                    WorkflowStepTask.instance_id == WorkflowInstance.id,
                    WorkflowStepTask.assignee_user_id.in_(actor_ids),
                    WorkflowStepTask.status == "PENDING",
                    _mention_task_note_filter(),
                ),
            )
            .filter(WorkflowInstanceStep.step_order == WorkflowInstance.current_step_order)
            .all()
        )
        existing_instance_ids = {int(inst.id) for _req, inst, _step in rows}
        for mention_row in pending_mention_rows:
            if int(mention_row[1].id) not in existing_instance_ids:
                rows.append(mention_row)
                existing_instance_ids.add(int(mention_row[1].id))
        rows.sort(key=lambda row: int(row[0].id), reverse=True)

    dynamic_rows = []
    if not is_super:
        dynamic_query = (
            db.session.query(WorkflowRequest, WorkflowInstance)
            .join(WorkflowInstance, WorkflowInstance.request_id == WorkflowRequest.id)
            .filter(
                WorkflowInstance.template_id.is_(None),
                WorkflowInstance.is_completed.is_(False),
            )
        )
        if search:
            dynamic_like = f"%{search}%"
            dynamic_conditions = [
                WorkflowRequest.title.ilike(dynamic_like),
                WorkflowRequest.description.ilike(dynamic_like),
                User.email.ilike(dynamic_like),
            ]
            if search.isdigit():
                dynamic_conditions.insert(0, WorkflowRequest.id == int(search))
            dynamic_query = (
                dynamic_query
                .join(User, User.id == WorkflowRequest.requester_id)
                .filter(or_(*dynamic_conditions))
            )
        dynamic_rows = dynamic_query.order_by(WorkflowInstance.id.desc()).all()

    inbox_access_snapshot = load_workflow_access_snapshot(
        [
            *(req for req, _inst, _step in rows),
            *(req for req, _inst in dynamic_rows),
        ],
        actor_users,
        mention_access_action=MENTION_ACCESS_ACTION,
        mention_access_revoked_action=MENTION_ACCESS_REVOKED_ACTION,
        retained_follower_actions=(
            HIERARCHY_BYPASS_FOLLOWER_ACTION,
            ASSISTANT_SECRETARY_REDIRECT_FOLLOWER_ACTION,
            WORKFLOW_CYCLE_FOLLOWER_ACTION,
            WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION,
        ),
        mention_task_notes=MENTION_TASK_NOTES,
        mention_task_prefix=MENTION_TASK_NOTE,
    )

    if dynamic_rows:
        existing_instance_ids = {int(inst.id) for _req, inst, _step in rows}
        for dynamic_request, dynamic_instance in dynamic_rows:
            if int(dynamic_instance.id) in existing_instance_ids:
                continue
            instance_steps = inbox_access_snapshot.steps_by_instance.get(
                int(dynamic_instance.id),
                [],
            )
            prior_decider_ids = inbox_access_snapshot.decided_users_by_instance.get(
                int(dynamic_instance.id),
                set(),
            )
            bypass_actor_users = [
                actor_user
                for actor_user in actor_users
                if int(getattr(actor_user, "id", 0) or 0) not in prior_decider_ids
            ]
            if not bypass_actor_users:
                continue
            if not resolve_hierarchy_bypass_step(
                dynamic_instance,
                [int(actor_user.id) for actor_user in bypass_actor_users],
                instance_steps=instance_steps,
                can_actor_act=lambda candidate: any(
                    inbox_access_snapshot.can_act(actor_user, candidate)
                    for actor_user in bypass_actor_users
                ),
            ):
                continue
            current_dynamic_step = inbox_access_snapshot.current_step_for(dynamic_instance)
            if (
                not current_dynamic_step
                or (current_dynamic_step.status or "").strip().upper() != "PENDING"
            ):
                continue
            rows.append((dynamic_request, dynamic_instance, current_dynamic_step))
            existing_instance_ids.add(int(dynamic_instance.id))
            hierarchy_bypass_instance_ids.add(int(dynamic_instance.id))

        rows.sort(key=lambda row: int(row[0].id), reverse=True)

    actor_super_admin_ids = set()
    for actor_user in actor_users:
        try:
            if (
                execution.get("execution_context") != "SELF"
                and explicit_context_actor
                and int(actor_user.id) == int(explicit_context_actor.id)
            ):
                continue
            if actor_user.has_role("SUPER_ADMIN"):
                actor_super_admin_ids.add(int(actor_user.id))
        except Exception:
            pass
    rows = [
        (req, inst, step)
        for req, inst, step in rows
        if _actor_context_can_view_request_from_snapshot(
            req,
            actor_users,
            inbox_access_snapshot,
            actor_super_admin_ids,
        )
    ]

    if execution.get("execution_context") != "SELF":
        rows = [
            (req, inst, step)
            for req, inst, step in rows
            if can_execute_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        ]

    # PARALLEL_SYNC: if the step is still pending but the current user already responded/bypassed,
    # hide it from their inbox (it will remain for other pending assignees).
    if not _is_admin(_workflow_actor()):
        actor_ids = [int(u.id) for u in (actor_users or []) if getattr(u, "id", None)]
        if actor_ids:
            filtered = []
            for req, inst, step in rows:
                try:
                    if (getattr(step, "mode", "") or "").strip().upper() == "PARALLEL_SYNC":
                        pending = bool(
                            set(actor_ids).intersection(
                                inbox_access_snapshot.pending_task_users_by_step.get(
                                    (int(inst.id), int(step.step_order)),
                                    set(),
                                )
                            )
                        )
                        if not pending:
                            continue
                except Exception:
                    # If anything goes wrong, keep the row (better than hiding it)
                    pass
                filtered.append((req, inst, step))
            rows = filtered

    if not database_paginated:
        workflow_total = len(rows)
        inbox_pages = max(1, (workflow_total + inbox_per_page - 1) // inbox_per_page)
        inbox_page = min(requested_inbox_page, inbox_pages)
        inbox_start = (inbox_page - 1) * inbox_per_page
        rows = rows[inbox_start:inbox_start + inbox_per_page]
    new_request_ids = unopened_workflow_request_ids(
        current_user.id,
        {
            int(req.id): int(getattr(inst, "current_step_order", 0) or 0)
            for req, inst, _step in rows
        },
    )

    corr_tasks = _correspondence_inbox_tasks(actor_users, search)
    request_summaries = _workflow_user_summaries(rows)
    for req, inst, step in rows:
        summary = request_summaries[req.id]
        if inbox_access_snapshot.pending_mentions(inst.id).intersection(actor_ids):
            summary["waiting_for"] = "بانتظار متابعتك عبر المنشن"

    movement_tasks = []
    try:
        from models import TransportPermit
        from portal.transport import _can_process_movement

        movement_tasks = [
            permit for permit in (
                TransportPermit.query
                .filter(TransportPermit.status == "SUBMITTED", TransportPermit.is_deleted.is_(False))
                .order_by(TransportPermit.created_at.desc())
                .all()
            )
            if _can_process_movement(permit)
        ]
    except Exception:
        movement_tasks = []

    supply_tasks = []
    try:
        from models import InvEmployeeRequest
        from portal.supply_requests import _can_process

        supply_tasks = [
            supply_request for supply_request in (
                InvEmployeeRequest.query
                .filter(InvEmployeeRequest.status == "SUBMITTED")
                .order_by(InvEmployeeRequest.created_at.desc())
                .all()
            )
            if _can_process(supply_request)
        ]
    except Exception:
        supply_tasks = []
    

    # --- Circulars (last 5) ---
    last_circulars = []
    try:
        last_circulars = (visible_circulars_query(PortalCircular.query, current_user)
                          .order_by(PortalCircular.created_at.desc(), PortalCircular.id.desc())
                          .limit(5)
                          .all())
    except Exception:
        last_circulars = []

    return render_template(
        "workflow/inbox.html",
        rows=rows,
        corr_tasks=corr_tasks,
        q=search,
        last_circulars=last_circulars,
        request_summaries=request_summaries,
        new_request_ids=new_request_ids,
        workflow_total=workflow_total,
        inbox_page=inbox_page,
        inbox_pages=inbox_pages,
        inbox_per_page=inbox_per_page,
        inbox_first_item=(inbox_start + 1) if workflow_total else 0,
        inbox_last_item=min(inbox_start + len(rows), workflow_total),
        hierarchy_bypass_instance_ids=hierarchy_bypass_instance_ids,
        movement_tasks=movement_tasks,
        supply_tasks=supply_tasks,
    )


_WORKFLOW_DASHBOARD_QUEUES = {
    "my_action": "بانتظار إجرائي",
    "created": "طلباتي",
    "following": "أتابعها",
    "in_progress": "قيد الإجراء",
    "completed": "المكتملة",
    "returned": "المعادة / المرفوضة",
    "correspondence": "قادمة من الصادر والوارد",
    "overdue": "متأخرة عندي",
}
_WORKFLOW_DASHBOARD_ALL_QUEUE = "all"
_WORKFLOW_DASHBOARD_ALL_LABEL = "جميع المسارات"


@workflow_bp.route("/work")
@login_required
@perm_required("WORKFLOW_DASHBOARD_READ")
def work_dashboard():
    """Procedural Workflow dashboard for tasks, tracking, and correspondence."""
    selected_queue = (request.args.get("queue") or "my_action").strip().lower()
    if selected_queue not in {*_WORKFLOW_DASHBOARD_QUEUES, _WORKFLOW_DASHBOARD_ALL_QUEUE}:
        selected_queue = "my_action"
    search = (request.args.get("q") or "").strip()
    selected_assignee_id = request.args.get("assignee_id", type=int)
    if selected_assignee_id is not None and selected_assignee_id <= 0:
        selected_assignee_id = None
    selected_assignee = (
        db.session.get(User, selected_assignee_id)
        if selected_assignee_id else None
    )
    if selected_assignee is None:
        selected_assignee_id = None
    elif selected_queue == "my_action":
        # Selecting an employee means "their pending work", not the signed-in
        # actor's personal queue.  Other queue cards (for example overdue)
        # remain available when the user wants an additional restriction.
        selected_queue = _WORKFLOW_DASHBOARD_ALL_QUEUE

    execution = get_execution_context()
    actor_users = _workflow_actor_users()
    explicit_context_actor = execution.get("acting_for_user")
    actor_ids = {int(user.id) for user in actor_users if getattr(user, "id", None)}

    qry = WorkflowRequest.query.order_by(WorkflowRequest.id.desc())
    # Keep attendance-delay paths out of the main Masar dashboard.  They have
    # their own tracking entry point under the portal navigation.
    qry = qry.filter(~_portal_workflow_scope_clause())
    if search:
        like = f"%{search}%"
        conditions = [
            WorkflowRequest.title.ilike(like),
            WorkflowRequest.description.ilike(like),
        ]
        if search.isdigit():
            conditions.append(WorkflowRequest.id == int(search))
        qry = qry.filter(or_(*conditions))

    try:
        scan_limit = max(
            100,
            min(int(current_app.config.get("WORKFLOW_DASHBOARD_SCAN_LIMIT", 1500)), 5000),
        )
    except (TypeError, ValueError):
        scan_limit = 1500
    requests = qry.limit(scan_limit).all()
    access_snapshot = load_workflow_access_snapshot(
        requests,
        actor_users,
        mention_access_action=MENTION_ACCESS_ACTION,
        mention_access_revoked_action=MENTION_ACCESS_REVOKED_ACTION,
        retained_follower_actions=(
            HIERARCHY_BYPASS_FOLLOWER_ACTION,
            ASSISTANT_SECRETARY_REDIRECT_FOLLOWER_ACTION,
            WORKFLOW_CYCLE_FOLLOWER_ACTION,
            WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION,
        ),
        mention_task_notes=MENTION_TASK_NOTES,
        mention_task_prefix=MENTION_TASK_NOTE,
    )
    correspondence_contexts = load_dashboard_correspondence_contexts(requests)
    actor_super_admin_ids = set()
    for actor_user in actor_users:
        try:
            if (
                execution.get("execution_context") != "SELF"
                and explicit_context_actor
                and int(actor_user.id) == int(explicit_context_actor.id)
            ):
                continue
            if actor_user.has_role("SUPER_ADMIN"):
                actor_super_admin_ids.add(int(actor_user.id))
        except Exception:
            pass

    assignee_ids_by_signature = {}

    def _current_step_assignee_ids(step, instance) -> list[int]:
        """Return employees who still have to act on the current step."""
        if not step or (step.status or "").strip().upper() != "PENDING":
            return []

        mentioned_user_ids = access_snapshot.pending_mentions(
            getattr(instance, "id", None)
        )
        if (step.mode or "").strip().upper() == "PARALLEL_SYNC" and instance:
            assignee_ids = access_snapshot.pending_task_users_by_step.get(
                (int(instance.id), int(step.step_order)),
                set(),
            )
        else:
            signature = (
                (step.approver_kind or "").strip().upper(),
                step.approver_user_id,
                (step.approver_role or "").strip().casefold(),
                step.approver_department_id,
                step.approver_directorate_id,
                step.approver_unit_id,
                step.approver_section_id,
                step.approver_division_id,
                step.approver_org_node_id,
                step.approver_committee_id,
                (step.committee_delivery_mode or "").strip().upper(),
            )
            if signature not in assignee_ids_by_signature:
                try:
                    assignee_ids_by_signature[signature] = resolve_step_approver_user_ids(step)
                except Exception:
                    assignee_ids_by_signature[signature] = []
            assignee_ids = assignee_ids_by_signature[signature]

        return list(dict.fromkeys([
            *assignee_ids,
            *sorted(mentioned_user_ids),
        ]))

    rows = []
    now = datetime.utcnow()
    for req in requests:
        if (
            execution.get("execution_context") != "SELF"
            and not can_execute_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        ):
            continue
        if not _actor_context_can_view_request_from_snapshot(
            req,
            actor_users,
            access_snapshot,
            actor_super_admin_ids,
        ):
            continue
        inst = access_snapshot.instance_for(req.id)
        current_step = access_snapshot.current_step_for(inst)
        current_step_assignee_ids = _current_step_assignee_ids(current_step, inst)

        mentioned_task_user_ids = access_snapshot.pending_mentions(getattr(inst, "id", None))
        mentioned_task_for_actor = bool(actor_ids.intersection(mentioned_task_user_ids))

        current_step_pending_task_users = set()
        if current_step and inst:
            current_step_pending_task_users = access_snapshot.pending_task_users_by_step.get(
                (int(inst.id), int(current_step.step_order)),
                set(),
            )
        current_step_needs_action = bool(
            current_step
            and current_step.status == "PENDING"
            and (
                any(access_snapshot.can_act(user, current_step) for user in actor_users)
                or bool(actor_ids.intersection(current_step_pending_task_users))
            )
        )
        needs_action = bool(
            current_step
            and current_step.status == "PENDING"
            and any(access_snapshot.can_act(user, current_step) for user in actor_users)
        )
        needs_action = needs_action or mentioned_task_for_actor
        follower_ids = access_snapshot.follower_ids(req.id)
        overdue = bool(
            current_step
            and current_step.status == "PENDING"
            and current_step_needs_action
            and current_step.due_at
            and current_step.due_at < now
        )
        corr_source = correspondence_contexts.get(int(req.id))
        rows.append({
            "req": req,
            "inst": inst,
            "step": current_step,
            "step_assignee_details": [],
            "step_assignee_overflow": 0,
            "template": None,
            "requester": None,
            "needs_action": needs_action,
            "mentioned_task_for_actor": mentioned_task_for_actor,
            "created": int(req.requester_id or 0) == int(_workflow_actor().id),
            "following": bool(actor_ids.intersection(follower_ids)),
            "in_progress": (req.status or "").upper() == "IN_PROGRESS",
            "completed": (req.status or "").upper() in {"APPROVED", "CLOSED"},
            "closed": (req.status or "").upper() == "CLOSED",
            "returned": (req.status or "").upper() == "REJECTED",
            "correspondence": bool(corr_source),
            "corr_source": corr_source,
            "overdue": overdue,
            "assignee_ids": set(current_step_assignee_ids),
        })

    def matches(row: dict, queue: str) -> bool:
        if selected_assignee_id and selected_assignee_id not in row["assignee_ids"]:
            return False
        if queue == _WORKFLOW_DASHBOARD_ALL_QUEUE:
            return True
        return {
            "my_action": row["needs_action"],
            "created": row["created"],
            "following": row["following"],
            "in_progress": row["in_progress"],
            "completed": row["completed"],
            "returned": row["returned"],
            "correspondence": row["correspondence"],
            "overdue": row["overdue"],
        }.get(queue, False)

    counts = {
        queue: sum(1 for row in rows if matches(row, queue))
        for queue in _WORKFLOW_DASHBOARD_QUEUES
    }
    counts[_WORKFLOW_DASHBOARD_ALL_QUEUE] = sum(
        1 for row in rows if matches(row, _WORKFLOW_DASHBOARD_ALL_QUEUE)
    )
    filtered = [row for row in rows if matches(row, selected_queue)]
    page = max(1, request.args.get("page", type=int, default=1))
    try:
        per_page = max(
            10,
            min(int(current_app.config.get("WORKFLOW_DASHBOARD_PAGE_SIZE", 50)), 100),
        )
    except (TypeError, ValueError):
        per_page = 50
    total = len(filtered)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    start = (page - 1) * per_page
    page_rows = filtered[start:start + per_page]
    new_badge_rows = [
        row
        for row in page_rows
        if workflow_request_can_be_new(row["req"].status)
    ]
    new_request_ids = unopened_workflow_request_ids(
        current_user.id,
        {
            int(row["req"].id): int(
                getattr(row.get("inst"), "current_step_order", 0) or 0
            )
            for row in new_badge_rows
        },
    )
    for row in page_rows:
        row["is_new"] = int(row["req"].id) in new_request_ids

    try:
        assignee_preview_limit = max(
            2,
            min(int(current_app.config.get("WORKFLOW_DASHBOARD_ASSIGNEE_PREVIEW_LIMIT", 8)), 20),
        )
    except (TypeError, ValueError):
        assignee_preview_limit = 8

    page_user_ids = {
        int(row["req"].requester_id)
        for row in page_rows
        if row["req"].requester_id
    }
    template_ids = {
        int(row["inst"].template_id)
        for row in page_rows
        if row["inst"] and row["inst"].template_id
    }
    for row in page_rows:
        assignee_ids = list(row.get("assignee_ids") or [])

        row["step_assignee_overflow"] = max(0, len(assignee_ids) - assignee_preview_limit)
        preview_ids = assignee_ids[:assignee_preview_limit]
        if (
            selected_assignee_id
            and selected_assignee_id in assignee_ids
            and selected_assignee_id not in preview_ids
            and preview_ids
        ):
            preview_ids[-1] = selected_assignee_id
        row["_step_assignee_ids"] = preview_ids
        page_user_ids.update(row["_step_assignee_ids"])
        if selected_assignee_id and selected_assignee_id in assignee_ids:
            page_user_ids.add(selected_assignee_id)

    page_users = (
        User.query.filter(User.id.in_(page_user_ids)).all()
        if page_user_ids else []
    )
    page_user_map = {int(user.id): user for user in page_users}
    template_map = {
        int(template.id): template
        for template in (
            WorkflowTemplate.query.filter(WorkflowTemplate.id.in_(template_ids)).all()
            if template_ids else []
        )
    }
    hierarchy_position_cache = {}
    current_committee_summaries = build_committee_summaries(
        committee_ids=(
            row["step"].approver_committee_id
            for row in page_rows
            if row["step"]
            and (row["step"].approver_kind or "").strip().upper() == "COMMITTEE"
            and row["step"].approver_committee_id
        )
    )
    for row in page_rows:
        req = row["req"]
        instance = row["inst"]
        step = row["step"]
        mentioned_user_ids = access_snapshot.pending_mentions(
            getattr(instance, "id", None)
        )
        row["requester"] = page_user_map.get(int(req.requester_id or 0))
        row["template"] = (
            template_map.get(int(instance.template_id))
            if instance and instance.template_id else None
        )
        step_assignees = [
            page_user_map[user_id]
            for user_id in row.pop("_step_assignee_ids", [])
            if user_id in page_user_map
        ]
        step_assignee_details = []
        for assignee in step_assignees:
            hierarchy_key = (
                int(assignee.id),
                int(step.approver_org_node_id or 0) if step else 0,
                (step.routing_node_label or "") if step else "",
            )
            if hierarchy_key not in hierarchy_position_cache:
                hierarchy_position_cache[hierarchy_key] = hierarchy_position_label(
                    assignee,
                    routing_node_label=step.routing_node_label if step else None,
                    org_node_id=step.approver_org_node_id if step else None,
                )
            step_assignee_details.append({
                "user": assignee,
                "hierarchy_position": hierarchy_position_cache[hierarchy_key],
                "via_mention": int(assignee.id) in mentioned_user_ids,
            })
        row["step_assignee_details"] = step_assignee_details
        row["committee_summary"] = (
            current_committee_summaries.get(int(step.approver_committee_id))
            if step
            and (step.approver_kind or "").strip().upper() == "COMMITTEE"
            and step.approver_committee_id
            else None
        )

    return render_template(
        "workflow/work_dashboard.html",
        rows=page_rows,
        counts=counts,
        queue_labels={
            **_WORKFLOW_DASHBOARD_QUEUES,
            _WORKFLOW_DASHBOARD_ALL_QUEUE: _WORKFLOW_DASHBOARD_ALL_LABEL,
        },
        queue_cards=_WORKFLOW_DASHBOARD_QUEUES,
        selected_queue=selected_queue,
        q=search,
        assignee_users=(
            User.query
            .order_by(User.name.asc(), User.username.asc(), User.email.asc(), User.id.asc())
            .all()
        ),
        selected_assignee_id=selected_assignee_id,
        selected_assignee=selected_assignee,
        total=total,
        page=page,
        pages=pages,
    )


@workflow_bp.route("/reports")
@login_required
@perm_required("WORKFLOW_REPORTS_READ")
def workflow_reports():
    """Report catalog for Masar, ready for additional report cards."""
    legacy_query = {
        key: value
        for key in ("q", "status", "user_id", "page")
        if (value := request.args.get(key)) not in (None, "")
    }
    if legacy_query:
        return redirect(url_for("workflow.workflow_employee_paths_report", **legacy_query))
    can_manage_email = current_user.has_perm("WORKFLOW_REPORTS_EMAIL_MANAGE")
    email_config = get_report_email_config() if can_manage_email else None
    return render_template(
        "workflow/reports_index.html",
        can_manage_email=can_manage_email,
        email_config=email_config,
    )


@workflow_bp.route("/reports/employee-workflow")
@login_required
@perm_required("WORKFLOW_REPORTS_READ")
def workflow_employee_paths_report():
    """Employee workload and workflow-opening report for Masar."""
    search = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "").strip().upper()
    selected_user_id = request.args.get("user_id", type=int)
    page = request.args.get("page", type=int, default=1)

    report = build_employee_workflow_report(
        current_user,
        search=search,
        status=status,
        selected_user_id=selected_user_id,
        page=page,
        per_page=50,
    )
    return render_template(
        "workflow/reports.html",
        q=search,
        status=status,
        selected_user_id=selected_user_id,
        **report,
    )


@workflow_bp.route("/reports/open-approvals")
@login_required
@perm_required("WORKFLOW_REPORTS_READ")
def workflow_open_approvals_report():
    """Open approvals across Portal requests, inventory, and achievements."""
    search = (request.args.get("q") or "").strip()
    category = (request.args.get("category") or "").strip().upper()
    page = request.args.get("page", type=int, default=1)

    report = build_open_approval_report(
        current_user,
        search=search,
        category=category,
        page=page,
        per_page=50,
    )
    return render_template(
        "workflow/open_approvals_report.html",
        q=search,
        **report,
    )


@workflow_bp.route("/reports/actual-attendance")
@login_required
@perm_required("WORKFLOW_REPORTS_READ")
def workflow_actual_attendance_report():
    """Weekly matrix built from the actual daily attendance table."""
    ensure_actual_attendance_report_mapping()
    report = build_actual_attendance_report(request.args.get("week_start"))
    return render_template("workflow/actual_attendance_report.html", **report)


@workflow_bp.route("/reports/actual-attendance/mapping", methods=["GET", "POST"])
@login_required
@perm_required("WORKFLOW_REPORTS_READ")
def workflow_actual_attendance_mapping():
    """Manage the independent printed-report placement of employees."""

    ensure_actual_attendance_report_mapping()
    ensure_actual_attendance_report_mapping_tables()
    users = (
        User.query
        .join(EmployeeFile, EmployeeFile.user_id == User.id)
        .order_by(User.name.asc(), User.email.asc(), User.id.asc())
        .all()
    )
    valid_user_ids = {int(user.id) for user in users if getattr(user, "id", None)}

    if request.method == "POST":
        try:
            db.session.query(AttendanceReportAssignment).delete(synchronize_session=False)
            for user in users:
                user_id = int(user.id)
                if request.form.get(f"hide_{user_id}") == "1":
                    db.session.add(
                        AttendanceReportAssignment(
                            user_id=user_id,
                            group_key=REPORT_HIDDEN_GROUP_KEY,
                            sort_order=0,
                        )
                    )
                    continue
                selected = {
                    value
                    for value in request.form.getlist(f"groups_{user_id}")
                    if value in {key for key, _label in DISPLAY_REPORT_GROUPS}
                }
                for sort_order, group_key in enumerate(
                    key for key, _label in DISPLAY_REPORT_GROUPS if key in selected
                ):
                    db.session.add(
                        AttendanceReportAssignment(
                            user_id=user_id,
                            group_key=group_key,
                            sort_order=sort_order,
                        )
                    )
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash("تعذر حفظ ربط الأشخاص بالفئات.", "danger")
        else:
            flash("تم حفظ ربط الأشخاص بالفئات.", "success")
        return redirect(url_for("workflow.workflow_actual_attendance_mapping"))

    try:
        assignments = (
            AttendanceReportAssignment.query
            .filter(AttendanceReportAssignment.user_id.in_(valid_user_ids or {-1}))
            .order_by(
                AttendanceReportAssignment.user_id.asc(),
                AttendanceReportAssignment.sort_order.asc(),
                AttendanceReportAssignment.id.asc(),
            )
            .all()
        )
    except (OperationalError, ProgrammingError):
        # Keep the mapping page usable while an older deployment is catching
        # up with the additive report-assignment table.
        db.session.rollback()
        assignments = []
        flash("تعذر قراءة الربط المحفوظ؛ سيتم عرض الصفحة بالتصنيف الافتراضي.", "warning")
    assignments_by_user = {}
    for assignment in assignments:
        assignments_by_user.setdefault(int(assignment.user_id), set()).add(assignment.group_key)
    return render_template(
        "workflow/actual_attendance_mapping.html",
        users=users,
        report_groups=DISPLAY_REPORT_GROUPS,
        report_hidden_key=REPORT_HIDDEN_GROUP_KEY,
        assignments_by_user=assignments_by_user,
    )


@workflow_bp.route("/reports/email-settings", methods=["GET", "POST"])
@login_required
@perm_required("WORKFLOW_REPORTS_EMAIL_MANAGE")
def workflow_report_email_settings():
    """Configure, send, and inspect Masar workflow report emails."""
    if request.method == "POST":
        action = (request.form.get("action") or "save").strip().lower()
        if action in {"send_now", "test"}:
            try:
                result = send_workflow_report_email_now(current_user)
                flash(
                    f"تم إرسال تقرير مسار عند الطلب إلى {result['recipients']} مستلم/مستلمين.",
                    "success",
                )
            except Exception as exc:
                db.session.rollback()
                flash(f"تعذر إرسال تقرير مسار: {exc}", "danger")
            return redirect(url_for("workflow.workflow_report_email_settings"))

        payload = {
            "enabled": request.form.get("enabled"),
            "send_times": request.form.getlist("send_times"),
            "send_time": request.form.get("send_time"),
            "frequency": request.form.get("frequency"),
            "interval_days": request.form.get("interval_days"),
            "weekdays": request.form.getlist("weekdays"),
            "skip_weekly_holidays": request.form.get("skip_weekly_holidays"),
            "skip_official_holidays": request.form.get("skip_official_holidays"),
            "excluded_dates": request.form.get("excluded_dates"),
            "recipient_user_ids": request.form.getlist("recipient_user_ids"),
            "recipient_emails": request.form.get("recipient_emails"),
            "start_date": request.form.get("start_date"),
            "include_details": request.form.get("include_details"),
            "include_open_approvals": request.form.get("include_open_approvals"),
            "viewer_user_id": current_user.id,
        }
        try:
            save_report_email_config(payload)
            db.session.add(AuditLog(
                user_id=current_user.id,
                action="WORKFLOW_REPORTS_EMAIL_SETTINGS_UPDATE",
                note=(
                    f"enabled={bool(payload.get('enabled'))}; "
                    f"frequency={payload.get('frequency')}; "
                    f"times={','.join(payload.get('send_times') or [payload.get('send_time') or ''])}"
                ),
                target_type="SYSTEM_SETTING",
                created_at=datetime.utcnow(),
            ))
            db.session.commit()
            flash("تم حفظ إعدادات إرسال تقارير مسار.", "success")
        except Exception as exc:
            db.session.rollback()
            flash(f"تعذر حفظ إعدادات الإرسال: {exc}", "danger")
        return redirect(url_for("workflow.workflow_report_email_settings"))

    config = get_report_email_config()
    try:
        delivery_history = (
            WorkflowReportEmailDelivery.query
            .filter_by(report_key="EMPLOYEE_WORKFLOW")
            .order_by(
                WorkflowReportEmailDelivery.created_at.desc(),
                WorkflowReportEmailDelivery.id.desc(),
            )
            .limit(100)
            .all()
        )
    except Exception:
        db.session.rollback()
        delivery_history = []
    users = (
        User.query
        .filter(User.email.isnot(None))
        .order_by(func.coalesce(User.name, User.email).asc(), User.id.asc())
        .all()
    )
    weekdays = [
        (0, "الاثنين"),
        (1, "الثلاثاء"),
        (2, "الأربعاء"),
        (3, "الخميس"),
        (4, "الجمعة"),
        (5, "السبت"),
        (6, "الأحد"),
    ]
    return render_template(
        "workflow/report_email_settings.html",
        config=config,
        delivery_history=delivery_history,
        users=users,
        weekdays=weekdays,
        today=date.today().isoformat(),
    )


# =========================
# Circulars (for all users)
# =========================
@workflow_bp.route("/circulars")
@login_required
def circulars_list():
    rows = []
    try:
        rows = (visible_circulars_query(
                    PortalCircular.query,
                    current_user,
                    include_inactive_for_managers=True,
                )
                .order_by(PortalCircular.created_at.desc(), PortalCircular.id.desc())
                .limit(200)
                .all())
    except Exception:
        rows = []
    try:
        can_manage = bool(current_user.has_perm("PORTAL_CIRCULARS_MANAGE"))
    except Exception:
        can_manage = False
    return render_template(
        "workflow/circulars.html",
        rows=rows,
        can_manage=can_manage,
    )


@workflow_bp.route("/circulars/<int:circular_id>")
@login_required
def circulars_view(circular_id: int):
    row = PortalCircular.query.get_or_404(circular_id)
    if not can_user_view_circular(row, current_user):
        abort(404)
    return render_template("workflow/circular_view.html", row=row)




@workflow_bp.route("/delayed")
@login_required
def delayed_workflows():
    """Read-only daily report for overdue paths and the viewer's pending achievements."""
    if not is_workflow_delay_summary_viewer(current_user):
        abort(403)

    now = datetime.utcnow()
    rows = [
        row
        for row in get_overdue_workflow_rows(now=now)
        if can_user_pass_confidential_workflow_gate(current_user, row["request"])
    ]

    page = max(1, request.args.get("page", type=int, default=1))
    try:
        per_page = max(
            10,
            min(int(current_app.config.get("WORKFLOW_FOLLOWING_PAGE_SIZE", 50)), 100),
        )
    except (TypeError, ValueError):
        per_page = 50

    total = len(rows)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    start = (page - 1) * per_page
    page_rows = rows[start:start + per_page]

    pending_achievements_query = HREmployeeAchievement.query.filter(
        HREmployeeAchievement.user_id == int(current_user.id),
        HREmployeeAchievement.status == "PENDING",
    )
    pending_achievement_count = pending_achievements_query.count()
    pending_achievements = (
        pending_achievements_query
        .order_by(
            HREmployeeAchievement.created_at.desc(),
            HREmployeeAchievement.id.desc(),
        )
        .limit(100)
        .all()
    )

    return render_template(
        "workflow/delayed.html",
        rows=page_rows,
        total=total,
        page=page,
        pages=pages,
        now=now,
        max_overdue_days=max(
            (int(row["overdue_days"] or 0) for row in rows),
            default=0,
        ),
        pending_achievements=pending_achievements,
        pending_achievement_count=pending_achievement_count,
        achievement_types=ACHIEVEMENT_TYPES,
        achievement_statuses=ACHIEVEMENT_STATUSES,
        previous_page_url=(
            url_for("workflow.delayed_workflows", page=page - 1)
            if page > 1 else None
        ),
        next_page_url=(
            url_for("workflow.delayed_workflows", page=page + 1)
            if page < pages else None
        ),
    )


@workflow_bp.route("/following")
@login_required
def following():
    """Requests I can follow in the main Masar workflow area."""
    return _following_page()


def _portal_workflow_scope_clause():
    """Return the SQL scope for attendance-delay workflows in the portal."""
    delay_workflow_exists = db.session.query(HRAttendanceDelayRequest.id).filter(
        HRAttendanceDelayRequest.workflow_request_id == WorkflowRequest.id,
    ).exists()
    return delay_workflow_exists


def _following_page(
    *,
    portal_only: bool = False,
    following_endpoint: str = "workflow.following",
):
    """Render the shared tracking page for Masar or the administrative portal."""
    search = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "").strip().upper()
    relation = (request.args.get("relation") or "").strip().lower()
    template_id = (request.args.get("template_id") or "").strip()
    request_type_id = (request.args.get("request_type_id") or "").strip()
    date_from = (request.args.get("date_from") or "").strip()
    date_to = (request.args.get("date_to") or "").strip()
    current_step = (request.args.get("current_step") or "").strip()
    sla_state = (request.args.get("sla_state") or "").strip().lower()
    sort = (request.args.get("sort") or "id_desc").strip().lower()
    summary_filter = (request.args.get("summary_filter") or "all").strip().lower()
    if summary_filter not in {"all", "open", "closed", "overdue"}:
        summary_filter = "all"

    def _arg_int(value):
        try:
            return int(value)
        except Exception:
            return None

    def _parse_day(value, *, end_of_day=False):
        value = (value or "").strip()
        if not value:
            return None
        try:
            dt = datetime.strptime(value, "%Y-%m-%d")
            if end_of_day:
                return dt + timedelta(days=1)
            return dt
        except Exception:
            return None

    execution = get_execution_context()
    effective_user = _workflow_actor()
    actor_users = [effective_user]
    explicit_context_actor = execution.get("acting_for_user")

    actor_ids = [int(getattr(u, "id", 0)) for u in (actor_users or []) if getattr(u, "id", None)]

    def _parallel_task_exists(*, pending_only: bool = False):
        clauses = [
            WorkflowStepTask.instance_id == WorkflowInstance.id,
        ]
        if actor_ids:
            clauses.append(WorkflowStepTask.assignee_user_id.in_(actor_ids))
        else:
            clauses.append(WorkflowStepTask.assignee_user_id == effective_user.id)
        if pending_only:
            clauses.extend([
                WorkflowStepTask.step_order == WorkflowInstance.current_step_order,
                WorkflowStepTask.status == "PENDING",
            ])
        return db.session.query(WorkflowStepTask.id).filter(*clauses).exists()

    def _committee_member_clause(user):
        user_id = int(getattr(user, "id", 0) or 0)
        if not user_id:
            return db.text("0")

        role_value = getattr(user, "role", "") or ""
        role_variants = _role_variants(role_value)
        committee_role_clause = (
            or_(*[CommitteeAssignee.role.ilike(value) for value in role_variants])
            if role_variants else CommitteeAssignee.role.ilike(role_value)
        )
        return db.session.query(CommitteeAssignee.id).filter(
            CommitteeAssignee.committee_id == WorkflowInstanceStep.approver_committee_id,
            CommitteeAssignee.is_active.is_(True),
            or_(
                db.and_(CommitteeAssignee.kind == "USER", CommitteeAssignee.user_id == user_id),
                db.and_(CommitteeAssignee.kind == "ROLE", committee_role_clause),
            ),
            or_(
                WorkflowInstanceStep.committee_delivery_mode.is_(None),
                WorkflowInstanceStep.committee_delivery_mode.in_(["Committee_ALL", "COMMITTEE_ALL"]),
                db.and_(
                    WorkflowInstanceStep.committee_delivery_mode.in_(["Committee_CHAIR", "COMMITTEE_CHAIR"]),
                    CommitteeAssignee.member_role.ilike("CHAIR"),
                ),
                db.and_(
                    WorkflowInstanceStep.committee_delivery_mode.in_(["Committee_SECRETARY", "COMMITTEE_SECRETARY"]),
                    CommitteeAssignee.member_role.ilike("SECRETARY"),
                ),
                db.and_(
                    WorkflowInstanceStep.committee_delivery_mode.in_(["Committee_MEMBERS", "COMMITTEE_MEMBERS"]),
                    db.or_(
                        CommitteeAssignee.member_role.is_(None),
                        ~CommitteeAssignee.member_role.ilike("CHAIR"),
                    ),
                ),
            ),
        ).exists()

    def _current_assignment_clause():
        clauses = []
        for u in (actor_users or []):
            uid = int(getattr(u, "id", 0) or 0)
            if not uid:
                continue

            role_value = getattr(u, "role", "") or ""
            role_norm = _norm_role(role_value)
            role_variants = _role_variants(role_value)

            clauses.append(db.and_(
                WorkflowInstanceStep.approver_kind == "USER",
                WorkflowInstanceStep.approver_user_id == uid,
            ))

            if role_variants:
                clauses.append(db.and_(
                    WorkflowInstanceStep.approver_kind == "ROLE",
                    or_(*[WorkflowInstanceStep.approver_role.ilike(v) for v in role_variants]),
                ))

            dept_id = getattr(u, "department_id", None)
            dept_manager_exists = db.session.query(OrgUnitManager.id).filter(
                OrgUnitManager.unit_type == "DEPARTMENT",
                OrgUnitManager.unit_id == WorkflowInstanceStep.approver_department_id,
                or_(OrgUnitManager.manager_user_id == uid, OrgUnitManager.deputy_user_id == uid),
            ).exists()
            dept_parts = [dept_manager_exists]
            if dept_id and role_norm == "dept_head":
                dept_parts.append(WorkflowInstanceStep.approver_department_id == int(dept_id))
            clauses.append(db.and_(
                WorkflowInstanceStep.approver_kind == "DEPARTMENT",
                or_(*dept_parts),
            ))

            dir_manager_exists = db.session.query(OrgUnitManager.id).filter(
                OrgUnitManager.unit_type == "DIRECTORATE",
                OrgUnitManager.unit_id == WorkflowInstanceStep.approver_directorate_id,
                or_(OrgUnitManager.manager_user_id == uid, OrgUnitManager.deputy_user_id == uid),
            ).exists()
            dir_parts = [dir_manager_exists]
            if role_norm in ("directorate_head", "directorate_deputy"):
                dir_id = _get_effective_directorate_id(u)
                if dir_id:
                    dir_parts.append(WorkflowInstanceStep.approver_directorate_id == int(dir_id))
            clauses.append(db.and_(
                WorkflowInstanceStep.approver_kind == "DIRECTORATE",
                or_(*dir_parts),
            ))

            for kind, unit_type, step_col in (
                ("UNIT", "UNIT", WorkflowInstanceStep.approver_unit_id),
                ("SECTION", "SECTION", WorkflowInstanceStep.approver_section_id),
                ("DIVISION", "DIVISION", WorkflowInstanceStep.approver_division_id),
            ):
                manager_exists = db.session.query(OrgUnitManager.id).filter(
                    OrgUnitManager.unit_type == unit_type,
                    OrgUnitManager.unit_id == step_col,
                    or_(OrgUnitManager.manager_user_id == uid, OrgUnitManager.deputy_user_id == uid),
                ).exists()
                clauses.append(db.and_(
                    WorkflowInstanceStep.approver_kind == kind,
                    manager_exists,
                ))

            org_node_manager_exists = db.session.query(OrgNodeManager.id).filter(
                OrgNodeManager.node_id == WorkflowInstanceStep.approver_org_node_id,
                or_(OrgNodeManager.manager_user_id == uid, OrgNodeManager.deputy_user_id == uid),
            ).exists()
            clauses.append(db.and_(
                WorkflowInstanceStep.approver_kind == "ORG_NODE",
                org_node_manager_exists,
            ))

            committee_member_exists = _committee_member_clause(u)
            clauses.append(db.and_(
                WorkflowInstanceStep.approver_kind == "COMMITTEE",
                committee_member_exists,
            ))

        if not clauses:
            return db.text("0")

        current_normal_step = db.and_(
            WorkflowInstanceStep.step_order == WorkflowInstance.current_step_order,
            WorkflowInstanceStep.status == "PENDING",
            or_(*clauses),
        )

        try:
            return or_(current_normal_step, _parallel_task_exists(pending_only=True))
        except Exception:
            return current_normal_step

    q = (
        db.session.query(WorkflowRequest, WorkflowInstance, WorkflowTemplate)
        .join(WorkflowInstance, WorkflowInstance.request_id == WorkflowRequest.id)
        .outerjoin(WorkflowTemplate, WorkflowTemplate.id == WorkflowInstance.template_id)
        .outerjoin(WorkflowInstanceStep, WorkflowInstanceStep.instance_id == WorkflowInstance.id)
        .outerjoin(User, User.id == WorkflowRequest.requester_id)
    )

    # The portal tracking view remains dedicated to attendance-delay paths.
    # The main Masar tracking view also includes them so employees and
    # workflow participants can follow the same request from either report.
    portal_scope_clause = _portal_workflow_scope_clause()
    if portal_only:
        q = q.filter(portal_scope_clause)

    # Visibility filter
    if not _is_admin(_workflow_actor()):
        decided_clause = (
            WorkflowInstanceStep.decided_by_id.in_(actor_ids)
            if actor_ids
            else (WorkflowInstanceStep.decided_by_id == effective_user.id)
        )

        try:
            parallel_involved_exists = _parallel_task_exists()
        except Exception:
            parallel_involved_exists = db.text("0")

        committee_history_clauses = [
            db.and_(
                WorkflowInstanceStep.approver_kind == "COMMITTEE",
                _committee_member_clause(user),
            )
            for user in (actor_users or [])
            if getattr(user, "id", None)
        ]
        committee_history_clause = (
            or_(*committee_history_clauses)
            if committee_history_clauses else db.text("0")
        )

        q = q.filter(
            or_(
                WorkflowRequest.requester_id.in_(actor_ids) if actor_ids else WorkflowRequest.requester_id == effective_user.id,
                decided_clause,
                parallel_involved_exists,
                committee_history_clause,
                _current_assignment_clause(),
            )
        )

    # Advanced filters
    if search:
        like = f"%{search}%"
        conds = [
            WorkflowRequest.title.ilike(like),
            WorkflowRequest.description.ilike(like),
            User.name.ilike(like),
            User.email.ilike(like),
            WorkflowTemplate.name.ilike(like),
        ]
        if "ديناميكي" in search or "هيكل" in search:
            conds.append(WorkflowInstance.template_id.is_(None))
        if search.isdigit():
            try:
                conds.insert(0, WorkflowRequest.id == int(search))
            except Exception:
                pass
        q = q.filter(or_(*conds))

    allowed_statuses = ["DRAFT", "IN_PROGRESS", "APPROVED", "REJECTED", "CLOSED"]
    if status in allowed_statuses:
        q = q.filter(WorkflowRequest.status == status)

    if template_id.lower() == "dynamic":
        q = q.filter(WorkflowInstance.template_id.is_(None))
    else:
        tid = _arg_int(template_id)
        if tid:
            q = q.filter(WorkflowInstance.template_id == tid)

    rtid = _arg_int(request_type_id)
    if rtid:
        q = q.filter(WorkflowRequest.request_type_id == rtid)

    step_no = _arg_int(current_step)
    if step_no is not None:
        q = q.filter(WorkflowInstance.current_step_order == step_no)

    start_dt = _parse_day(date_from)
    if start_dt:
        q = q.filter(WorkflowRequest.created_at >= start_dt)

    end_dt = _parse_day(date_to, end_of_day=True)
    if end_dt:
        q = q.filter(WorkflowRequest.created_at < end_dt)

    if relation == "created" and actor_ids:
        q = q.filter(WorkflowRequest.requester_id.in_(actor_ids))
    elif relation == "current":
        q = q.filter(_current_assignment_clause())
    elif relation == "decided" and actor_ids:
        q = q.filter(WorkflowInstanceStep.decided_by_id.in_(actor_ids))
    elif relation == "parallel" and actor_ids:
        try:
            q = q.filter(_parallel_task_exists())
        except Exception:
            pass

    sort_map = {
        "id_asc": WorkflowRequest.id.asc(),
        "id_desc": WorkflowRequest.id.desc(),
        "created_asc": WorkflowRequest.created_at.asc(),
        "created_desc": WorkflowRequest.created_at.desc(),
        "title_asc": WorkflowRequest.title.asc(),
        "status_asc": WorkflowRequest.status.asc(),
        "step_asc": WorkflowInstance.current_step_order.asc(),
        "step_desc": WorkflowInstance.current_step_order.desc(),
    }
    order_expr = sort_map.get(sort, WorkflowRequest.id.desc())

    rows = (
        q.distinct(WorkflowRequest.id)
        .order_by(order_expr, WorkflowRequest.id.desc())
        .all()
    )
    following_access_snapshot = load_workflow_access_snapshot(
        (req for req, _inst, _template in rows),
        actor_users,
        mention_access_action=MENTION_ACCESS_ACTION,
        mention_access_revoked_action=MENTION_ACCESS_REVOKED_ACTION,
        retained_follower_actions=(
            HIERARCHY_BYPASS_FOLLOWER_ACTION,
            ASSISTANT_SECRETARY_REDIRECT_FOLLOWER_ACTION,
            WORKFLOW_CYCLE_FOLLOWER_ACTION,
            WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION,
        ),
        mention_task_notes=MENTION_TASK_NOTES,
        mention_task_prefix=MENTION_TASK_NOTE,
    )
    actor_super_admin_ids = set()
    for actor_user in actor_users:
        try:
            if (
                execution.get("execution_context") != "SELF"
                and explicit_context_actor
                and int(actor_user.id) == int(explicit_context_actor.id)
            ):
                continue
            if actor_user.has_role("SUPER_ADMIN"):
                actor_super_admin_ids.add(int(actor_user.id))
        except Exception:
            pass
    rows = [
        (req, inst, tpl)
        for req, inst, tpl in rows
        if _actor_context_can_view_request_from_snapshot(
            req,
            actor_users,
            following_access_snapshot,
            actor_super_admin_ids,
        )
    ]
    if execution.get("execution_context") != "SELF":
        rows = [
            (req, inst, tpl)
            for req, inst, tpl in rows
            if can_execute_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        ]

    # SLA filter is applied after loading because it depends on template SLA + current time.
    now = datetime.utcnow()

    def _is_overdue(req, inst, tpl):
        try:
            if inst and (getattr(req, "status", "") or "").upper() not in ("APPROVED", "REJECTED", "CLOSED"):
                current_step_row = following_access_snapshot.current_step_for(inst)
                if current_step_row and is_sla_suspended(current_step_row.sla_days):
                    return False
                if current_step_row and current_step_row.due_at:
                    return now > current_step_row.due_at
            days = int(getattr(tpl, "sla_days_default", 0) or 0)
            created_at = getattr(req, "created_at", None)
            if not days or not created_at:
                return False
            if (getattr(req, "status", "") or "").upper() in ("APPROVED", "REJECTED", "CLOSED"):
                return False
            return now > (created_at + timedelta(days=days))
        except Exception:
            return False

    if sla_state == "overdue":
        rows = [(req, inst, tpl) for (req, inst, tpl) in rows if _is_overdue(req, inst, tpl)]
    elif sla_state == "on_time":
        rows = [(req, inst, tpl) for (req, inst, tpl) in rows if not _is_overdue(req, inst, tpl)]

    try:
        templates = WorkflowTemplate.query.order_by(WorkflowTemplate.name.asc()).all()
    except Exception:
        templates = []

    try:
        request_types = RequestType.query.order_by(RequestType.name_ar.asc()).all()
    except Exception:
        request_types = []

    filters = {
        "q": search,
        "status": status,
        "relation": relation,
        "template_id": template_id,
        "request_type_id": request_type_id,
        "date_from": date_from,
        "date_to": date_to,
        "current_step": current_step,
        "sla_state": sla_state,
        "sort": sort,
    }
    active_filters_count = sum(
        1 for k, v in filters.items()
        if v and not (k == "sort" and v == "id_desc")
    )

    summary_rows = list(rows)
    summary = {
        "total": len(summary_rows),
        "open": sum(1 for req, _inst, _tpl in summary_rows if (getattr(req, "status", "") or "").upper() != "CLOSED"),
        "closed": sum(1 for req, _inst, _tpl in summary_rows if (getattr(req, "status", "") or "").upper() == "CLOSED"),
        "overdue": sum(1 for req, inst, tpl in summary_rows if _is_overdue(req, inst, tpl)),
        "active_filters": active_filters_count,
    }

    if summary_filter == "open":
        rows = [
            row for row in summary_rows
            if (getattr(row[0], "status", "") or "").upper() != "CLOSED"
        ]
    elif summary_filter == "closed":
        rows = [
            row for row in summary_rows
            if (getattr(row[0], "status", "") or "").upper() == "CLOSED"
        ]
    elif summary_filter == "overdue":
        rows = [row for row in summary_rows if _is_overdue(row[0], row[1], row[2])]

    displayed_total = len(rows)
    page = max(1, request.args.get("page", type=int, default=1))
    try:
        per_page = max(
            10,
            min(int(current_app.config.get("WORKFLOW_FOLLOWING_PAGE_SIZE", 50)), 100),
        )
    except (TypeError, ValueError):
        per_page = 50
    pages = max(1, (displayed_total + per_page - 1) // per_page)
    page = min(page, pages)
    page_start = (page - 1) * per_page
    rows = rows[page_start:page_start + per_page]
    page_request_ids = {
        int(req.id)
        for req, _inst, _tpl in rows
        if getattr(req, "id", None)
    }
    delay_request_ids = set()
    if page_request_ids:
        delay_request_ids = {
            int(request_id)
            for (request_id,) in (
                db.session.query(HRAttendanceDelayRequest.workflow_request_id)
                .filter(HRAttendanceDelayRequest.workflow_request_id.in_(page_request_ids))
                .all()
            )
        }
    pagination_args = request.args.to_dict(flat=True)
    pagination_args.pop("page", None)
    previous_page_url = (
        url_for(following_endpoint, page=page - 1, **pagination_args)
        if page > 1 else None
    )
    next_page_url = (
        url_for(following_endpoint, page=page + 1, **pagination_args)
        if page < pages else None
    )

    summary_urls = {}
    summary_url_args = {
        key: value
        for key, value in request.args.to_dict(flat=True).items()
        if key != "summary_filter" and value not in (None, "")
    }
    for filter_key in ("all", "open", "closed", "overdue"):
        url_args = dict(summary_url_args)
        if filter_key != "all":
            url_args["summary_filter"] = filter_key
        summary_urls[filter_key] = url_for(following_endpoint, **url_args)

    instance_ids = [int(inst.id) for _req, inst, _tpl in rows if inst and getattr(inst, "id", None)]
    report_steps = [
        step
        for instance_id in instance_ids
        for step in following_access_snapshot.steps_by_instance.get(instance_id, [])
    ]

    step_count_map = {}
    current_step_map = {}
    instance_order_map = {
        int(inst.id): int(inst.current_step_order or 0)
        for _req, inst, _tpl in rows
        if inst and getattr(inst, "id", None)
    }
    for step in report_steps:
        instance_id = int(step.instance_id)
        step_count_map[instance_id] = step_count_map.get(instance_id, 0) + 1
        if int(step.step_order or 0) == instance_order_map.get(instance_id):
            current_step_map[instance_id] = step

    user_ids = {
        int(step.approver_user_id)
        for step in report_steps
        if getattr(step, "approver_user_id", None)
    }
    users_map = {
        int(user.id): user
        for user in (User.query.filter(User.id.in_(user_ids)).all() if user_ids else [])
    }
    department_ids = {
        int(step.approver_department_id)
        for step in report_steps if step.approver_department_id
    }
    directorate_ids = {
        int(step.approver_directorate_id)
        for step in report_steps if step.approver_directorate_id
    }
    unit_ids = {
        int(step.approver_unit_id)
        for step in report_steps if step.approver_unit_id
    }
    section_ids = {
        int(step.approver_section_id)
        for step in report_steps if step.approver_section_id
    }
    division_ids = {
        int(step.approver_division_id)
        for step in report_steps if step.approver_division_id
    }
    committee_ids = {
        int(step.approver_committee_id)
        for step in report_steps if step.approver_committee_id
    }
    depts_map = {
        int(row.id): row for row in (
            Department.query.filter(Department.id.in_(department_ids)).all()
            if department_ids else []
        )
    }
    dirs_map = {
        int(row.id): row for row in (
            Directorate.query.filter(Directorate.id.in_(directorate_ids)).all()
            if directorate_ids else []
        )
    }
    units_map = {
        int(row.id): row for row in (
            Unit.query.filter(Unit.id.in_(unit_ids)).all()
            if unit_ids else []
        )
    }
    sections_map = {
        int(row.id): row for row in (
            Section.query.filter(Section.id.in_(section_ids)).all()
            if section_ids else []
        )
    }
    divisions_map = {
        int(row.id): row for row in (
            Division.query.filter(Division.id.in_(division_ids)).all()
            if division_ids else []
        )
    }
    committees_map = {
        int(row.id): row for row in (
            Committee.query.filter(Committee.id.in_(committee_ids)).all()
            if committee_ids else []
        )
    }
    current_target_map = {
        instance_id: _step_target_label(
            step,
            users_map=users_map,
            depts_map=depts_map,
            dirs_map=dirs_map,
            units_map=units_map,
            sections_map=sections_map,
            divisions_map=divisions_map,
            committees_map=committees_map,
        )
        for instance_id, step in current_step_map.items()
    }
    current_committee_summaries = build_committee_summaries(
        committee_ids=(
            step.approver_committee_id
            for step in current_step_map.values()
            if (step.approver_kind or "").strip().upper() == "COMMITTEE"
            and step.approver_committee_id
        )
    )

    return render_template(
        "workflow/following.html",
        rows=rows,
        q=search,
        filters=filters,
        templates=templates,
        request_types=request_types,
        status_options=allowed_statuses,
        summary=summary,
        summary_filter=summary_filter,
        summary_urls=summary_urls,
        displayed_total=displayed_total,
        page=page,
        pages=pages,
        previous_page_url=previous_page_url,
        next_page_url=next_page_url,
        now=now,
        step_count_map=step_count_map,
        current_step_map=current_step_map,
        current_target_map=current_target_map,
        current_committee_summaries=current_committee_summaries,
        delay_request_ids=delay_request_ids,
        portal_mode=portal_only,
        following_endpoint=following_endpoint,
    )

# =========================
# View Request (Timeline + Action)
# =========================
def _is_raw_super_admin(user=None) -> bool:
    """Check the signed-in account without consulting delegated context."""
    user = user or current_user
    raw_role = str(getattr(user, "role", "") or "").strip().upper()
    normalized = raw_role.replace("-", "_").replace(" ", "_")
    return normalized in {"SUPER_ADMIN", "SUPERADMIN"}


def _sample_workflow_request_for_user(user: User):
    """Pick one recent request for the read-only SuperAdmin example screen.

    This is intentionally a bounded lookup used only by the SuperAdmin entry
    point.  It does not change the normal inbox/dashboard queries.
    """
    candidates = []

    owned = (
        WorkflowRequest.query
        .filter(WorkflowRequest.requester_id == user.id)
        .order_by(WorkflowRequest.created_at.desc(), WorkflowRequest.id.desc())
        .first()
    )
    if owned:
        candidates.append(owned)

    direct_step = (
        WorkflowRequest.query
        .join(WorkflowInstance, WorkflowInstance.request_id == WorkflowRequest.id)
        .join(
            WorkflowInstanceStep,
            WorkflowInstanceStep.instance_id == WorkflowInstance.id,
        )
        .filter(
            or_(
                WorkflowInstanceStep.approver_user_id == user.id,
                WorkflowInstanceStep.decided_by_id == user.id,
            )
        )
        .order_by(WorkflowRequest.created_at.desc(), WorkflowRequest.id.desc())
        .distinct()
        .first()
    )
    if direct_step:
        candidates.append(direct_step)

    parallel_task = (
        WorkflowRequest.query
        .join(WorkflowStepTask, WorkflowStepTask.request_id == WorkflowRequest.id)
        .filter(WorkflowStepTask.assignee_user_id == user.id)
        .order_by(WorkflowRequest.created_at.desc(), WorkflowRequest.id.desc())
        .first()
    )
    if parallel_task:
        candidates.append(parallel_task)

    for candidate in candidates:
        if _user_can_view_request(user, candidate):
            return candidate

    # Keep the example useful for organizational/committee viewers whose
    # access is derived from a role or structure rather than a frozen user id.
    for candidate in (
        WorkflowRequest.query
        .order_by(WorkflowRequest.created_at.desc(), WorkflowRequest.id.desc())
        .limit(25)
        .all()
    ):
        if _user_can_view_request(user, candidate):
            return candidate
    return None


@workflow_bp.route("/view-as/<int:user_id>")
@login_required
def view_as_user_workflow(user_id: int):
    """Open one user's latest visible workflow request in read-only mode."""
    if not _is_raw_super_admin():
        abort(403)

    target = User.query.get_or_404(user_id)
    req = _sample_workflow_request_for_user(target)
    if not req:
        return render_template(
            "workflow/view_as_unavailable.html",
            target=target,
        )
    return redirect(
        url_for(
            "workflow.view_request_as_user",
            request_id=req.id,
            user_id=target.id,
        )
    )


@workflow_bp.route("/request/<int:request_id>/view-as/<int:user_id>")
@login_required
def view_request_as_user(request_id: int, user_id: int):
    """Render the existing request details as a safe read-only example."""
    if not _is_raw_super_admin():
        abort(403)

    target = User.query.get_or_404(user_id)
    req = WorkflowRequest.query.get_or_404(request_id)
    if not _user_can_view_request(target, req):
        abort(403)

    # Keep the real Flask-Login identity and all delegation/session state
    # untouched.  The request details route consumes this request-local value
    # only to build a read-only presentation.
    g._workflow_view_as_user = target
    return view_request(request_id)


def _safe_schedule_change_view_context(req):
    """Load optional schedule-change details without breaking legacy paths.

    The schedule-change feature adds a one-to-one table that may be absent on
    deployments where runtime schema sync is disabled or its migration has
    not completed.  Every workflow request page is shared, so a missing
    optional table must not prevent ordinary requests from opening.
    """
    title = (getattr(req, "title", "") or "").strip()
    if title != SCHEDULE_CHANGE_TEMPLATE_NAME and not title.startswith(
        f"{SCHEDULE_CHANGE_TEMPLATE_NAME} - "
    ):
        return None

    table_name = "hr_attendance_schedule_change_request"
    try:
        record = getattr(req, "attendance_schedule_change_request", None)
    except (OperationalError, ProgrammingError) as exc:
        message = str(exc).casefold()
        missing_table = table_name in message and any(
            marker in message
            for marker in (
                "no such table",
                "does not exist",
                "doesn't exist",
                "invalid object name",
            )
        )
        if not missing_table:
            raise

        db.session.rollback()
        current_app.logger.warning(
            "Skipping optional schedule-change details for workflow request %s; table %s is missing",
            getattr(req, "id", None),
            table_name,
        )
        return None

    return schedule_change_view_context(record)


@workflow_bp.route("/request/<int:request_id>")
@login_required
def view_request(request_id):
    req = WorkflowRequest.query.get_or_404(request_id)
    view_as_user = getattr(g, "_workflow_view_as_user", None)
    view_as_readonly = bool(view_as_user)
    attendance_delay_case = get_delay_case_for_request(req.id)
    attendance_schedule_change = _safe_schedule_change_view_context(req)
    attendance_delay_direct_managers = []
    if attendance_delay_case and getattr(attendance_delay_case, "employee_id", None):
        try:
            attendance_delay_direct_managers = resolve_responsible_managers(
                int(attendance_delay_case.employee_id)
            )
        except Exception:
            logger.exception(
                "Unable to resolve attendance-delay managers for request %s",
                request_id,
            )
    attendance_actor = view_as_user or current_user
    attendance_delay_employee = bool(
        attendance_delay_case
        and int(getattr(attendance_delay_case, "employee_id", 0) or 0) == int(attendance_actor.id)
    )
    attendance_delay_employee_form = bool(
        attendance_delay_employee
        and (req.status or "").strip().upper() == "IN_PROGRESS"
    )
    execution = get_execution_context()
    explicit_context_actor = execution.get("acting_for_user")

    actor_users = [view_as_user] if view_as_readonly else _workflow_actor_users()

    if view_as_readonly:
        if not _user_can_view_request(view_as_user, req):
            abort(403)
    elif execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            flash("لا تملك صلاحية الاطلاع ضمن سياق التنفيذ المحدد.", "danger")
            return redirect(url_for("workflow.inbox"))

    can_view_as_delay_summary_viewer = False
    if not view_as_readonly and not _actor_context_can_view_request(req, actor_users):
        # The daily overdue-path report is an explicit read-only audience for
        # the Secretary General, Super Admins and global notification
        # observers.  Keep the confidentiality gate mandatory; the report
        # must never become a way around confidential correspondence ACLs.
        can_view_as_delay_summary_viewer = (
            is_workflow_delay_summary_viewer(current_user)
            and is_workflow_request_overdue(req.id)
            and can_user_pass_confidential_workflow_gate(current_user, req)
        )
        if not can_view_as_delay_summary_viewer:
            flash("غير مصرح لك بمراجعة هذا الطلب", "danger")
            return redirect(url_for("workflow.inbox"))

    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()

    # A SuperAdmin example must not consume notifications or create a
    # workflow-request-view row for either the target or the signed-in admin.
    if not view_as_readonly:
        # ✅ Mark related WORKFLOW notifications as read when the approver opens the request
        try:
            pending_notifs = (
                Notification.query
                .filter(
                    Notification.user_id == current_user.id,
                    Notification.is_mirror.is_(False),
                    Notification.is_read.is_(False),
                    Notification.is_visible.is_(True),
                    Notification.type == "WORKFLOW",
                    or_(
                        and_(
                            Notification.target_type == "WorkflowRequest",
                            Notification.target_id == req.id,
                        ),
                        Notification.message.contains(f"#{req.id}"),
                    ),
                )
                .all()
            )
            if pending_notifs:
                for n in pending_notifs:
                    n.is_read = True
                    if n.event_key:
                        _sync_mirror_for_event(n.event_key)
                db.session.commit()
        except Exception:
            db.session.rollback()

        try:
            if mark_workflow_request_viewed(
                current_user.id,
                req.id,
                inst.current_step_order if inst else 0,
            ):
                db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Unable to record workflow request view for request %s and user %s",
                req.id,
                current_user.id,
            )

    template = WorkflowTemplate.query.get(inst.template_id) if (inst and inst.template_id) else None
    corr_source = correspondence_context(req)
    if corr_source:
        corr_source["url"] = url_for(
            "portal.inbound_view" if corr_source["kind"] == "IN" else "portal.outbound_view",
            **(
                {"inbound_id": corr_source["item"].id}
                if corr_source["kind"] == "IN"
                else {"outbound_id": corr_source["item"].id}
            ),
        )
        if corr_source.get("source_inbound_id"):
            corr_source["parent_inbound_url"] = url_for(
                "portal.inbound_view",
                inbound_id=corr_source["source_inbound_id"],
            )


    steps = []
    current_step = None
    can_decide = False
    attendance_delay_secretary_decision = False
    execution_can_approve = True
    execution_can_reject = True
    can_escalate = False
    next_parallel_step = None
    next_parallel_candidates = []
    next_dynamic_branch_steps = []
    hierarchy_bypass_step = None
    assistant_secretary_redirect_targets = []
    parallel_candidates = []
    parallel_awaiting_authorization = False
    can_authorize_parallel = False

    if inst:
        steps = (
            WorkflowInstanceStep.query
            .filter_by(instance_id=inst.id)
            .order_by(WorkflowInstanceStep.step_order.asc())
            .all()
        )
        current_step = next((s for s in steps if s.step_order == inst.current_step_order), None)
        if current_step and current_step.status == "PENDING":
            can_decide = any(_user_can_act_on_step(u, current_step) for u in actor_users)
            if attendance_delay_case and can_decide:
                try:
                    attendance_delay_secretary_decision = int(current_user.id) in attendance_delay_secretary_user_ids()
                except (TypeError, ValueError):
                    attendance_delay_secretary_decision = False
            if execution.get("execution_context") != "SELF":
                execution_can_approve = can_execute_action(
                    "APPROVE",
                    module_id=_workflow_authorization_module(req),
                    request_obj=req,
                )
                execution_can_reject = can_execute_action(
                    "REJECT",
                    module_id=_workflow_authorization_module(req),
                    request_obj=req,
                )
                can_decide = can_decide and (execution_can_approve or execution_can_reject)
            if not can_decide:
                hierarchy_bypass_step = resolve_hierarchy_bypass_step(
                    inst,
                    [getattr(user, "id", None) for user in actor_users],
                )
            elif (getattr(current_step, "mode", "") or "").strip().upper() != "PARALLEL_SYNC":
                assistant_secretary_redirect_targets = _assistant_secretary_redirect_targets(
                    current_user,
                    current_step,
                )

        # A sequential approver must select the recipients of an immediately
        # following parallel step as part of the approval transaction.
        if current_step and can_decide and (getattr(current_step, "mode", "") or "").upper() != "PARALLEL_SYNC":
            next_dynamic_branch_steps = resolve_dynamic_branch_steps(inst, current_step)
            next_parallel_step = next(
                (
                    s for s in steps
                    if int(getattr(s, "step_order", 0) or 0) == int(current_step.step_order) + 1
                    and (getattr(s, "mode", "") or "").strip().upper() == "PARALLEL_SYNC"
                ),
                None,
            )
            if next_parallel_step and not attendance_delay_case:
                candidate_ids = resolve_parallel_candidate_user_ids(
                    req,
                    inst,
                    next_parallel_step,
                )
                candidate_map = {
                    int(u.id): u
                    for u in User.query.filter(User.id.in_(candidate_ids)).all()
                } if candidate_ids else {}
                next_parallel_candidates = sorted(
                    (candidate_map[uid] for uid in candidate_ids if uid in candidate_map),
                    key=lambda u: ((u.full_name or u.email or "").casefold(), int(u.id)),
                )

        # ✅ Allow escalation for viewers while workflow is still in progress
        try:
            can_escalate = not bool(getattr(inst, 'is_completed', False))
        except Exception:
            can_escalate = False

    # Closing is a separate lifecycle action after the workflow has reached a
    # final decision.  Personal mode remains limited to the request creator;
    # an explicit scoped acting permission may grant the same operation.
    can_close = (
        (int(getattr(_workflow_actor(), "id", 0) or 0) == int(req.requester_id or 0)
         if execution.get("execution_context") == "SELF"
         else can_execute_action(
             "CLOSE",
             module_id=_workflow_authorization_module(req),
             request_obj=req,
         ))
        and (req.status or "").strip().upper() in {"APPROVED", "REJECTED"}
    )
    can_delete_request = can_delete_workflow_request(_workflow_actor(), req)
    can_reopen_workflow = bool(inst and steps)
    if can_reopen_workflow:
        if execution.get("execution_context") == "SELF":
            can_reopen_workflow = _user_can_reopen_workflow_request(
                req,
                _workflow_actor(),
            )
        else:
            can_reopen_workflow = can_execute_action(
                "REOPEN",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
            )

    # =========================
    # SLA helpers for UI (step SLA value + remaining days)
    # =========================
    step_sla_days_map = {}
    sla_days_remaining_map = {}
    try:
        # Runtime values are authoritative for both predefined and dynamic
        # routes. They preserve the SLA that was effective when the request
        # was created even if the template/settings change later.
        for s in (steps or []):
            runtime_sla = getattr(s, "sla_days", None)
            if runtime_sla is not None:
                step_sla_days_map[int(getattr(s, "step_order", 0) or 0)] = runtime_sla

        if template:
            tsteps = WorkflowTemplateStep.query.filter_by(template_id=template.id).all()
            for ts in tsteps:
                try:
                    so = int(getattr(ts, 'step_order', 0) or 0)
                except Exception:
                    continue
                val = getattr(ts, 'sla_days', None)
                if val is None:
                    val = getattr(template, 'sla_days_default', None)
                if so not in step_sla_days_map:
                    step_sla_days_map[so] = val

        now = datetime.utcnow()
        for s in (steps or []):
            due = getattr(s, 'due_at', None)
            if not due:
                continue
            try:
                diff_sec = (due - now).total_seconds()
                days = int(math.ceil(diff_sec / 86400.0)) if diff_sec > 0 else 0
                sla_days_remaining_map[int(getattr(s, 'step_order', 0) or 0)] = days
            except Exception:
                continue
    except Exception:
        step_sla_days_map = {}
        sla_days_remaining_map = {}

    # Attachments (linked table)
    atts = RequestAttachment.query.filter_by(request_id=req.id).all()
    file_ids = [a.archived_file_id for a in atts]
    files_map = {}
    if file_ids:
        files = ArchivedFile.query.filter(ArchivedFile.id.in_(file_ids)).all()
        files_map = {f.id: f for f in files}

    active_attachment_file_ids = {
        int(file.id)
        for file in files_map.values()
        if not getattr(file, "is_deleted", False)
    }

    can_delete_workflow_attachment_ids = {
        int(attachment.id)
        for attachment in atts
        if (
            getattr(attachment, "archived_file", None)
            and not getattr(attachment.archived_file, "is_deleted", False)
            and _can_delete_workflow_attachment(
                _workflow_actor(),
                req,
                attachment.archived_file,
            )
        )
    }

    audit_viewer = view_as_user or current_user
    audit = (
        AuditLog.query
        .options(joinedload(AuditLog.user))
        .filter_by(request_id=req.id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .all()
    )
    detailed_audit = []
    for log in audit:
        meeting_details = _meeting_workflow_audit_details(log)
        detailed_audit.append({
            "id": log.id,
            "action": log.action,
            "user": log.user,
            "user_id": log.user_id,
            "on_behalf_of_user": log.on_behalf_of_user,
            "on_behalf_of_id": log.on_behalf_of_id,
            "actual_user": log.actual_user or log.user,
            "actual_user_id": log.actual_user_id or log.user_id,
            "acting_for_user": log.acting_for_user or log.on_behalf_of_user,
            "acting_for_user_id": log.acting_for_user_id or log.on_behalf_of_id,
            "formal_delegation": log.formal_delegation,
            "execution_context": log.execution_context or "SELF",
            "created_at": log.created_at,
            "note": meeting_details.get("note") or _strip_workflow_operation_source(
                audit_display_note(log, audit_viewer)
            ),
            "meeting_id": meeting_details.get("meeting_id"),
            "meeting_title": meeting_details.get("meeting_title"),
            "meeting_url": meeting_details.get("meeting_url"),
            "is_workflow_comment": (log.action or "").upper()
            in {"WORKFLOW_COMMENT", "WORKFLOW_REPLY"},
        })
    simple_audit = _workflow_user_summary(req, current_step, audit_rows=audit)
    can_delete_workflow_comments = _is_admin(current_user)
    simple_comments = []
    for log in audit:
        if (log.action or "").upper() not in {"WORKFLOW_COMMENT", "WORKFLOW_REPLY"}:
            continue
        safe_note = _clean_workflow_note(audit_display_note(log, audit_viewer))
        if not safe_note:
            continue
        safe_actor = audit_display_actor(log, audit_viewer)
        simple_comments.append({
            "kind": "تعليق" if log.action == "WORKFLOW_COMMENT" else "رد",
            "author": (
                (safe_actor.full_name or safe_actor.email)
                if safe_actor else "النظام"
            ),
            "created_at": log.created_at,
            "note": safe_note,
        })
    technical_actions = {
        "PAGE_VIEW",
        "VIEW_PAGE",
        "REQUEST_VIEWED",
        "USER_ACTION",
        "USER_ACTION_FAILED",
        "WORKFLOW_COMMENT_DELETED",
        ASSISTANT_SECRETARY_REDIRECT_FOLLOWER_ACTION,
        WORKFLOW_CYCLE_FOLLOWER_ACTION,
        WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION,
    }
    action_labels = {
        "WORKFLOW_STARTED": "تم بدء المسار",
        "WORKFLOW_COMPLETED": "اكتمل المسار",
        "WORKFLOW_REOPENED_TO_STEP": "تمت إعادة فتح المسار",
        "WORKFLOW_CYCLE_OPENED": "تم فتح دورة جديدة بسبب إيميل جديد",
        "CORR_WORKFLOW_CYCLE_LINKED": "تم ربط الإيميل الجديد بالمسار",
        "WORKFLOW_CYCLE_LINKED": "تم ربط الطلب الجديد بالمسار",
        WORKFLOW_CYCLE_FOLLOWER_ACTION: "تمت إضافة متابع للدورة",
        WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION: "تم السماح بالاطلاع على الدورة السابقة",
        "CORR_WORKFLOW_START": "تم ربط البريد الإلكتروني وبدء الدورة",
        ASSISTANT_SECRETARY_STEP_REDIRECT_ACTION: "تمت إعادة التوجيه من مساعد الأمين العام",
        "STEP_APPROVED": "تم الاطلاع والمتابعة",
        "STEP_REJECTED": "تم توقيف المسار",
        "WORKFLOW_COMMENT": "تمت إضافة تعليق",
        "WORKFLOW_REPLY": "تمت إضافة رد",
        MENTION_ACCESS_ACTION: "تمت إضافة مستخدم بالمنشن",
        MENTION_ACCESS_REVOKED_ACTION: "تمت إزالة مستخدم من المنشن",
        MENTION_TASK_COMPLETED_ACTION: "اكتملت متابعة المنشن",
        "DYNAMIC_BRANCH_SELECTED": "تم توجيه المسار إلى دائرة مختارة",
        "PARALLEL_SYNC_AUTHORIZED": "تم توجيه الخطوة المتزامنة",
        "PARALLEL_SYNC_RESPONDED": "تمت متابعة الخطوة المتزامنة",
        "WORKFLOW_ATTACHMENT_UPLOADED": "تمت إضافة مرفق",
        "WORKFLOW_ATTACHMENT_DELETED": "تم حذف مرفق من المسار",
        "MEETING_WORKFLOW_LINK": "تم ربط الاجتماع بالمسار",
    }
    user_audit = []
    # The activity feed is displayed newest-first, while the story reader
    # needs the same authoritative events in their actual chronological order.
    # Keep a separate, uncollapsed representation so no comment, mention,
    # attachment, or reopen event disappears from the story.
    story_events = []
    step_order_by_id = {
        int(step.id): int(step.step_order)
        for step in steps
        if getattr(step, "id", None) is not None and getattr(step, "step_order", None) is not None
    }
    for log in audit:
        action = (log.action or "").upper()
        if action in technical_actions:
            continue
        audit_actor = audit_display_actor(log, audit_viewer)
        principal = audit_principal(log)
        if (
            can_view_delegation_details(log, audit_viewer)
            and log.formal_delegation
            and audit_actor
            and principal
        ):
            audit_author = f"{audit_actor.full_name} بموجب تفويض عن {principal.full_name}"
        elif can_view_delegation_details(log, audit_viewer) and audit_actor and principal:
            audit_author = f"{audit_actor.full_name} بالنيابة عن {principal.full_name}"
        else:
            audit_author = audit_actor.full_name if audit_actor else "النظام"
        attachment_activity = action == "WORKFLOW_ATTACHMENT_UPLOADED"
        attachment_note = _user_facing_audit_note(
            log,
            action,
            files_map,
            viewer=audit_viewer,
        )
        meeting_details = _meeting_workflow_audit_details(log)
        if meeting_details:
            attachment_note = meeting_details["note"]
        attachment_name = ""
        if attachment_activity:
            attachment_name = attachment_note
            if attachment_name.startswith("اسم المرفق:"):
                attachment_name = attachment_name.split(":", 1)[1].strip()
        event_step_order = None
        try:
            target_id = int(getattr(log, "target_id", 0) or 0)
            if action in {"STEP_APPROVED", "STEP_REJECTED", "WORKFLOW_REOPENED_TO_STEP"}:
                event_step_order = step_order_by_id.get(target_id)
            if event_step_order is None:
                event_step_order, _event_source = _parse_attachment_meta(
                    getattr(log, "note", None)
                )
        except (TypeError, ValueError):
            event_step_order = None
        event = {
            "id": log.id,
            "action": action_labels.get(action, ui_label(log.action)),
            "action_code": action,
            "author": audit_author,
            "created_at": log.created_at,
            "note": attachment_note,
            "meeting_id": meeting_details.get("meeting_id"),
            "meeting_title": meeting_details.get("meeting_title"),
            "meeting_url": meeting_details.get("meeting_url"),
            "step_order": event_step_order,
            "is_workflow_comment": action in {"WORKFLOW_COMMENT", "WORKFLOW_REPLY"},
            "attachment_file_id": (
                int(log.target_id)
                if attachment_activity
                and getattr(log, "target_id", None) in active_attachment_file_ids
                else None
            ),
            "_is_attachment_activity": attachment_activity,
            "_attachment_group_key": (
                _attachment_activity_group_key(log) if attachment_activity else None
            ),
            "_attachment_name": attachment_name,
            "_attachment_action_code": action if attachment_activity else None,
        }
        user_audit.append(event)
        # The normal step cards already show the initial route decisions.
        # Additional events become story cards in chronological order.  After
        # a reopen, later decisions are retained as cards too, so the reader
        # can see the new round of steps after the reopen event.
        if action not in {"WORKFLOW_STARTED", "STEP_APPROVED", "STEP_REJECTED"}:
            story_events.append({
                key: value for key, value in event.items()
                if not key.startswith("_")
            })

    # A single upload request can contain many files.  Keep one readable card
    # in the normal activity feed while preserving the individual AuditLog
    # rows above for technical audit, attachment lookup, and deletion safety.
    user_audit = _collapse_attachment_activity_entries(user_audit)
    story_events.reverse()
    if any(event.get("action_code") == "WORKFLOW_REOPENED_TO_STEP" for event in story_events):
        post_reopen_decisions = []
        reopen_seen = False
        for log in reversed(audit):
            action_code = (log.action or "").upper()
            if action_code == "WORKFLOW_REOPENED_TO_STEP":
                reopen_seen = True
                continue
            if not reopen_seen or action_code not in {"STEP_APPROVED", "STEP_REJECTED"}:
                continue
            matching = next(
                (item for item in user_audit if item.get("id") == log.id),
                None,
            )
            if matching:
                post_reopen_decisions.append({
                    key: value for key, value in matching.items()
                    if not key.startswith("_")
                })
        story_events.extend(post_reopen_decisions)
        story_events.sort(
            key=lambda event: (
                event.get("created_at") or datetime.min,
                int(event.get("id") or 0),
            )
        )
    if not audit:
        decided_steps = [row for row in steps if getattr(row, "decided_at", None)]
        if decided_steps:
            latest_step = max(decided_steps, key=lambda row: row.decided_at)
            actor = User.query.get(latest_step.decided_by_id) if latest_step.decided_by_id else None
            actor_name = actor.full_name if actor else "الجهة المسؤولة"
            if latest_step.status == "APPROVED":
                simple_audit["last_action"] = f"تمت المتابعة من {actor_name}"
            elif latest_step.status == "REJECTED":
                simple_audit["last_action"] = f"تم توقيف المسار بواسطة {actor_name}"
            if _clean_workflow_note(latest_step.note):
                simple_comments.append({
                    "kind": "تعليق",
                    "author": actor_name,
                    "created_at": latest_step.decided_at,
                    "note": _clean_workflow_note(latest_step.note),
                })

    # A correspondence path can contain several independent workflow runs.
    # Keep the old requests immutable and expose the group as coloured,
    # numbered tabs.  Visibility is checked per cycle so an older confidential
    # cycle cannot become visible merely because the user can see the newest
    # reply.
    cycle_root_request = cycle_root(req) or req
    cycle_rows = cycles_for(req) or [req]
    visible_cycle_rows = []
    for cycle_row in cycle_rows:
        is_current_cycle = int(getattr(cycle_row, "id", 0) or 0) == int(req.id)
        if is_current_cycle:
            visible_cycle_rows.append(cycle_row)
            continue
        try:
            if _user_can_view_request(audit_viewer, cycle_row):
                visible_cycle_rows.append(cycle_row)
        except Exception:
            current_app.logger.exception(
                "Unable to check visibility for cycle %s in request group %s",
                getattr(cycle_row, "id", None),
                getattr(cycle_root_request, "id", None),
            )
    if not any(int(getattr(row, "id", 0) or 0) == int(req.id) for row in visible_cycle_rows):
        visible_cycle_rows.append(req)
    visible_cycle_rows.sort(
        key=lambda row: (
            int(getattr(row, "cycle_number", None) or 1),
            getattr(row, "created_at", None) or datetime.min,
            int(getattr(row, "id", 0) or 0),
        )
    )

    cycle_tabs = []
    cycle_tab_by_id = {}
    cycle_context_by_id = {}
    for cycle_row in visible_cycle_rows:
        cycle_tab = attach_cycle_display(
            cycle_row,
            is_current=int(getattr(cycle_row, "id", 0) or 0) == int(req.id),
        )
        cycle_tab["url"] = url_for("workflow.view_request", request_id=cycle_row.id)
        cycle_tabs.append(cycle_tab)
        cycle_tab_by_id[int(cycle_row.id)] = cycle_tab
        try:
            cycle_context_by_id[int(cycle_row.id)] = correspondence_context(cycle_row)
        except Exception:
            cycle_context_by_id[int(cycle_row.id)] = None

    # Load the runtime steps for every visible cycle once.  The main page
    # still renders the current cycle with its full controls, while the story
    # reader uses these frozen step snapshots to explain older cycles without
    # reopening them or issuing one query per step.
    cycle_request_ids = [
        int(cycle_row.id)
        for cycle_row in visible_cycle_rows
        if getattr(cycle_row, "id", None)
    ]
    cycle_steps_by_request_id = {}
    if cycle_request_ids:
        if inst and int(req.id) in cycle_request_ids:
            cycle_steps_by_request_id[int(req.id)] = list(steps or [])

        other_cycle_request_ids = [
            cycle_id for cycle_id in cycle_request_ids
            if cycle_id != int(req.id)
        ]
        cycle_instance_rows = []
        if other_cycle_request_ids:
            cycle_instance_rows = (
                WorkflowInstance.query
                .filter(WorkflowInstance.request_id.in_(other_cycle_request_ids))
                .all()
            )
        cycle_request_id_by_instance_id = {
            int(instance.id): int(instance.request_id)
            for instance in cycle_instance_rows
            if getattr(instance, "id", None) and getattr(instance, "request_id", None)
        }
        if inst and getattr(inst, "id", None):
            cycle_request_id_by_instance_id[int(inst.id)] = int(req.id)
        cycle_instance_ids = [
            int(instance.id)
            for instance in cycle_instance_rows
            if getattr(instance, "id", None)
        ]
        if cycle_instance_ids:
            cycle_step_rows = (
                WorkflowInstanceStep.query
                .filter(WorkflowInstanceStep.instance_id.in_(cycle_instance_ids))
                .order_by(
                    WorkflowInstanceStep.instance_id.asc(),
                    WorkflowInstanceStep.step_order.asc(),
                )
                .all()
            )
            for cycle_step in cycle_step_rows:
                cycle_request_id = cycle_request_id_by_instance_id.get(
                    int(getattr(cycle_step, "instance_id", 0) or 0)
                )
                if cycle_request_id is not None:
                    cycle_steps_by_request_id.setdefault(cycle_request_id, []).append(cycle_step)

    all_cycle_story_steps = [
        step
        for cycle_steps in cycle_steps_by_request_id.values()
        for step in cycle_steps
    ]

    # The grouped story contains the milestones that matter to a reader:
    # email/cycle creation, route start and completion, decisions, comments,
    # mentions, attachments, and explicit reopen actions.  Page-view and
    # internal audit noise stays in the detailed audit section.
    cycle_story_events = []
    cycle_story_actions = {
        "WORKFLOW_CYCLE_OPENED",
        "CORR_WORKFLOW_CYCLE_LINKED",
        "WORKFLOW_CYCLE_LINKED",
        WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION,
        "WORKFLOW_STARTED",
        "WORKFLOW_COMPLETED",
        "WORKFLOW_REOPENED_TO_STEP",
        ASSISTANT_SECRETARY_STEP_REDIRECT_ACTION,
        "STEP_APPROVED",
        "STEP_REJECTED",
        "WORKFLOW_COMMENT",
        "WORKFLOW_REPLY",
        MENTION_ACCESS_ACTION,
        MENTION_ACCESS_REVOKED_ACTION,
        MENTION_TASK_COMPLETED_ACTION,
        "DYNAMIC_BRANCH_SELECTED",
        "PARALLEL_SYNC_AUTHORIZED",
        "PARALLEL_SYNC_RESPONDED",
        "WORKFLOW_ATTACHMENT_UPLOADED",
        "WORKFLOW_ATTACHMENT_DELETED",
        "MEETING_WORKFLOW_LINK",
    }
    for cycle_row in visible_cycle_rows:
        cycle_id = int(cycle_row.id)
        cycle_tab = cycle_tab_by_id[cycle_id]
        cycle_source = cycle_context_by_id.get(cycle_id) or {}
        cycle_audit = (
            list(reversed(audit))
            if cycle_id == int(req.id)
            else AuditLog.query
            .filter_by(request_id=cycle_id)
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
            .all()
        )
        attachment_count = sum(
            1 for log in cycle_audit
            if (getattr(log, "action", None) or "").upper() == "WORKFLOW_ATTACHMENT_UPLOADED"
        )
        attachment_seen = False
        for log in cycle_audit:
            action = (getattr(log, "action", None) or "").upper()
            if action not in cycle_story_actions:
                continue
            if action == "WORKFLOW_ATTACHMENT_UPLOADED":
                if attachment_seen:
                    continue
                attachment_seen = True
                note = (
                    f"تمت إضافة {attachment_count} مرفق"
                    if attachment_count == 1
                    else f"تمت إضافة {attachment_count} مرفقات"
                )
            else:
                meeting_details = _meeting_workflow_audit_details(log)
                note = meeting_details.get("note") or _clean_workflow_note(
                    _strip_workflow_operation_source(
                        audit_display_note(log, audit_viewer)
                    )
                )
            if action == "WORKFLOW_ATTACHMENT_UPLOADED":
                meeting_details = {}
            actor = audit_display_actor(log, audit_viewer)
            actor_name = (
                (getattr(actor, "full_name", None) or getattr(actor, "email", None))
                if actor else None
            ) or "النظام"
            display_action = action_labels.get(action, ui_label(action))
            if action == "WORKFLOW_CYCLE_OPENED" and not cycle_source:
                display_action = "تم فتح دورة جديدة بسبب طلب جديد"
            cycle_story_events.append({
                "id": int(getattr(log, "id", 0) or 0),
                "cycle_request_id": cycle_id,
                "cycle_number": cycle_tab["number"],
                "cycle_label": cycle_tab["label"],
                "cycle_color": cycle_tab["color"],
                "cycle_soft_color": cycle_tab["soft_color"],
                "cycle_border_color": cycle_tab["border_color"],
                "action": display_action,
                "action_code": action,
                "author": actor_name,
                "created_at": getattr(log, "created_at", None),
                "note": note,
                "meeting_id": meeting_details.get("meeting_id"),
                "meeting_title": meeting_details.get("meeting_title"),
                "meeting_url": meeting_details.get("meeting_url"),
                "email_subject": cycle_source.get("subject") or "",
                "email_ref": cycle_source.get("ref_no") or "",
            })
    cycle_story_events.sort(
        key=lambda event: (
            event.get("created_at") or datetime.min,
            int(event.get("id") or 0),
        )
    )

    step_att_counts = {}
    attachment_upload_logs = []
    try:
        attachment_upload_logs = (
            AuditLog.query
            .filter(AuditLog.request_id == req.id)
            .filter(AuditLog.action == 'WORKFLOW_ATTACHMENT_UPLOADED')
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
            .all()
        )
        for lg in attachment_upload_logs:
            try:
                if int(getattr(lg, "target_id", 0) or 0) not in active_attachment_file_ids:
                    continue
            except (TypeError, ValueError):
                continue
            so, _src = _parse_attachment_meta(getattr(lg, 'note', None))
            if so is None:
                continue
            try:
                so = int(so)
            except Exception:
                continue
            step_att_counts[so] = step_att_counts.get(so, 0) + 1
    except Exception:
        pass

    log_map = {}
    try:
        if file_ids:
            file_id_set = {int(file_id) for file_id in file_ids if file_id}
            for lg in attachment_upload_logs:
                fid = getattr(lg, 'target_id', None)
                if not fid or int(fid) not in file_id_set:
                    continue
                fid = int(fid)
                if fid in log_map:
                    continue
                so, src = _parse_attachment_meta(getattr(lg, 'note', None))
                log_map[fid] = {
                    'step_order': so,
                    'source': src,
                    'uploaded_at': getattr(lg, 'created_at', None),
                    'user_id': getattr(lg, 'user_id', None),
                }
    except Exception:
        log_map = {}

    try:
        active_mention_logs = _active_mention_access_logs(req.id)
    except Exception:
        active_mention_logs = {}

    user_ids = {int(req.requester_id)} if req.requester_id else set()
    user_ids.update(
        int(manager.id)
        for manager in attendance_delay_direct_managers
        if getattr(manager, "id", None)
    )
    for step in steps:
        for user_id in (step.approver_user_id, step.decided_by_id):
            if user_id:
                user_ids.add(int(user_id))
    for step in all_cycle_story_steps:
        for user_id in (step.approver_user_id, step.decided_by_id):
            if user_id:
                user_ids.add(int(user_id))
    user_ids.update(
        int(file_item.owner_id)
        for file_item in files_map.values()
        if getattr(file_item, "owner_id", None)
    )
    user_ids.update(
        int(meta["user_id"])
        for meta in log_map.values()
        if meta.get("user_id")
    )
    user_ids.update(int(user_id) for user_id in active_mention_logs)
    try:
        for escalation in list(getattr(req, "escalations", None) or []):
            if getattr(escalation, "to_user_id", None):
                user_ids.add(int(escalation.to_user_id))
            for target_id in (escalation.targets or "").split(","):
                if target_id.strip().isdigit():
                    user_ids.add(int(target_id.strip()))
    except Exception:
        pass

    users_map = {
        int(user.id): user
        for user in (User.query.filter(User.id.in_(user_ids)).all() if user_ids else [])
    }
    user_org_path_map = {}
    department_ids = {
        int(step.approver_department_id)
        for step in steps if step.approver_department_id
    }
    department_ids.update(
        int(step.approver_department_id)
        for step in all_cycle_story_steps
        if step.approver_department_id
    )
    directorate_ids = {
        int(step.approver_directorate_id)
        for step in steps if step.approver_directorate_id
    }
    directorate_ids.update(
        int(step.approver_directorate_id)
        for step in all_cycle_story_steps
        if step.approver_directorate_id
    )
    unit_ids = {
        int(step.approver_unit_id)
        for step in steps if step.approver_unit_id
    }
    unit_ids.update(
        int(step.approver_unit_id)
        for step in all_cycle_story_steps
        if step.approver_unit_id
    )
    section_ids = {
        int(step.approver_section_id)
        for step in steps if step.approver_section_id
    }
    section_ids.update(
        int(step.approver_section_id)
        for step in all_cycle_story_steps
        if step.approver_section_id
    )
    division_ids = {
        int(step.approver_division_id)
        for step in steps if step.approver_division_id
    }
    division_ids.update(
        int(step.approver_division_id)
        for step in all_cycle_story_steps
        if step.approver_division_id
    )
    org_node_ids = {
        int(step.approver_org_node_id)
        for step in steps if step.approver_org_node_id
    }
    org_node_ids.update(
        int(step.approver_org_node_id)
        for step in all_cycle_story_steps
        if step.approver_org_node_id
    )
    committee_ids = {
        int(step.approver_committee_id)
        for step in steps if step.approver_committee_id
    }
    committee_ids.update(
        int(step.approver_committee_id)
        for step in all_cycle_story_steps
        if step.approver_committee_id
    )
    depts_map = {
        int(row.id): row for row in (
            Department.query.filter(Department.id.in_(department_ids)).all()
            if department_ids else []
        )
    }
    dirs_map = {
        int(row.id): row for row in (
            Directorate.query.filter(Directorate.id.in_(directorate_ids)).all()
            if directorate_ids else []
        )
    }
    units_map = {
        int(row.id): row for row in (
            Unit.query.filter(Unit.id.in_(unit_ids)).all()
            if unit_ids else []
        )
    }
    sections_map = {
        int(row.id): row for row in (
            Section.query.filter(Section.id.in_(section_ids)).all()
            if section_ids else []
        )
    }
    divisions_map = {
        int(row.id): row for row in (
            Division.query.filter(Division.id.in_(division_ids)).all()
            if division_ids else []
        )
    }
    org_nodes_map = {
        int(row.id): row for row in (
            OrgNode.query.filter(OrgNode.id.in_(org_node_ids)).all()
            if org_node_ids else []
        )
    }
    org_node_approver_names_map = org_node_approver_names(org_node_ids)
    committees_map = {
        int(row.id): row for row in (
            Committee.query.filter(Committee.id.in_(committee_ids)).all()
            if committee_ids else []
        )
    }
    reopen_step_options = [
        {
            "order": int(step.step_order),
            "label": _step_target_label(
                step,
                users_map=users_map,
                depts_map=depts_map,
                dirs_map=dirs_map,
                units_map=units_map,
                sections_map=sections_map,
                divisions_map=divisions_map,
                committees_map=committees_map,
            ),
        }
        for step in steps
        if int(step.step_order or 0) <= int(inst.current_step_order or 0)
    ] if can_reopen_workflow else []
    committee_summaries = build_committee_summaries(
        committee_ids=(
            step.approver_committee_id
            for step in steps
            if (step.approver_kind or "").strip().upper() == "COMMITTEE"
            and step.approver_committee_id
        )
    )
    cycle_story_events_by_request_id = {}
    for event in cycle_story_events:
        cycle_story_events_by_request_id.setdefault(
            int(event.get("cycle_request_id") or 0),
            [],
        ).append(event)
    cycle_story_cycles = [
        {
            "id": cycle_tab["id"],
            "number": cycle_tab["number"],
            "label": cycle_tab["label"],
            "status_label": cycle_tab["status_label"],
            "color": cycle_tab["color"],
            "soft_color": cycle_tab["soft_color"],
            "border_color": cycle_tab["border_color"],
            "is_current": cycle_tab["is_current"],
            "steps": cycle_steps_by_request_id.get(cycle_tab["id"], []),
            "events": cycle_story_events_by_request_id.get(cycle_tab["id"], []),
        }
        for cycle_tab in cycle_tabs
    ]
    mentioned_users = []
    mentioned_task_statuses = {}
    mention_removable_user_ids = set()
    story_mentions_by_step = {}
    try:
        mentioned_users = [
            users_map[uid]
            for uid in sorted(active_mention_logs)
            if uid in users_map
        ]
        is_super_admin_user = bool(current_user.has_role("SUPER_ADMIN"))
        mention_removable_user_ids = {
            uid
            for uid, log in active_mention_logs.items()
            if is_super_admin_user or int(getattr(log, "user_id", 0) or 0) == int(current_user.id)
        }
        if inst:
            mention_tasks = (
                WorkflowStepTask.query
                .filter(
                    WorkflowStepTask.instance_id == inst.id,
                    _mention_task_note_filter(),
                )
                .order_by(WorkflowStepTask.step_order.desc(), WorkflowStepTask.id.desc())
                .all()
            )
            for mention_task in mention_tasks:
                user_id = int(mention_task.assignee_user_id or 0)
                if user_id and user_id not in mentioned_task_statuses:
                    mentioned_task_statuses[user_id] = mention_task.status

        # Keep the participant beside the step where they were mentioned so
        # the story reader explains who joined the workflow and why.
        for user_id, mention_log in active_mention_logs.items():
            user = users_map.get(int(user_id))
            if not user:
                continue
            step_order, _source = _parse_attachment_meta(getattr(mention_log, "note", None))
            try:
                step_order = int(step_order) if step_order is not None else 0
            except (TypeError, ValueError):
                step_order = 0
            story_mentions_by_step.setdefault(step_order, []).append(user)
    except Exception:
        mentioned_users = []
        mentioned_task_statuses = {}
        mention_removable_user_ids = set()
        story_mentions_by_step = {}

    def _human_size(num_bytes):
        try:
            n = int(num_bytes or 0)
        except Exception:
            n = 0
        if n < 1024:
            return f"{n} B"
        kb = n / 1024
        if kb < 1024:
            return f"{kb:.1f} KB"
        mb = kb / 1024
        if mb < 1024:
            return f"{mb:.1f} MB"
        gb = mb / 1024
        return f"{gb:.2f} GB"

    def _source_label(src):
        s = (src or '').strip().upper()
        if not s:
            return 'غير محدد'
        if s == 'CREATE':
            return 'إنشاء الطلب'
        if s == 'STEP_DECISION':
            return 'قرار خطوة'
        if s == 'ARCHIVE_UPLOAD':
            return 'رفع من الأرشيف'
        if s == 'MANUAL_UPLOAD':
            return 'رفع يدوي'
        if s == 'CORRESPONDENCE_CARD':
            return 'بطاقة PDF للمعاملة'
        if s == 'CORRESPONDENCE':
            return 'مرفق معاملة'
        if s == 'NOTE_COMMENT':
            return 'تعليق'
        if s == 'NOTE_REPLY':
            return 'رد'
        if s.startswith('NOTE_'):
            return 'تعليق/رد'
        return s

    pre_att_items = []
    step_att_items = {}
    unknown_att_items = []
    try:
        for a in atts:
            f = files_map.get(a.archived_file_id)
            if not f or getattr(f, 'is_deleted', False):
                continue

            meta = log_map.get(int(f.id), {})
            so = meta.get('step_order')
            src = meta.get('source')

            # Best-effort: consider create/archive/manual as step 0
            if so is None and src and str(src).strip().upper() in ('CREATE', 'ARCHIVE_UPLOAD', 'MANUAL_UPLOAD'):
                so = 0

            uploaded_at_dt = meta.get('uploaded_at') or getattr(f, 'upload_date', None)
            uploaded_at = uploaded_at_dt.strftime('%Y-%m-%d %H:%M') if uploaded_at_dt else None

            u = None
            uid = meta.get('user_id')
            if uid:
                u = users_map.get(int(uid))
            if u is None and getattr(f, 'owner_id', None):
                u = users_map.get(int(getattr(f, 'owner_id')))

            uploaded_by = None
            if u:
                uploaded_by = getattr(u, 'email', None) or getattr(u, 'full_name', None) or getattr(u, 'name', None)

            item = {
                'file_id': int(f.id),
                'name': getattr(f, 'original_name', None) or getattr(f, 'stored_name', None) or f"File #{f.id}",
                'size_human': _human_size(getattr(f, 'file_size', 0)),
                'file_type': getattr(f, 'file_type', None),
                'uploaded_by': uploaded_by,
                'uploaded_at': uploaded_at,
                'source_label': _source_label(src),
            }

            if so is None:
                unknown_att_items.append(item)
                continue

            try:
                so_int = int(so)
            except Exception:
                unknown_att_items.append(item)
                continue

            if so_int <= 0:
                pre_att_items.append(item)
            else:
                step_att_items.setdefault(so_int, []).append(item)
    except Exception:
        pre_att_items = []
        step_att_items = {}
        unknown_att_items = []


    # escalation counts per step
    step_esc_counts = {}
    total_escalations = 0
    try:
        escs = RequestEscalation.query.filter_by(request_id=req.id).all()
        for e in escs:
            total_escalations += 1
            so = getattr(e, 'step_order', None)
            if so is None:
                continue
            try:
                so_int = int(so)
            except Exception:
                continue
            step_esc_counts[so_int] = step_esc_counts.get(so_int, 0) + 1
    except Exception:
        step_esc_counts = {}
        total_escalations = 0
    # =========================
    # PARALLEL_SYNC UI helpers
    # =========================
    parallel_tasks = []
    my_parallel_task = None
    can_bypass_parallel = False
    can_bypass_parallel_as_committee_chair = False
    try:
        if current_step and (getattr(current_step, "mode", "") or "").strip().upper() == "PARALLEL_SYNC":
            if not view_as_readonly:
                try:
                    ensure_parallel_tasks(req, inst, current_step)
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    logger.exception("Failed to ensure parallel tasks for request %s step %s", req.id, current_step.step_order)

            parallel_tasks = (
                WorkflowStepTask.query
                .options(joinedload(WorkflowStepTask.assignee))
                .filter_by(instance_id=inst.id, step_order=current_step.step_order)
                .order_by(WorkflowStepTask.assignee_user_id.asc())
                .all()
            )

            # Find my task (directly or via delegation identity)
            actor_ids = []
            try:
                actor_ids = [int(u.id) for u in (actor_users or []) if getattr(u, "id", None)]
            except Exception:
                actor_ids = []
            if not actor_ids:
                actor_ids = [int(current_user.id)]

            my_parallel_task = (
                WorkflowStepTask.query
                .filter(
                    WorkflowStepTask.instance_id == inst.id,
                    WorkflowStepTask.step_order == current_step.step_order,
                    WorkflowStepTask.assignee_user_id.in_(actor_ids),
                )
                .first()
            )

            selected_actor = _workflow_actor()
            last_actor_id = int(getattr(inst, "last_step_actor_id", 0) or 0)
            if _is_admin(selected_actor):
                can_bypass_parallel = True
            elif last_actor_id and last_actor_id == int(selected_actor.id):
                can_bypass_parallel = True

            # Apply the selected persona consistently to the parallel-step
            # controls.  The real account remains available only in the
            # protected technical audit trail.
            if not can_bypass_parallel and can_committee_chair_bypass_parallel_step(
                selected_actor.id,
                current_step,
            ):
                can_bypass_parallel = True
                can_bypass_parallel_as_committee_chair = True

            if not parallel_tasks:
                parallel_awaiting_authorization = True
                candidate_ids = resolve_parallel_candidate_user_ids(req, inst, current_step)
                candidate_map = {
                    int(u.id): u
                    for u in User.query.filter(User.id.in_(candidate_ids)).all()
                } if candidate_ids else {}
                parallel_candidates = sorted(
                    (candidate_map[uid] for uid in candidate_ids if uid in candidate_map),
                    key=lambda u: ((u.full_name or u.email or "").casefold(), int(u.id)),
                )
                # Selecting the initial participants remains reserved for the
                # previous-step actor or an administrator.  A chair can only
                # bypass already assigned committee members.
                can_authorize_parallel = (
                    can_bypass_parallel
                    and not can_bypass_parallel_as_committee_chair
                )
    except Exception:
        parallel_tasks = []
        my_parallel_task = None
        can_bypass_parallel = False
        can_bypass_parallel_as_committee_chair = False

    # In PARALLEL_SYNC: show action buttons only to the assignee who still has a PENDING task.
    try:
        if current_step and (getattr(current_step, "mode", "") or "").strip().upper() == "PARALLEL_SYNC":
            if my_parallel_task and (getattr(my_parallel_task, "status", "") or "") == "PENDING":
                can_decide = execution.get("execution_context") == "SELF" or (
                    execution_can_approve or execution_can_reject
                )
            else:
                can_decide = False
    except Exception:
        pass

    if view_as_readonly:
        can_manage_quick_endorsements = False
        can_use_secretary_endorsements = False
        can_use_employee_endorsements = False
        can_decide = False
        can_escalate = False
        can_close = False
        can_delete_request = False
        can_delete_workflow_comments = False
        can_reopen_workflow = False
        can_bypass_parallel = False
        can_bypass_parallel_as_committee_chair = False
        can_authorize_parallel = False
        hierarchy_bypass_step = None
        assistant_secretary_redirect_targets = []
        attendance_delay_employee_form = False
    else:
        can_manage_quick_endorsements = _can_manage_quick_endorsements(current_user)
        can_use_secretary_endorsements = _can_use_secretary_endorsements(current_user)
        can_use_employee_endorsements = _can_use_employee_endorsements(current_user)

    # The calendar shortcut is intentionally manual, but it saves users from
    # re-entering the active step's SLA deadline when one is available.
    calendar_suggested_due_at = getattr(current_step, "due_at", None) if current_step else None
    try:
        calendar_suggested_local = to_local_time(calendar_suggested_due_at)
    except Exception:
        calendar_suggested_local = None
    if calendar_suggested_local is None:
        calendar_suggested_local = datetime.now(app_timezone())
    calendar_suggested_date = calendar_suggested_local.strftime("%Y-%m-%d")
    calendar_suggested_time = calendar_suggested_local.strftime("%H:%M")

    view_template = (
        "workflow/view_request_view_as.html"
        if view_as_readonly
        else "workflow/view_request.html"
    )
    return render_template(
        view_template,
        req=req,
        view_as_readonly=view_as_readonly,
        view_as_user=view_as_user,
        hide_shell=view_as_readonly,
        inst=inst,
        steps=steps,
        current_step=current_step,
        can_decide=can_decide,
        can_escalate=can_escalate,
        can_close=can_close,
        can_delete_request=can_delete_request,
        can_reopen_workflow=can_reopen_workflow,
        reopen_step_options=reopen_step_options,
        attachments=atts,
        files_map=files_map,
        audit=detailed_audit,
        simple_audit=simple_audit,
        simple_comments=simple_comments,
        user_audit=user_audit,
        story_events=story_events,
        can_delete_workflow_comments=can_delete_workflow_comments,
        # Dynamic paths do not have a WorkflowTemplate row, but an administrator
        # must still get the complete audit view so comment controls are usable.
        show_detailed_audit=_should_show_detailed_workflow_audit(
            audit_viewer,
            template,
            can_delete_workflow_comments,
        ),
        users_map=users_map,
        user_org_path_map=user_org_path_map,
        depts_map=depts_map,
        dirs_map=dirs_map,
        units_map=units_map,
        sections_map=sections_map,
        divisions_map=divisions_map,
        org_nodes_map=org_nodes_map,
        org_node_approver_names_map=org_node_approver_names_map,
        committees_map=committees_map,
        committee_summaries=committee_summaries,
        step_att_counts=step_att_counts,
        step_att_items=step_att_items,
        pre_att_items=pre_att_items,
        template=template,
        step_sla_days_map=step_sla_days_map,
        sla_days_remaining_map=sla_days_remaining_map,
        step_escalation_counts=step_esc_counts,
        total_escalations=total_escalations,
        parallel_tasks=parallel_tasks,
        my_parallel_task=my_parallel_task,
        can_bypass_parallel=can_bypass_parallel,
        can_bypass_parallel_as_committee_chair=can_bypass_parallel_as_committee_chair,
        can_authorize_parallel=can_authorize_parallel,
        parallel_awaiting_authorization=parallel_awaiting_authorization,
        parallel_candidates=parallel_candidates,
        next_parallel_step=next_parallel_step,
        next_parallel_candidates=next_parallel_candidates,
        next_dynamic_branch_steps=next_dynamic_branch_steps,
        hierarchy_bypass_step=hierarchy_bypass_step,
        assistant_secretary_redirect_targets=assistant_secretary_redirect_targets,
        mentioned_users=mentioned_users,
        mentioned_task_statuses=mentioned_task_statuses,
        mention_removable_user_ids=mention_removable_user_ids,
        story_mentions_by_step=story_mentions_by_step,
        corr_source=corr_source,
        cycle_root_request=cycle_root_request,
        cycle_tabs=cycle_tabs,
        cycle_story_events=cycle_story_events,
        cycle_story_cycles=cycle_story_cycles,
        cycle_count=len(cycle_tabs),
        corr_status_labels=CORR_STATUS_LABELS,
        corr_action_labels=CORR_ACTION_LABELS,
        execution_context=(
            {"execution_context": "SELF"}
            if view_as_readonly
            else execution
        ),
        attendance_delay_case=attendance_delay_case,
        attendance_delay_secretary_decision=attendance_delay_secretary_decision,
        attendance_schedule_change=attendance_schedule_change,
        attendance_delay_direct_managers=attendance_delay_direct_managers,
        attendance_delay_employee=attendance_delay_employee,
        attendance_delay_employee_form=attendance_delay_employee_form,
        attendance_delay_response_label=ATTENDANCE_DELAY_RESPONSE_LABEL,
        execution_can_approve=execution_can_approve,
        execution_can_reject=execution_can_reject,
        calendar_suggested_due_at=calendar_suggested_due_at,
        calendar_suggested_date=calendar_suggested_date,
        calendar_suggested_time=calendar_suggested_time,
        calendar_reminder_options=CALENDAR_REMINDER_OPTIONS,
        secretary_endorsements=(
            _get_secretary_endorsements(
                seed_defaults=can_manage_quick_endorsements,
                seeded_by=current_user,
            )
            if can_use_secretary_endorsements or can_manage_quick_endorsements
            else ()
        ),
        employee_endorsements=(
            _get_employee_endorsements()
            if can_use_employee_endorsements or can_manage_quick_endorsements
            else ()
        ),
        can_use_secretary_endorsements=can_use_secretary_endorsements,
        can_use_employee_endorsements=can_use_employee_endorsements,
        can_manage_quick_endorsements=can_manage_quick_endorsements,
    )



@workflow_bp.route("/request/<int:request_id>/calendar", methods=["POST"])
@login_required
def add_request_to_calendar(request_id: int):
    """Create a private calendar entry after validating workflow visibility."""
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    actor_users = _workflow_actor_users()

    if execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            abort(403)

    if not _actor_context_can_view_request(req, actor_users):
        abort(403)

    event_input, errors = parse_calendar_event_input(
        request.form,
        forced_event_type="WORKFLOW",
    )
    if errors:
        for error in errors:
            flash(error, "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    instance = WorkflowInstance.query.filter_by(request_id=req.id).first()
    current_step = None
    if instance:
        current_step = (
            WorkflowInstanceStep.query
            .filter_by(
                instance_id=instance.id,
                step_order=instance.current_step_order,
            )
            .first()
        )

    row = UserCalendarEvent(
        owner_user_id=current_user.id,
        title=event_input.title,
        description=event_input.description,
        event_type="WORKFLOW",
        start_at=event_input.start_at,
        end_at=event_input.end_at,
        all_day=event_input.all_day,
        reminder_minutes_before=event_input.reminder_minutes_before,
        workflow_request_id=req.id,
        workflow_step_order=getattr(current_step, "step_order", None),
    )
    db.session.add(row)
    db.session.flush()
    db.session.add(AuditLog(
        request_id=req.id,
        user_id=current_user.id,
        action="WORKFLOW_CALENDAR_EVENT_CREATED",
        note=(
            f"calendar_event_id={row.id} "
            f"step_order={getattr(current_step, 'step_order', None)}"
        ),
        target_type="USER_CALENDAR_EVENT",
        target_id=row.id,
        created_at=datetime.utcnow(),
    ))
    db.session.commit()

    flash("تمت إضافة الموعد المرتبط بالمسار إلى تقويمك.", "success")
    return_to = safe_local_notification_url(request.form.get("return_to"))
    return redirect(return_to or url_for("portal.user_calendar"))


@workflow_bp.route("/request/<int:request_id>/close", methods=["POST"])
@login_required
def close_request(request_id):
    """Let the original creator close a request after its workflow is final."""
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    explicit_decision = None

    if execution.get("execution_context") == "SELF":
        if int(req.requester_id or 0) != int(_workflow_actor().id or 0):
            abort(403)
    else:
        try:
            explicit_decision = authorize_action(
                "CLOSE",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
            )
        except AuthorizationError:
            abort(403)
        if not _actor_context_can_view_request(
            req,
            _workflow_actor_users(),
        ):
            abort(403)

    current_status = (req.status or "").strip().upper()
    if current_status == "CLOSED":
        flash("الطلب مغلق بالفعل.", "info")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    if current_status not in {"APPROVED", "REJECTED"}:
        flash("يمكن إغلاق الطلب بعد انتهاء مساره فقط.", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    # Keep the audience based on the notifications that were actually
    # delivered for this workflow.  This is more precise than rebuilding the
    # route from the current organisation structure, which may have changed
    # since the workflow started.
    close_notification_recipient_ids = {
        int(user_id)
        for (user_id,) in (
            db.session.query(Notification.user_id)
            .filter(
                Notification.target_type == "WorkflowRequest",
                Notification.target_id == req.id,
                Notification.source == "workflow",
                Notification.is_mirror.is_(False),
            )
            .distinct()
            .all()
        )
        if user_id
    }

    req.status = "CLOSED"
    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    record_execution_audit(
        action="REQUEST_CLOSED",
        actual_user_id=current_user.id,
        request_id=req.id,
        target_type="WorkflowRequest",
        target_id=req.id,
        old_status=current_status,
        new_status="CLOSED",
        note=(
            "أغلق منشئ الطلب الطلب بعد انتهاء المسار."
            if execution.get("execution_context") == "SELF"
            else "أُغلق الطلب بصلاحية تشغيلية بالنيابة."
        ),
    )
    _send_workflow_closed_notifications(
        req,
        inst,
        actor_id=int(getattr(current_user, "id", 0) or 0) or None,
    )
    if explicit_decision:
        notify_principal_of_execution(
            explicit_decision,
            action="CLOSE",
            target_label=f"الطلب #{req.id}",
            target_type="WorkflowRequest",
            target_id=req.id,
            link_url=url_for("workflow.view_request", request_id=req.id),
            source="workflow",
            sensitive=True,
        )
    if close_notification_recipient_ids:
        _notify_users(
            close_notification_recipient_ids,
            message=f"تم إغلاق المسار المرتبط بالطلب #{req.id}.",
            ntype="WORKFLOW",
            actor_id=current_user.id,
            req=req,
        )
    db.session.commit()

    flash("تم إغلاق الطلب بنجاح.", "success")
    return redirect(url_for("workflow.view_request", request_id=req.id))


@workflow_bp.route("/request/<int:request_id>/reopen", methods=["POST"])
@login_required
def reopen_request_to_step(request_id):
    """Reopen a workflow request and resume it from a selected prior step."""
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    working_user = _workflow_actor()
    explicit_decision = None
    if execution.get("execution_context") == "SELF":
        if not _user_can_reopen_workflow_request(req, working_user):
            abort(403)
    else:
        try:
            explicit_decision = authorize_action(
                "REOPEN",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
            )
        except AuthorizationError:
            abort(403)

    actor_users = _workflow_actor_users()

    # A selected scoped context must explicitly grant viewing.  Formal
    # delegations remain subject to the principal's normal visibility and
    # confidentiality rules; this check validates the selected context/scope.
    if execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            flash("لا تملك صلاحية الاطلاع ضمن سياق التنفيذ المحدد.", "danger")
            return redirect(url_for("workflow.inbox"))

    if not _actor_context_can_view_request(req, actor_users):
        abort(403)

    target_step_order = request.form.get("target_step_order")
    reason = _strip_workflow_operation_source(request.form.get("reason"))
    sla_mode = request.form.get("sla_mode")
    sla_days = request.form.get("sla_days")
    try:
        target_step = reopen_workflow_to_step(
            req.id,
            target_step_order,
            current_user.id,
            reason,
            auto_commit=False,
            sla_mode=sla_mode,
            sla_days=sla_days,
            effective_user_id=working_user.id,
        )
        if is_sla_suspended(target_step.sla_days):
            sla_message = "تم تعليق SLA للخطوات المعاد فتحها."
        elif (sla_mode or "").strip().upper() == "CUSTOM":
            sla_message = f"تم ضبط SLA على {target_step.sla_days} يومًا لكل خطوة معاد فتحها."
        else:
            sla_message = "تم الإبقاء على SLA الحالي للخطوات المعاد فتحها."
        sync_correspondence_from_workflow(
            req,
            actor_user_id=working_user.id,
            note=(
                f"إعادة فتح مسار الطلب #{req.id} والعودة إلى الخطوة "
                f"{target_step.step_order}: {reason}. {sla_message}"
            ),
        )
        if explicit_decision:
            notify_principal_of_execution(
                explicit_decision,
                action="REOPEN",
                target_label=f"إعادة فتح الطلب #{req.id}",
                target_type="WorkflowRequest",
                target_id=req.id,
                link_url=url_for("workflow.view_request", request_id=req.id),
                source="workflow",
                sensitive=True,
            )
        db.session.commit()
        flash(
            f"تمت إعادة فتح المسار والعودة إلى الخطوة {target_step.step_order}. {sla_message}",
            "success",
        )
    except (TypeError, ValueError) as error:
        db.session.rollback()
        flash(str(error), "danger")
    except Exception:
        db.session.rollback()
        logger.exception("Failed to reopen workflow request %s", req.id)
        flash("تعذر إعادة فتح المسار.", "danger")

    return redirect(url_for("workflow.view_request", request_id=req.id))






# =========================
# Request Attachments (Step-aware view)
# =========================
@workflow_bp.route("/request/<int:request_id>/attachments")
@login_required
def request_attachments(request_id):
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()

    

    # The attachment view follows the one selected work persona too.
    can_view = _actor_context_can_view_request(req, _workflow_actor_users())

    if not can_view:
        abort(403)

    if execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            abort(403)

    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    template = WorkflowTemplate.query.get(inst.template_id) if (inst and inst.template_id) else None

    atts = (
        RequestAttachment.query
        .options(joinedload(RequestAttachment.archived_file))
        .filter_by(request_id=req.id)
        .all()
    )

    files = []
    for a in atts:
        f = getattr(a, "archived_file", None)
        if f and not getattr(f, "is_deleted", False):
            files.append(f)

    total_count = len(files)

    def _human_size(num_bytes: int | None) -> str:
        n = int(num_bytes or 0)
        if n < 1024:
            return f"{n} B"
        kb = n / 1024
        if kb < 1024:
            return f"{kb:.1f} KB"
        mb = kb / 1024
        if mb < 1024:
            return f"{mb:.1f} MB"
        gb = mb / 1024
        return f"{gb:.2f} GB"

    def _source_label(src: str | None) -> str:
        s = (src or "").strip().upper()
        if not s:
            return "غير محدد"
        if s == "CREATE":
            return "إنشاء الطلب"
        if s == "STEP_DECISION":
            return "قرار خطوة"
        if s == "ARCHIVE_UPLOAD":
            return "رفع من الأرشيف"
        if s == "MANUAL_UPLOAD":
            return "رفع يدوي"
        if s == "CORRESPONDENCE_CARD":
            return "بطاقة PDF للمعاملة"
        if s == "CORRESPONDENCE":
            return "مرفق معاملة"
        if s == "NOTE_COMMENT":
            return "تعليق"
        if s == "NOTE_REPLY":
            return "رد"
        if s.startswith("NOTE_"):
            return "تعليق/رد"
        return s

    # Map each file to its first attachment-audit log (upload moment)
    file_ids = [f.id for f in files]
    log_map = {}

    user_ids = set()
    for f in files:
        if getattr(f, "owner_id", None):
            user_ids.add(int(f.owner_id))

    if file_ids:
        logs = (
            AuditLog.query
            .filter(AuditLog.request_id == req.id)
            .filter(AuditLog.action == "WORKFLOW_ATTACHMENT_UPLOADED")
            .filter(AuditLog.target_id.in_(file_ids))
            .order_by(AuditLog.created_at.asc())
            .all()
        )
        for lg in logs:
            fid = getattr(lg, "target_id", None)
            if fid and fid not in log_map:
                log_map[int(fid)] = lg
            if getattr(lg, "user_id", None):
                user_ids.add(int(lg.user_id))

    users_map = {}
    if user_ids:
        users = User.query.filter(User.id.in_(list(user_ids))).all()
        users_map = {u.id: u for u in users}

    items = []
    for f in files:
        lg = log_map.get(int(f.id))
        step_order = None
        source = None
        uploaded_at = None
        uploader = None

        if lg:
            step_order, source = _parse_attachment_meta(getattr(lg, "note", None))
            uploaded_at = getattr(lg, "created_at", None)
            uploader = users_map.get(getattr(lg, "user_id", None))

        # best-effort fallback
        if step_order is None and source and source.strip().upper() in ("CREATE", "ARCHIVE_UPLOAD"):
            step_order = 0

        if uploaded_at is None:
            uploaded_at = getattr(f, "upload_date", None)

        if uploader is None:
            uploader = users_map.get(getattr(f, "owner_id", None))

        uploaded_by = None
        if uploader:
            uploaded_by = uploader.email or uploader.name

        items.append({
            "attachment_id": int(next(
                attachment.id
                for attachment in atts
                if int(attachment.archived_file_id) == int(f.id)
            )),
            "file_id": int(f.id),
            "name": getattr(f, "original_name", None) or getattr(f, "stored_name", None) or f"File #{f.id}",
            "mime_type": getattr(f, "mime_type", None),
            "file_type": getattr(f, "file_type", None),
            "size_human": _human_size(getattr(f, "file_size", 0)),
            "uploaded_by": uploaded_by,
            "uploaded_at": (uploaded_at.strftime("%Y-%m-%d %H:%M") if uploaded_at else None),
            "step_order": step_order,
            "source_label": _source_label(source),
        })

    # Group by step order
    grouped = {}
    for it in items:
        so = it.get("step_order")
        key = 9999 if so is None else int(so)
        grouped.setdefault(key, []).append(it)

    groups = []
    for key in sorted(grouped.keys()):
        if key == 0:
            title = "📌 عند إنشاء الطلب / الإرفاق"
        elif key == 9999:
            title = "❓ غير محدد (مرفقات قديمة)"
        else:
            title = f"🧩 الخطوة {key}"

        groups.append({
            "key": key,
            "title": title,
            "items": grouped[key]
        })

    return render_template(
        "workflow/request_attachments.html",
        req=req,
        inst=inst,
        template=template,
        groups=groups,
        total_count=total_count,
        can_delete_workflow_attachment_ids={
            int(attachment.id)
            for attachment in atts
            if (
                getattr(attachment, "archived_file", None)
                and not getattr(attachment.archived_file, "is_deleted", False)
                and _can_delete_workflow_attachment(
                    _workflow_actor(),
                    req,
                    attachment.archived_file,
                )
            )
        },
    )


# =========================
# Request Escalations (Per request/step)
# =========================
@workflow_bp.route("/request/<int:request_id>/escalations")
@login_required
def request_escalations(request_id):
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()

    

    can_view = _actor_context_can_view_request(req, _workflow_actor_users())

    if not can_view:
        abort(403)

    if execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            abort(403)

    step_raw = (request.args.get('step') or '').strip()
    step_filter = None
    if step_raw and step_raw.isdigit():
        try:
            step_filter = int(step_raw)
        except Exception:
            step_filter = None

    q = (
        RequestEscalation.query
        .options(joinedload(RequestEscalation.from_user))
        .options(joinedload(RequestEscalation.to_user))
        .filter(RequestEscalation.request_id == req.id)
    )

    if step_filter is not None:
        q = q.filter(RequestEscalation.step_order == step_filter)

    escalations = q.order_by(RequestEscalation.created_at.desc()).all()

    users_map = {u.id: u for u in User.query.all()}
    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    template = WorkflowTemplate.query.get(inst.template_id) if (inst and inst.template_id) else None

    return render_template(
        "workflow/request_escalations.html",
        req=req,
        inst=inst,
        template=template,
        escalations=escalations,
        users_map=users_map,
        step_filter=step_filter,
    )


# =========================
# Delete Request (permanent permission or temporary owner revoke)
# =========================
@workflow_bp.route("/request/<int:request_id>/delete", methods=["POST"])
@login_required
def delete_request(request_id):
    """Hard-delete a request while preserving its audit trail."""
    req = WorkflowRequest.query.get_or_404(request_id)
    working_user = _workflow_actor()

    if not can_delete_workflow_request(working_user, req):
        flash("انتهت مهلة الحذف أو لا تملك صلاحية حذف هذا الطلب.", "danger")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    rid = req.id
    requester_id = req.requester_id
    if is_super_admin(working_user):
        deletion_mode = "SUPER_ADMIN"
    elif can_permanently_delete_workflow(working_user):
        deletion_mode = "PERMANENT_PERMISSION"
    else:
        deletion_mode = "TEMPORARY_REVOKE"

    # Collect recipients who have received/handled the request so far (steps + commenters)
    recipients_user_ids = set()
    roles_to_notify = set()

    if requester_id:
        recipients_user_ids.add(int(requester_id))

    try:
        # Anyone who wrote an audit entry on this request (best-effort)
        audit_uids = (
            db.session.query(AuditLog.user_id)
            .filter(AuditLog.request_id == rid)
            .filter(AuditLog.user_id.isnot(None))
            .distinct()
            .all()
        )
        for (uid,) in audit_uids:
            if uid:
                recipients_user_ids.add(int(uid))
    except Exception:
        pass

    inst_for_notify = WorkflowInstance.query.filter_by(request_id=rid).first()
    if inst_for_notify:
        steps_q = WorkflowInstanceStep.query.filter_by(instance_id=inst_for_notify.id)
        if inst_for_notify.current_step_order:
            steps_q = steps_q.filter(WorkflowInstanceStep.step_order <= int(inst_for_notify.current_step_order))
        steps_for_notify = steps_q.all()

        for st in steps_for_notify:
            # who decided
            if getattr(st, 'decided_by_id', None):
                recipients_user_ids.add(int(st.decided_by_id))

            # who should have received the step
            kind = (getattr(st, 'approver_kind', None) or '').upper()
            if kind == 'USER' and getattr(st, 'approver_user_id', None):
                recipients_user_ids.add(int(st.approver_user_id))
            elif kind == 'ROLE' and getattr(st, 'approver_role', None):
                roles_to_notify.add((st.approver_role or '').strip())
            elif kind == 'DEPARTMENT' and getattr(st, 'approver_department_id', None):
                dept_id = int(st.approver_department_id)
                dept_users = (
                    User.query
                    .filter(User.department_id == dept_id)
                    .filter(User.role.in_(['dept_head', 'deputy_head']))
                    .all()
                )
                for u in dept_users:
                    recipients_user_ids.add(int(u.id))
            elif kind == 'DIRECTORATE' and getattr(st, 'approver_directorate_id', None):
                dir_id = int(st.approver_directorate_id)
                dept_ids = [d.id for d in Department.query.filter(Department.directorate_id == dir_id).all()]
                if dept_ids:
                    dir_users = (
                        User.query
                        .filter(User.department_id.in_(dept_ids))
                        .filter(User.role.in_(['directorate_head']))
                        .all()
                    )
                    for u in dir_users:
                        recipients_user_ids.add(int(u.id))

    # Do not notify the deleter themselves
    try:
        recipients_user_ids.discard(int(working_user.id))
    except Exception:
        pass

    try:
        # Build a lightweight snapshot before deleting (for audit + timeline preview)
        snapshot = None
        try:
            inst_snapshot = WorkflowInstance.query.filter_by(request_id=rid).first()
            template_snapshot = WorkflowTemplate.query.get(inst_snapshot.template_id) if (inst_snapshot and inst_snapshot.template_id) else None

            steps_snapshot = []
            if inst_snapshot:
                steps_rows = (
                    WorkflowInstanceStep.query
                    .filter_by(instance_id=inst_snapshot.id)
                    .order_by(WorkflowInstanceStep.step_order.asc())
                    .all()
                )
                # Resolve decided_by emails (best effort)
                decided_by_ids = {int(s.decided_by_id) for s in steps_rows if getattr(s, "decided_by_id", None)}
                decided_map = {}
                if decided_by_ids:
                    for u in User.query.filter(User.id.in_(decided_by_ids)).all():
                        decided_map[int(u.id)] = (u.email or u.name or str(u.id))
                for s in steps_rows:
                    steps_snapshot.append({
                        "step_order": s.step_order,
                        "mode": getattr(s, "mode", "SEQUENTIAL"),
                        "approver_kind": getattr(s, "approver_kind", None),
                        "status": getattr(s, "status", None),
                        "decided_by_id": getattr(s, "decided_by_id", None),
                        "decided_by_email": decided_map.get(int(s.decided_by_id)) if getattr(s, "decided_by_id", None) else None,
                        "decided_at": s.decided_at.isoformat() if getattr(s, "decided_at", None) else None,
                    })

            approvals_snapshot = []
            for a in (
                Approval.query.filter_by(request_id=rid)
                .order_by(Approval.created_at.asc(), Approval.id.asc())
                .all()
            ):
                approvals_snapshot.append({
                    "user_id": a.user_id,
                    "action": a.action,
                    "note": a.note,
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                })

            requester_obj = req.requester
            snapshot = {
                "id": rid,
                "title": req.title,
                "description": req.description,
                "status": req.status,
                "priority": req.priority,
                "created_at": req.created_at.isoformat() if req.created_at else None,
                "requester": {
                    "id": requester_obj.id,
                    "name": requester_obj.name,
                    "email": requester_obj.email,
                    "role": requester_obj.role,
                } if requester_obj else None,
                "request_type": {
                    "id": req.request_type.id,
                    "code": req.request_type.code,
                    "name_ar": req.request_type.name_ar,
                    "name_en": req.request_type.name_en,
                } if getattr(req, "request_type", None) else None,
                "instance": {
                    "id": inst_snapshot.id,
                    "template_id": inst_snapshot.template_id,
                    "template_name": template_snapshot.name if template_snapshot else None,
                    "current_step_order": inst_snapshot.current_step_order,
                    "is_completed": inst_snapshot.is_completed,
                    "last_step_actor_id": inst_snapshot.last_step_actor_id,
                    "last_step_actor_email": inst_snapshot.last_step_actor.email if getattr(inst_snapshot, "last_step_actor", None) else None,
                } if inst_snapshot else None,
                "steps": steps_snapshot,
                "approvals": approvals_snapshot,
                "deleted_at": datetime.utcnow().isoformat(),
                "deleted_by": working_user.email,
            }
        except Exception:
            snapshot = None

        # Detach previous audit entries so FK won't block deletion

        AuditLog.query.filter(AuditLog.request_id == rid).update(
            {
                AuditLog.request_id: None,
                AuditLog.target_type: "WorkflowRequest",
                AuditLog.target_id: rid,
            },
            synchronize_session=False
        )

        # Preserve a user's personal calendar history while removing the
        # foreign-key reference to the workflow that is being deleted.
        UserCalendarEvent.query.filter(
            UserCalendarEvent.workflow_request_id == rid,
        ).update(
            {
                UserCalendarEvent.workflow_request_id: None,
                UserCalendarEvent.workflow_step_order: None,
            },
            synchronize_session=False,
        )

        # Delete dependent workflow rows
        Approval.query.filter_by(request_id=rid).delete(synchronize_session=False)
        RequestEscalation.query.filter_by(request_id=rid).delete(synchronize_session=False)
        RequestAttachment.query.filter_by(request_id=rid).delete(synchronize_session=False)

        inst = WorkflowInstance.query.filter_by(request_id=rid).first()
        if inst:
            # WorkflowInstanceStep uses instance_id (no request_id)
            WorkflowInstanceStep.query.filter_by(instance_id=inst.id).delete(synchronize_session=False)
            db.session.delete(inst)

        # Create deletion audit log (without request_id FK)
        db.session.add(AuditLog(
            action="REQUEST_DELETED",
            user_id=working_user.id,
            target_type="WorkflowRequest",
            target_id=rid,
            note=(
                f"Request #{rid} deleted by {working_user.email} ({deletion_mode})\n"
                + (f"SNAPSHOT_JSON:{json.dumps(snapshot, ensure_ascii=False)}" if snapshot else "")
            )
        ))

        # Notify requester + all parties who received the request so far (steps/handlers)
        message = f"تم حذف الطلب رقم #{rid} بواسطة الإدارة."

        for uid in sorted(recipients_user_ids):
            try:
                emit_event(
                    actor_id=working_user.id,
                    action="REQUEST_DELETED",
                    message=message,
                    target_type="WorkflowRequest",
                    target_id=rid,
                    notify_user_id=int(uid),
                    level="WARNING",
                    auto_commit=False,
                )
            except Exception:
                pass

        for role in sorted({r for r in roles_to_notify if (r or '').strip()}):
            try:
                emit_event(
                    actor_id=working_user.id,
                    action="REQUEST_DELETED",
                    message=message,
                    target_type="WorkflowRequest",
                    target_id=rid,
                    notify_role=(role or '').strip(),
                    level="WARNING",
                    auto_commit=False,
                )
            except Exception:
                pass

        # Finally delete the request
        db.session.delete(req)
        db.session.commit()

        flash("✅ تم حذف الطلب نهائياً.", "success")
        return redirect(url_for("workflow.inbox"))

    except Exception as e:
        db.session.rollback()
        flash(f"تعذّر حذف الطلب: {e}", "danger")
        return redirect(url_for("workflow.view_request", request_id=rid))

@workflow_bp.route("/request/<int:request_id>/escalate", methods=["GET", "POST"])
@login_required
def escalate_request(request_id):
    """Send a first- or second-level alert for the active workflow step.

    Behavior:
    - Level 1 goes to the current assignee(s) and the related directorate head.
    - Level 2 goes to the Assistant Secretary General resolved from the
      canonical organization hierarchy.
    - Creates a warning notification, and also a message in internal 'Messages' inbox.
    - Works against runtime steps, so predefined and dynamic routes share the
    same behavior.
    """
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    working_user = _workflow_actor()
    explicit_decision = None

    

    can_view = _actor_context_can_view_request(req, _workflow_actor_users())

    if not can_view:
        flash("غير مصرح لك بالوصول لهذا الطلب", "danger")
        return redirect(url_for("workflow.inbox"))

    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    template = WorkflowTemplate.query.get(inst.template_id) if (inst and inst.template_id) else None

    if execution.get("execution_context") != "SELF":
        try:
            explicit_decision = authorize_action(
                "FOLLOW_UP",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
            )
        except AuthorizationError:
            abort(403)

    if not inst or getattr(inst, 'is_completed', False):
        flash("لا يمكن إرسال تنبيه لطلب مكتمل أو بدون مسار.", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    steps = (
        WorkflowInstanceStep.query
        .filter_by(instance_id=inst.id)
        .order_by(WorkflowInstanceStep.step_order.asc())
        .all()
    )
    current_step = next((s for s in steps if s.step_order == inst.current_step_order), None)

    if not current_step or current_step.status != "PENDING":
        flash("لا توجد خطوة حالية قابلة لإرسال التنبيه.", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    # Level 1: current step actor(s) + legacy/canonical directorate head.
    step_recips = _step_actor_user_ids(current_step)
    dir_id = _infer_directorate_id_for_step(req, current_step)
    dir_head_ids = _directorate_head_user_ids(dir_id)
    hierarchy_dir_head_ids = _hierarchy_manager_user_ids(
        req,
        current_step,
        {"GENERAL_DIRECTOR", "DIRECTORATE"},
    )
    first_recipient_ids = sorted({
        int(rid)
        for rid in (step_recips + dir_head_ids + hierarchy_dir_head_ids)
        if rid and int(rid) != int(working_user.id)
    })

    # Level 2: the Assistant Secretary General on the relevant hierarchy path.
    second_recipient_ids = sorted({
        int(rid)
        for rid in _hierarchy_manager_user_ids(req, current_step, {"SEC_GEN_ASSIST"})
        if rid and int(rid) != int(working_user.id)
    })
    requested_alert_level = request.form.get("alert_level", type=int) or 1
    recipient_options = {
        1: first_recipient_ids,
        2: second_recipient_ids,
    }
    base_recipient_ids = list(recipient_options.get(requested_alert_level, []))

    # Delegation-aware alert recipients:
    # if any primary recipient (الأصيل) has an active delegation now, notify the delegatee too.
    recipient_ids = list(base_recipient_ids)
    delegation_pairs = []  # (from_user_id, to_user_id)
    try:
        from models import Delegation
        now = datetime.now()
        if base_recipient_ids:
            delegated_rows = (
                Delegation.query
                .filter(
                    Delegation.from_user_id.in_(base_recipient_ids),
                    Delegation.is_active.is_(True),
                    Delegation.starts_at <= now,
                    Delegation.expires_at >= now,
                )
                .all()
            )
            for d in (delegated_rows or []):
                try:
                    fid = int(getattr(d, "from_user_id", 0) or 0)
                    tid = int(getattr(d, "to_user_id", 0) or 0)
                    if tid and tid != int(working_user.id):
                        recipient_ids.append(tid)
                        delegation_pairs.append((fid, tid))
                except Exception:
                    pass
    except Exception:
        pass

    recipient_ids = sorted({int(rid) for rid in recipient_ids if rid and int(rid) != int(working_user.id)})

    recipient_users = []
    if recipient_ids:
        recipient_users = User.query.filter(User.id.in_(recipient_ids)).order_by(User.email.asc()).all()

    first_recipient_users = (
        User.query.filter(User.id.in_(first_recipient_ids)).order_by(User.email.asc()).all()
        if first_recipient_ids else []
    )
    second_recipient_users = (
        User.query.filter(User.id.in_(second_recipient_ids)).order_by(User.email.asc()).all()
        if second_recipient_ids else []
    )

    # For display
    users_map = {u.id: u for u in User.query.all()}
    depts_map = {d.id: d for d in Department.query.all()}
    dirs_map = {d.id: d for d in Directorate.query.all()}
    units_map = {u.id: u for u in Unit.query.all()}
    sections_map = {s.id: s for s in Section.query.all()}
    divisions_map = {d.id: d for d in Division.query.all()}
    committees_map = {c.id: c for c in Committee.query.all()}
    target_label = _step_target_label(current_step, users_map=users_map, depts_map=depts_map, dirs_map=dirs_map, units_map=units_map, sections_map=sections_map, divisions_map=divisions_map, committees_map=committees_map)

    categories = [
        "SLA_RISK",          # خطر تجاوز SLA
        "URGENT",            # عاجل
        "MISSING_INFO",      # نقص معلومات
        "BLOCKED",           # معيق/متوقف
        "CONFLICT",          # تعارض/خلاف
        "NEED_GUIDANCE",     # بحاجة لتوجيه
        "OTHER",             # أخرى
    ]

    if request.method == "POST":
        category = (request.form.get("category") or "").strip()
        desc = (request.form.get("description") or "").strip()

        if requested_alert_level not in (1, 2):
            flash("اختر مستوى تنبيه صحيحًا.", "danger")
            return redirect(request.url)

        if category not in categories:
            flash("اختر نوع تنبيه صحيحًا.", "danger")
            return redirect(request.url)

        if not desc:
            flash("وصف التنبيه مطلوب.", "danger")
            return redirect(request.url)

        if not recipient_ids:
            if requested_alert_level == 2:
                flash("لم يتم العثور على مساعد أمين عام معيّن على مسار الهيكلية لهذا الطلب.", "danger")
            else:
                flash("لا يوجد مستلمون للخطوة الحالية لإرسال التنبيه إليهم.", "danger")
            return redirect(request.url)

        primary_to = int((base_recipient_ids[0] if 'base_recipient_ids' in locals() and base_recipient_ids else recipient_ids[0]))
        targets_str = ",".join(str(i) for i in recipient_ids)

        # Record the alert in the legacy escalation table for compatibility.
        esc = RequestEscalation(
            request_id=req.id,
            from_user_id=working_user.id,
            to_user_id=primary_to,
            category=category,
            description=desc,
            alert_level=requested_alert_level,
            step_order=int(getattr(current_step, 'step_order', 0) or 0),
            targets=targets_str,
        )
        db.session.add(esc)

        # Mark request escalated (legacy flags)
        try:
            req.is_escalated = True
            req.escalated_at = datetime.utcnow()
        except Exception:
            pass

        # Build message (internal communications)
        link = _build_absolute_url(url_for('workflow.view_request', request_id=req.id))
        due = getattr(current_step, 'due_at', None)
        due_str = due.strftime('%Y-%m-%d %H:%M') if due else 'غير محدد'
        remaining_days = None
        try:
            if due:
                diff = (due - datetime.utcnow()).total_seconds()
                remaining_days = int(math.ceil(diff / 86400.0)) if diff > 0 else 0
        except Exception:
            remaining_days = None

        rec_emails = []
        try:
            rec_emails = [u.email for u in recipient_users if getattr(u, 'email', None)]
        except Exception:
            rec_emails = []

        alert_level_label = f"التنبيه {requested_alert_level}"
        subject = f"🚨 {alert_level_label} على الطلب #{req.id} (الخطوة {current_step.step_order})"
        body_lines = [
            f"تم تسجيل {alert_level_label} على مسار الطلب.",
            "",
            f"الطلب: #{req.id} — {req.title or ''}",
            f"المسار: {template.name if template else 'ديناميكي حسب الهيكل الإداري'}",
            f"الخطوة الحالية: {current_step.step_order}",
            f"الجهة المسؤولة: {target_label}",
            f"موعد SLA لهذه الخطوة: {due_str}" + (f" (متبقي {remaining_days} يوم)" if remaining_days is not None else ""),
            "",
            f"سبب/شرح التنبيه (من {working_user.email}):",
            desc,
            "",
        ]

        body_lines += [
            "تم إرسال هذا التنبيه إلى:",
            ("- " + "\n- ".join(rec_emails)) if rec_emails else "- (غير متاح)",
            "",
            "رابط للاطلاع فقط:",
            link,
        ]
        body = "\n".join(body_lines)

        # Level 2 is addressed directly to the Assistant Secretary General;
        # do not label that internal message as a directorate broadcast.
        target_kind = "DIRECTORATE" if requested_alert_level == 1 and dir_id else "USER"
        target_id = int(dir_id) if target_kind == "DIRECTORATE" else primary_to

        msg = Message(
            sender_id=working_user.id,
            subject=subject,
            body=body,
            target_kind=target_kind,
            target_id=target_id,
            created_at=datetime.utcnow(),
            reply_to_id=None,
            is_system_generated=True,
        )
        db.session.add(msg)
        db.session.flush()

        # recipients
        rows = [
            MessageRecipient(
                message_id=msg.id,
                recipient_user_id=int(rid),
                is_read=False,
                read_at=None,
                is_deleted=False,
                deleted_at=None,
            )
            for rid in recipient_ids
        ]
        db.session.add_all(rows)

        # Audit
        db.session.add(
            AuditLog(
                request_id=req.id,
                user_id=working_user.id,
                action="REQUEST_ESCALATION",
                note=f"Alert level={requested_alert_level} step={current_step.step_order} ({category}) targets={targets_str}: {desc[:200]}",
                target_type="WorkflowRequest",
                target_id=req.id,
                created_at=datetime.utcnow(),
            )
        )

        # Notifications (bell + SSE)
        for rid in recipient_ids:
            try:
                emit_event(
                    actor_id=working_user.id,
                    action="REQUEST_ESCALATION",
                    message=f"🚨 {alert_level_label} يحتاج انتباه: #{req.id} (الخطوة {current_step.step_order})",
                    target_type="WorkflowRequest",
                    target_id=req.id,
                    notify_user_id=int(rid),
                    level="WARNING",
                    auto_commit=False,
                )
            except Exception:
                pass

        if explicit_decision:
            notify_principal_of_execution(
                explicit_decision,
                action="FOLLOW_UP",
                target_label=f"تنبيه الطلب #{req.id}",
                target_type="WorkflowRequest",
                target_id=req.id,
                link_url=url_for("workflow.view_request", request_id=req.id),
                source="workflow",
                sensitive=False,
            )

        try:
            db.session.commit()
            flash(f"تم إرسال {alert_level_label} بنجاح.", "warning")
            return redirect(url_for("workflow.view_request", request_id=req.id))
        except Exception as e:
            db.session.rollback()
            flash(f"تعذر إرسال التنبيه: {e}", "danger")

    return render_template(
        "workflow/escalate.html",
        req=req,
        categories=categories,
        recipient_users=recipient_users,
        recipients=recipient_users,
        first_recipient_users=first_recipient_users,
        second_recipient_users=second_recipient_users,
        requested_alert_level=requested_alert_level,
        step_order=(current_step.step_order if current_step else None),
        current_step=current_step,
        target_label=target_label,
        template=template,
    )

# =========================
# Assistant Secretary General Redirect
# =========================
@workflow_bp.route(
    "/request/<int:request_id>/step/<int:step_order>/redirect-to-general-manager",
    methods=["POST"],
)
@login_required
def redirect_assistant_secretary_step(request_id, step_order):
    req = WorkflowRequest.query.get_or_404(request_id)
    working_user = _workflow_actor()
    execution = get_execution_context()
    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    if not inst or int(inst.current_step_order or 0) != int(step_order):
        abort(403)

    step = WorkflowInstanceStep.query.filter_by(
        instance_id=inst.id,
        step_order=step_order,
        status="PENDING",
    ).first()
    if not step or (getattr(step, "mode", "") or "").strip().upper() == "PARALLEL_SYNC":
        abort(403)
    if execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "FORWARD",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            abort(403)

    if not _user_can_act_on_step(working_user, step) or not _is_assistant_secretary_general(working_user, step):
        abort(403)

    targets = _assistant_secretary_redirect_targets(working_user, step)
    target_ids = {int(target["node_id"]) for target in targets}
    try:
        target_node_id = int(request.form.get("target_node_id") or 0)
    except (TypeError, ValueError):
        target_node_id = 0
    if target_node_id not in target_ids:
        abort(403)

    target_node = db.session.get(OrgNode, target_node_id)
    if not target_node:
        abort(404)

    note = _strip_workflow_operation_source(request.form.get("note"))
    target_label = f"مدير عام {target_node.name_ar}"
    old_target_label = step.routing_label or _step_target_label(step) or "الجهة الحالية"

    step.approver_kind = "ORG_NODE"
    step.approver_user_id = None
    step.approver_role = None
    step.approver_department_id = None
    step.approver_directorate_id = None
    step.approver_unit_id = None
    step.approver_section_id = None
    step.approver_division_id = None
    step.approver_org_node_id = target_node.id
    step.approver_committee_id = None
    step.committee_delivery_mode = None
    step.routing_label = target_label
    step.routing_job_title = "مدير عام"
    step.routing_node_label = node_path_label(target_node)
    step.routing_reason = "أعيد التوجيه من مساعد الأمين العام" + (
        f": {note}" if note else ""
    )
    db.session.add(step)

    db.session.add(AuditLog(
        request_id=req.id,
        user_id=working_user.id,
        action=ASSISTANT_SECRETARY_STEP_REDIRECT_ACTION,
        old_status="PENDING",
        new_status="PENDING",
        note=(
            f"أعاد مساعد الأمين العام توجيه الخطوة {step_order} "
            f"من «{old_target_label}» إلى «{target_label}»"
            + (f" — {note}" if note else "")
        ),
        target_type="WORKFLOW_STEP",
        target_id=step.id,
    ))
    db.session.add(AuditLog(
        request_id=req.id,
        user_id=working_user.id,
        action=ASSISTANT_SECRETARY_REDIRECT_FOLLOWER_ACTION,
        note="احتُفظ بمساعد الأمين العام ضمن متابعي الطلب بعد إعادة التوجيه.",
        target_type="USER",
        target_id=working_user.id,
    ))

    target_user_ids = resolve_step_approver_user_ids(step)
    if not target_user_ids:
        db.session.rollback()
        flash("لا يوجد مدير عام مكلّف على الجهة المختارة.", "danger")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    # This hand-off keeps the same step number. Invalidate only the new
    # assignees' earlier visits so a repeated assignment is shown as new while
    # existing followers retain their own read state.
    invalidate_workflow_request_views(req.id, user_ids=target_user_ids)

    actor_label = working_user.full_name or working_user.email or "مساعد الأمين العام"
    for target_user_id in target_user_ids:
        emit_event(
            actor_id=working_user.id,
            action=ASSISTANT_SECRETARY_STEP_REDIRECT_ACTION,
            message=(
                f"أعاد {actor_label} توجيه الطلب #{req.id} إليك لاتخاذ الإجراء "
                f"بصفتك {target_label}."
            ),
            target_type="WorkflowRequest",
            target_id=req.id,
            notify_user_id=target_user_id,
            level="WORKFLOW",
            auto_commit=False,
        )

    sync_correspondence_from_workflow(
        req,
        actor_user_id=working_user.id,
        note=(
            f"إعادة توجيه الخطوة {step_order} من مساعد الأمين العام إلى {target_label}"
            + (f" — {note}" if note else "")
        ),
    )
    db.session.commit()
    flash(f"تمت إعادة توجيه المسار إلى {target_label}.", "success")
    return redirect(url_for("workflow.view_request", request_id=req.id))


# =========================
# Decide Step (Approve/Reject)
# =========================
@workflow_bp.route("/request/<int:request_id>/step/<int:step_order>/decide", methods=["POST"])
@login_required
def decide_request_step(request_id, step_order):
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    explicit_decision = None

    actor_users = _workflow_actor_users()

    if execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            abort(403)

    if not _actor_context_can_view_request(req, actor_users):
        abort(403)

    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    if not inst:
        flash("لا يوجد مسار عمل لهذا الطلب.", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    step = WorkflowInstanceStep.query.filter_by(
        instance_id=inst.id,
        step_order=step_order
    ).first()

    if not step:
        flash("الخطوة غير موجودة.", "danger")
        return redirect(url_for("workflow.view_request", request_id=req.id))
    # The selected work persona is the only identity that may act on this
    # step.  Do not fall back to the signed-in delegate's own assignments:
    # that would mix two inboxes and record the action under the wrong person.
    acting_user = _workflow_actor()
    used_delegation = get_active_delegation()
    if not _user_can_act_on_step(acting_user, step):
        abort(403)

    decision = (request.form.get("decision") or "").strip().upper()
    # This line used to be added by request instrumentation. It is not part of
    # the user's comment and must neither be saved nor sent in notifications.
    note = _strip_workflow_operation_source(request.form.get("note"))
    authorized_parallel_user_ids = request.form.getlist("parallel_assignee_ids")
    selected_dynamic_branch_step_orders = request.form.getlist("dynamic_branch_step_orders")
    if not selected_dynamic_branch_step_orders:
        legacy_branch_order = request.form.get("dynamic_branch_step_order")
        if legacy_branch_order:
            selected_dynamic_branch_step_orders = [legacy_branch_order]

    if decision not in ("APPROVED", "REJECTED"):
        flash("قرار غير صالح.", "danger")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    if execution.get("execution_context") != "SELF":
        operation = "APPROVE" if decision == "APPROVED" else "REJECT"
        try:
            explicit_decision = authorize_action(
                operation,
                module_id=_workflow_authorization_module(req),
                request_obj=req,
            )
        except AuthorizationError:
            abort(403)

        # The grant authorizes a bounded operation on behalf of the principal;
        # the principal must still be the workflow actor for this step.
        acting_user = execution.get("acting_for_user")
        if not acting_user or not _user_can_act_on_step(acting_user, step):
            abort(403)
        used_delegation = None

    saved_paths = []
    attached_count = 0
    mentioned_users = []
    unresolved_mentions = []

    delegation = used_delegation

    try:
        decide_step(req.id, step_order, current_user.id, decision,
                  note=note, auto_commit=False,
                  effective_user_id=acting_user.id,
                  on_behalf_of_id=(acting_user.id if acting_user.id != current_user.id else None),
                   delegation_id=(delegation.id if delegation and acting_user.id != current_user.id else None),
                   authorized_parallel_user_ids=authorized_parallel_user_ids,
                   selected_dynamic_branch_step_orders=selected_dynamic_branch_step_orders)
        sync_correspondence_from_workflow(
            req,
            actor_user_id=acting_user.id,
            note=(
                f"قرار الخطوة {step_order} في مسار #{req.id}: "
                f"{'موافقة' if decision == 'APPROVED' else 'توقيف المسار'}"
                + (f" — {note}" if note else "")
            ),
        )

        # Attach files uploaded with the decision (multiple)
        uploaded_files = _uploaded_files_from_request("files", "scanned_files")
        attachment_batch_id = _new_attachment_batch_id()
        for fs in uploaded_files:
            for archived, saved_path in _save_upload_with_embedded_email_attachments(
                fs, owner_id=acting_user.id, visibility="workflow", description=None
            ):
                if hasattr(archived, "workflow_request_id"):
                    setattr(archived, "workflow_request_id", req.id)

                db.session.add(archived)
                db.session.flush()
                saved_paths.append(saved_path)

                db.session.add(RequestAttachment(request_id=req.id, archived_file_id=archived.id))
                _audit_attachment(
                    req_id=req.id,
                    file_id=archived.id,
                    step_order=step_order,
                    source="STEP_DECISION",
                    original_name=archived.original_name,
                    uploaded_by_id=acting_user.id,
                    batch_id=attachment_batch_id,
                )
                attached_count += 1

        # A comment entered with the action may include mentions.  Create
        # their access/task before distributing the update, so they receive
        # the exact same comment and attachment information as every other
        # active participant.
        mentioned_users, unresolved_mentions = _grant_mention_access(
            req,
            inst,
            note,
            step_order=(getattr(inst, "current_step_order", None) if inst else None),
            send_notifications=False,
        )
        _send_workflow_step_update(
            req,
            inst,
            note=note,
            attached_count=attached_count,
            decision=decision,
            actor_id=acting_user.id,
        )

        if explicit_decision:
            notify_principal_of_execution(
                explicit_decision,
                action=("APPROVE" if decision == "APPROVED" else "REJECT"),
                target_label=f"الطلب #{req.id}",
                target_type="WorkflowRequest",
                target_id=req.id,
                link_url=url_for("workflow.view_request", request_id=req.id),
                source="workflow",
                sensitive=True,
            )

        db.session.commit()
        flash("تم حفظ الإجراء بنجاح.", "success")
        if mentioned_users:
            labels = ", ".join(
                (user.full_name or user.username or user.email or f"#{user.id}")
                for user in mentioned_users[:5]
            )
            extra = "" if len(mentioned_users) <= 5 else f" +{len(mentioned_users) - 5}"
            flash(f"تمت إضافة المذكورين إلى المسار: {labels}{extra}", "info")
        if unresolved_mentions:
            flash(f"لم يتم العثور على: {', '.join(unresolved_mentions[:5])}", "warning")
    except Exception as e:
        db.session.rollback()
        for sp in saved_paths:
            try:
                if os.path.exists(sp):
                    os.remove(sp)
            except Exception:
                pass
        flash(f"خطأ أثناء حفظ الإجراء: {e}", "danger")

    return redirect(url_for("workflow.view_request", request_id=req.id))


# =========================
# PARALLEL_SYNC - Authorize selected assignees
# =========================
@workflow_bp.route("/request/<int:request_id>/step/<int:step_order>/parallel/authorize", methods=["POST"])
@login_required
def authorize_parallel_assignees(request_id: int, step_order: int):
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    actor_users = _workflow_actor_users()

    if not _actor_context_can_view_request(req, actor_users):
        abort(403)

    inst = WorkflowInstance.query.filter_by(request_id=req.id).first_or_404()
    step = WorkflowInstanceStep.query.filter_by(
        instance_id=inst.id,
        step_order=step_order,
    ).first_or_404()
    if (
        int(getattr(inst, "current_step_order", 0) or 0) != int(step_order)
        or (getattr(step, "mode", "") or "").strip().upper() != "PARALLEL_SYNC"
    ):
        flash("الخطوة المتزامنة ليست نشطة حاليًا.", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    if execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "FOLLOW_UP",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
            )
        except AuthorizationError:
            abort(403)

    acting_user = _workflow_actor()
    used_delegation = get_active_delegation()
    if not (
        _is_admin(acting_user)
        or int(getattr(inst, "last_step_actor_id", 0) or 0) == int(acting_user.id)
    ):
        abort(403)

    selected_ids = request.form.getlist("parallel_assignee_ids")
    try:
        selected = authorize_parallel_step(
            req,
            inst,
            step,
            authorized_user_ids=selected_ids,
            actor_user_id=current_user.id,
            effective_user_id=acting_user.id,
            on_behalf_of_id=(acting_user.id if acting_user.id != current_user.id else None),
            delegation_id=(
                used_delegation.id
                if used_delegation and acting_user.id != current_user.id
                else None
            ),
            auto_commit=False,
        )
        sync_correspondence_from_workflow(
            req,
            actor_user_id=acting_user.id,
            note=(
                f"توجيه الخطوة المتزامنة {step_order} في مسار #{req.id} "
                f"إلى {len(selected)} مشارك/مشاركين"
            ),
        )
        db.session.commit()
        flash("تم توجيه الخطوة المتزامنة إلى المختارين فقط.", "success")
    except Exception as exc:
        db.session.rollback()
        flash(f"تعذّر توجيه الخطوة المتزامنة: {exc}", "danger")

    return redirect(url_for("workflow.view_request", request_id=req.id))


# =========================
# PARALLEL_SYNC - Bypass assignee
# =========================
@workflow_bp.route("/request/<int:request_id>/step/<int:step_order>/parallel/bypass", methods=["POST"])
@login_required
def bypass_parallel_assignee(request_id: int, step_order: int):
    req = WorkflowRequest.query.get_or_404(request_id)

    # Delegation-aware viewer: only the selected persona is considered.
    can_view = _actor_context_can_view_request(req, _workflow_actor_users())
    if not can_view:
        abort(403)

    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    if not inst:
        abort(404)

    step = WorkflowInstanceStep.query.filter_by(instance_id=inst.id, step_order=step_order).first()
    if not step:
        abort(404)

    if (getattr(step, "mode", "") or "").strip().upper() != "PARALLEL_SYNC":
        flash("هذه ليست خطوة متزامنة.", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    # The bypass authority belongs to the selected persona, not to the
    # delegate's personal account.  This keeps an active delegation from
    # silently lending either identity's unrelated authority to the other.
    acting_user = _workflow_actor()
    used_delegation = get_active_delegation()
    may_bypass = False
    if _is_admin(acting_user):
        may_bypass = True
    elif int(getattr(inst, "last_step_actor_id", 0) or 0) == int(acting_user.id):
        may_bypass = True
    elif can_committee_chair_bypass_parallel_step(acting_user.id, step):
        may_bypass = True

    if not may_bypass:
        abort(403)

    bypass_all = (request.form.get("bypass_all") or "").strip() == "1"

    raw_assignee = (request.form.get("assignee_user_id") or "").strip()
    assignee_user_id = 0
    if raw_assignee:
        try:
            assignee_user_id = int(raw_assignee)
        except Exception:
            assignee_user_id = 0

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("سبب التجاوز مطلوب.", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    # If bypass_all=1 -> bypass all remaining pending assignees
    if bypass_all:
        try:
            bypass_all_parallel_tasks(
                request_id=req.id,
                step_order=step_order,
                actor_user_id=current_user.id,
                effective_user_id=acting_user.id,
                reason=reason,
                on_behalf_of_id=(acting_user.id if acting_user.id != current_user.id else None),
                auto_commit=False,
            )
            sync_correspondence_from_workflow(
                req,
                actor_user_id=acting_user.id,
                note=f"تجاوز المتبقين في الخطوة {step_order} من مسار #{req.id}: {reason}",
            )
            db.session.commit()
            flash("تم تجاوز جميع المتبقين في الخطوة المتزامنة.", "success")
        except Exception as e:
            db.session.rollback()
            flash(f"تعذّر تجاوز المتبقين: {e}", "danger")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    if not assignee_user_id:
        flash("يرجى اختيار مستخدم للتجاوز أو استخدام (تجاوز المتبقين).", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    try:
        bypass_parallel_task(
            request_id=req.id,
            step_order=step_order,
            actor_user_id=current_user.id,
            effective_user_id=acting_user.id,
            assignee_user_id=assignee_user_id,
            reason=reason,
            on_behalf_of_id=(acting_user.id if acting_user.id != current_user.id else None),
            auto_commit=False,
        )
        sync_correspondence_from_workflow(
            req,
            actor_user_id=acting_user.id,
            note=f"تجاوز مستخدم في الخطوة {step_order} من مسار #{req.id}: {reason}",
        )
        db.session.commit()
        flash("تم تنفيذ التجاوز بنجاح.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"تعذّر تنفيذ التجاوز: {e}", "danger")

    return redirect(url_for("workflow.view_request", request_id=req.id))



# =========================
# Remove a mention
# =========================
@workflow_bp.route("/request/<int:request_id>/mention/<int:mentioned_user_id>/remove", methods=["POST"])
@login_required
def remove_request_mention(request_id: int, mentioned_user_id: int):
    req = WorkflowRequest.query.get_or_404(request_id)
    working_user = _workflow_actor()

    # The selected persona owns its visible workflow contributions.
    if not _actor_context_can_view_request(req, [working_user]):
        abort(403)

    active_grant = _active_mention_access_logs(req.id).get(int(mentioned_user_id))
    if not active_grant:
        flash("هذا المستخدم غير مضاف حاليًا بالمنشن.", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    is_super_admin_user = bool(working_user.has_role("SUPER_ADMIN"))
    grant_owner = audit_principal(active_grant) or getattr(active_grant, "actual_user", None) or getattr(active_grant, "user", None)
    if not is_super_admin_user and int(getattr(grant_owner, "id", 0) or 0) != int(working_user.id):
        abort(403)

    mentioned_user = User.query.get(int(mentioned_user_id))
    mentioned_label = (
        (mentioned_user.full_name or mentioned_user.email)
        if mentioned_user else f"مستخدم #{mentioned_user_id}"
    )

    try:
        now = datetime.utcnow()
        mention_tasks = (
            WorkflowStepTask.query
            .filter(
                WorkflowStepTask.request_id == req.id,
                WorkflowStepTask.assignee_user_id == int(mentioned_user_id),
                _mention_task_note_filter(),
            )
            .all()
        )
        for task in mention_tasks:
            # Keep the runtime row for audit and for a possible re-add, but
            # remove it from the active pending workload immediately.
            if task.status == "PENDING":
                task.status = "BYPASSED"
                task.response = "NONE"
                task.bypassed_by_id = int(working_user.id)
                task.bypass_reason = "Removed from workflow mention"
                task.bypassed_at = now

        db.session.add(AuditLog(
            request_id=req.id,
            user_id=working_user.id,
            action=MENTION_ACCESS_REVOKED_ACTION,
            old_status=req.status,
            new_status=req.status,
            note=f"تمت إزالة المستخدم المشار إليه={mentioned_label}",
            target_type="USER",
            target_id=int(mentioned_user_id),
            created_at=now,
        ))
        db.session.commit()
        flash(f"تمت إزالة {mentioned_label} من المنشن. يمكنك إضافته من جديد في أي وقت.", "success")
    except Exception:
        db.session.rollback()
        logger.exception("Failed to remove workflow mention for request %s", req.id)
        flash("تعذرت إزالة المستخدم من المنشن.", "danger")

    return redirect(url_for("workflow.view_request", request_id=req.id))


# =========================
# Add Note / Comment (without decision)
# =========================
@workflow_bp.route(
    "/request/<int:request_id>/comments/<int:audit_log_id>/delete",
    methods=["POST"],
)
@login_required
def delete_workflow_comment(request_id, audit_log_id):
    """Allow admins to remove a workflow comment or legacy reply."""
    working_user = _workflow_actor()
    if not _is_admin(working_user):
        abort(403)

    req = WorkflowRequest.query.get_or_404(request_id)
    comment = AuditLog.query.filter_by(id=audit_log_id, request_id=req.id).first_or_404()
    if (comment.action or "").upper() not in {"WORKFLOW_COMMENT", "WORKFLOW_REPLY"}:
        abort(404)

    try:
        db.session.delete(comment)
        db.session.add(
            AuditLog(
                request_id=req.id,
                user_id=working_user.id,
                action="WORKFLOW_COMMENT_DELETED",
                old_status=req.status,
                new_status=req.status,
                note="تم حذف تعليق من سجل المسار.",
                target_type="AuditLog",
                target_id=audit_log_id,
            )
        )
        db.session.commit()
        flash("تم حذف التعليق من المسار.", "success")
    except Exception:
        db.session.rollback()
        logger.exception(
            "Failed to delete workflow comment %s from request %s",
            audit_log_id,
            req.id,
        )
        flash("تعذر حذف التعليق.", "danger")

    return redirect(url_for("workflow.view_request", request_id=req.id))


@workflow_bp.route("/endorsements/manage", methods=["POST"])
@login_required
def manage_secretary_endorsements():
    """Add, edit, or remove prepared endorsements for one selected audience."""
    working_user = _workflow_actor()
    if not _can_manage_quick_endorsements(working_user):
        abort(403)

    action = (request.form.get("action") or "").strip().upper()
    request_id = request.form.get("request_id")
    delay_case_id = request.form.get("delay_case_id")
    raw_audience = request.form.get("endorsement_audience")
    audience = _normalize_endorsement_audience(raw_audience)
    # Forms from the old single-list screen continue to manage the Secretary
    # General list.  New employee forms always submit their explicit audience.
    if not audience:
        if (raw_audience or "").strip():
            abort(400)
        audience = ENDORSEMENT_AUDIENCE_SECRETARY

    try:
        if action == "ADD":
            text = " ".join((request.form.get("endorsement_text") or "").split())
            if not text or len(text) > 160:
                flash("اكتب تأشيرة بين حرف واحد و160 حرفًا.", "warning")
                return _endorsement_redirect(request_id, delay_case_id)

            row = WorkflowQuickEndorsement.query.filter(
                WorkflowQuickEndorsement.audience == audience,
                func.lower(WorkflowQuickEndorsement.text) == text.casefold()
            ).first()
            if row and row.is_active:
                flash("هذه التأشيرة موجودة بالفعل.", "info")
                return _endorsement_redirect(request_id, delay_case_id)
            if row:
                row.is_active = True
                row.sort_order = (
                    db.session.query(func.max(WorkflowQuickEndorsement.sort_order))
                    .filter(WorkflowQuickEndorsement.audience == audience)
                    .scalar() or 0
                ) + 1
                audit_action = "WORKFLOW_ENDORSEMENT_RESTORED"
            else:
                row = WorkflowQuickEndorsement(
                    audience=audience,
                    text=text,
                    sort_order=(
                        db.session.query(func.max(WorkflowQuickEndorsement.sort_order))
                        .filter(WorkflowQuickEndorsement.audience == audience)
                        .scalar() or 0
                    ) + 1,
                    created_by_id=working_user.id,
                )
                db.session.add(row)
                db.session.flush()
                audit_action = "WORKFLOW_ENDORSEMENT_CREATED"

            db.session.add(AuditLog(
                user_id=working_user.id,
                action=audit_action,
                note=text,
                target_type=f"WORKFLOW_{audience}_ENDORSEMENT",
                target_id=row.id,
            ))
            db.session.commit()
            flash("تمت إضافة التأشيرة.", "success")

        elif action == "EDIT":
            try:
                endorsement_id = int(request.form.get("endorsement_id"))
            except (TypeError, ValueError):
                abort(400)
            text = " ".join((request.form.get("endorsement_text") or "").split())
            if not text or len(text) > 160:
                flash("اكتب تأشيرة بين حرف واحد و160 حرفًا.", "warning")
                return _endorsement_redirect(request_id, delay_case_id)
            row = WorkflowQuickEndorsement.query.filter_by(
                id=endorsement_id,
                audience=audience,
                is_active=True,
            ).first()
            if not row:
                abort(404)
            duplicate = WorkflowQuickEndorsement.query.filter(
                WorkflowQuickEndorsement.id != row.id,
                WorkflowQuickEndorsement.audience == audience,
                WorkflowQuickEndorsement.is_active.is_(True),
                func.lower(WorkflowQuickEndorsement.text) == text.casefold(),
            ).first()
            if duplicate:
                flash("هذه التأشيرة موجودة بالفعل.", "info")
                return _endorsement_redirect(request_id, delay_case_id)
            old_text = row.text
            row.text = text
            db.session.add(AuditLog(
                user_id=working_user.id,
                action="WORKFLOW_ENDORSEMENT_UPDATED",
                note=f"{old_text} ← {text}",
                target_type=f"WORKFLOW_{audience}_ENDORSEMENT",
                target_id=row.id,
            ))
            db.session.commit()
            flash("تم تعديل التأشيرة.", "success")

        elif action == "REMOVE":
            try:
                endorsement_id = int(request.form.get("endorsement_id"))
            except (TypeError, ValueError):
                abort(400)
            row = WorkflowQuickEndorsement.query.filter_by(
                id=endorsement_id,
                audience=audience,
                is_active=True,
            ).first()
            if not row:
                abort(404)
            row.is_active = False
            db.session.add(AuditLog(
                user_id=working_user.id,
                action="WORKFLOW_ENDORSEMENT_REMOVED",
                note=row.text,
                target_type=f"WORKFLOW_{audience}_ENDORSEMENT",
                target_id=row.id,
            ))
            db.session.commit()
            flash("تمت إزالة التأشيرة.", "success")
        else:
            abort(400)
    except Exception:
        db.session.rollback()
        logger.exception("Failed to update workflow quick endorsements")
        flash("تعذر تحديث التأشيرات.", "danger")

    return _endorsement_redirect(request_id, delay_case_id)


@workflow_bp.route("/request/<int:request_id>/note", methods=["POST"])
@login_required
def add_request_note(request_id):
    req = WorkflowRequest.query.get_or_404(request_id)
    execution = get_execution_context()
    working_user = _workflow_actor()
    explicit_decisions = []

    

    can_view = _actor_context_can_view_request(req, _workflow_actor_users())

    if not can_view:
        abort(403)

    if execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            abort(403)

    if execution.get("execution_context") != "SELF":
        try:
            authorize_action(
                "VIEW",
                module_id=_workflow_authorization_module(req),
                request_obj=req,
                require_formal=False,
            )
        except AuthorizationError:
            abort(403)

    endorsement_ids = request.form.getlist("endorsement_ids")
    if not endorsement_ids:
        legacy_endorsement_id = request.form.get("endorsement_id")
        endorsement_ids = [legacy_endorsement_id] if legacy_endorsement_id else []

    raw_endorsement_audience = request.form.get("endorsement_audience")
    endorsement_audience = _normalize_endorsement_audience(raw_endorsement_audience)
    if endorsement_ids:
        if (raw_endorsement_audience or "").strip() and not endorsement_audience:
            abort(400)

        # Old clients did not submit an audience.  Resolve it only when the
        # actor has exactly one list available, so an employee can never use
        # a Secretary-General endorsement by supplying its database ID.
        if not endorsement_audience:
            allowed_audiences = []
            if _can_use_secretary_endorsements(working_user):
                allowed_audiences.append(ENDORSEMENT_AUDIENCE_SECRETARY)
            if _can_use_employee_endorsements(working_user):
                allowed_audiences.append(ENDORSEMENT_AUDIENCE_EMPLOYEE)
            if len(allowed_audiences) != 1:
                abort(403 if not allowed_audiences else 400)
            endorsement_audience = allowed_audiences[0]

        if (
            endorsement_audience == ENDORSEMENT_AUDIENCE_SECRETARY
            and not _can_use_secretary_endorsements(working_user)
        ):
            abort(403)
        if (
            endorsement_audience == ENDORSEMENT_AUDIENCE_EMPLOYEE
            and not _can_use_employee_endorsements(working_user)
        ):
            abort(403)

        endorsement_notes = _quick_endorsement_notes(
            endorsement_ids,
            endorsement_audience,
        )
        if endorsement_notes is None:
            abort(400)
    else:
        endorsement_notes = []

    free_note = _strip_workflow_operation_source(request.form.get("note"))
    note = "\n".join(endorsement_notes or []) or free_note
    # A note never changes the workflow state. Keep one unified action for
    # all users; legacy WORKFLOW_REPLY audit entries remain readable.
    kind = "COMMENT"

    uploaded_files = _uploaded_files_from_request("files", "scanned_files")

    if not note and not uploaded_files:
        flash("يرجى كتابة نص أو إرفاق ملف/ملفات.", "warning")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    if execution.get("execution_context") != "SELF":
        requested_actions = []
        if note:
            requested_actions.append("FOLLOW_UP")
        if uploaded_files:
            requested_actions.append("EDIT")
        try:
            for requested_action in requested_actions:
                explicit_decisions.append(
                    authorize_action(
                        requested_action,
                        module_id=_workflow_authorization_module(req),
                        request_obj=req,
                    )
                )
        except AuthorizationError:
            abort(403)

    # determine current step order (best-effort)
    inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
    step_order = None
    if inst and inst.current_step_order:
        step_order = int(inst.current_step_order)

    saved_paths = []
    try:
        # 1) Save note (if any)
        if note:
            audit_note = note
            if step_order is not None and free_note:
                # Keep the step context in an internal line.  Display helpers
                # remove it from the visible comment, while the story reader
                # can still place the later comment beside its originating
                # step.
                audit_note = f"{note}\nمصدر العملية: workflow_comment | step={step_order}"
            db.session.add(AuditLog(
                request_id=req.id,
                user_id=working_user.id,
                action=f"WORKFLOW_{kind}",
                old_status=req.status,
                new_status=req.status,
                note=audit_note,
                target_type="WorkflowRequest",
                target_id=req.id,
            ))

        # 2) Save attachments (if any)
        attached_count = 0
        attachment_batch_id = _new_attachment_batch_id()
        for fs in uploaded_files:
            for archived, saved_path in _save_upload_with_embedded_email_attachments(
                fs, owner_id=working_user.id, visibility="workflow", description=None
            ):
                if hasattr(archived, "workflow_request_id"):
                    setattr(archived, "workflow_request_id", req.id)

                db.session.add(archived)
                db.session.flush()
                saved_paths.append(saved_path)

                db.session.add(RequestAttachment(request_id=req.id, archived_file_id=archived.id))
                _audit_attachment(
                    req_id=req.id,
                    file_id=archived.id,
                    step_order=step_order,
                    source=f"NOTE_{kind}",
                    original_name=archived.original_name,
                    uploaded_by_id=working_user.id,
                    batch_id=attachment_batch_id,
                )
                attached_count += 1

        contribution = "تعليق ومرفق" if note and attached_count else ("تعليق" if note else "مرفق")
        _complete_mention_task_after_contribution(
            req,
            inst,
            user_id=working_user.id,
            step_order=step_order,
            contribution=contribution,
        )

        # 3) Mentions: grant access + notify mentioned users/roles.
        mentioned_users, unresolved_mentions = _grant_mention_access(
            req,
            inst,
            note,
            step_order=step_order,
        )

        actor_label = working_user.full_name or working_user.email

        # 4) Notifications
        # Build message (note + attachments)
        msg_parts = []
        if note:
            msg_parts.append(note)
        if attached_count:
            msg_parts.append(f"📎 مرفقات جديدة: {attached_count}")
        msg_tail = " | ".join(msg_parts) if msg_parts else "📎 مرفقات جديدة"

        notified_user_ids = set()

        if working_user.id == req.requester_id:
            # Requester -> notify current pending approvers (if any)
            target_ids = []
            if inst:
                st = WorkflowInstanceStep.query.filter_by(
                    instance_id=inst.id,
                    step_order=inst.current_step_order
                ).first()
                if st and st.status == "PENDING":
                    if st.approver_kind == "USER" and st.approver_user_id:
                        target_ids = [int(st.approver_user_id)]
                    elif st.approver_kind == "ROLE" and st.approver_role:
                        users = User.query.filter(User.role.ilike((st.approver_role or "").strip())).all()
                        target_ids = [u.id for u in users]
                    elif st.approver_kind == "DEPARTMENT" and st.approver_department_id:
                        users = User.query.filter(
                            User.department_id == st.approver_department_id,
                            User.role.ilike("dept_head")
                        ).all()
                        target_ids = [u.id for u in users]

            for uid in set(target_ids):
                notified_user_ids.add(int(uid))
                emit_event(
                    actor_id=working_user.id,
                    action="WORKFLOW_REQUESTER_NOTE",
                    message=f"تحديث من مقدم الطلب على الطلب #{req.id}: {msg_tail}",
                    target_type="WorkflowRequest",
                    target_id=req.id,
                    notify_user_id=uid,
                    level="WORKFLOW",
                    track_for_actor=True,
                    auto_commit=False,
                )

        else:
            # Reviewer -> notify requester
            label = "تعليق"
            notified_user_ids.add(int(req.requester_id))
            emit_event(
                actor_id=working_user.id,
                action="WORKFLOW_NOTE",
                message=f"{label} على طلبك #{req.id} من {actor_label}: {msg_tail}",
                target_type="WorkflowRequest",
                target_id=req.id,
                notify_user_id=req.requester_id,
                level="WORKFLOW",
                track_for_actor=True,
                auto_commit=False,
            )

        # ✅ Followers: notify previous approvers so they stay informed
        try:
            followers = _get_request_followers_user_ids(req.id)
            followers.discard(int(working_user.id))
            # avoid duplicates for users already notified above
            for uid in notified_user_ids:
                followers.discard(int(uid))
            if followers:
                label2 = "تحديث" if working_user.id == req.requester_id else ("تعليق" if kind == "COMMENT" else "رد")
                for uid in sorted(followers):
                    emit_event(
                        actor_id=working_user.id,
                        action="WORKFLOW_FOLLOWER_UPDATE",
                        message=f"{label2} على الطلب #{req.id} من {actor_label}: {msg_tail}",
                        target_type="WorkflowRequest",
                        target_id=req.id,
                        notify_user_id=int(uid),
                        level="WORKFLOW",
                        auto_commit=False,
                    )
        except Exception:
            pass

        for explicit_decision in explicit_decisions:
            notify_principal_of_execution(
                explicit_decision,
                action=explicit_decision.action,
                target_label=f"تحديث الطلب #{req.id}",
                target_type="WorkflowRequest",
                target_id=req.id,
                link_url=url_for("workflow.view_request", request_id=req.id),
                source="workflow",
                sensitive=False,
            )

        db.session.commit()
        flash("تم إرسال التحديث بنجاح.", "success")
        if mentioned_users:
            labels = ", ".join([(u.full_name or u.email or f"#{u.id}") for u in mentioned_users[:5]])
            extra = "" if len(mentioned_users) <= 5 else f" +{len(mentioned_users) - 5}"
            flash(f"تمت إضافة المذكورين إلى المسار: {labels}{extra}", "info")
        if unresolved_mentions:
            flash(f"لم يتم العثور على: {', '.join(unresolved_mentions[:5])}", "warning")

    except Exception as e:
        db.session.rollback()
        for sp in saved_paths:
            try:
                if os.path.exists(sp):
                    os.remove(sp)
            except Exception:
                pass
        flash(f"خطأ أثناء إرسال التحديث: {e}", "danger")

    return redirect(url_for("workflow.view_request", request_id=req.id))
