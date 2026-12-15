"""Approval routing for HR leave and permission requests.

The HR request tables predate the generic workflow engine.  This module adds a
small, auditable runtime workflow without changing their public status fields.
Approval and read-only CC recipients are deliberately separate concepts.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Iterable

from sqlalchemy import exists, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, load_only, noload

from extensions import db
from models import (
    AuditLog,
    Delegation,
    Department,
    Directorate,
    EmployeeFile,
    EmployeeResponsibleAssignment,
    HRLeaveRequest,
    HRPermissionRequest,
    HRRequestApprovalStep,
    HRRequestObserver,
    Notification,
    OrgNode,
    OrgNodeAssignment,
    OrgNodeManager,
    OrgNodeType,
    OrgUnitAssignment,
    OrgUnitManager,
    SystemSetting,
    User,
    UserPermission,
)
from utils.notification_links import notification_target_path
from utils.role_codes import canonical_role_key


KIND_LEAVE = "LEAVE"
KIND_PERMISSION = "PERMISSION"

STAGE_DIRECT_MANAGER = "DIRECT_MANAGER"
STAGE_GENERAL_DIRECTOR = "GENERAL_DIRECTOR"
STAGE_ADMINISTRATIVE_AFFAIRS = "ADMINISTRATIVE_AFFAIRS"
STAGE_HR = "HR"
STAGE_SECRETARY_GENERAL = "SECRETARY_GENERAL"

SCOPE_USER = "USER"
SCOPE_GENERAL_DIRECTOR = "GENERAL_DIRECTOR"
SCOPE_ADMINISTRATIVE_AFFAIRS = "ADMINISTRATIVE_AFFAIRS"
SCOPE_HR = "HR"
SCOPE_SECRETARY_GENERAL = "SECRETARY_GENERAL"

# This is deliberately a direct, per-user exception.  It is not resolved
# through ``User.has_perm`` because administrators inherit broad permissions;
# only an explicit UserPermission row may opt a person out of the general HR
# notification audience.
HR_NOTIFICATIONS_EXEMPT_PERMISSION = "HR_NOTIFICATIONS_EXEMPT"

# ``VIEW_ONLY`` is used for the Secretary-General copy of compensatory leave
# requests.  It is never an actionable approval step, but it must be retired
# when the request is cancelled or resubmitted.
ACTIVE_STEP_STATUSES = {"PENDING", "WAITING", "VIEW_ONLY"}

ESCALATION_LEVELS = (1, 2)
ESCALATION_UNIT_MINUTES = "MINUTES"
ESCALATION_UNIT_HOURS = "HOURS"
ESCALATION_UNIT_WORKING_DAYS = "WORKING_DAYS"
ESCALATION_UNITS = frozenset({
    ESCALATION_UNIT_MINUTES,
    ESCALATION_UNIT_HOURS,
    ESCALATION_UNIT_WORKING_DAYS,
})

ESCALATION_TARGET_NONE = "NONE"
ESCALATION_TARGET_AUTO_NEXT = "AUTO_NEXT"
ESCALATION_TARGET_DEPUTY = "DEPUTY"
ESCALATION_TARGET_GENERAL_DIRECTOR = "GENERAL_DIRECTOR"
ESCALATION_TARGET_HR = "HR"
ESCALATION_TARGET_SECRETARY_GENERAL = "SECRETARY_GENERAL"
ESCALATION_TARGET_USER_PREFIX = "USER:"
ESCALATION_REASON_NO_TARGET = "NO_ESCALATION_TARGET"
HR_REQUEST_EVENT_KEY_PREFIX = "hr-request:"
HR_REQUEST_NOTIFICATION_EVENT_INDEX = "uq_notification_hr_request_event"
HR_APPROVAL_TASK_NOTIFICATION_TYPES = (
    "HR_APPROVAL",
    "HR_APPROVAL_REMINDER",
    "HR_APPROVAL_ESCALATED",
)
ESCALATION_FIXED_TARGETS = frozenset({
    ESCALATION_TARGET_NONE,
    ESCALATION_TARGET_AUTO_NEXT,
    ESCALATION_TARGET_DEPUTY,
    ESCALATION_TARGET_GENERAL_DIRECTOR,
    ESCALATION_TARGET_HR,
    ESCALATION_TARGET_SECRETARY_GENERAL,
})


def _normalize(value: str | None) -> str:
    return "".join(ch for ch in (value or "").strip().upper() if ch.isalnum())


def _is_super_admin_actor(user: User | None) -> bool:
    """Return whether *user* is a super-admin in the current work context.

    ``User.has_role`` resolves a selected delegated principal first.  Keep
    delegated sessions scoped to that principal, while using the stored role
    as a defensive fallback in personal mode so a legacy role label cannot
    reject a super-admin at the final approval POST.
    """
    if not user:
        return False

    try:
        if user.has_role("SUPER_ADMIN"):
            return True
    except Exception:
        pass

    delegated_context = False
    try:
        from flask import current_user, has_request_context
        from utils.permissions import is_delegated_identity_selected

        delegated_context = bool(
            has_request_context()
            and getattr(current_user, "is_authenticated", False)
            and int(getattr(current_user, "id", 0) or 0) == int(getattr(user, "id", 0) or 0)
            and is_delegated_identity_selected()
        )
    except Exception:
        # Keep background jobs and older installations working if the
        # delegation helpers are unavailable outside a request context.
        pass

    # In delegated mode ``has_role`` has already evaluated the selected
    # principal. Do not fall back to the technical account's stored role.
    if delegated_context:
        return False

    try:
        raw_role = str(getattr(user, "role", "") or "").strip()
        normalized_role = canonical_role_key(raw_role)
        if normalized_role in {"SUPERADMIN", "SUPER_ADMIN"}:
            return True
        if normalized_role.startswith("SUPER") and "ADMIN" in normalized_role:
            return True
        return "سوبر" in raw_role and ("أدمن" in raw_role or "ادمن" in raw_role)
    except Exception:
        return False


def _is_secretary_general_label(value: str | None) -> bool:
    """Return whether a role/title/org label identifies the Secretary General.

    Deployments have historically stored this value in several places and
    formats (role code, Arabic/English title, or an organizational node).  Do
    not match assistant/deputy titles merely because they contain the same
    words; the label must start with the Secretary-General title itself.
    """
    normalized = _normalize(value)
    if not normalized:
        return False
    if canonical_role_key(value) == "GENERALSECRETARY":
        return True
    return normalized.startswith((
        "GENERALSECRETARY",
        "SECRETARYGENERAL",
        "الأمينالعام",
        "الامينالعام",
        "أمينعام",
        "امينعام",
    ))


def _setting_int(key: str, default: int, minimum: int = 1) -> int:
    try:
        raw = db.session.query(SystemSetting.value).filter(SystemSetting.key == key).scalar()
        value = int((raw or "").strip())
        return value if value >= minimum else default
    except Exception:
        return default


def escalation_setting_key(kind: str, level: int, field: str) -> str:
    kind = (kind or "").strip().upper()
    level = int(level)
    field = (field or "").strip().upper()
    if kind not in {KIND_LEAVE, KIND_PERMISSION} or level not in ESCALATION_LEVELS:
        raise ValueError("INVALID_ESCALATION_POLICY")
    if field not in {"VALUE", "UNIT", "TARGET"}:
        raise ValueError("INVALID_ESCALATION_POLICY_FIELD")
    return f"HR_{kind}_ESCALATION_{level}_{field}"


def normalize_escalation_target(value: str | None) -> str | None:
    target = (value or "").strip().upper()
    if target in ESCALATION_FIXED_TARGETS:
        return target
    if target.startswith(ESCALATION_TARGET_USER_PREFIX):
        user_id = target.removeprefix(ESCALATION_TARGET_USER_PREFIX).strip()
        if user_id.isdigit() and int(user_id) > 0:
            return f"{ESCALATION_TARGET_USER_PREFIX}{int(user_id)}"
    return None


def get_escalation_policies() -> dict[str, dict[int, dict[str, int | str]]]:
    keys = {"HR_APPROVAL_ESCALATION_WORKDAYS"}
    keys.update(
        escalation_setting_key(kind, level, field)
        for kind in (KIND_LEAVE, KIND_PERMISSION)
        for level in ESCALATION_LEVELS
        for field in ("VALUE", "UNIT", "TARGET")
    )
    values = {
        row.key: (row.value or "").strip()
        for row in SystemSetting.query.filter(SystemSetting.key.in_(keys)).all()
    }
    try:
        legacy_days = max(1, int(values.get("HR_APPROVAL_ESCALATION_WORKDAYS") or 2))
    except (TypeError, ValueError):
        legacy_days = 2

    policies: dict[str, dict[int, dict[str, int | str]]] = {
        KIND_LEAVE: {},
        KIND_PERMISSION: {},
    }
    for kind in (KIND_LEAVE, KIND_PERMISSION):
        for level in ESCALATION_LEVELS:
            if kind == KIND_LEAVE:
                default_value = legacy_days
                default_unit = ESCALATION_UNIT_WORKING_DAYS
                default_target = ESCALATION_TARGET_AUTO_NEXT
            else:
                default_value = 60
                default_unit = ESCALATION_UNIT_MINUTES
                default_target = ESCALATION_TARGET_NONE

            try:
                value = min(10080, max(1, int(values.get(
                    escalation_setting_key(kind, level, "VALUE"),
                ) or default_value)))
            except (TypeError, ValueError):
                value = default_value
            unit = (values.get(
                escalation_setting_key(kind, level, "UNIT"),
            ) or default_unit).upper()
            if unit not in ESCALATION_UNITS:
                unit = default_unit
            target = normalize_escalation_target(values.get(
                escalation_setting_key(kind, level, "TARGET"),
            ) or default_target) or default_target
            policies[kind][level] = {
                "value": value,
                "unit": unit,
                "target": target,
            }
    return policies


def get_escalation_policy(kind: str, level: int) -> dict[str, int | str]:
    kind = (kind or "").strip().upper()
    level = int(level)
    if kind not in {KIND_LEAVE, KIND_PERMISSION}:
        raise ValueError("INVALID_REQUEST_KIND")
    if level not in ESCALATION_LEVELS:
        raise ValueError("INVALID_ESCALATION_LEVEL")
    return get_escalation_policies()[kind][level]


def _add_escalation_period(start: datetime, value: int, unit: str) -> datetime:
    if unit == ESCALATION_UNIT_MINUTES:
        return start + timedelta(minutes=value)
    if unit == ESCALATION_UNIT_HOURS:
        return start + timedelta(hours=value)
    return add_working_days(start, value)


def _configured_escalation_count(step: HRRequestApprovalStep) -> int:
    count = max(0, int(getattr(step, "escalation_count", 0) or 0))
    reason = (getattr(step, "escalation_reason", None) or "").strip().upper()
    if count == 1 and reason in {"ACTIVE_DELEGATION", "NO_DIRECT_MANAGER", "NO_ORG_MANAGER"}:
        return 0
    return count


def _has_terminal_no_target_escalation(step: HRRequestApprovalStep) -> bool:
    """Whether a failed escalation has already been closed for this step."""
    return (
        (getattr(step, "escalation_reason", None) or "").strip().upper()
        == ESCALATION_REASON_NO_TARGET
    )


def _next_escalation_level(step: HRRequestApprovalStep) -> int | None:
    if _has_terminal_no_target_escalation(step):
        return None
    level = _configured_escalation_count(step) + 1
    return level if level in ESCALATION_LEVELS else None


def escalation_due_at(
    kind: str,
    level: int,
    assigned_at: datetime,
    *,
    policies: dict[str, dict[int, dict[str, int | str]]] | None = None,
) -> datetime | None:
    policy = (policies or get_escalation_policies())[kind][level]
    if policy["target"] == ESCALATION_TARGET_NONE:
        return None
    return _add_escalation_period(
        assigned_at,
        int(policy["value"]),
        str(policy["unit"]),
    )


def refresh_pending_escalation_deadlines(*, now: datetime | None = None) -> int:
    now = now or datetime.utcnow()
    policies = get_escalation_policies()
    refreshed = 0
    for step in HRRequestApprovalStep.query.filter_by(
        stage_code=STAGE_DIRECT_MANAGER,
        status="PENDING",
    ).all():
        level = _next_escalation_level(step)
        assigned_at = step.assigned_at or step.created_at or now
        step.due_at = (
            escalation_due_at(
                step.request_kind,
                level,
                assigned_at,
                policies=policies,
            )
            if level
            else None
        )
        step.updated_at = now
        refreshed += 1
    return refreshed


def add_working_days(start: datetime, working_days: int) -> datetime:
    """Add Sunday-Thursday working days while preserving the time of day."""
    current = start
    remaining = max(0, int(working_days or 0))
    while remaining:
        current += timedelta(days=1)
        if current.weekday() not in {4, 5}:  # Friday/Saturday
            remaining -= 1
    return current


def _request_link(kind: str, request_id: int) -> str:
    endpoint = "leaves" if kind == KIND_LEAVE else "permissions"
    return f"/portal/hr/approvals/{endpoint}/{int(request_id)}"


def _dismiss_request_task_notifications(kind: str, request_id: int) -> int:
    """Hide task notifications that became stale after a workflow decision.

    Approval-task notifications are actionable only while their workflow stage
    is open.  The decision and approval-history notifications are intentionally
    kept visible, so this only removes the misleading ``waiting for your
    decision`` copies from the portal inbox.
    """
    return (
        Notification.query
        .filter(
            Notification.link_url == _request_link(kind, request_id),
            Notification.source == "portal",
            Notification.is_mirror.is_(False),
            Notification.is_visible.is_(True),
            Notification.type.in_(HR_APPROVAL_TASK_NOTIFICATION_TYPES),
        )
        .update(
            {"is_visible": False, "is_read": True},
            synchronize_session=False,
        )
    )


def dismiss_terminal_hr_request_task_notifications(*, user_id: int | None = None) -> int:
    """Hide legacy approval-task notifications for closed HR requests.

    Older installations may already contain a reminder created before the
    request was finally approved or rejected.  This small, user-scoped cleanup
    keeps those rows from resurfacing without changing notification history or
    touching unrelated portal notifications.
    """
    query = (
        Notification.query
        .with_entities(Notification.id, Notification.link_url)
        .filter(
            Notification.source == "portal",
            Notification.is_mirror.is_(False),
            Notification.is_visible.is_(True),
            Notification.type.in_(HR_APPROVAL_TASK_NOTIFICATION_TYPES),
            Notification.link_url.isnot(None),
        )
    )
    if user_id:
        query = query.filter(Notification.user_id == int(user_id))

    candidates = query.all()
    if not candidates:
        return 0

    request_ids_by_kind: dict[str, set[int]] = {
        KIND_LEAVE: set(),
        KIND_PERMISSION: set(),
    }
    candidate_request_keys: dict[int, tuple[str, int]] = {}
    for notification_id, raw_link in candidates:
        link = (raw_link or "").split("?", 1)[0].rstrip("/")
        parts = link.split("/")
        if len(parts) != 6 or parts[:4] != ["", "portal", "hr", "approvals"]:
            continue
        kind = {
            "leaves": KIND_LEAVE,
            "permissions": KIND_PERMISSION,
        }.get(parts[4])
        try:
            request_id = int(parts[5])
        except (TypeError, ValueError):
            request_id = 0
        if not kind or request_id <= 0:
            continue
        candidate_request_keys[int(notification_id)] = (kind, request_id)
        request_ids_by_kind[kind].add(request_id)

    if not candidate_request_keys:
        return 0

    submitted_ids: dict[str, set[int]] = {
        KIND_LEAVE: set(),
        KIND_PERMISSION: set(),
    }
    for kind, model in (
        (KIND_LEAVE, HRLeaveRequest),
        (KIND_PERMISSION, HRPermissionRequest),
    ):
        request_ids = request_ids_by_kind[kind]
        if not request_ids:
            continue
        submitted_ids[kind] = {
            int(request_id)
            for (request_id,) in (
                model.query
                .with_entities(model.id)
                .filter(model.id.in_(request_ids))
                .filter(func.upper(model.status) == "SUBMITTED")
                .all()
            )
        }

    stale_ids = [
        notification_id
        for notification_id, (kind, request_id) in candidate_request_keys.items()
        if request_id not in submitted_ids[kind]
    ]
    if not stale_ids:
        return 0

    return (
        Notification.query
        .filter(Notification.id.in_(stale_ids))
        .update(
            {"is_visible": False, "is_read": True},
            synchronize_session=False,
        )
    )


def _hr_request_event_key(kind: str, request_id: int, *parts: object) -> str:
    """Return a stable, index-scoped key for one logical HR request event."""
    kind_token = "l" if (kind or "").upper() == KIND_LEAVE else "p"
    normalized_parts = [
        "".join(
            character
            for character in str(part).strip().lower()
            if character.isalnum() or character in {"-", "_"}
        )
        for part in parts
        if part is not None and str(part).strip()
    ]
    suffix = ":".join(normalized_parts) or "event"
    candidate = f"{HR_REQUEST_EVENT_KEY_PREFIX}{kind_token}:{int(request_id)}:{suffix}"
    if len(candidate) <= 64:
        return candidate

    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:24]
    return f"{HR_REQUEST_EVENT_KEY_PREFIX}{kind_token}:{int(request_id)}:{digest}"[:64]


def _is_duplicate_hr_request_event(error: IntegrityError) -> bool:
    message = str(getattr(error, "orig", error) or "").lower()
    return (
        HR_REQUEST_NOTIFICATION_EVENT_INDEX.lower() in message
        or (
            "unique" in message
            and "notification.user_id" in message
            and "notification.event_key" in message
            and "notification.is_mirror" in message
        )
    )


def _add_notification_once(
    *,
    user_id: int,
    message: str,
    ntype: str,
    link_url: str,
    event_key: str | None,
    created_at: datetime,
    email_delivery_mode: str | None = None,
    actor_id: int | None = None,
) -> Notification | None:
    """Insert one recipient copy and tolerate a concurrent duplicate event."""
    if event_key:
        with db.session.no_autoflush:
            existing = (
                db.session.query(Notification.id)
                .filter(
                    Notification.user_id == int(user_id),
                    Notification.event_key == event_key,
                    Notification.is_mirror.is_(False),
                )
                .first()
            )
        if existing:
            return None

    notification_kwargs = {
        "user_id": int(user_id),
        "type": ntype,
        "message": message,
        "source": "portal",
        "link_url": link_url,
        "event_key": event_key,
        "actor_id": actor_id,
        "is_mirror": False,
        "is_read": False,
        "created_at": created_at,
    }
    if email_delivery_mode is not None:
        notification_kwargs["email_delivery_mode"] = email_delivery_mode
    notification = Notification(**notification_kwargs)

    if not event_key:
        db.session.add(notification)
        db.session.flush([notification])
        return notification

    try:
        # The savepoint keeps the surrounding approval transaction usable if
        # another worker wins the same unique event insert concurrently.
        with db.session.begin_nested():
            db.session.add(notification)
            db.session.flush([notification])
    except IntegrityError as error:
        if _is_duplicate_hr_request_event(error):
            return None
        raise
    return notification


def _request_notification_recipient_ids(kind: str, request_id: int) -> set[int]:
    """Return the requester and users assigned to the current approval step."""
    kind = (kind or "").upper()
    row = _request(kind, request_id)
    if not row:
        return set()

    recipient_ids = {int(row.user_id)}
    active_step = next(
        (step for step in approval_steps(kind, request_id) if step.status == "PENDING"),
        None,
    )
    if active_step:
        recipient_ids.update(_step_approver_ids(active_step))
    return recipient_ids


def can_receive_request_notification(user: User, kind: str, request_id: int) -> bool:
    if not user or not getattr(user, "id", None):
        return False
    return int(user.id) in _request_notification_recipient_ids(kind, request_id)


def _notify(
    user_ids: Iterable[int],
    message: str,
    *,
    kind: str,
    request_id: int,
    ntype: str = "HR_APPROVAL",
    event_key: str | None = None,
    decision_actor_id: int | None = None,
) -> None:
    try:
        link = notification_target_path(
            "HR_LEAVE_REQUEST" if kind == KIND_LEAVE else "HR_PERMISSION_REQUEST",
            request_id,
        ) or _request_link(kind, request_id)
    except Exception:
        link = _request_link(kind, request_id)
    recipient_ids = {int(value) for value in user_ids if value}
    authorized_recipient_ids = _request_notification_recipient_ids(kind, request_id)
    if decision_actor_id:
        # ``decide_request`` validates the actor against the active step before
        # changing its status.  Keep that validated actor eligible for the
        # decision receipt after the step is closed or the next one is opened.
        authorized_recipient_ids.add(int(decision_actor_id))
    recipient_ids.intersection_update(authorized_recipient_ids)
    # HR requests use their existing notification audience as the single source
    # of truth for both channels.  This keeps waiting approval stages silent and
    # queues email only when a user actually becomes the current approver.
    from services.notification_email import (
        HR_REQUEST_EMAIL_MODE,
        enqueue_notification_email,
    )

    now = datetime.utcnow()
    for user_id in sorted(recipient_ids):
        notification = _add_notification_once(
            user_id=user_id,
            message=message,
            ntype=ntype,
            link_url=link,
            event_key=event_key,
            actor_id=decision_actor_id,
            email_delivery_mode=HR_REQUEST_EMAIL_MODE,
            created_at=now,
        )
        if notification is not None:
            enqueue_notification_email(notification)


def _request(kind: str, request_id: int):
    if kind == KIND_LEAVE:
        return db.session.get(HRLeaveRequest, int(request_id))
    if kind == KIND_PERMISSION:
        return db.session.get(HRPermissionRequest, int(request_id))
    return None


def _request_employee_name(row) -> str:
    try:
        return row.user.full_name
    except Exception:
        return f"#{getattr(row, 'user_id', '')}"


def _request_label(kind: str) -> str:
    return "إجازة" if kind == KIND_LEAVE else "مغادرة"


def _active_delegation_for(user_id: int, now: datetime | None = None) -> Delegation | None:
    now = now or datetime.utcnow()
    return (
        Delegation.query
        .filter(
            Delegation.from_user_id == int(user_id),
            Delegation.is_active.is_(True),
            Delegation.starts_at <= now,
            Delegation.expires_at >= now,
        )
        .order_by(Delegation.expires_at.desc(), Delegation.id.desc())
        .first()
    )


def _dynamic_node_chain(user_id: int):
    assignment = (
        OrgNodeAssignment.query.filter_by(user_id=int(user_id), is_primary=True).first()
        or OrgNodeAssignment.query.filter_by(user_id=int(user_id)).order_by(OrgNodeAssignment.id.desc()).first()
    )
    node = assignment.node if assignment else None
    seen: set[int] = set()
    while node is not None and node.id not in seen:
        seen.add(int(node.id))
        yield node
        node = node.parent


def _unit_parent(unit_type: str, unit_id: int):
    unit_type = (unit_type or "").upper()
    try:
        if unit_type == "SECTION":
            from models import Section
            row = db.session.get(Section, unit_id)
            return ("DEPARTMENT", row.department_id) if row and row.department_id else (None, None)
        if unit_type == "DIVISION":
            from models import Division
            row = db.session.get(Division, unit_id)
            if row and getattr(row, "section_id", None):
                return "SECTION", row.section_id
            if row and getattr(row, "department_id", None):
                return "DEPARTMENT", row.department_id
        if unit_type == "DEPARTMENT":
            row = db.session.get(Department, unit_id)
            return ("DIRECTORATE", row.directorate_id) if row and row.directorate_id else (None, None)
        if unit_type == "DIRECTORATE":
            row = db.session.get(Directorate, unit_id)
            return ("ORGANIZATION", row.organization_id) if row and row.organization_id else (None, None)
    except Exception:
        pass
    return None, None


def _legacy_unit_chain(user_id: int):
    user = db.session.get(User, int(user_id))
    if not user:
        return
    assignment = (
        OrgUnitAssignment.query.filter_by(user_id=user.id, is_primary=True).first()
        or OrgUnitAssignment.query.filter_by(user_id=user.id).order_by(OrgUnitAssignment.id.desc()).first()
    )
    candidates: list[tuple[str, int]] = []
    if assignment and assignment.unit_type and assignment.unit_id:
        candidates.append((assignment.unit_type.upper(), int(assignment.unit_id)))
    else:
        for unit_type, field in (
            ("DIVISION", "division_id"),
            ("SECTION", "section_id"),
            ("DEPARTMENT", "department_id"),
            ("DIRECTORATE", "directorate_id"),
        ):
            value = getattr(user, field, None)
            if value:
                candidates.append((unit_type, int(value)))
                break

    seen: set[tuple[str, int]] = set()
    while candidates:
        unit_type, unit_id = candidates.pop(0)
        key = (unit_type, unit_id)
        if key in seen:
            continue
        seen.add(key)
        yield key
        parent_type, parent_id = _unit_parent(unit_type, unit_id)
        if parent_type and parent_id:
            candidates.append((parent_type, int(parent_id)))

    # A number of legacy users have only the explicit directorate field.
    if getattr(user, "directorate_id", None):
        key = ("DIRECTORATE", int(user.directorate_id))
        if key not in seen:
            yield key


def _manager_from_row(row, employee_user_id: int) -> User | None:
    if row and row.manager_user_id and int(row.manager_user_id) != int(employee_user_id):
        return row.manager_user
    if row and row.deputy_user_id and int(row.deputy_user_id) != int(employee_user_id):
        return row.deputy_user
    return None


def resolve_direct_manager(user_id: int) -> User | None:
    """Resolve the responsible manager from employee data and both org models."""
    explicit = (
        EmployeeResponsibleAssignment.query
        .filter_by(employee_user_id=int(user_id), is_active=True)
        .order_by(EmployeeResponsibleAssignment.id.asc())
        .first()
    )
    explicit_manager = getattr(explicit, "responsible", None) if explicit else None
    if explicit_manager and int(explicit_manager.id) != int(user_id):
        return explicit_manager

    employee_file = db.session.get(EmployeeFile, int(user_id))
    if employee_file and employee_file.direct_manager_user_id:
        manager_id = int(employee_file.direct_manager_user_id)
        if manager_id != int(user_id):
            manager = db.session.get(User, manager_id)
            if manager:
                return manager

    for node in _dynamic_node_chain(user_id):
        manager = _manager_from_row(
            OrgNodeManager.query.filter_by(node_id=node.id).first(),
            user_id,
        )
        if manager:
            return manager

    for unit_type, unit_id in _legacy_unit_chain(user_id):
        manager = _manager_from_row(
            OrgUnitManager.query.filter_by(unit_type=unit_type, unit_id=unit_id).first(),
            user_id,
        )
        if manager:
            return manager
    return None


def resolve_responsible_managers(user_id: int) -> list[User]:
    """Resolve one responsible manager from every active org placement.

    Leave approvals use all returned managers in parallel. Older employee data
    that has no dynamic placement continues to use the existing direct-manager
    resolution as a fallback.
    """
    explicit_assignments = (
        EmployeeResponsibleAssignment.query
        .filter_by(employee_user_id=int(user_id), is_active=True)
        .order_by(EmployeeResponsibleAssignment.id.asc())
        .all()
    )
    if explicit_assignments:
        explicit_managers: list[User] = []
        seen_explicit_ids: set[int] = set()
        for assignment in explicit_assignments:
            manager = getattr(assignment, "responsible", None)
            if not manager or int(manager.id) == int(user_id):
                continue
            if int(manager.id) in seen_explicit_ids:
                continue
            seen_explicit_ids.add(int(manager.id))
            explicit_managers.append(manager)
        if explicit_managers:
            return explicit_managers

    user = db.session.get(User, int(user_id))
    manager_ids: list[int] = []
    if user:
        try:
            from workflow.dynamic_paths import requester_dynamic_manager_options

            manager_ids = [
                int(option["user_id"])
                for option in requester_dynamic_manager_options(user)
                if option.get("user_id") and int(option["user_id"]) != int(user_id)
            ]
        except Exception:
            manager_ids = []

    if not manager_ids:
        manager = resolve_direct_manager(user_id)
        if manager:
            manager_ids = [int(manager.id)]

    seen: set[int] = set()
    managers: list[User] = []
    for manager_id in manager_ids:
        if manager_id in seen:
            continue
        manager = db.session.get(User, manager_id)
        if manager:
            seen.add(manager_id)
            managers.append(manager)
    return managers


def _serialize_approver_ids(user_ids: Iterable[int]) -> str | None:
    normalized: list[int] = []
    seen: set[int] = set()
    for value in user_ids:
        if not value:
            continue
        user_id = int(value)
        if user_id not in seen:
            seen.add(user_id)
            normalized.append(user_id)
    return json.dumps(normalized, separators=(",", ":")) if normalized else None


def _step_approver_ids(step: HRRequestApprovalStep | None) -> list[int]:
    if not step:
        return []
    values: list[int] = []
    raw = (getattr(step, "approver_user_ids", None) or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            parsed_values = parsed if isinstance(parsed, list) else [parsed]
            values.extend(int(value) for value in parsed_values if value)
        except (TypeError, ValueError, json.JSONDecodeError):
            values.extend(int(value.strip()) for value in raw.split(",") if value.strip().isdigit())
    if not values and step.approver_user_id:
        values.append(int(step.approver_user_id))
    return list(dict.fromkeys(values))


def _initial_step_approver_ids(step: HRRequestApprovalStep | None) -> list[int]:
    """Return the candidates assigned before any timed escalation.

    ``approver_user_ids`` is intentionally mutable: it represents the people
    who may act now.  Escalation replaces it with the new target, so the
    immutable snapshot is used for employee-facing history and request lists.
    Older rows do not have the snapshot.  For an already-escalated direct
    stage, try to reconstruct the responsible-manager list from the request
    owner before falling back to the current candidate list.
    """
    if not step:
        return []
    raw = (getattr(step, "initial_approver_user_ids", None) or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            parsed_values = parsed if isinstance(parsed, list) else [parsed]
            values = [int(value) for value in parsed_values if value]
        except (TypeError, ValueError, json.JSONDecodeError):
            values = [
                int(value.strip())
                for value in raw.split(",")
                if value.strip().isdigit()
            ]
        if values:
            return list(dict.fromkeys(values))
    if (
        (getattr(step, "stage_code", None) or "").upper() == STAGE_DIRECT_MANAGER
        and _configured_escalation_count(step) > 0
    ):
        row = _request(step.request_kind, step.request_id)
        if row:
            reconstructed_ids = [
                int(manager.id)
                for manager in resolve_responsible_managers(int(row.user_id))
                if manager and int(manager.id) != int(row.user_id)
            ]
            if reconstructed_ids:
                return list(dict.fromkeys(reconstructed_ids))
    return _step_approver_ids(step)


def _user_participated_in_step(user_id: int | None, step: HRRequestApprovalStep | None) -> bool:
    """Whether a user may retain read-only history access for a step.

    Timed escalation deliberately replaces ``approver_user_ids`` so that only
    the current target can make a decision.  The original direct managers
    remain participants, however, and must be able to follow the request
    after one or more escalations.  This helper is intentionally separate
    from :func:`can_user_act`: it never grants an approval action.
    """
    if not step:
        return False
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        return False

    if normalized_user_id in _step_approver_ids(step):
        return True
    if normalized_user_id in _initial_step_approver_ids(step):
        return True
    return normalized_user_id in {
        int(value)
        for value in (
            getattr(step, "decided_by_id", None),
            getattr(step, "escalated_from_user_id", None),
        )
        if value
    }


def approval_candidate_names_map(steps: Iterable[HRRequestApprovalStep]) -> dict[int, list[str]]:
    """Return ordered parallel-approver names keyed by approval-step id."""
    step_rows = [step for step in steps if step and step.id]
    ids_by_step = {int(step.id): _step_approver_ids(step) for step in step_rows}
    all_ids = {user_id for user_ids in ids_by_step.values() for user_id in user_ids}
    users_by_id = {
        int(user.id): user
        for user in User.query.filter(User.id.in_(all_ids)).all()
    } if all_ids else {}
    return {
        step_id: [
            users_by_id[user_id].full_name or users_by_id[user_id].email or f"#{user_id}"
            for user_id in user_ids
            if user_id in users_by_id
        ]
        for step_id, user_ids in ids_by_step.items()
    }


def initial_approval_candidate_names_map(
    steps: Iterable[HRRequestApprovalStep],
) -> dict[int, list[str]]:
    """Return the original candidate names, surviving later escalations."""
    step_rows = [step for step in steps if step and step.id]
    ids_by_step = {
        int(step.id): _initial_step_approver_ids(step)
        for step in step_rows
    }
    all_ids = {user_id for user_ids in ids_by_step.values() for user_id in user_ids}
    users_by_id = {
        int(user.id): user
        for user in User.query.filter(User.id.in_(all_ids)).all()
    } if all_ids else {}
    return {
        step_id: [
            users_by_id[user_id].full_name or users_by_id[user_id].email or f"#{user_id}"
            for user_id in user_ids
            if user_id in users_by_id
        ]
        for step_id, user_ids in ids_by_step.items()
    }


def direct_approver_names_for_requests(kind: str, request_ids: Iterable[int]) -> dict[int, list[str]]:
    """Return the original direct-stage approver names for request lists."""
    normalized_ids = {int(request_id) for request_id in request_ids if request_id}
    if not normalized_ids:
        return {}
    steps = HRRequestApprovalStep.query.filter(
        HRRequestApprovalStep.request_kind == (kind or "").upper(),
        HRRequestApprovalStep.request_id.in_(normalized_ids),
        HRRequestApprovalStep.stage_code == STAGE_DIRECT_MANAGER,
    ).all()
    names_by_step = initial_approval_candidate_names_map(steps)
    return {int(step.request_id): names_by_step.get(int(step.id), []) for step in steps}


def request_ids_user_participated_in(user: User, kind: str) -> list[int]:
    """Requests the user can still act on or previously received/decided."""
    if not user:
        return []
    request_ids: set[int] = set()
    # This list is used by the approval-history inbox.  Loading full steps
    # also joins their related User records, even though the visibility check
    # only needs the routing ids below.
    steps = (
        db.session.query(
            HRRequestApprovalStep.request_id,
            HRRequestApprovalStep.approver_user_id,
            HRRequestApprovalStep.approver_user_ids,
            HRRequestApprovalStep.initial_approver_user_ids,
            HRRequestApprovalStep.decided_by_id,
            HRRequestApprovalStep.escalated_from_user_id,
        )
        .filter(HRRequestApprovalStep.request_kind == (kind or "").upper())
        .all()
    )
    for step in steps:
        if _user_participated_in_step(user.id, step):
            request_ids.add(int(step.request_id))
    return sorted(request_ids)


def _deputy_for_manager(manager_user_id: int, employee_user_id: int) -> User | None:
    for row in OrgNodeManager.query.filter_by(manager_user_id=int(manager_user_id)).all():
        if row.deputy_user_id and int(row.deputy_user_id) not in {int(manager_user_id), int(employee_user_id)}:
            return row.deputy_user
    for row in OrgUnitManager.query.filter_by(manager_user_id=int(manager_user_id)).all():
        if row.deputy_user_id and int(row.deputy_user_id) not in {int(manager_user_id), int(employee_user_id)}:
            return row.deputy_user
    return None


def resolve_general_director(user_id: int, exclude_ids: Iterable[int] = ()) -> User | None:
    excluded = {int(value) for value in exclude_ids if value}
    excluded.add(int(user_id))

    for node in _dynamic_node_chain(user_id):
        type_code = _normalize(getattr(getattr(node, "type", None), "code", None))
        if type_code not in {"DIRECTORATE", "GENERALDIRECTOR"}:
            continue
        row = OrgNodeManager.query.filter_by(node_id=node.id).first()
        for candidate in (getattr(row, "manager_user", None), getattr(row, "deputy_user", None)):
            if candidate and candidate.id not in excluded:
                return candidate

    for unit_type, unit_id in _legacy_unit_chain(user_id):
        if unit_type != "DIRECTORATE":
            continue
        row = OrgUnitManager.query.filter_by(unit_type="DIRECTORATE", unit_id=unit_id).first()
        for candidate in (getattr(row, "manager_user", None), getattr(row, "deputy_user", None)):
            if candidate and candidate.id not in excluded:
                return candidate
    return None


def secretary_general_user_ids() -> list[int]:
    ids: set[int] = set()
    # This resolver is used by read-heavy pages as well as notifications. Only
    # fetch scalar columns; loading full User objects also triggers their
    # permission and employee-file relationships.
    for user_id, role_value, job_title in User.query.with_entities(
        User.id,
        User.role,
        User.job_title,
    ).all():
        if _is_secretary_general_label(role_value) or _is_secretary_general_label(job_title):
            ids.add(int(user_id))
    try:
        rows = (
            OrgNodeManager.query
            .join(OrgNode, OrgNode.id == OrgNodeManager.node_id)
            .join(OrgNodeType, OrgNodeType.id == OrgNode.type_id)
            .with_entities(
                OrgNodeManager.manager_user_id,
                OrgNodeType.code,
                OrgNodeType.name_ar,
                OrgNodeType.name_en,
                OrgNode.code,
                OrgNode.name_ar,
                OrgNode.name_en,
            )
            .all()
        )
        for manager_id, *labels in rows:
            if manager_id and any(_is_secretary_general_label(label) for label in labels):
                ids.add(int(manager_id))
    except Exception:
        # Older deployments may not have the dynamic organization tables; the
        # role/title resolver above remains a safe fallback there.
        pass
    return sorted(ids)


def _is_secretary_general(user: User) -> bool:
    return bool(user and (int(user.id) in secretary_general_user_ids() or _is_secretary_general_label(user.role)))


def _is_secretariat(user: User) -> bool:
    role = _normalize(getattr(user, "role", None))
    return _is_secretary_general_label(role) or role in {"ASSISTANTSECRETARYGENERAL", "SECGENASSIST"}


def _is_hr_approver(user: User) -> bool:
    if not user:
        return False
    role = _normalize(user.role)
    if role in {"HR", "HRMANAGER", "HRADMIN", "ADMIN", "SUPERADMIN"}:
        return True
    try:
        return bool(user.has_perm("HR_EMPLOYEE_MANAGE") or user.has_perm("HR_MASTERDATA_MANAGE"))
    except Exception:
        return False


def _is_administrative_affairs_label(*values: str | None) -> bool:
    label = " ".join(str(value or "") for value in values).casefold()
    return bool(
        ("شؤون" in label and ("إداري" in label or "اداري" in label))
        or ("administrative" in label and "affairs" in label)
    )


def administrative_affairs_manager_user_ids() -> list[int]:
    """Resolve the currently assigned Administrative Affairs manager(s)."""
    manager_ids: set[int] = set()

    # Optional explicit override supports organizations whose directory labels
    # differ from the standard Administrative Affairs naming.
    try:
        setting_rows = SystemSetting.query.filter(SystemSetting.key.in_((
            "HR_ADMINISTRATIVE_AFFAIRS_MANAGER_USER_IDS",
            "HR_ATTENDANCE_EDIT_HR_APPROVER_USER_IDS",
            "TRANSPORT_ADMIN_USER_ID",
        ))).all()
        for setting in setting_rows:
            raw = (setting.value or "").strip()
            if not raw:
                continue
            try:
                decoded = json.loads(raw)
            except (TypeError, ValueError):
                decoded = raw.replace(";", ",").split(",")
            if not isinstance(decoded, (list, tuple, set)):
                decoded = [decoded]
            manager_ids.update(int(value) for value in decoded if str(value).strip().isdigit())
    except Exception:
        pass

    try:
        dynamic_assignments = (
            db.session.query(
                OrgNodeManager.manager_user_id,
                OrgNode.name_ar,
                OrgNode.name_en,
                OrgNode.code,
            )
            .join(OrgNode, OrgNode.id == OrgNodeManager.node_id)
            .all()
        )
        for manager_user_id, name_ar, name_en, code in dynamic_assignments:
            if manager_user_id and _is_administrative_affairs_label(
                name_ar,
                name_en,
                code,
            ):
                manager_ids.add(int(manager_user_id))
    except Exception:
        pass

    try:
        for assignment in OrgUnitManager.query.filter(
            OrgUnitManager.unit_type.in_(("DIRECTORATE", "DEPARTMENT"))
        ).all():
            unit_type = (assignment.unit_type or "").upper()
            unit = (
                db.session.get(Directorate, assignment.unit_id)
                if unit_type == "DIRECTORATE"
                else db.session.get(Department, assignment.unit_id)
            )
            if assignment.manager_user_id and unit and _is_administrative_affairs_label(
                unit.name_ar,
                unit.name_en,
                unit.code,
            ):
                manager_ids.add(int(assignment.manager_user_id))
    except Exception:
        pass

    # Role-based fallback covers installations that have not populated the
    # organizational manager tables yet.
    for user in User.query.all():
        role = _normalize(getattr(user, "role", None))
        if role in {"HRADMIN", "HRMANAGER", "ADMINISTRATIVEAFFAIRSMANAGER"}:
            manager_ids.add(int(user.id))
    return sorted(manager_ids)


def _can_approve_all_requests(user: User) -> bool:
    if not user:
        return False
    try:
        return bool(
            user.has_perm("HR_REQUESTS_APPROVE")
            and user.has_perm("HR_REQUESTS_VIEW_ALL")
        )
    except Exception:
        return False


def hr_observer_user_ids() -> list[int]:
    """Return HR staff eligible for leave-request updates.

    Management permissions are assigned to some department heads for their
    work, but that must not make them recipients of all employee absences.
    """
    return hr_notification_user_ids()


def hr_notification_exempt_user_ids() -> set[int]:
    """Return users explicitly excluded from the general HR audience.

    The exception applies only to broad HR routing.  Notifications sent to a
    user because they are the requester, a direct manager, or an explicitly
    assigned approver do not use this audience and remain intact.
    """
    try:
        return {
            int(user_id)
            for (user_id,) in (
                UserPermission.query
                .with_entities(UserPermission.user_id)
                .filter(func.upper(UserPermission.key) == HR_NOTIFICATIONS_EXEMPT_PERMISSION)
                .filter(UserPermission.is_allowed.is_(True))
                .all()
            )
            if user_id
        }
    except Exception:
        # Notification delivery must remain available on older or partially
        # migrated installations; a missing permission row simply means no
        # user is exempt.
        return set()


def hr_notification_user_ids(*, include_exempt: bool = False) -> list[int]:
    """Return HR/Administrative Affairs staff for request notifications.

    Approval permissions are intentionally not enough here: those permissions
    are also assigned to directors and department heads.  Notifications for an
    employee's leave or departure must stay within the responsible personnel
    or Administrative Affairs department.
    """
    hr_department_ids: set[int] = set()
    for department in Department.query.filter_by(is_active=True).all():
        label = " ".join((
            getattr(department, "name_ar", "") or "",
            getattr(department, "name_en", "") or "",
            getattr(department, "code", "") or "",
        )).casefold()
        if any(value in label for value in (
            "الموارد البشرية",
            "human resources",
            "الشؤون الإدارية",
            "الشؤون الادارية",
            "administrative affairs",
        )):
            hr_department_ids.add(int(department.id))

    recipient_ids: set[int] = set()
    for user in User.query.all():
        role = _normalize(getattr(user, "role", None))
        if role in {"HR", "HRMANAGER", "HRADMIN"}:
            recipient_ids.add(int(user.id))
            continue
        if getattr(user, "department_id", None) in hr_department_ids:
            recipient_ids.add(int(user.id))

    if hr_department_ids:
        for employee_file in EmployeeFile.query.filter(EmployeeFile.department_id.in_(hr_department_ids)).all():
            if employee_file.user_id:
                recipient_ids.add(int(employee_file.user_id))
    recipient_ids.update(administrative_affairs_manager_user_ids())
    if not include_exempt:
        recipient_ids.difference_update(hr_notification_exempt_user_ids())
    return sorted(recipient_ids)


def hr_approval_user_ids() -> list[int]:
    """Return HR users who may receive an explicitly assigned approval task.

    The notification exception suppresses broad HR copies, but must not remove
    a user from an approval step or an escalation explicitly routed to HR.
    Those are direct work assignments and remain visible to the assignee.
    """
    return hr_notification_user_ids(include_exempt=True)


def _stage_due_at(kind: str, stage_code: str, assigned_at: datetime) -> datetime | None:
    if stage_code == STAGE_DIRECT_MANAGER:
        return escalation_due_at(kind, 1, assigned_at)
    days = _setting_int("HR_APPROVAL_ESCALATION_WORKDAYS", 2)
    return add_working_days(assigned_at, days)


def _stage_reminder_at(step: HRRequestApprovalStep) -> datetime:
    assigned = step.assigned_at or step.created_at or datetime.utcnow()
    if step.request_kind == KIND_PERMISSION and step.stage_code == STAGE_DIRECT_MANAGER:
        return assigned + timedelta(minutes=_setting_int("HR_PERMISSION_APPROVAL_REMINDER_MINUTES", 30))
    return add_working_days(assigned, _setting_int("HR_APPROVAL_REMINDER_WORKDAYS", 1))


def is_special_leave(row: HRLeaveRequest) -> bool:
    if is_sick_leave(row):
        # Sick leave always continues through Administrative Affairs/HR and
        # the Secretary General so an attendance-generated annual day can be
        # replaced only after a fully approved medical request.
        return True
    leave_type = getattr(row, "leave_type", None)
    if (getattr(leave_type, "code", None) or "").strip().upper() in {"UNPAID", "STUDY", "W", "U"}:
        # Statutory unpaid and study leave must be reviewed by HR and the
        # Secretary-General after the employee's responsible managers.
        return True
    if leave_type and bool(getattr(leave_type, "is_external", False)):
        return True
    if (getattr(row, "leave_place", None) or "").upper() == "EXTERNAL":
        return True
    try:
        return bool(leave_type and leave_type.max_days and row.days and int(row.days) > int(leave_type.max_days))
    except Exception:
        return False


def is_sick_leave(row: HRLeaveRequest | None) -> bool:
    leave_type = getattr(row, "leave_type", None) if row else None
    code = _normalize(getattr(leave_type, "code", None))
    names = " ".join((
        getattr(leave_type, "name_ar", None) or "",
        getattr(leave_type, "name_en", None) or "",
    )).casefold()
    return code in {"S", "SICK", "MEDICAL", "SICKLEAVE", "MEDICALLEAVE"} or "مرض" in names or "sick" in names or "medical" in names


def is_compensatory_leave(row: HRLeaveRequest | None) -> bool:
    """Whether a leave request must use the compensatory-leave route.

    ``COMPENSATORY`` is the built-in code.  The aliases and Arabic/English
    labels keep the route compatible with existing databases where the leave
    type was created manually before this feature was introduced.
    """
    leave_type = getattr(row, "leave_type", None) if row else None
    code = _normalize(getattr(leave_type, "code", None))
    names = " ".join((
        getattr(leave_type, "name_ar", None) or "",
        getattr(leave_type, "name_en", None) or "",
    )).casefold()
    return (
        code in {"COMPENSATORY", "COMPENSATORYLEAVE", "COMPLEAVE", "COMP"}
        or "تعويض" in names
        or "compensatory" in names
    )


def is_official_permission(row: HRPermissionRequest | None) -> bool:
    """Whether a departure request is an official departure.

    Permission types have historically been configured by code in some
    deployments and by their Arabic/English name in others, so retain both
    forms when choosing the approval route.
    """
    permission_type = getattr(row, "permission_type", None) if row else None
    code = _normalize(getattr(permission_type, "code", None))
    names = " ".join((
        getattr(permission_type, "name_ar", None) or "",
        getattr(permission_type, "name_en", None) or "",
    )).casefold()
    return (
        code in {
            "OFFICIAL", "OFFICIALDEPARTURE", "OFFICIALPERMISSION",
            "OFFICIALLEAVE", "MISSION",
        }
        or "مغادرة رسمية" in names
        or "official departure" in names
    )


def requires_secretary_general_leave_approval(row: HRLeaveRequest) -> bool:
    """Whether this requester must obtain the Secretary-General's approval.

    Ministers, deputies/under-secretaries, and directors general are identified
    from their role/title as well as their active management assignment.  The
    latter keeps the route correct where the old user role is only ``employee``.
    """
    user = getattr(row, "user", None) or db.session.get(User, getattr(row, "user_id", None))
    if not user:
        return False
    role = _normalize(getattr(user, "role", None))
    if role in {
        "MINISTER", "DEPUTYMINISTER", "MINISTRYDEPUTY", "UNDERSECRETARY",
        "WAKIL", "GENERALDIRECTOR", "DIRECTORGENERAL",
    }:
        return True

    labels = [getattr(user, "job_title", None), getattr(user, "role", None)]
    labels.extend(
        assignment.title
        for assignment in OrgNodeAssignment.query.filter_by(user_id=user.id).all()
        if assignment.title
    )
    normalized_labels = " ".join(str(label or "") for label in labels).casefold()
    if any(label in normalized_labels for label in (
        "minister", "deputy minister", "undersecretary", "general director",
        "وزير", "وكيل", "مدير عام", "الإدارة العامة",
    )):
        return True

    if OrgUnitManager.query.filter_by(manager_user_id=user.id, unit_type="DIRECTORATE").first():
        return True
    try:
        return bool(
            OrgNodeManager.query
            .join(OrgNode, OrgNode.id == OrgNodeManager.node_id)
            .join(OrgNodeType, OrgNodeType.id == OrgNode.type_id)
            .filter(
                OrgNodeManager.manager_user_id == user.id,
                func.upper(OrgNodeType.code).in_(("DIRECTORATE", "GENERAL_DIRECTOR", "GENERALDIRECTOR")),
            )
            .first()
        )
    except Exception:
        return False


def _step_specs(kind: str, row) -> list[tuple[str, str]]:
    specs = [(STAGE_DIRECT_MANAGER, SCOPE_USER)]
    if kind == KIND_PERMISSION and is_official_permission(row):
        # Official departures remain subject to the responsible manager's
        # review, then require the Secretary-General's final approval.
        return [
            (STAGE_DIRECT_MANAGER, SCOPE_USER),
            (STAGE_SECRETARY_GENERAL, SCOPE_SECRETARY_GENERAL),
        ]
    if kind == KIND_LEAVE and is_compensatory_leave(row):
        # Compensatory leave is a separately controlled balance.  It must be
        # reviewed in the employee's operational hierarchy, then by
        # Administrative Affairs.  The Secretary General receives a tracked
        # copy for information only; their VIEW_ONLY step never blocks final
        # approval or exposes decision controls.
        return [
            (STAGE_DIRECT_MANAGER, SCOPE_USER),
            (STAGE_GENERAL_DIRECTOR, SCOPE_GENERAL_DIRECTOR),
            (STAGE_ADMINISTRATIVE_AFFAIRS, SCOPE_ADMINISTRATIVE_AFFAIRS),
            (STAGE_SECRETARY_GENERAL, SCOPE_SECRETARY_GENERAL),
        ]
    if kind == KIND_LEAVE and is_sick_leave(row):
        specs.extend(((STAGE_HR, SCOPE_HR), (STAGE_SECRETARY_GENERAL, SCOPE_SECRETARY_GENERAL)))
    elif kind == KIND_LEAVE and requires_secretary_general_leave_approval(row):
        # A minister, deputy/under-secretary, or director general submits
        # directly to the Secretary-General.  These positions do not need a
        # parallel direct-manager or unrelated HR review stage.
        return [(STAGE_SECRETARY_GENERAL, SCOPE_SECRETARY_GENERAL)]
    elif kind == KIND_LEAVE and is_special_leave(row):
        specs.extend(((STAGE_HR, SCOPE_HR), (STAGE_SECRETARY_GENERAL, SCOPE_SECRETARY_GENERAL)))
    return specs


def start_request_flow(
    kind: str,
    row,
    *,
    now: datetime | None = None,
    restart: bool = False,
) -> list[HRRequestApprovalStep]:
    """Create approval steps and notify the first approval stage.

    The function is idempotent so legacy/admin routes can safely call it after
    flushing a request.
    """
    kind = (kind or "").upper()
    now = now or datetime.utcnow()
    request_created_at = getattr(row, "created_at", None)
    submission_at = (
        request_created_at
        if isinstance(request_created_at, datetime)
        else now
    )

    # Keep the request-level submission event populated even for requests
    # created before the runtime workflow was introduced.  The approval trail
    # uses this timestamp and creator as its first movement, so a legacy row
    # must not appear without a submission date or actor.
    if getattr(row, "submitted_at", None) is None:
        row.submitted_at = submission_at
    if getattr(row, "created_by_id", None) is None:
        row.created_by_id = getattr(row, "user_id", None)

    existing = (
        HRRequestApprovalStep.query
        .filter_by(request_kind=kind, request_id=int(row.id))
        .order_by(HRRequestApprovalStep.step_order.asc())
        .all()
    )
    if existing and not restart:
        return existing

    if existing and restart:
        # Preserve prior decisions as immutable history, but retire any open
        # steps from the previous version so an edited request cannot still be
        # approved through its stale (possibly shorter) route.
        for prior_step in existing:
            if (prior_step.status or "").upper() in ACTIVE_STEP_STATUSES:
                prior_step.status = "CANCELLED"
                prior_step.decided_at = now
                prior_step.decision_note = "أُلغي مسار الاعتماد السابق بعد تعديل الطلب."
                prior_step.updated_at = now

    # ``step_order`` is unique across the request for compatibility with the
    # initial flow schema.  A reopened request therefore appends its fresh
    # path, and ``flow_revision`` lets the UI show the path as a new round.
    previous_flow_revision = max(
        (int(getattr(step, "flow_revision", 1) or 1) for step in existing),
        default=0,
    )
    flow_revision = previous_flow_revision + 1 if existing else 1
    first_step_order = max((int(step.step_order or 0) for step in existing), default=0) + 1

    managers = resolve_responsible_managers(int(row.user_id))
    original_manager_id = managers[0].id if managers else None
    first_manager_was_delegated = False
    effective_approver_ids: list[int] = []
    for index, manager in enumerate(managers):
        delegation = _active_delegation_for(manager.id, now)
        effective_id = int(delegation.to_user_id) if delegation else int(manager.id)
        if index == 0 and delegation:
            first_manager_was_delegated = True
        if effective_id not in effective_approver_ids:
            effective_approver_ids.append(effective_id)
    initial_escalation_reason = "ACTIVE_DELEGATION" if first_manager_was_delegated else None

    if not effective_approver_ids:
        first_approver = resolve_general_director(int(row.user_id))
        if first_approver:
            effective_approver_ids = [int(first_approver.id)]
        initial_escalation_reason = "NO_DIRECT_MANAGER" if first_approver else None
    if not effective_approver_ids:
        secretary_ids = secretary_general_user_ids()
        if secretary_ids:
            effective_approver_ids = [int(secretary_ids[0])]
        initial_escalation_reason = "NO_ORG_MANAGER" if effective_approver_ids else None

    # Initial delegation/fallback is routing, not one of the two timed
    # escalation levels configured by the administrator.
    record_initial_escalation = kind != KIND_PERMISSION and bool(initial_escalation_reason)

    first_approver_id = effective_approver_ids[0] if effective_approver_ids else None

    steps: list[HRRequestApprovalStep] = []
    compensatory_leave = kind == KIND_LEAVE and is_compensatory_leave(row)
    for index, (stage_code, approver_scope) in enumerate(_step_specs(kind, row), start=0):
        order = first_step_order + index
        approver_user_id = None
        approver_user_ids = None
        if stage_code == STAGE_DIRECT_MANAGER:
            approver_user_id = first_approver_id
            approver_user_ids = _serialize_approver_ids(effective_approver_ids)
        elif stage_code == STAGE_HR:
            hr_approver_ids = hr_approval_user_ids()
            approver_user_id = hr_approver_ids[0] if hr_approver_ids else None
            approver_user_ids = _serialize_approver_ids(hr_approver_ids)
        elif stage_code == STAGE_GENERAL_DIRECTOR:
            general_director = resolve_general_director(int(row.user_id))
            if general_director:
                delegation = _active_delegation_for(general_director.id, now)
                general_director_id = int(
                    delegation.to_user_id if delegation else general_director.id
                )
                approver_user_id = general_director_id
                approver_user_ids = _serialize_approver_ids([general_director_id])
        elif stage_code == STAGE_ADMINISTRATIVE_AFFAIRS:
            administrative_ids: list[int] = []
            for candidate_id in administrative_affairs_manager_user_ids():
                if int(candidate_id) == int(row.user_id):
                    continue
                delegation = _active_delegation_for(int(candidate_id), now)
                effective_id = int(delegation.to_user_id) if delegation else int(candidate_id)
                if effective_id != int(row.user_id) and effective_id not in administrative_ids:
                    administrative_ids.append(effective_id)
            approver_user_id = administrative_ids[0] if administrative_ids else None
            approver_user_ids = _serialize_approver_ids(administrative_ids)
        elif stage_code == STAGE_SECRETARY_GENERAL:
            secretary_ids = secretary_general_user_ids()
            approver_user_id = secretary_ids[0] if secretary_ids else None
            approver_user_ids = _serialize_approver_ids(secretary_ids)

        active = index == 0
        is_view_only = bool(
            compensatory_leave
            and stage_code == STAGE_SECRETARY_GENERAL
        )
        step = HRRequestApprovalStep(
            request_kind=kind,
            request_id=int(row.id),
            flow_revision=flow_revision,
            step_order=order,
            stage_code=stage_code,
            approver_scope=approver_scope,
            approver_user_id=approver_user_id,
            approver_user_ids=approver_user_ids,
            initial_approver_user_ids=(
                approver_user_ids if stage_code == STAGE_DIRECT_MANAGER else None
            ),
            status="VIEW_ONLY" if is_view_only else ("PENDING" if active else "WAITING"),
            assigned_at=now if (active or is_view_only) else None,
            due_at=_stage_due_at(kind, stage_code, now) if active and not is_view_only else None,
            escalated_at=now if active and record_initial_escalation else None,
            escalated_from_user_id=(
                original_manager_id
                if first_manager_was_delegated and record_initial_escalation
                else None
            ),
            escalation_count=0,
            escalation_reason=initial_escalation_reason if record_initial_escalation else None,
        )
        db.session.add(step)
        steps.append(step)

    _record_compensatory_secretary_observers(
        kind,
        row,
        steps,
        now,
    )

    row.status = "SUBMITTED"
    row.approver_user_id = first_approver_id
    row.updated_at = now

    approval_recipient_ids = set(effective_approver_ids)
    approval_recipient_ids.discard(int(row.user_id))
    initial_step = next((step for step in steps if step.status == "PENDING"), None)

    _notify(
        [row.user_id],
        f"تم تقديم طلب {_request_label(kind)} رقم #{row.id} وهو بانتظار الاعتماد.",
        kind=kind,
        request_id=row.id,
        ntype="HR_REQUEST_SUBMITTED",
        event_key=_hr_request_event_key(
            kind,
            row.id,
            "flow",
            flow_revision,
            "submitted",
        ),
    )

    if effective_approver_ids:
        _notify(
            approval_recipient_ids,
            f"طلب {_request_label(kind)} رقم #{row.id} للموظف {_request_employee_name(row)} بانتظار اعتمادك.",
            kind=kind,
            request_id=row.id,
            event_key=_hr_request_event_key(
                kind,
                row.id,
                "flow",
                flow_revision,
                "step",
                initial_step.step_order if initial_step else first_step_order,
                "assigned",
            ),
        )
    else:
        _notify(
            [row.user_id],
            f"تعذر تحديد معتمد لطلب {_request_label(kind)} رقم #{row.id} للموظف {_request_employee_name(row)}. يلزم ضبط المسؤول التنظيمي.",
            kind=kind,
            request_id=row.id,
            ntype="HR_REQUEST_ROUTING_ERROR",
            event_key=_hr_request_event_key(
                kind,
                row.id,
                "flow",
                flow_revision,
                "initial-routing-error",
            ),
        )
    return steps


def reopen_permission_request(
    row: HRPermissionRequest,
    *,
    changed_by: User,
    previous_day: str | None,
    previous_from_time: str | None,
    previous_to_time: str | None,
    now: datetime | None = None,
) -> list[HRRequestApprovalStep]:
    """Return an approved departure to the same approval path.

    Historical decisions remain untouched. The new round is appended to the
    runtime path, while notifications stay limited to the requester and the
    approvers assigned to the new active step.
    """
    now = now or datetime.utcnow()
    row.status = "SUBMITTED"
    row.submitted_at = now
    row.decided_at = None
    row.decided_by_id = None
    row.decision_note = None
    row.approver_user_id = None
    row.updated_at = now

    steps = start_request_flow(KIND_PERMISSION, row, now=now, restart=True)
    flow_revision = max(
        (int(step.flow_revision or 1) for step in steps),
        default=1,
    )
    recipient_ids = _request_notification_recipient_ids(KIND_PERMISSION, row.id)
    old_range = f"{previous_from_time or '-'} - {previous_to_time or '-'}"
    new_range = f"{getattr(row, 'from_time', None) or '-'} - {getattr(row, 'to_time', None) or '-'}"
    old_day = previous_day or '-'
    new_day = getattr(row, 'day', None) or '-'
    _notify(
        recipient_ids,
        (
            f"تم تعديل طلب المغادرة رقم #{row.id} للموظف "
            f"{_request_employee_name(row)} بتاريخ {old_day} من {old_range} "
            f"إلى تاريخ {new_day} من {new_range}، "
            "وأُعيد إلى مسار الاعتماد. يرجى مراجعة التغيير قبل اتخاذ القرار."
        ),
        kind=KIND_PERMISSION,
        request_id=row.id,
        ntype="HR_PERMISSION_REOPENED",
        event_key=_hr_request_event_key(
            KIND_PERMISSION,
            row.id,
            "flow",
            flow_revision,
            "reopened",
        ),
    )
    db.session.add(AuditLog(
        user_id=changed_by.id,
        action="HR_PERMISSION_REOPENED",
        old_status="APPROVED",
        new_status="SUBMITTED",
        target_type="HR_PERMISSION_REQUEST",
        target_id=row.id,
        note=(
            f"previous_day={old_day}; current_day={new_day}; "
            f"previous_time={old_range}; current_time={new_range}"
        ),
        created_at=now,
    ))
    return steps


def approval_steps(kind: str, request_id: int) -> list[HRRequestApprovalStep]:
    return (
        HRRequestApprovalStep.query
        .filter_by(request_kind=(kind or "").upper(), request_id=int(request_id))
        .order_by(HRRequestApprovalStep.step_order.asc())
        .all()
    )


def current_step(kind: str, request_id: int) -> HRRequestApprovalStep | None:
    return (
        HRRequestApprovalStep.query
        .filter_by(request_kind=(kind or "").upper(), request_id=int(request_id), status="PENDING")
        .order_by(HRRequestApprovalStep.step_order.asc())
        .first()
    )


def request_progress(kind: str, row, *, active_step: HRRequestApprovalStep | None = None) -> dict[str, str]:
    """Return the employee-facing Arabic status for a leave or departure request."""
    status = (getattr(row, "status", None) or "").strip().upper()
    progress = {
        "status": status,
        "label": "حالة غير محددة",
        "badge": "secondary",
        "current_stage": "",
    }

    if status == "DRAFT":
        progress.update(label="مسودة", badge="secondary")
    elif status == "SUBMITTED":
        step = active_step if active_step is not None else current_step(kind, row.id)
        if step:
            stage = stage_label(step.stage_code)
            progress.update(
                label=f"قيد الاعتماد — بانتظار {stage}",
                badge="warning",
                current_stage=stage,
            )
        else:
            progress.update(label="قيد الاعتماد — جارٍ تحديد جهة الاعتماد", badge="warning")
    elif status == "APPROVED":
        progress.update(label="معتمد نهائياً", badge="success")
    elif status == "REJECTED":
        progress.update(label="مرفوض", badge="danger")
    elif status == "CANCELLED":
        progress.update(label="ملغى", badge="secondary")

    return progress


def request_progress_map(kind: str, rows: Iterable) -> dict[int, dict[str, str]]:
    """Build employee-facing progress labels without one query per request."""
    request_rows = [row for row in rows if row and getattr(row, "id", None)]
    request_ids = [int(row.id) for row in request_rows]
    if not request_ids:
        return {}

    active_steps = (
        HRRequestApprovalStep.query
        .filter(HRRequestApprovalStep.request_kind == (kind or "").upper())
        .filter(HRRequestApprovalStep.request_id.in_(request_ids))
        .filter(HRRequestApprovalStep.status == "PENDING")
        .order_by(HRRequestApprovalStep.request_id.asc(), HRRequestApprovalStep.step_order.asc())
        .all()
    )
    steps_by_request = {int(step.request_id): step for step in active_steps}
    return {
        int(row.id): request_progress(kind, row, active_step=steps_by_request.get(int(row.id)))
        for row in request_rows
    }


def can_user_act(user: User, step: HRRequestApprovalStep | None, *, now: datetime | None = None) -> bool:
    if not user or not step or str(step.status or "").strip().upper() != "PENDING":
        return False
    if _is_super_admin_actor(user):
        return True
    # The Secretary-General receives compensatory leave submissions as a
    # tracked copy only.  Enforce that distinction here as well as in the UI,
    # so a broad HR permission cannot turn the observer copy into an approval
    # action through a crafted request.
    if step.request_kind == KIND_LEAVE:
        row = _request(KIND_LEAVE, step.request_id)
        if (
            is_compensatory_leave(row)
            and HRRequestObserver.query.filter_by(
                request_kind=KIND_LEAVE,
                request_id=step.request_id,
                user_id=user.id,
                observer_scope="SECRETARY_GENERAL_VIEW_ONLY",
            ).first()
        ):
            return False
    if _can_approve_all_requests(user):
        return True
    approver_ids = _step_approver_ids(step)
    for approver_user_id in approver_ids:
        if approver_user_id == user.id:
            return True
        delegation = _active_delegation_for(approver_user_id, now)
        if delegation and delegation.to_user_id == user.id:
            return True

    # A timed escalation changes the active recipient, but it must not remove
    # the original direct manager's ability to finish the request.  This is
    # intentionally limited to the direct-manager stage and to the immutable
    # initial candidates; later escalation targets are not treated as direct
    # managers and remain governed by the current approver list.
    if (
        (getattr(step, "stage_code", None) or "").upper() == STAGE_DIRECT_MANAGER
        and _configured_escalation_count(step) > 0
        and int(user.id) in set(_initial_step_approver_ids(step))
    ):
        return True
    if approver_ids:
        return False

    scope = (step.approver_scope or SCOPE_USER).upper()
    if scope == SCOPE_HR:
        return int(user.id) in set(hr_approval_user_ids())
    if scope == SCOPE_SECRETARY_GENERAL:
        return int(user.id) in set(secretary_general_user_ids())
    return False


def _scope_approver_ids(step: HRRequestApprovalStep) -> list[int]:
    candidate_ids = _step_approver_ids(step)
    if candidate_ids:
        return candidate_ids
    if step.approver_scope == SCOPE_HR:
        return hr_approval_user_ids()
    if step.approver_scope == SCOPE_SECRETARY_GENERAL:
        return secretary_general_user_ids()
    return []


def _activate_next_step(kind: str, row, step: HRRequestApprovalStep, now: datetime) -> HRRequestApprovalStep | None:
    next_step = (
        HRRequestApprovalStep.query
        .filter(
            HRRequestApprovalStep.request_kind == kind,
            HRRequestApprovalStep.request_id == row.id,
            HRRequestApprovalStep.step_order > step.step_order,
            HRRequestApprovalStep.status == "WAITING",
        )
        .order_by(HRRequestApprovalStep.step_order.asc())
        .first()
    )
    if not next_step:
        return None
    next_step.status = "PENDING"
    next_step.assigned_at = now
    next_step.due_at = _stage_due_at(kind, next_step.stage_code, now)
    row.approver_user_id = next_step.approver_user_id
    recipients = _scope_approver_ids(next_step)
    if recipients:
        _notify(
            recipients,
            f"طلب {_request_label(kind)} رقم #{row.id} للموظف {_request_employee_name(row)} وصل إلى مرحلة {stage_label(next_step.stage_code)}.",
            kind=kind,
            request_id=row.id,
            event_key=_hr_request_event_key(
                kind,
                row.id,
                "flow",
                next_step.flow_revision,
                "step",
                next_step.step_order,
                "assigned",
            ),
        )
    else:
        _notify(
            [row.user_id],
            f"تعذر تحديد معتمد لطلب {_request_label(kind)} رقم #{row.id} في مرحلة {stage_label(next_step.stage_code)}. يلزم ضبط الصلاحيات التنظيمية.",
            kind=kind,
            request_id=row.id,
            ntype="HR_REQUEST_ROUTING_ERROR",
            event_key=_hr_request_event_key(
                kind,
                row.id,
                "flow",
                next_step.flow_revision,
                "step",
                next_step.step_order,
                "routing-error",
            ),
        )
    return next_step


def stage_label(stage_code: str | None) -> str:
    return {
        STAGE_DIRECT_MANAGER: "المسؤولون على الهيكلية",
        STAGE_GENERAL_DIRECTOR: "المدير العام",
        STAGE_ADMINISTRATIVE_AFFAIRS: "الشؤون الإدارية",
        STAGE_HR: "الموارد البشرية",
        STAGE_SECRETARY_GENERAL: "الأمين العام",
    }.get((stage_code or "").upper(), stage_code or "-")


def _observer_groups(kind: str, row) -> dict[str, set[int]]:
    if kind == KIND_PERMISSION:
        return {
            "DIRECT_MANAGER": {
                int(manager.id)
                for manager in resolve_responsible_managers(int(row.user_id))
            },
            "HR": set(hr_notification_user_ids()),
        }

    groups: dict[str, set[int]] = {
        "HR": set(hr_observer_user_ids()),
        "GENERAL_DIRECTOR": set(),
        "SECRETARY_GENERAL": set(secretary_general_user_ids()),
        "SECRETARIAT": set(),
    }
    general_director = resolve_general_director(int(row.user_id))
    if general_director:
        groups["GENERAL_DIRECTOR"].add(int(general_director.id))
    for user in User.query.all():
        if _is_secretariat(user):
            groups["SECRETARIAT"].add(int(user.id))
    return groups


def _record_compensatory_secretary_observers(
    kind: str,
    row,
    steps: Iterable[HRRequestApprovalStep],
    now: datetime,
) -> list[int]:
    """Persist Secretary-General read access without sending an early alert.

    The explicit observer row preserves read access even if the organizational
    assignment changes later.  The matching ``VIEW_ONLY`` workflow step keeps
    the copy visible in the request's approval trail.  ``notified_at`` remains
    empty because view access is not an email, notification, or escalation.
    """
    if kind != KIND_LEAVE or not is_compensatory_leave(row):
        return []

    secretary_step = next(
        (
            step for step in steps
            if step.stage_code == STAGE_SECRETARY_GENERAL
            and (step.status or "").upper() == "VIEW_ONLY"
        ),
        None,
    )
    if not secretary_step:
        return []

    recipient_ids = [
        user_id
        for user_id in _step_approver_ids(secretary_step)
        if int(user_id) != int(row.user_id)
    ]
    for user_id in recipient_ids:
        observer = HRRequestObserver.query.filter_by(
            request_kind=kind,
            request_id=row.id,
            user_id=user_id,
        ).first()
        if observer is None:
            observer = HRRequestObserver(
                request_kind=kind,
                request_id=row.id,
                user_id=user_id,
                observer_scope="SECRETARY_GENERAL_VIEW_ONLY",
                notified_at=None,
                created_at=now,
            )
            db.session.add(observer)
        else:
            observer.observer_scope = "SECRETARY_GENERAL_VIEW_ONLY"
            observer.notified_at = None
    return recipient_ids


def _record_final_observers(kind: str, row, now: datetime) -> None:
    """Preserve permission-request visibility without sending observer alerts."""
    if kind == KIND_LEAVE:
        return

    seen: set[int] = set()
    for scope, user_ids in _observer_groups(kind, row).items():
        for user_id in sorted(user_ids):
            if user_id in seen:
                continue
            seen.add(user_id)
            observer = HRRequestObserver.query.filter_by(
                request_kind=kind,
                request_id=row.id,
                user_id=user_id,
            ).first()
            if not observer:
                observer = HRRequestObserver(
                    request_kind=kind,
                    request_id=row.id,
                    user_id=user_id,
                    observer_scope=scope,
                    created_at=now,
                )
                db.session.add(observer)


def decide_request(kind: str, row, actor: User, action: str, note: str | None = None, *, now: datetime | None = None) -> str:
    kind = (kind or "").upper()
    action = (action or "").upper()
    now = now or datetime.utcnow()
    step = current_step(kind, row.id)
    if action not in {"APPROVE", "REJECT"}:
        raise ValueError("INVALID_ACTION")
    if not can_user_act(actor, step, now=now):
        raise PermissionError("NOT_CURRENT_APPROVER")
    if (row.status or "").upper() != "SUBMITTED":
        raise ValueError("REQUEST_NOT_PENDING")

    step.status = "APPROVED" if action == "APPROVE" else "REJECTED"
    step.decided_at = now
    step.decided_by_id = actor.id
    step.decision_note = (note or "").strip() or None
    step.updated_at = now
    decision_event_key = _hr_request_event_key(
        kind,
        row.id,
        "flow",
        step.flow_revision,
        "step",
        step.step_order,
        "decision",
        action,
    )
    # Close task/reminder copies before notifying the next stage.  Otherwise a
    # previous manager reminder can remain visible after a later stage (such as
    # the Secretary-General) has already completed the request.
    _dismiss_request_task_notifications(kind, row.id)

    if action == "REJECT":
        for waiting in approval_steps(kind, row.id):
            if waiting.status == "WAITING":
                waiting.status = "SKIPPED"
        row.status = "REJECTED"
        row.decided_at = now
        row.decided_by_id = actor.id
        row.decision_note = step.decision_note
        row.approver_user_id = None
        row.updated_at = now
        _notify(
            [row.user_id, actor.id],
            f"تم رفض طلب {_request_label(kind)} رقم #{row.id} في مرحلة {stage_label(step.stage_code)}.",
            kind=kind,
            request_id=row.id,
            ntype="HR_REQUEST_REJECTED",
            event_key=decision_event_key,
            decision_actor_id=actor.id,
        )
        result = "REJECTED"
    else:
        next_step = _activate_next_step(kind, row, step, now)
        if next_step:
            row.updated_at = now
            _notify(
                [row.user_id, actor.id],
                (
                    f"تمت الموافقة على طلب {_request_label(kind)} رقم #{row.id} "
                    f"في مرحلة {stage_label(step.stage_code)} وانتقل إلى المرحلة التالية."
                ),
                kind=kind,
                request_id=row.id,
                ntype="HR_REQUEST_APPROVED",
                event_key=decision_event_key,
                decision_actor_id=actor.id,
            )
            result = "NEXT"
        else:
            row.status = "APPROVED"
            row.decided_at = now
            row.decided_by_id = actor.id
            row.decision_note = step.decision_note
            row.approver_user_id = None
            row.updated_at = now
            _record_final_observers(kind, row, now)
            _notify(
                [row.user_id, actor.id],
                f"تم اعتماد طلب {_request_label(kind)} رقم #{row.id} اعتمادًا نهائيًا.",
                kind=kind,
                request_id=row.id,
                ntype="HR_REQUEST_APPROVED",
                event_key=decision_event_key,
                decision_actor_id=actor.id,
            )
            result = "APPROVED"

    db.session.add(AuditLog(
        user_id=actor.id,
        action=f"HR_{kind}_{action}",
        old_status="SUBMITTED",
        new_status=row.status,
        target_type=f"HR_{kind}_REQUEST",
        target_id=row.id,
        note=f"stage={step.stage_code}; {step.decision_note or ''}".strip(),
        created_at=now,
    ))
    return result


def cancel_request_flow(kind: str, request_id: int, *, now: datetime | None = None) -> None:
    now = now or datetime.utcnow()
    kind = (kind or "").upper()
    for step in approval_steps(kind, request_id):
        if step.status in ACTIVE_STEP_STATUSES:
            step.status = "CANCELLED"
            step.updated_at = now


def _escalation_target(step: HRRequestApprovalStep, row, now: datetime) -> tuple[User | None, str | None]:
    current_id = step.approver_user_id
    if current_id:
        delegation = _active_delegation_for(current_id, now)
        if delegation and delegation.to_user_id != current_id:
            return delegation.to_user, "ACTIVE_DELEGATION"
        deputy = _deputy_for_manager(current_id, row.user_id)
        if deputy:
            return deputy, "DEPUTY"
    excluded = {current_id, step.escalated_from_user_id}
    general_director = resolve_general_director(row.user_id, exclude_ids=excluded)
    if general_director:
        return general_director, "GENERAL_DIRECTOR"
    for user_id in secretary_general_user_ids():
        if user_id not in excluded:
            return db.session.get(User, user_id), "SECRETARY_GENERAL_FALLBACK"
    return None, None


def _configured_escalation_target_ids(
    step: HRRequestApprovalStep,
    row,
    target: str,
    now: datetime,
) -> tuple[list[int], str | None]:
    current_ids = set(_step_approver_ids(step))
    excluded_ids = current_ids | {int(row.user_id)}
    target_ids: list[int] = []
    reason: str | None = None

    if target == ESCALATION_TARGET_AUTO_NEXT:
        user, reason = _escalation_target(step, row, now)
        if user:
            target_ids = [int(user.id)]
    elif target == ESCALATION_TARGET_DEPUTY:
        reason = "DEPUTY"
        for current_id in current_ids:
            delegation = _active_delegation_for(current_id, now)
            if delegation and delegation.to_user_id != current_id:
                target_ids.append(int(delegation.to_user_id))
                continue
            deputy = _deputy_for_manager(current_id, row.user_id)
            if deputy:
                target_ids.append(int(deputy.id))
    elif target == ESCALATION_TARGET_GENERAL_DIRECTOR:
        reason = "GENERAL_DIRECTOR"
        user = resolve_general_director(row.user_id, exclude_ids=excluded_ids)
        if user:
            target_ids = [int(user.id)]
    elif target == ESCALATION_TARGET_HR:
        reason = "HR"
        target_ids = hr_approval_user_ids()
    elif target == ESCALATION_TARGET_SECRETARY_GENERAL:
        reason = "SECRETARY_GENERAL"
        target_ids = secretary_general_user_ids()
    elif target.startswith(ESCALATION_TARGET_USER_PREFIX):
        reason = "CONFIGURED_USER"
        user_id = int(target.removeprefix(ESCALATION_TARGET_USER_PREFIX))
        if db.session.get(User, user_id):
            target_ids = [user_id]

    normalized_ids: list[int] = []
    seen: set[int] = set()
    for user_id in target_ids:
        user_id = int(user_id)
        if user_id in excluded_ids or user_id in seen:
            continue
        if db.session.get(User, user_id):
            seen.add(user_id)
            normalized_ids.append(user_id)
    return normalized_ids, reason


def _initialize_legacy_pending_flows(now: datetime) -> int:
    """Attach the new workflow to requests submitted before this feature existed."""
    initialized = 0
    for kind, model in ((KIND_LEAVE, HRLeaveRequest), (KIND_PERMISSION, HRPermissionRequest)):
        has_runtime_flow = exists().where(
            HRRequestApprovalStep.request_kind == kind,
            HRRequestApprovalStep.request_id == model.id,
        )
        rows = model.query.filter(
            func.upper(model.status) == "SUBMITTED",
            ~has_runtime_flow,
        ).all()
        for row in rows:
            submitted_at = getattr(row, "submitted_at", None)
            created_at = getattr(row, "created_at", None)
            assigned_at = submitted_at if isinstance(submitted_at, datetime) else created_at
            start_request_flow(kind, row, now=assigned_at if isinstance(assigned_at, datetime) else now)
            initialized += 1
    return initialized


def process_pending_approvals(*, now: datetime | None = None, send_notifications: bool = True) -> dict[str, int]:
    """Send reminders and apply the configured two-level escalations."""
    now = now or datetime.utcnow()
    initialized = _initialize_legacy_pending_flows(now)
    policies = get_escalation_policies()
    reminded = 0
    escalated = 0
    unresolved = 0
    pending_steps = HRRequestApprovalStep.query.filter_by(status="PENDING").order_by(HRRequestApprovalStep.id.asc()).all()
    request_ids_by_kind = {
        kind: {
            int(step.request_id)
            for step in pending_steps
            if step.request_kind == kind
        }
        for kind in (KIND_LEAVE, KIND_PERMISSION)
    }
    request_rows = {
        KIND_LEAVE: {
            int(row.id): row
            for row in HRLeaveRequest.query.filter(
                HRLeaveRequest.id.in_(request_ids_by_kind[KIND_LEAVE]),
            ).all()
        } if request_ids_by_kind[KIND_LEAVE] else {},
        KIND_PERMISSION: {
            int(row.id): row
            for row in HRPermissionRequest.query.filter(
                HRPermissionRequest.id.in_(request_ids_by_kind[KIND_PERMISSION]),
            ).all()
        } if request_ids_by_kind[KIND_PERMISSION] else {},
    }

    for step in pending_steps:
        row = request_rows.get(step.request_kind, {}).get(int(step.request_id))
        if not row or (row.status or "").upper() != "SUBMITTED":
            step.status = "CANCELLED"
            continue

        # A missing escalation target is a terminal routing outcome.  The
        # request remains with its current approver, but it must not re-enter
        # the general reminder cycle on later worker runs.  Otherwise a
        # Secretary-General who has no higher escalation target receives the
        # same notification indefinitely.
        if _has_terminal_no_target_escalation(step):
            continue

        reminder_at = _stage_reminder_at(step)
        cooldown_ok = not step.reminder_sent_at or (now - step.reminder_sent_at) >= timedelta(hours=24)
        if now >= reminder_at and cooldown_ok:
            reminder_number = int(step.reminder_count or 0) + 1
            if send_notifications:
                _notify(
                    _scope_approver_ids(step),
                    f"تذكير: طلب {_request_label(step.request_kind)} رقم #{row.id} للموظف {_request_employee_name(row)} ما زال بانتظار قرارك.",
                    kind=step.request_kind,
                    request_id=row.id,
                    ntype="HR_APPROVAL_REMINDER",
                    event_key=_hr_request_event_key(
                        step.request_kind,
                        row.id,
                        "flow",
                        step.flow_revision,
                        "step",
                        step.step_order,
                        "reminder",
                        reminder_number,
                    ),
                )
            step.reminder_sent_at = now
            step.reminder_count = reminder_number
            if step.request_kind == KIND_LEAVE:
                row.reminder_sent_at = now
                row.reminder_count = int(row.reminder_count or 0) + 1
            reminded += 1

        if step.stage_code != STAGE_DIRECT_MANAGER or not step.due_at or now < step.due_at:
            continue

        level = _next_escalation_level(step)
        if not level:
            step.due_at = None
            continue

        policy = policies[step.request_kind][level]
        target_code = str(policy["target"])
        if target_code == ESCALATION_TARGET_NONE:
            step.due_at = None
            continue

        previous_candidate_ids = _step_approver_ids(step)
        target_ids, reason = _configured_escalation_target_ids(
            step,
            row,
            target_code,
            now,
        )
        if target_ids:
            old_id = step.approver_user_id or (previous_candidate_ids[0] if previous_candidate_ids else None)
            step.approver_user_id = target_ids[0]
            step.approver_user_ids = _serialize_approver_ids(target_ids)
            row.approver_user_id = target_ids[0]
            step.escalated_from_user_id = old_id
            step.escalated_at = now
            step.escalation_count = level
            step.escalation_reason = f"SLA_{level}_{reason or target_code}"[:120]
            step.assigned_at = now
            next_level = level + 1 if level < max(ESCALATION_LEVELS) else None
            step.due_at = (
                escalation_due_at(
                    step.request_kind,
                    next_level,
                    now,
                    policies=policies,
                )
                if next_level
                else None
            )
            step.reminder_sent_at = None
            row.updated_at = now
            if send_notifications:
                _notify(
                    target_ids,
                    f"تم تصعيد طلب {_request_label(step.request_kind)} رقم #{row.id} إليك لعدم اتخاذ إجراء ضمن المهلة. الاعتماد ليس تلقائيًا.",
                    kind=step.request_kind,
                    request_id=row.id,
                    ntype="HR_APPROVAL_ESCALATED",
                    event_key=_hr_request_event_key(
                        step.request_kind,
                        row.id,
                        "flow",
                        step.flow_revision,
                        "step",
                        step.step_order,
                        "escalation",
                        level,
                    ),
                )
            escalated += 1
        else:
            # There is no valid escalation target (for example, the direct
            # manager is already the Secretary-General).  This is a terminal
            # routing outcome for this step: keep the request pending for the
            # current approver, but do not schedule the same failed attempt
            # again on the next worker run.
            step.due_at = None
            step.escalation_reason = ESCALATION_REASON_NO_TARGET
            step.updated_at = now
            if send_notifications:
                _notify(
                    [row.user_id, *_step_approver_ids(step)],
                    f"تعذر تصعيد طلب {_request_label(step.request_kind)} رقم #{row.id}: لا يوجد نائب أو مسؤول أعلى مضبوط.",
                    kind=step.request_kind,
                    request_id=row.id,
                    ntype="HR_REQUEST_ROUTING_ERROR",
                    event_key=_hr_request_event_key(
                        step.request_kind,
                        row.id,
                        "flow",
                        step.flow_revision,
                        "step",
                        step.step_order,
                        "escalation",
                        level,
                        "routing-error",
                    ),
                )
            unresolved += 1

    return {
        "initialized": initialized,
        "reminded": reminded,
        "escalated": escalated,
        "unresolved": unresolved,
    }


def request_ids_user_can_act_on(user: User, kind: str) -> list[int]:
    kind = (kind or "").upper()
    if not user or not getattr(user, "id", None):
        return []

    can_approve_every_request = _can_approve_all_requests(user)
    can_approve_every_request = can_approve_every_request or _is_super_admin_actor(user)
    if can_approve_every_request:
        return [
            int(request_id)
            for (request_id,) in (
                db.session.query(HRRequestApprovalStep.request_id)
                .filter_by(request_kind=kind, status="PENDING")
                .distinct()
                .order_by(HRRequestApprovalStep.request_id.asc())
                .all()
            )
        ]

    # ``HRRequestApprovalStep`` has joined User relationships.  The badge and
    # inbox only need these scalar routing fields, so selecting the full ORM
    # model used to hydrate unrelated users (and their select-in relations) for
    # every pending step.  This lightweight row still provides every attribute
    # consumed by ``can_user_act``.
    pending_steps = (
        db.session.query(
            HRRequestApprovalStep.request_kind,
            HRRequestApprovalStep.request_id,
            HRRequestApprovalStep.status,
            HRRequestApprovalStep.approver_scope,
            HRRequestApprovalStep.approver_user_id,
            HRRequestApprovalStep.approver_user_ids,
            HRRequestApprovalStep.stage_code,
            HRRequestApprovalStep.initial_approver_user_ids,
            HRRequestApprovalStep.escalation_count,
            HRRequestApprovalStep.escalation_reason,
        )
        .filter(
            HRRequestApprovalStep.request_kind == kind,
            HRRequestApprovalStep.status == "PENDING",
        )
        .all()
    )
    if not pending_steps:
        return []

    # Resolve delegations once for the whole inbox.  Calling ``can_user_act``
    # for every row previously performed a latest-delegation query for every
    # candidate approver, making Portal entry time grow with all pending HR
    # requests in the system.  Preserve its exact "latest active delegation"
    # rule while loading the relevant rows in bounded batches.
    approver_ids = {
        int(approver_id)
        for step in pending_steps
        for approver_id in _step_approver_ids(step)
        if approver_id
    }
    delegated_approver_ids: set[int] = set()
    now = datetime.utcnow()
    candidate_delegator_ids = {
        int(from_user_id)
        for (from_user_id,) in (
            db.session.query(Delegation.from_user_id)
            .filter(
                Delegation.to_user_id == int(user.id),
                Delegation.is_active.is_(True),
                Delegation.starts_at <= now,
                Delegation.expires_at >= now,
            )
            .distinct()
            .all()
        )
        if from_user_id and int(from_user_id) in approver_ids
    }
    candidate_delegator_id_list = sorted(candidate_delegator_ids)
    for offset in range(0, len(candidate_delegator_id_list), 400):
        chunk = candidate_delegator_id_list[offset:offset + 400]
        delegation_rows = (
            db.session.query(
                Delegation.from_user_id,
                Delegation.to_user_id,
            )
            .filter(
                Delegation.from_user_id.in_(chunk),
                Delegation.is_active.is_(True),
                Delegation.starts_at <= now,
                Delegation.expires_at >= now,
            )
            .order_by(
                Delegation.from_user_id.asc(),
                Delegation.expires_at.desc(),
                Delegation.id.desc(),
            )
            .all()
        )
        seen_delegators: set[int] = set()
        for from_user_id, to_user_id in delegation_rows:
            normalized_from_id = int(from_user_id)
            if normalized_from_id in seen_delegators:
                continue
            seen_delegators.add(normalized_from_id)
            if to_user_id and int(to_user_id) == int(user.id):
                delegated_approver_ids.add(normalized_from_id)

    # A Secretary-General compensatory-leave copy is explicitly read-only.
    # Batch that exception instead of loading the leave and observer once per
    # pending step before even checking its assigned approver.
    read_only_request_ids: set[int] = set()
    if kind == KIND_LEAVE:
        pending_request_ids = {int(step.request_id) for step in pending_steps}
        observer_request_ids = {
            int(request_id)
            for (request_id,) in (
                db.session.query(HRRequestObserver.request_id)
                .filter(
                    HRRequestObserver.request_kind == KIND_LEAVE,
                    HRRequestObserver.user_id == int(user.id),
                    HRRequestObserver.observer_scope == "SECRETARY_GENERAL_VIEW_ONLY",
                )
                .all()
            )
            if request_id and int(request_id) in pending_request_ids
        }
        observer_id_list = sorted(observer_request_ids)
        for offset in range(0, len(observer_id_list), 400):
            chunk = observer_id_list[offset:offset + 400]
            leave_rows = (
                HRLeaveRequest.query
                .options(
                    load_only(HRLeaveRequest.id, HRLeaveRequest.leave_type_id),
                    noload("*"),
                    joinedload(HRLeaveRequest.leave_type),
                )
                .filter(HRLeaveRequest.id.in_(chunk))
                .all()
            )
            read_only_request_ids.update(
                int(row.id) for row in leave_rows if is_compensatory_leave(row)
            )

    scope_user_ids: dict[str, set[int]] = {}

    def user_matches_scope(scope: str) -> bool:
        if scope not in scope_user_ids:
            if scope == SCOPE_HR:
                scope_user_ids[scope] = {int(value) for value in hr_approval_user_ids()}
            elif scope == SCOPE_SECRETARY_GENERAL:
                scope_user_ids[scope] = {
                    int(value) for value in secretary_general_user_ids()
                }
            else:
                scope_user_ids[scope] = set()
        return int(user.id) in scope_user_ids[scope]

    ids: set[int] = set()
    for step in pending_steps:
        request_id = int(step.request_id)
        if request_id in read_only_request_ids:
            continue
        step_approver_ids = _step_approver_ids(step)
        if step_approver_ids:
            if any(
                int(approver_id) == int(user.id)
                or int(approver_id) in delegated_approver_ids
                for approver_id in step_approver_ids
            ):
                ids.add(request_id)
            if request_id in ids:
                continue

        # Keep escalated requests visible in the original manager's actionable
        # inbox as well as in the escalation target's inbox.  The full
        # ``can_user_act`` check remains the final authorization at decision
        # time, including the compensatory-leave observer restriction.
        if (
            (getattr(step, "stage_code", None) or "").upper() == STAGE_DIRECT_MANAGER
            and _configured_escalation_count(step) > 0
            and int(user.id) in set(_initial_step_approver_ids(step))
        ):
            ids.add(request_id)
            continue
        scope = (step.approver_scope or SCOPE_USER).upper()
        if user_matches_scope(scope):
            ids.add(request_id)
    return sorted(ids)


def can_view_request(user: User, kind: str, request_id: int) -> bool:
    if current := current_step(kind, request_id):
        if can_user_act(user, current):
            return True
    if HRRequestObserver.query.filter_by(request_kind=kind, request_id=request_id, user_id=user.id).first():
        return True
    for step in approval_steps(kind, request_id):
        if _user_participated_in_step(user.id, step):
            return True
    try:
        return bool(user.has_perm("HR_REQUESTS_VIEW_ALL") or _is_super_admin_actor(user))
    except Exception:
        return False


def can_view_absence_board(user: User) -> bool:
    if not user:
        return False
    if _is_hr_approver(user) or _is_secretariat(user):
        return True
    try:
        if user.has_perm("HR_ABSENCE_BOARD_VIEW") or user.has_perm("HR_REQUESTS_VIEW_ALL"):
            return True
    except Exception:
        pass
    dynamic_general_manager = (
        OrgNodeManager.query
        .join(OrgNode, OrgNode.id == OrgNodeManager.node_id)
        .join(OrgNodeType, OrgNodeType.id == OrgNode.type_id)
        .filter(
            OrgNodeManager.manager_user_id == user.id,
            func.upper(OrgNodeType.code).in_(("DIRECTORATE", "GENERAL_DIRECTOR", "SECRETARY_GENERAL")),
        )
        .first()
    )
    return bool(
        OrgUnitManager.query.filter_by(manager_user_id=user.id, unit_type="DIRECTORATE").first()
        or dynamic_general_manager
    )


def _descendant_node_ids(root_ids: Iterable[int]) -> set[int]:
    all_ids = {int(value) for value in root_ids if value}
    frontier = set(all_ids)
    while frontier:
        children = {int(row.id) for row in OrgNode.query.filter(OrgNode.parent_id.in_(frontier)).all()}
        children -= all_ids
        if not children:
            break
        all_ids.update(children)
        frontier = children
    return all_ids


def board_visible_user_ids(user: User) -> set[int] | None:
    """Return None for global visibility, otherwise the manager's org scope."""
    if _is_hr_approver(user) or _is_secretariat(user):
        return None
    has_board_view_permission = False
    try:
        if user.has_perm("HR_REQUESTS_VIEW_ALL"):
            return None
        has_board_view_permission = bool(user.has_perm("HR_ABSENCE_BOARD_VIEW"))
    except Exception:
        pass

    visible: set[int] = set()
    directorate_ids = {
        int(row.unit_id)
        for row in OrgUnitManager.query.filter_by(manager_user_id=user.id, unit_type="DIRECTORATE").all()
    }
    if directorate_ids:
        department_ids = [row.id for row in Department.query.filter(Department.directorate_id.in_(directorate_ids)).all()]
        for row in User.query.filter(or_(User.directorate_id.in_(directorate_ids), User.department_id.in_(department_ids))).all():
            visible.add(int(row.id))
        for row in EmployeeFile.query.filter(or_(EmployeeFile.directorate_id.in_(directorate_ids), EmployeeFile.department_id.in_(department_ids))).all():
            visible.add(int(row.user_id))

    node_ids = [
        row.node_id
        for row in (
            OrgNodeManager.query
            .join(OrgNode, OrgNode.id == OrgNodeManager.node_id)
            .join(OrgNodeType, OrgNodeType.id == OrgNode.type_id)
            .filter(
                OrgNodeManager.manager_user_id == user.id,
                func.upper(OrgNodeType.code).in_(("DIRECTORATE", "GENERAL_DIRECTOR", "SECRETARY_GENERAL")),
            )
            .all()
        )
    ]
    if node_ids:
        descendants = _descendant_node_ids(node_ids)
        for row in OrgNodeAssignment.query.filter(OrgNodeAssignment.node_id.in_(descendants)).all():
            visible.add(int(row.user_id))

    if not visible:
        observer_rows = HRRequestObserver.query.filter_by(user_id=user.id).all()
        for observer in observer_rows:
            row = _request(observer.request_kind, observer.request_id)
            if row:
                visible.add(int(row.user_id))
    # HR_ABSENCE_BOARD_VIEW is a direct read permission. If it was granted to
    # a user who has no manager/org assignment, returning an empty set makes
    # the page accessible but permanently blank. Keep manager scopes narrow;
    # only the unscoped permission holder falls back to global board access.
    if not visible and has_board_view_permission:
        return None
    return visible
