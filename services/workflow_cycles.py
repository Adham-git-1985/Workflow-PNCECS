"""Helpers for grouping correspondence workflows into visible cycles.

One correspondence thread can be acted on more than once.  A cycle is a
normal ``WorkflowRequest`` with a stable parent/root id; this keeps the
existing workflow engine and audit trail intact while allowing the UI to show
one path with several coloured tabs.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import or_, func

from extensions import db
from models import WorkflowRequest


# Audit action used when the creator explicitly lets the new cycle's
# recipients read the immediately preceding cycle.  This is deliberately
# separate from WORKFLOW_CYCLE_FOLLOWER: the latter grants access to the new
# cycle, while this action grants read-only access to the previous one.
WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION = "WORKFLOW_CYCLE_PREVIOUS_VIEW"


# The palette is intentionally colour-blind-friendly and is used consistently
# in the cycle tabs, badges, and story timeline.  Text labels and the cycle
# number are always rendered as well; colour is never the only identifier.
CYCLE_PALETTE = (
    {
        "name": "أزرق",
        "value": "#2563eb",
        "soft": "#eff6ff",
        "border": "#93c5fd",
    },
    {
        "name": "بنفسجي",
        "value": "#7c3aed",
        "soft": "#f5f3ff",
        "border": "#c4b5fd",
    },
    {
        "name": "تركوازي",
        "value": "#0f766e",
        "soft": "#f0fdfa",
        "border": "#99f6e4",
    },
    {
        "name": "برتقالي",
        "value": "#c2410c",
        "soft": "#fff7ed",
        "border": "#fdba74",
    },
    {
        "name": "وردي",
        "value": "#be185d",
        "soft": "#fdf2f8",
        "border": "#f9a8d4",
    },
    {
        "name": "أخضر",
        "value": "#15803d",
        "soft": "#f0fdf4",
        "border": "#86efac",
    },
)


def cycle_style(cycle_number: int | None) -> dict:
    """Return the stable display style for one cycle number."""
    try:
        number = max(1, int(cycle_number or 1))
    except (TypeError, ValueError):
        number = 1
    return dict(CYCLE_PALETTE[(number - 1) % len(CYCLE_PALETTE)])


def cycle_color(cycle_number: int | None) -> str:
    return cycle_style(cycle_number)["value"]


def cycle_root_id(request_obj: WorkflowRequest | None) -> int | None:
    """Return the root request id for a request or cycle."""
    if not request_obj:
        return None
    try:
        return int(request_obj.parent_request_id or request_obj.id)
    except (TypeError, ValueError):
        return None


def cycle_root(request_obj: WorkflowRequest | None) -> WorkflowRequest | None:
    root_id = cycle_root_id(request_obj)
    if not root_id:
        return None
    if request_obj and int(getattr(request_obj, "id", 0) or 0) == root_id:
        return request_obj
    return db.session.get(WorkflowRequest, root_id)


def cycle_query(root_id: int):
    """Return all cycles in one path group, oldest first."""
    root_id = int(root_id)
    return (
        WorkflowRequest.query
        .filter(or_(
            WorkflowRequest.id == root_id,
            WorkflowRequest.parent_request_id == root_id,
        ))
        .order_by(
            WorkflowRequest.cycle_number.asc(),
            WorkflowRequest.created_at.asc(),
            WorkflowRequest.id.asc(),
        )
    )


def cycles_for(request_obj: WorkflowRequest | None) -> list[WorkflowRequest]:
    root_id = cycle_root_id(request_obj)
    if not root_id:
        return []
    rows = cycle_query(root_id).all()
    # Legacy rows may predate cycle_number.  Keep the visual order stable and
    # allow the caller to persist the style later without changing history.
    for index, row in enumerate(rows, start=1):
        if not getattr(row, "cycle_number", None):
            row.cycle_number = index
    return rows


def next_cycle_number(root_id: int) -> int:
    """Return the next cycle number in a path group."""
    root_id = int(root_id)
    group_filter = or_(
        WorkflowRequest.id == root_id,
        WorkflowRequest.parent_request_id == root_id,
    )
    maximum = db.session.query(func.max(WorkflowRequest.cycle_number)).filter(group_filter).scalar()
    group_count = db.session.query(WorkflowRequest.id).filter(group_filter).count()
    try:
        # Legacy rows can have NULL cycle numbers in databases upgraded before
        # the cycle feature.  Their first linked reply is still cycle 2, not a
        # second cycle 1; the count also protects against mixed legacy/new rows.
        return max(1, int(maximum or 0) + 1, int(group_count or 0) + 1)
    except (TypeError, ValueError):
        return max(1, int(group_count or 0) + 1)


def attach_cycle_display(row: WorkflowRequest, *, is_current: bool = False) -> dict:
    """Build the small serializable context used by cycle tabs."""
    number = int(getattr(row, "cycle_number", None) or 1)
    style = cycle_style(number)
    status = (getattr(row, "status", None) or "").strip().upper()
    status_labels = {
        "DRAFT": "مسودة",
        "IN_PROGRESS": "مفتوحة",
        "APPROVED": "مكتملة",
        "REJECTED": "موقوفة",
        "CLOSED": "مغلقة",
    }
    return {
        "id": int(row.id),
        "number": number,
        "status": status,
        "status_label": status_labels.get(status, status or "غير محددة"),
        "color": getattr(row, "cycle_color", None) or style["value"],
        "soft_color": style["soft"],
        "border_color": style["border"],
        "label": f"الدورة {number}",
        "title": (getattr(row, "title", None) or "").strip(),
        "created_at": getattr(row, "cycle_opened_at", None) or getattr(row, "created_at", None),
        "is_current": bool(is_current),
    }


def cycle_participant_ids(root_id: int) -> set[int]:
    """Collect users who took part in any workflow cycle.

    Imports are intentionally local: this service is imported by the workflow
    routes before the workflow engine is fully initialised.
    """
    from models import (
        AuditLog,
        WorkflowInstance,
        WorkflowInstanceStep,
        WorkflowRequestView,
        WorkflowStepTask,
    )
    from workflow.engine import resolve_step_approver_user_ids

    try:
        root = db.session.get(WorkflowRequest, int(root_id))
        rows = cycles_for(root)
    except (TypeError, ValueError):
        return set()
    if not rows:
        return set()

    request_ids = [int(row.id) for row in rows if getattr(row, "id", None)]
    participant_ids = {
        int(row.requester_id)
        for row in rows
        if getattr(row, "requester_id", None)
    }

    instances = WorkflowInstance.query.filter(
        WorkflowInstance.request_id.in_(request_ids)
    ).all()
    instance_ids = [int(row.id) for row in instances if getattr(row, "id", None)]
    participant_ids.update(
        int(row.last_step_actor_id)
        for row in instances
        if getattr(row, "last_step_actor_id", None)
    )

    if instance_ids:
        steps = WorkflowInstanceStep.query.filter(
            WorkflowInstanceStep.instance_id.in_(instance_ids)
        ).all()
        for step in steps:
            for user_id in (
                getattr(step, "approver_user_id", None),
                getattr(step, "decided_by_id", None),
            ):
                if user_id:
                    participant_ids.add(int(user_id))
            try:
                participant_ids.update(resolve_step_approver_user_ids(step))
            except Exception:
                pass

        participant_ids.update(
            int(task.assignee_user_id)
            for task in WorkflowStepTask.query.filter(
                WorkflowStepTask.instance_id.in_(instance_ids)
            ).all()
            if getattr(task, "assignee_user_id", None)
        )

    participant_ids.update(
        int(user_id)
        for (user_id,) in db.session.query(WorkflowRequestView.user_id)
        .filter(WorkflowRequestView.request_id.in_(request_ids))
        .all()
        if user_id
    )

    # A cycle follower grant is request-scoped, so preserve access and
    # notification delivery for people who were explicitly added before.
    participant_ids.update(
        int(log.target_id)
        for log in AuditLog.query.filter(
            AuditLog.request_id.in_(request_ids),
            AuditLog.action == "WORKFLOW_CYCLE_FOLLOWER",
            AuditLog.target_type == "USER",
            AuditLog.target_id.isnot(None),
        ).all()
        if log.target_id
    )
    return participant_ids


def workflow_request_participant_ids(request_id: int) -> set[int]:
    """Collect the concrete recipients of one workflow request.

    The result is calculated after the workflow instance is created, so it
    includes resolved approvers and parallel task assignees rather than only
    the requester.  It is used for an optional, read-only previous-cycle
    grant and intentionally does not grant any action permission.
    """
    from models import (
        WorkflowInstance,
        WorkflowInstanceStep,
        WorkflowRequestView,
        WorkflowStepTask,
    )
    from workflow.engine import resolve_step_approver_user_ids

    try:
        request_obj = db.session.get(WorkflowRequest, int(request_id))
    except (TypeError, ValueError):
        return set()
    if not request_obj:
        return set()

    participant_ids = set()
    if getattr(request_obj, "requester_id", None):
        participant_ids.add(int(request_obj.requester_id))

    instance = WorkflowInstance.query.filter_by(request_id=request_obj.id).first()
    if not instance:
        return participant_ids

    if getattr(instance, "last_step_actor_id", None):
        participant_ids.add(int(instance.last_step_actor_id))

    steps = WorkflowInstanceStep.query.filter_by(instance_id=instance.id).all()
    for step in steps:
        for user_id in (
            getattr(step, "approver_user_id", None),
            getattr(step, "decided_by_id", None),
        ):
            if user_id:
                participant_ids.add(int(user_id))
        try:
            participant_ids.update(resolve_step_approver_user_ids(step))
        except Exception:
            # A malformed legacy routing row must not prevent the new cycle
            # from being opened; concrete approvers and task assignees remain.
            pass

    participant_ids.update(
        int(task.assignee_user_id)
        for task in WorkflowStepTask.query.filter_by(instance_id=instance.id).all()
        if getattr(task, "assignee_user_id", None)
    )
    participant_ids.update(
        int(user_id)
        for (user_id,) in db.session.query(WorkflowRequestView.user_id)
        .filter(WorkflowRequestView.request_id == request_obj.id)
        .all()
        if user_id
    )
    return participant_ids


def grant_previous_cycle_view_access(
    root_request: WorkflowRequest,
    new_cycle_request: WorkflowRequest,
    user_ids,
    *,
    actor_user_id: int | None = None,
    created_at: datetime | None = None,
) -> int:
    """Grant selected users read-only access to the preceding cycle.

    Grants are stored on the preceding request because workflow visibility is
    request-scoped.  The immediately preceding cycle is selected by cycle
    number, so opening cycle 3 does not accidentally expose cycle 1 when the
    intended context is cycle 2.  The caller owns the transaction.
    """
    from models import AuditLog

    if not root_request or not new_cycle_request:
        return 0

    try:
        root_id = int(cycle_root_id(root_request) or root_request.id)
        new_cycle_id = int(new_cycle_request.id)
        new_cycle_number = int(getattr(new_cycle_request, "cycle_number", None) or 1)
    except (AttributeError, TypeError, ValueError):
        return 0

    previous_cycles = [
        row
        for row in cycles_for(db.session.get(WorkflowRequest, root_id))
        if int(getattr(row, "id", 0) or 0) != new_cycle_id
        and int(getattr(row, "cycle_number", None) or 1) < new_cycle_number
    ]
    if not previous_cycles:
        return 0
    previous_cycle = max(
        previous_cycles,
        key=lambda row: (
            int(getattr(row, "cycle_number", None) or 1),
            getattr(row, "created_at", None) or datetime.min,
            int(getattr(row, "id", 0) or 0),
        ),
    )

    normalized_user_ids = set()
    for user_id in user_ids or ():
        try:
            if int(user_id) > 0:
                normalized_user_ids.add(int(user_id))
        except (TypeError, ValueError):
            continue
    if actor_user_id:
        try:
            normalized_user_ids.discard(int(actor_user_id))
        except (TypeError, ValueError):
            pass
    if not normalized_user_ids:
        return 0

    existing_user_ids = {
        int(target_id)
        for (target_id,) in db.session.query(AuditLog.target_id)
        .filter(
            AuditLog.request_id == int(previous_cycle.id),
            AuditLog.action == WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION,
            AuditLog.target_type == "USER",
            AuditLog.target_id.in_(normalized_user_ids),
        )
        .all()
        if target_id
    }

    timestamp = created_at or datetime.utcnow()
    granted = 0
    for user_id in sorted(normalized_user_ids.difference(existing_user_ids)):
        db.session.add(AuditLog(
            request_id=previous_cycle.id,
            user_id=actor_user_id,
            action=WORKFLOW_CYCLE_PREVIOUS_VIEW_ACTION,
            note=(
                f"تم منح المستخدم #{user_id} صلاحية استعراض الدورة "
                f"{getattr(previous_cycle, 'cycle_number', 1) or 1} للقراءة فقط "
                f"بسبب فتح الدورة {new_cycle_number} ضمن المسار #{root_id}."
            ),
            target_type="USER",
            target_id=user_id,
            created_at=timestamp,
        ))
        granted += 1
    return granted
