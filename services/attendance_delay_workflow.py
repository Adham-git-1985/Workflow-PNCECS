"""Workflow helpers for official attendance-delay notices.

The attendance summary is kept as the measured source of truth.  This module
stores the request-specific snapshot, resolves the approval audience, and
contains the small background-job operation that raises the two-hour alert.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Iterable

from extensions import db
from models import (
    ArchivedFile,
    AuditLog,
    Department,
    Directorate,
    HRDisciplinaryCase,
    HRAttendanceDelayAssignment,
    HRAttendanceDelayRequest,
    Notification,
    OrgNodeManager,
    OrgUnitManager,
    RequestAttachment,
    RequestEscalation,
    SystemSetting,
    User,
    UserPermission,
    WorkflowInstance,
    WorkflowInstanceStep,
    WorkflowStepTask,
    WorkflowRequest,
)
from services.hr_request_workflow import (
    administrative_affairs_manager_user_ids,
    hr_notification_user_ids,
    resolve_responsible_managers,
    secretary_general_user_ids,
)
from services.notification_email import (
    ATTENDANCE_DELAY_EMAIL_MODE,
    enqueue_notification_email,
)
from utils.file_uploads import clean_original_filename, random_storage_name
from utils.notification_links import notification_target_path


ATTENDANCE_DELAY_WORKFLOW_LABEL = "نموذج تأخير عن العمل"
ATTENDANCE_DELAY_RESPONSE_LABEL = "نموذج تبرير غياب / تأخير"
ATTENDANCE_DELAY_OVERDUE_TYPE = "ATTENDANCE_DELAY_OVERDUE"
ATTENDANCE_DELAY_DIRECT_MANAGERS_ROLE = "ATTENDANCE_DELAY_DIRECT_MANAGERS"
ATTENDANCE_DELAY_CASE_PENDING_EMPLOYEE = "PENDING_EMPLOYEE"
ATTENDANCE_DELAY_CASE_PENDING_SECRETARY = "PENDING_SECRETARY_GENERAL"
ATTENDANCE_DELAY_CASE_ASSIGNED_ADMIN_FINANCE = "ASSIGNED_ADMIN_FINANCE"
ATTENDANCE_DELAY_CASE_RETURNED_SECRETARY = "RETURNED_TO_SECRETARY_GENERAL"
ATTENDANCE_DELAY_CASE_CLOSED = "CLOSED"
ATTENDANCE_DELAY_CASE_NOTICE = "ATTENDANCE_DELAY_NOTICE"
ATTENDANCE_DELAY_CASE_EMPLOYEE_SUBMITTED = "ATTENDANCE_DELAY_EMPLOYEE_SUBMITTED"
ATTENDANCE_DELAY_CASE_ASSIGNED = "ATTENDANCE_DELAY_ASSIGNED"
ATTENDANCE_DELAY_CASE_ADMIN_ACTION = "ATTENDANCE_DELAY_ADMIN_ACTION"
ATTENDANCE_DELAY_CASE_CLOSED_EVENT = "ATTENDANCE_DELAY_CLOSED"
ATTENDANCE_DELAY_CASE_FINAL_DECISION = "ATTENDANCE_DELAY_FINAL_DECISION"
ATTENDANCE_DELAY_ADMIN_ACTION_PERMISSION = "HR_ATTENDANCE_DELAY_ADMIN_ACTION"
logger = logging.getLogger(__name__)


def attendance_delay_direct_manager_step(step: WorkflowInstanceStep | None) -> bool:
    """Return whether a step is the multi-manager delay-justification stage."""
    return bool(
        step
        and (getattr(step, "approver_role", None) or "").strip().upper()
        == ATTENDANCE_DELAY_DIRECT_MANAGERS_ROLE
    )


def _compact_attendance_label(value: str | None) -> str:
    """Normalize Arabic/English role and organization labels for routing."""
    text = str(value or "").strip().casefold()
    for source, target in (
        ("أ", "ا"),
        ("إ", "ا"),
        ("آ", "ا"),
        ("ى", "ي"),
        ("ة", "ه"),
        ("ؤ", "و"),
        ("ئ", "ي"),
    ):
        text = text.replace(source, target)
    return "".join(character for character in text if character.isalnum())


def _attendance_delay_setting_user_ids(keys: Iterable[str]) -> set[int]:
    """Read optional per-installation overrides without requiring a migration."""
    result: set[int] = set()
    try:
        rows = SystemSetting.query.filter(SystemSetting.key.in_(tuple(keys))).all()
    except Exception:
        return result

    for row in rows:
        raw = (getattr(row, "value", None) or "").strip()
        if not raw:
            continue
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            decoded = raw.replace(";", ",").split(",")
        values = decoded if isinstance(decoded, (list, tuple, set)) else [decoded]
        for value in values:
            try:
                user_id = int(value)
            except (TypeError, ValueError):
                continue
            if user_id > 0 and db.session.get(User, user_id) is not None:
                result.add(user_id)
    return result


def _attendance_delay_profile_user_ids(markers: Iterable[str]) -> set[int]:
    normalized_markers = tuple(
        _compact_attendance_label(marker) for marker in markers if marker
    )
    if not normalized_markers:
        return set()
    result: set[int] = set()
    try:
        rows = User.query.with_entities(User.id, User.role, User.job_title).all()
    except Exception:
        return result
    for user_id, role, job_title in rows:
        role_text = _compact_attendance_label(role)
        title_text = _compact_attendance_label(job_title)
        if any(marker in role_text or marker in title_text for marker in normalized_markers):
            result.add(int(user_id))
    return result


def _attendance_delay_node_manager_ids(
    label_matcher,
    *,
    legacy_unit_types: tuple[str, ...] = (),
) -> set[int]:
    """Resolve managers from both the approved dynamic chart and legacy units."""
    result: set[int] = set()
    try:
        for assignment in OrgNodeManager.query.all():
            node = getattr(assignment, "node", None)
            node_type = getattr(node, "type", None)
            labels = (
                getattr(node, "name_ar", None),
                getattr(node, "name_en", None),
                getattr(node, "code", None),
                getattr(node_type, "name_ar", None),
                getattr(node_type, "name_en", None),
                getattr(node_type, "code", None),
            )
            if assignment.manager_user_id and label_matcher(*labels):
                result.add(int(assignment.manager_user_id))
    except Exception:
        pass

    if not legacy_unit_types:
        return result
    try:
        assignments = OrgUnitManager.query.filter(
            OrgUnitManager.unit_type.in_(legacy_unit_types)
        ).all()
        for assignment in assignments:
            unit_type = (assignment.unit_type or "").strip().upper()
            unit = None
            if unit_type == "DIRECTORATE":
                unit = db.session.get(Directorate, assignment.unit_id)
            elif unit_type == "DEPARTMENT":
                unit = db.session.get(Department, assignment.unit_id)
            if assignment.manager_user_id and unit and label_matcher(
                getattr(unit, "name_ar", None),
                getattr(unit, "name_en", None),
                getattr(unit, "code", None),
            ):
                result.add(int(assignment.manager_user_id))
    except Exception:
        pass
    return result


def _attendance_delay_hr_department_label(*values: str | None) -> bool:
    text = _compact_attendance_label(" ".join(str(value or "") for value in values))
    return any(
        _compact_attendance_label(marker) in text
        for marker in (
            "دائرة الموارد البشرية",
            "دائرة الشؤون البشرية",
            "human resources department",
            "hr department",
        )
    )


def _attendance_delay_hr_general_directorate_label(*values: str | None) -> bool:
    text = _compact_attendance_label(" ".join(str(value or "") for value in values))
    is_general = any(
        _compact_attendance_label(marker) in text
        for marker in (
            "الإدارة العامة",
            "مدير عام",
            "المدير العام",
            "general administration",
            "general directorate",
            "general director",
            "director general",
            "DIR_PLAN_HR_FIN",
        )
    )
    has_resources = "موارد" in text or "resources" in text
    has_people_or_finance = any(
        _compact_attendance_label(marker) in text
        for marker in (
            "البشرية",
            "الإدارية",
            "المالية",
            "humanresources",
            "administrative",
            "financial",
        )
    )
    has_hr_affairs = any(
        _compact_attendance_label(marker) in text
        for marker in (
            "الشؤون البشرية",
            "شؤون بشرية",
            "الموارد البشرية",
            "human resources",
            "personnel affairs",
        )
    )
    return bool(
        is_general
        and (
            (has_resources and has_people_or_finance)
            or ("administrative" in text and "financial" in text)
            or "dirplanhrfin" in text
            or has_hr_affairs
        )
    )


def _attendance_delay_hr_affairs_label(*values: str | None) -> bool:
    text = _compact_attendance_label(" ".join(str(value or "") for value in values))
    return any(
        _compact_attendance_label(marker) in text
        for marker in (
            "الشؤون البشرية",
            "شؤون بشرية",
            "human resources affairs",
            "personnel affairs",
        )
    )


def attendance_delay_hr_department_manager_user_ids() -> list[int]:
    """Return the manager of the Human Resources Department."""
    ids = _attendance_delay_setting_user_ids((
        "HR_ATTENDANCE_DELAY_HR_DEPARTMENT_MANAGER_USER_IDS",
        "HR_DEPARTMENT_MANAGER_USER_IDS",
    ))
    ids.update(_attendance_delay_node_manager_ids(
        _attendance_delay_hr_department_label,
        legacy_unit_types=("DEPARTMENT",),
    ))
    ids.update(_attendance_delay_profile_user_ids((
        "مدير دائرة الموارد البشرية",
        "مدير دائرة الشؤون البشرية",
        "HR_DEPARTMENT_MANAGER",
        "HUMAN_RESOURCES_DEPARTMENT_MANAGER",
        "HR_DIRECTOR",
        "HUMAN_RESOURCES_DIRECTOR",
        "PERSONNEL_DIRECTOR",
    )))
    return sorted(ids)


def attendance_delay_hr_general_director_user_ids() -> list[int]:
    """Return configured general directors for Human Resources affairs."""
    ids = _attendance_delay_setting_user_ids((
        "HR_ATTENDANCE_DELAY_HR_GENERAL_DIRECTOR_USER_IDS",
        "HR_GENERAL_DIRECTOR_USER_IDS",
    ))
    ids.update(_attendance_delay_node_manager_ids(
        _attendance_delay_hr_general_directorate_label,
        legacy_unit_types=("DIRECTORATE",),
    ))
    ids.update(_attendance_delay_profile_user_ids((
        "مدير عام الإدارة العامة للموارد الإدارية والمالية",
        "مدير عام الإدارة العامة للتخطيط والموارد البشرية والمالية",
        "مدير عام الشؤون البشرية",
        "المدير العام للشؤون البشرية",
        "مدير عام الموارد البشرية",
        "المدير العام للموارد البشرية",
        "مدير عام الإدارة العامة للشؤون البشرية",
        "HR_GENERAL_DIRECTOR",
        "GENERAL_DIRECTOR_HR",
        "HR_AFFAIRS_GENERAL_DIRECTOR",
        "DIRECTOR_GENERAL_HR_AFFAIRS",
        "DIRECTOR_GENERAL_HUMAN_RESOURCES",
        "ADMINISTRATIVE_FINANCIAL_GENERAL_DIRECTOR",
        "GENERAL_DIRECTOR_ADMINISTRATIVE_FINANCIAL",
    )))
    return sorted(ids)


def attendance_delay_hr_affairs_manager_user_ids() -> list[int]:
    """Return the final HR Affairs manager for attendance-delay requests."""
    ids = _attendance_delay_setting_user_ids((
        "HR_ATTENDANCE_DELAY_HR_AFFAIRS_MANAGER_USER_IDS",
        "HR_AFFAIRS_MANAGER_USER_IDS",
    ))
    ids.update(_attendance_delay_node_manager_ids(
        _attendance_delay_hr_affairs_label,
        legacy_unit_types=("DEPARTMENT", "DIRECTORATE"),
    ))
    ids.update(_attendance_delay_profile_user_ids((
        "مدير الشؤون البشرية",
        "مدير شؤون الموظفين",
        "مدير الموارد البشرية",
        "HR_AFFAIRS_MANAGER",
        "HUMAN_RESOURCES_AFFAIRS_MANAGER",
        "PERSONNEL_MANAGER",
        "HUMAN_RESOURCES_MANAGER",
        "HR_MANAGER",
    )))
    # In the approved organization chart this responsibility is currently
    # represented by the manager of the Human Resources Department, without a
    # separate "HR Affairs Manager" user/role. Keep the final stage usable in
    # that configuration; a separately configured HR-affairs manager above
    # always takes precedence.
    if not ids:
        ids.update(attendance_delay_hr_department_manager_user_ids())
    return sorted(ids)


def _as_ids(values: Iterable[int | None]) -> set[int]:
    result: set[int] = set()
    for value in values or ():
        try:
            if value:
                result.add(int(value))
        except (TypeError, ValueError):
            continue
    return result


def attendance_delay_decision_recipient_user_ids(
    case: HRAttendanceDelayRequest | None,
) -> set[int]:
    """Return only the employee and people who took part in this delay case."""
    if not case:
        return set()

    recipient_ids = _as_ids((
        getattr(case, "employee_id", None),
        getattr(case, "initiated_by_id", None),
        getattr(case, "current_assignee_id", None),
        getattr(case, "administrative_action_by_id", None),
    ))
    request_id = getattr(case, "workflow_request_id", None)
    request_row = getattr(case, "workflow_request", None)
    recipient_ids.update(_as_ids((getattr(request_row, "requester_id", None),)))

    try:
        recipient_ids.update(
            _as_ids(
                user_id
                for (user_id,) in (
                    db.session.query(HRAttendanceDelayAssignment.user_id)
                    .filter_by(case_id=case.id)
                    .all()
                )
            )
        )
    except Exception:
        logger.exception(
            "Unable to resolve assigned participants for attendance-delay case %s",
            getattr(case, "id", None),
        )

    if not request_id and request_row:
        request_id = getattr(request_row, "id", None)
    if not request_id:
        return recipient_ids

    instance = WorkflowInstance.query.filter_by(request_id=request_id).first()
    if not instance:
        return recipient_ids

    try:
        steps = WorkflowInstanceStep.query.filter_by(instance_id=instance.id).all()
        for step in steps:
            recipient_ids.update(
                _as_ids((getattr(step, "decided_by_id", None),))
            )
        recipient_ids.update(
            _as_ids(
                user_id
                for (user_id,) in (
                    db.session.query(WorkflowStepTask.assignee_user_id)
                    .filter_by(instance_id=instance.id)
                    .all()
                )
            )
        )
    except Exception:
        logger.exception(
            "Unable to resolve workflow participants for attendance-delay case %s",
            getattr(case, "id", None),
        )
    return recipient_ids


def attendance_delay_case_status_label(value: str | None) -> str:
    """Return the user-facing status for the lightweight delay notice flow."""
    return {
        ATTENDANCE_DELAY_CASE_PENDING_EMPLOYEE: "بانتظار تعبئة الموظف",
        ATTENDANCE_DELAY_CASE_PENDING_SECRETARY: "بانتظار إجراء الأمين العام",
        ATTENDANCE_DELAY_CASE_ASSIGNED_ADMIN_FINANCE: "بانتظار إجراء الشؤون الإدارية والمالية",
        ATTENDANCE_DELAY_CASE_RETURNED_SECRETARY: "عاد إلى الأمين العام",
        ATTENDANCE_DELAY_CASE_CLOSED: "منتهية",
    }.get((value or "").strip().upper(), "قيد المعالجة")


def attendance_delay_case_stage_label(value: str | None) -> str:
    return {
        ATTENDANCE_DELAY_CASE_PENDING_EMPLOYEE: "بانتظار تعبئة الموظف للتبرير",
        ATTENDANCE_DELAY_CASE_PENDING_SECRETARY: "بانتظار مراجعة الأمين العام",
        ATTENDANCE_DELAY_CASE_ASSIGNED_ADMIN_FINANCE: "بانتظار الإجراء الإداري والمالي",
        ATTENDANCE_DELAY_CASE_RETURNED_SECRETARY: "بانتظار الإجراء النهائي للأمين العام",
        ATTENDANCE_DELAY_CASE_CLOSED: "تم إنهاء معاملة التأخير",
    }.get((value or "").strip().upper(), "قيد المعالجة")


def _attendance_delay_admin_finance_label(*values: str | None) -> bool:
    text = _compact_attendance_label(" ".join(str(value or "") for value in values))
    compact_markers = (
        "الشؤون الادارية والمالية",
        "الشؤون الاداريةوالمالية",
        "الادارية والمالية",
        "الاداريه والماليه",
        "administrative financial affairs",
        "administrativeandfinancialaffairs",
        "administrativefinance",
        "administrativefinancial",
    )
    if any(_compact_attendance_label(marker) in text for marker in compact_markers):
        return True
    return (
        ("administrative" in text and "financial" in text)
        or ("اداري" in text and "مالي" in text)
    )


def attendance_delay_admin_finance_user_ids() -> list[int]:
    """Resolve employees eligible for the Secretary General's reassignment.

    The explicit setting is preferred, then the organization chart and the
    employee's department/directorate labels are inspected.  This keeps the
    selector useful on installations whose chart uses different role names.
    """
    ids = _attendance_delay_setting_user_ids((
        "HR_ATTENDANCE_DELAY_ADMIN_FINANCE_USER_IDS",
        "HR_ATTENDANCE_DELAY_ADMINISTRATIVE_AFFAIRS_USER_IDS",
    ))
    try:
        ids.update(
            int(row.user_id)
            for row in UserPermission.query
            .filter(UserPermission.key == ATTENDANCE_DELAY_ADMIN_ACTION_PERMISSION)
            .filter(UserPermission.is_allowed.is_(True))
            .all()
            if row.user_id
        )
    except Exception:
        logger.exception("Unable to resolve explicit attendance-delay action permissions")
    try:
        departments = {
            int(row.id): row
            for row in Department.query.all()
            if getattr(row, "id", None)
        }
        directorates = {
            int(row.id): row
            for row in Directorate.query.all()
            if getattr(row, "id", None)
        }
        rows = User.query.with_entities(
            User.id,
            User.role,
            User.job_title,
            User.department_id,
            User.directorate_id,
        ).all()
        for user_id, role, job_title, department_id, directorate_id in rows:
            department = departments.get(int(department_id)) if department_id else None
            directorate = directorates.get(int(directorate_id)) if directorate_id else None
            labels = (
                role,
                job_title,
                getattr(department, "name_ar", None),
                getattr(department, "name_en", None),
                getattr(department, "code", None),
                getattr(directorate, "name_ar", None),
                getattr(directorate, "name_en", None),
                getattr(directorate, "code", None),
            )
            if user_id and _attendance_delay_admin_finance_label(*labels):
                ids.add(int(user_id))
    except Exception:
        logger.exception("Unable to resolve administrative/financial delay assignees")

    # A manager explicitly resolved for Administrative Affairs is a safe
    # fallback on older installations that have no employee department link.
    if not ids:
        ids.update(administrative_affairs_manager_user_ids())
    return sorted(ids)


def attendance_delay_admin_finance_users() -> list[User]:
    ids = attendance_delay_admin_finance_user_ids()
    if not ids:
        return []
    users = User.query.filter(User.id.in_(ids)).order_by(
        User.name.asc(), User.username.asc(), User.email.asc()
    ).all()
    return users


def get_delay_case_for_request(request_id: int | None) -> HRAttendanceDelayRequest | None:
    if not request_id:
        return None
    return HRAttendanceDelayRequest.query.filter_by(
        workflow_request_id=int(request_id),
    ).first()


def purge_orphan_delay_cases() -> int:
    """Remove delay rows whose generic workflow request no longer exists.

    A failed/aborted first attempt can leave an attendance-delay row behind
    while its ``WorkflowRequest`` is rolled back or removed. SQLite may then
    reuse that request id, and the next attempt fails on the unique
    ``workflow_request_id`` constraint before the workflow can start. Such a
    row cannot be opened or progressed, so it is safe to remove it as part of
    the next start attempt. The caller's transaction controls the commit.
    """
    orphan_ids = [
        row_id
        for (row_id,) in (
            db.session.query(HRAttendanceDelayRequest.id)
            .outerjoin(
                WorkflowRequest,
                WorkflowRequest.id == HRAttendanceDelayRequest.workflow_request_id,
            )
            .filter(WorkflowRequest.id.is_(None))
            .all()
        )
        if row_id
    ]
    if not orphan_ids:
        return 0

    deleted = (
        db.session.query(HRAttendanceDelayRequest)
        .filter(HRAttendanceDelayRequest.id.in_(orphan_ids))
        .delete(synchronize_session="fetch")
    )
    db.session.flush()
    return int(deleted or 0)


def is_attendance_delay_workflow(req: WorkflowRequest | None) -> bool:
    return bool(req and get_delay_case_for_request(getattr(req, "id", None)))


def attendance_delay_parallel_candidate_user_ids(
    req: WorkflowRequest | None,
    step: WorkflowInstanceStep | None = None,
) -> list[int]:
    """Return the fixed candidates for an attendance-delay parallel step.

    New requests use this hook for the two HR approvals.  The Secretary-General
    fallback is retained for older in-flight requests created before the HR
    stage was inserted into the route.
    """
    if not is_attendance_delay_workflow(req):
        return []
    if (
        step
        and (getattr(step, "approver_role", None) or "").strip().upper()
        == ATTENDANCE_DELAY_DIRECT_MANAGERS_ROLE
    ):
        # The direct-manager stage is created as PARALLEL_SYNC when an
        # employee has more than one effective responsible manager.  Keep the
        # primary manager stored on the runtime step for compatibility, then
        # add every active responsible manager to the candidate pool.
        selected_ids = _as_ids((getattr(step, "approver_user_id", None),))
        case = get_delay_case_for_request(getattr(req, "id", None))
        if case and getattr(case, "employee_id", None):
            try:
                selected_ids.update(
                    int(manager.id)
                    for manager in resolve_responsible_managers(int(case.employee_id))
                    if getattr(manager, "id", None)
                    and int(manager.id) != int(case.employee_id)
                )
            except Exception:
                logger.exception(
                    "Unable to resolve all direct managers for attendance-delay request %s",
                    getattr(req, "id", None),
                )
        return sorted(selected_ids)
    if (
        step
        and (getattr(step, "approver_role", None) or "").strip().upper()
        == "ATTENDANCE_DELAY_HR_PARALLEL"
    ):
        department_ids = attendance_delay_hr_department_manager_user_ids()
        general_director_ids = attendance_delay_hr_general_director_user_ids()
        # The runtime step stores the selected department manager. Resolve the
        # selected general director in the same deterministic order used by
        # the start route, so a later directory change cannot add extra tasks.
        selected_ids = set()
        if getattr(step, "approver_user_id", None):
            selected_ids.add(int(step.approver_user_id))
        if general_director_ids:
            selected_ids.add(int(general_director_ids[0]))
        if selected_ids:
            return sorted(selected_ids)
        return sorted(set(department_ids[:1] + general_director_ids[:1]))
    return sorted(_as_ids(secretary_general_user_ids()))


def attendance_delay_secretary_user_ids() -> set[int]:
    return _as_ids(secretary_general_user_ids())


def notify_attendance_delay_case(
    case: HRAttendanceDelayRequest | None,
    message: str,
    *,
    user_ids: Iterable[int] | None = None,
    notification_type: str = ATTENDANCE_DELAY_CASE_NOTICE,
    actor_id: int | None = None,
    event_suffix: str | None = None,
) -> None:
    """Notify delay-case participants in the portal and by email.

    The event key makes retries idempotent for the same transition while the
    target points directly at the standalone delay notice page.
    """
    if not case or not getattr(case, "workflow_request", None):
        return
    recipients = _as_ids(user_ids or ())
    if not recipients:
        return
    suffix = (event_suffix or uuid.uuid4().hex).strip() or uuid.uuid4().hex
    event_key = f"attendance-delay:{int(case.id)}:{suffix}"[:64]
    now = datetime.utcnow()
    link_url = notification_target_path("HRAttendanceDelayRequest", case.id)
    for user_id in sorted(recipients):
        existing = Notification.query.filter_by(
            user_id=user_id,
            event_key=event_key,
            is_mirror=False,
        ).first()
        if existing:
            continue
        notification = Notification(
            user_id=user_id,
            type=notification_type,
            message=(message or "")[:255],
            is_read=False,
            created_at=now,
            actor_id=actor_id,
            event_key=event_key,
            is_mirror=False,
            source="portal",
            link_url=link_url,
            email_delivery_mode=ATTENDANCE_DELAY_EMAIL_MODE,
            is_visible=True,
            target_type="HRAttendanceDelayRequest",
            target_id=int(case.id),
        )
        db.session.add(notification)
        db.session.flush()
        try:
            enqueue_notification_email(notification)
        except Exception:
            # A mail configuration problem must not prevent the portal notice
            # from being committed or the case from moving forward.
            logger.exception("Unable to queue attendance-delay email notification")


def attendance_delay_participant_user_ids(req: WorkflowRequest | None) -> set[int]:
    """Return every user participating in an attendance-delay workflow.

    Delay routes are either created as frozen runtime steps or as standalone
    assignment rounds.  The primary user on a sequential step is therefore a
    participant even before that step becomes active.  The HR parallel step is
    slightly different: its second audience member may only exist in the
    candidate resolver (and may not have a task yet), so include both the
    resolver candidates and any persisted tasks.
    """
    case = get_delay_case_for_request(getattr(req, "id", None))
    if not case:
        return set()

    participant_ids = _as_ids(
        (
            getattr(req, "requester_id", None),
            getattr(case, "initiated_by_id", None),
            getattr(case, "employee_id", None),
            getattr(case, "current_assignee_id", None),
            getattr(case, "secretary_general_action_by_id", None),
            getattr(case, "administrative_action_by_id", None),
            getattr(case, "final_decision_by_id", None),
        )
    )

    # The standalone notice flow has no WorkflowInstance.  Its configured
    # Secretary-General audience and every person selected in an assignment
    # round are still request-scoped participants and must be eligible for the
    # protected workflow conversation.
    participant_ids.update(attendance_delay_secretary_user_ids())
    try:
        participant_ids.update(
            _as_ids(
                user_id
                for (user_id,) in (
                    db.session.query(HRAttendanceDelayAssignment.user_id)
                    .filter_by(case_id=case.id)
                    .all()
                )
            )
        )
    except Exception:
        logger.exception(
            "Unable to resolve standalone assignment participants for delay request %s",
            getattr(req, "id", None),
        )

    instance = WorkflowInstance.query.filter_by(request_id=req.id).first()
    if not instance:
        return participant_ids

    steps = (
        WorkflowInstanceStep.query
        .filter_by(instance_id=instance.id)
        .order_by(WorkflowInstanceStep.step_order.asc())
        .all()
    )
    for step in steps:
        participant_ids.update(_as_ids((getattr(step, "approver_user_id", None),)))
        if (getattr(step, "mode", "") or "").strip().upper() == "PARALLEL_SYNC":
            participant_ids.update(attendance_delay_parallel_candidate_user_ids(req, step))
        participant_ids.update(_as_ids((getattr(step, "decided_by_id", None),)))

    participant_ids.update(
        _as_ids(
            user_id
            for (user_id,) in (
                db.session.query(WorkflowStepTask.assignee_user_id)
                .filter_by(instance_id=instance.id)
                .all()
            )
        )
    )
    return participant_ids


def can_user_reopen_attendance_delay_workflow(
    req: WorkflowRequest | None,
    user: User | None,
) -> bool:
    """Return whether a path participant gets delay-path reopen access.

    ``WORKFLOW_REOPEN_TO_STEP`` remains the explicit global permission.  This
    helper only supplies the automatic, request-scoped grant for delay paths;
    the employee named in the delay case is deliberately excluded unless the
    caller already has that explicit permission (or an administrator role).
    """
    if not req or not user or not is_attendance_delay_workflow(req):
        return False

    try:
        user_id = int(user.id)
    except (TypeError, ValueError):
        return False

    try:
        if user.has_perm("WORKFLOW_REOPEN_TO_STEP"):
            return True
    except Exception:
        pass

    case = get_delay_case_for_request(getattr(req, "id", None))
    if not case or user_id == int(getattr(case, "employee_id", 0) or 0):
        return False
    return user_id in attendance_delay_participant_user_ids(req)


def mark_delay_case_final(
    req: WorkflowRequest | None,
    *,
    status: str,
    decision_by_id: int | None,
    decided_at: datetime | None = None,
) -> HRAttendanceDelayRequest | None:
    case = get_delay_case_for_request(getattr(req, "id", None))
    if not case:
        return None
    case.final_status = (status or "").strip().upper() or None
    case.final_decision_at = decided_at or datetime.utcnow()
    case.final_decision_by_id = int(decision_by_id) if decision_by_id else None
    db.session.add(case)
    return case


def update_attendance_delay_rejection_recommendation(
    case: HRAttendanceDelayRequest | None,
) -> dict | None:
    """Store the employee's yearly rejected-justification count and next HR recommendation.

    The first recommendation is a warning after three rejected justifications.
    A reprimand recommendation waits for the warning to be recorded in the
    employee's discipline record, then requires three more rejected cases.
    """
    if not case or (getattr(case, "final_status", None) or "").strip().upper() != "REJECTED":
        return None

    delay_day = str(getattr(case, "delay_day", "") or "").strip()
    year = delay_day[:4]
    if len(year) != 4 or not year.isdigit():
        return None

    db.session.flush()
    year_start = f"{year}-01-01"
    year_end = f"{year}-12-31"
    employee_id = int(case.employee_id)
    rejected_cases = HRAttendanceDelayRequest.query.filter(
        HRAttendanceDelayRequest.employee_id == employee_id,
        HRAttendanceDelayRequest.final_status == "REJECTED",
        HRAttendanceDelayRequest.delay_day >= year_start,
        HRAttendanceDelayRequest.delay_day <= year_end,
    )
    rejected_count = int(rejected_cases.count() or 0)
    recommendation = (getattr(case, "disciplinary_recommendation", None) or "").strip() or None
    new_recommendation = False

    if not recommendation and rejected_count >= 3:
        previous_recommendation = (
            HRAttendanceDelayRequest.query
            .filter(
                HRAttendanceDelayRequest.employee_id == employee_id,
                HRAttendanceDelayRequest.delay_day >= year_start,
                HRAttendanceDelayRequest.delay_day <= year_end,
                HRAttendanceDelayRequest.final_status == "REJECTED",
                HRAttendanceDelayRequest.id != int(case.id),
                HRAttendanceDelayRequest.disciplinary_recommendation.isnot(None),
            )
            .order_by(
                HRAttendanceDelayRequest.rejection_year_count.desc(),
                HRAttendanceDelayRequest.final_decision_at.desc(),
                HRAttendanceDelayRequest.id.desc(),
            )
            .first()
        )
        if previous_recommendation is None:
            recommendation = "تنبيه"
            new_recommendation = True
        else:
            recorded_action = HRDisciplinaryCase.query.filter_by(
                attendance_delay_case_id=previous_recommendation.id,
            ).first()
            if recorded_action and recorded_action.created_at:
                followup_rejections = int(
                    HRAttendanceDelayRequest.query.filter(
                        HRAttendanceDelayRequest.employee_id == employee_id,
                        HRAttendanceDelayRequest.final_status == "REJECTED",
                        HRAttendanceDelayRequest.final_decision_at > recorded_action.created_at,
                        HRAttendanceDelayRequest.delay_day >= year_start,
                        HRAttendanceDelayRequest.delay_day <= year_end,
                    ).count()
                    or 0
                )
                if followup_rejections >= 3:
                    recommendation = "لفت نظر"
                    new_recommendation = True

    case.rejection_year_count = rejected_count
    case.disciplinary_recommendation = recommendation
    db.session.add(case)
    return {
        "year": year,
        "count": rejected_count,
        "recommendation": recommendation,
        "new_recommendation": new_recommendation,
    }


def notify_delay_participants(
    req: WorkflowRequest | None,
    message: str,
    *,
    user_ids: Iterable[int] | None = None,
    notification_type: str = "WORKFLOW",
    actor_id: int | None = None,
    email_delivery_mode: str | None = None,
) -> None:
    """Add workflow notifications without importing the workflow engine."""
    if not req:
        return
    recipients = _as_ids(user_ids or ())
    if not recipients:
        return
    now = datetime.utcnow()
    link_url = notification_target_path("WorkflowRequest", req.id)
    event_key = uuid.uuid4().hex
    created_notifications = []
    delivery_mode = (email_delivery_mode or "GENERAL").strip().upper()
    for user_id in sorted(recipients):
        notification = Notification(
            user_id=user_id,
            type=notification_type,
            message=(message or "")[:255],
            is_read=False,
            created_at=now,
            actor_id=actor_id,
            event_key=event_key,
            is_mirror=False,
            source="workflow",
            link_url=link_url,
            email_delivery_mode=delivery_mode,
            target_type="WorkflowRequest",
            target_id=req.id,
        )
        db.session.add(notification)
        created_notifications.append(notification)

    # Notification emails are explicitly opted into.  Queue the delay notice
    # in the same transaction as the workflow so the worker cannot observe a
    # mail row for a request that failed to commit.
    if delivery_mode == ATTENDANCE_DELAY_EMAIL_MODE and created_notifications:
        db.session.flush()
        for notification in created_notifications:
            enqueue_notification_email(notification)


def notify_delay_final_decision(req: WorkflowRequest, status: str, actor_id: int | None) -> None:
    case = get_delay_case_for_request(req.id)
    if not case:
        return
    normalized_status = (status or "").strip().upper()
    rejection_summary = (
        update_attendance_delay_rejection_recommendation(case)
        if normalized_status == "REJECTED"
        else None
    )
    try:
        is_secretary_decision = int(actor_id or 0) in attendance_delay_secretary_user_ids()
    except (TypeError, ValueError):
        is_secretary_decision = False
    decision_author = "الأمين العام" if is_secretary_decision else "المعتمد"
    notify_delay_participants(
        req,
        f"قرار {decision_author} بشأن تبرير التأخير #{req.id}: {'مقبول' if normalized_status == 'APPROVED' else 'مرفوض'}.",
        user_ids={int(case.employee_id)},
        notification_type=ATTENDANCE_DELAY_CASE_FINAL_DECISION,
        actor_id=actor_id,
        email_delivery_mode=ATTENDANCE_DELAY_EMAIL_MODE,
    )
    recipients = attendance_delay_decision_recipient_user_ids(case)
    recipients.discard(int(case.employee_id))
    status_label = "مقبول" if normalized_status == "APPROVED" else "مرفوض"
    message = (
        f"نتيجة {decision_author} لتبرير التأخير #{req.id} للموظف "
        f"{getattr(case.employee, 'full_name', case.employee_id)}: {status_label}."
    )
    if rejection_summary:
        message += f" التكرار خلال {rejection_summary['year']}: {rejection_summary['count']}."
        if rejection_summary["recommendation"]:
            message += f" توصية إدارية: {rejection_summary['recommendation']}."
    notify_delay_participants(
        req,
        message,
        user_ids=recipients,
        actor_id=actor_id,
        notification_type=ATTENDANCE_DELAY_CASE_FINAL_DECISION,
        email_delivery_mode=ATTENDANCE_DELAY_EMAIL_MODE,
    )


def archive_generated_file(
    req: WorkflowRequest,
    payload: bytes,
    filename: str,
    *,
    owner_id: int,
    step_order: int | None,
    source: str,
    description: str | None = None,
) -> tuple[ArchivedFile, str]:
    """Persist a generated official file and attach it to the workflow request."""
    original_name = clean_original_filename(filename)
    if not original_name:
        raise ValueError("اسم الملف الرسمي غير صالح")
    archive_dir = Path(os.getcwd()) / "storage" / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    stored_name = random_storage_name(uuid.uuid4().hex, original_name)
    saved_path = archive_dir / stored_name
    saved_path.write_bytes(payload)
    archived = ArchivedFile(
        original_name=original_name,
        stored_name=stored_name,
        description=description,
        file_path=str(saved_path),
        mime_type=mimetypes.guess_type(original_name)[0] or "application/octet-stream",
        file_size=len(payload),
        owner_id=int(owner_id),
        visibility="workflow",
    )
    db.session.add(archived)
    db.session.flush()
    db.session.add(RequestAttachment(request_id=req.id, archived_file_id=archived.id))
    db.session.add(
        AuditLog(
            request_id=req.id,
            user_id=owner_id,
            action="WORKFLOW_ATTACHMENT_UPLOADED",
            old_status=None,
            new_status=None,
            note=(
                f"Attachment: {original_name} | file_id={archived.id} | "
                f"step={step_order if step_order is not None else ''} | source={source}"
            ),
            target_type="ARCHIVE_FILE",
            target_id=archived.id,
            created_at=datetime.utcnow(),
        )
    )
    return archived, str(saved_path)


def archive_generated_pdf(
    req: WorkflowRequest,
    payload: bytes,
    filename: str,
    *,
    owner_id: int,
    step_order: int | None,
    source: str,
    description: str | None = None,
) -> tuple[ArchivedFile, str]:
    """Backward-compatible wrapper for generated PDF attachments."""
    return archive_generated_file(
        req,
        payload,
        filename,
        owner_id=owner_id,
        step_order=step_order,
        source=source,
        description=description,
    )


def archive_generated_docx(
    req: WorkflowRequest,
    payload: bytes,
    filename: str,
    *,
    owner_id: int,
    step_order: int | None,
    source: str,
    description: str | None = None,
) -> tuple[ArchivedFile, str]:
    """Persist an editable Word form and attach it to the workflow request."""
    return archive_generated_file(
        req,
        payload,
        filename,
        owner_id=owner_id,
        step_order=step_order,
        source=source,
        description=description,
    )


def process_pending_delay_response_alerts(*, now: datetime | None = None) -> int:
    """Raise the one-time two-hour warning for unanswered employee requests."""
    now = now or datetime.utcnow()
    cases = (
        HRAttendanceDelayRequest.query
        .filter(HRAttendanceDelayRequest.employee_responded_at.is_(None))
        .filter(HRAttendanceDelayRequest.response_due_at.isnot(None))
        .filter(HRAttendanceDelayRequest.response_due_at <= now)
        .filter(HRAttendanceDelayRequest.overdue_notified_at.is_(None))
        .filter(HRAttendanceDelayRequest.final_status.is_(None))
        .order_by(HRAttendanceDelayRequest.id.asc())
        .all()
    )
    processed = 0
    for case in cases:
        req = case.workflow_request
        if not req or (req.status or "").strip().upper() in {"APPROVED", "REJECTED", "CLOSED"}:
            continue
        case_status = (getattr(case, "case_status", None) or "").strip().upper()
        if case_status == ATTENDANCE_DELAY_CASE_PENDING_EMPLOYEE:
            case.overdue_notified_at = now
            db.session.add(case)
            employee_message = (
                f"تنبيه: لم يتم تعبئة تبرير التأخير #{case.id} خلال ساعتين. "
                "يرجى فتح إشعار التأخير وإرسال السبب، وقد تُتخذ إجراءات إدارية عند عدم الرد."
            )
            notify_attendance_delay_case(
                case,
                employee_message,
                user_ids={int(case.employee_id)},
                notification_type=ATTENDANCE_DELAY_OVERDUE_TYPE,
                event_suffix="OVERDUE_EMPLOYEE",
            )
            recipients = _as_ids((case.initiated_by_id,))
            recipients.update(attendance_delay_secretary_user_ids())
            notify_attendance_delay_case(
                case,
                (
                    f"تأخر الموظف {getattr(case.employee, 'full_name', case.employee_id)} "
                    f"عن تعبئة تبرير التأخير #{case.id} أكثر من ساعتين."
                ),
                user_ids=recipients,
                notification_type=ATTENDANCE_DELAY_OVERDUE_TYPE,
                event_suffix="OVERDUE_ADMIN",
            )
            target_id = sorted(recipients or {int(case.initiated_by_id)})[0]
            db.session.add(
                RequestEscalation(
                    request_id=req.id,
                    from_user_id=int(case.employee_id),
                    to_user_id=int(target_id),
                    category="ATTENDANCE_DELAY_RESPONSE",
                    description=employee_message,
                    alert_level=1,
                    step_order=1,
                    targets=",".join(str(value) for value in sorted(recipients)),
                    created_at=now,
                )
            )
            db.session.add(
                AuditLog(
                    request_id=req.id,
                    user_id=case.initiated_by_id,
                    action="ATTENDANCE_DELAY_RESPONSE_OVERDUE",
                    old_status=case_status,
                    new_status=case_status,
                    note=employee_message,
                    target_type="HRAttendanceDelayRequest",
                    target_id=case.id,
                    created_at=now,
                )
            )
            processed += 1
            continue
        inst = WorkflowInstance.query.filter_by(request_id=req.id).first()
        current_step = (
            WorkflowInstanceStep.query.filter_by(
                instance_id=inst.id,
                step_order=inst.current_step_order,
                status="PENDING",
            ).first()
            if inst else None
        )
        if not current_step or int(current_step.step_order or 0) != 1:
            continue

        case.overdue_notified_at = now
        db.session.add(case)
        employee_message = (
            f"تنبيه: لم يتم الرد على نموذج تأخير عن العمل #{req.id} خلال ساعتين. "
            "قد تُتخذ إجراءات إدارية عند عدم تزويد التبرير."
        )
        admin_message = (
            f"تأخر الموظف عن الرد أكثر من ساعتين على نموذج تأخير عن العمل #{req.id}. "
            "يرجى متابعة التبرير والإجراء الإداري عند الحاجة."
        )
        notify_delay_participants(
            req,
            employee_message,
            user_ids={int(case.employee_id)},
            notification_type=ATTENDANCE_DELAY_OVERDUE_TYPE,
        )
        recipients = _as_ids((case.initiated_by_id,))
        recipients.update(hr_notification_user_ids())
        recipients.update(administrative_affairs_manager_user_ids())
        notify_delay_participants(
            req,
            admin_message,
            user_ids=recipients,
            notification_type=ATTENDANCE_DELAY_OVERDUE_TYPE,
        )
        escalation_target_ids = sorted(recipients or {int(case.initiated_by_id)})
        target_id = escalation_target_ids[0]
        db.session.add(
            RequestEscalation(
                request_id=req.id,
                from_user_id=int(case.employee_id),
                to_user_id=int(target_id),
                category="ATTENDANCE_DELAY_RESPONSE",
                description=admin_message,
                alert_level=1,
                step_order=1,
                targets=",".join(str(value) for value in escalation_target_ids),
                created_at=now,
            )
        )
        db.session.add(
            AuditLog(
                request_id=req.id,
                user_id=case.initiated_by_id,
                action="ATTENDANCE_DELAY_RESPONSE_OVERDUE",
                old_status=None,
                new_status=None,
                note=admin_message,
                target_type="WORKFLOW_STEP",
                target_id=current_step.id,
                created_at=now,
            )
        )
        processed += 1
    return processed


def employee_form_data(case: HRAttendanceDelayRequest, employee: User | None = None) -> dict:
    employee = employee or case.employee
    employee_file = getattr(employee, "employee_file", None) if employee else None
    department = getattr(getattr(employee_file, "department", None), "name_ar", None)
    if not department:
        department = getattr(getattr(employee, "department", None), "name_ar", None)
    return {
        "employee_name": getattr(employee, "full_name", None) if employee else "",
        "employee_no": getattr(employee_file, "employee_no", None) if employee_file else "",
        "job_title": getattr(employee, "job_title", None) or "",
        "department": department or "",
        "delay_day": case.delay_day,
        "first_in_time": case.first_in_time or "",
        "late_minutes": int(case.late_minutes or 0),
        "early_leave_minutes": int(case.early_leave_minutes or 0),
    }


def _delay_document_stage_label(step: WorkflowInstanceStep | None) -> str:
    if step and (getattr(step, "routing_label", None) or "").strip():
        return step.routing_label.strip()
    try:
        order = int(getattr(step, "step_order", 0) or 0)
    except (TypeError, ValueError):
        order = 0
    return {
        1: "تعبئة تبرير الموظف",
        2: "اعتماد المدير المباشر",
        3: "اعتماد الموارد البشرية",
        4: "اعتماد الأمين العام",
        5: "الاعتماد النهائي للشؤون البشرية",
    }.get(order, "مرحلة من مسار التأخير")


def _delay_document_user_name(user_id: int | None) -> str:
    try:
        user = db.session.get(User, int(user_id)) if user_id else None
    except (TypeError, ValueError):
        user = None
    if not user:
        return ""
    return (getattr(user, "full_name", None) or getattr(user, "name", None) or getattr(user, "email", None) or "").strip()


def _delay_document_stage_comment(
    approval_steps: list[dict],
    marker_groups: tuple[tuple[str, ...], ...],
) -> str:
    """Return the latest action note matching one of the ordered marker groups."""
    completed = [
        row for row in approval_steps
        if (row.get("note") or "").strip()
    ]
    for markers in marker_groups:
        for row in reversed(completed):
            label = _compact_attendance_label(row.get("label"))
            if any(_compact_attendance_label(marker) in label for marker in markers):
                return (row.get("note") or "").strip()
    return ""


def _delay_document_status(value: str | None, *, employee_step: bool = False) -> str:
    status = (value or "PENDING").strip().upper()
    if employee_step and status == "APPROVED":
        return "تمت تعبئة التبرير"
    return {
        "APPROVED": "تمت الموافقة",
        "CLOSED": "تم الإنهاء",
        "ACTED": "تم تسجيل الإجراء",
        "REJECTED": "تم الرفض",
        "RESPONDED": "تم الرد",
        "SKIPPED": "تم تجاوز المرحلة",
        "BYPASSED": "تم تجاوز المرحلة",
        "PENDING": "بانتظار الإجراء",
        "NONE": "بانتظار الإجراء",
    }.get(status, status or "بانتظار الإجراء")


def attendance_delay_workflow_form_data(req: WorkflowRequest) -> dict | None:
    """Build the Word-form payload from the current, frozen workflow state."""
    case = get_delay_case_for_request(getattr(req, "id", None))
    if not case:
        return None

    employee = case.employee
    data = employee_form_data(case, employee)
    data.update(case.response_payload())
    data.update({
        "request_no": req.id,
        "request_date": case.created_at.date() if case.created_at else datetime.utcnow().date(),
        "initiator_name": getattr(getattr(case, "initiated_by", None), "full_name", None) or "الشؤون البشرية",
        "workflow_status": (getattr(req, "status", None) or "IN_PROGRESS").strip().upper(),
    })

    instance = WorkflowInstance.query.filter_by(request_id=req.id).first()
    if not instance:
        # New notices are deliberately not generic workflow paths.  Build the
        # same Word payload from the explicit case state so the editable form
        # remains current after each employee/Secretary-General/admin action.
        case_status = (
            getattr(case, "case_status", None)
            or (
                ATTENDANCE_DELAY_CASE_CLOSED
                if (getattr(req, "status", None) or "").upper() == "CLOSED"
                else ATTENDANCE_DELAY_CASE_PENDING_EMPLOYEE
            )
        ).strip().upper()
        employee_name = _delay_document_user_name(getattr(case, "employee_id", None))
        admin_user_id = (
            getattr(case, "administrative_action_by_id", None)
            or getattr(case, "current_assignee_id", None)
        )
        secretary_user_id = (
            getattr(case, "secretary_general_action_by_id", None)
            or next(iter(sorted(attendance_delay_secretary_user_ids())), None)
        )
        approval_steps = [
            {
                "label": "تعبئة تبرير الموظف",
                "name": employee_name,
                "status": "APPROVED" if case.employee_responded_at else "PENDING",
                "note": (data.get("reason") or "").strip(),
                "employee_step": True,
            },
        ]
        if admin_user_id or case_status in {
            ATTENDANCE_DELAY_CASE_ASSIGNED_ADMIN_FINANCE,
            ATTENDANCE_DELAY_CASE_RETURNED_SECRETARY,
            ATTENDANCE_DELAY_CASE_CLOSED,
        }:
            approval_steps.append({
                "label": "الإجراء الإداري والمالي",
                "name": _delay_document_user_name(admin_user_id),
                "status": "ACTED" if getattr(case, "administrative_action_note", None) else "PENDING",
                "note": (getattr(case, "administrative_action_note", None) or "").strip(),
            })
        approval_steps.append({
            "label": "إجراء الأمين العام",
            "name": _delay_document_user_name(secretary_user_id) or "الأمين العام",
            "status": "CLOSED" if case_status == ATTENDANCE_DELAY_CASE_CLOSED else "PENDING",
            "note": (getattr(case, "secretary_general_note", None) or "").strip(),
        })
        data.update({
            "approval_steps": approval_steps,
            "current_step_order": 1 if case_status == ATTENDANCE_DELAY_CASE_PENDING_EMPLOYEE else 2,
            "current_stage_label": attendance_delay_case_stage_label(case_status),
            "administrative_affairs_comment": (
                getattr(case, "administrative_action_note", None) or ""
            ).strip(),
            "secretary_general_comment": (
                getattr(case, "secretary_general_note", None) or ""
            ).strip(),
            "workflow_status": (
                "CLOSED" if case_status == ATTENDANCE_DELAY_CASE_CLOSED else "IN_PROGRESS"
            ),
            "case_status": case_status,
        })
        if not (data.get("note") or "").strip():
            data["note"] = (data.get("reason") or "").strip()

        evidence_logs = (
            AuditLog.query
            .filter_by(
                request_id=req.id,
                action="WORKFLOW_ATTACHMENT_UPLOADED",
                target_type="ARCHIVE_FILE",
            )
            .filter(AuditLog.note.contains("source=ATTENDANCE_DELAY_EMPLOYEE_RESPONSE"))
            .order_by(AuditLog.id.asc())
            .all()
        )
        evidence_files = [
            db.session.get(ArchivedFile, row.target_id)
            for row in evidence_logs
            if row.target_id
        ]
        evidence_files = [row for row in evidence_files if row is not None]
        if evidence_files:
            data["has_document"] = "YES"
            if not (data.get("document_name") or "").strip():
                data["document_name"] = "، ".join(
                    dict.fromkeys(
                        (getattr(row, "original_name", None) or "مرفق مؤيد").strip()
                        for row in evidence_files
                    )
                )
        else:
            data.setdefault("has_document", "NO")
        data["signature_people"] = (
            [{"role": "الموظف", "name": employee_name}] if employee_name else []
        )
        return data

    steps = (
        WorkflowInstanceStep.query
        .filter_by(instance_id=instance.id)
        .order_by(WorkflowInstanceStep.step_order.asc())
        .all()
    )
    tasks_by_step: dict[int, list[WorkflowStepTask]] = {}
    for task in (
        WorkflowStepTask.query
        .filter_by(instance_id=instance.id)
        .order_by(WorkflowStepTask.step_order.asc(), WorkflowStepTask.id.asc())
        .all()
    ):
        tasks_by_step.setdefault(int(task.step_order), []).append(task)

    approval_steps = []
    for step in steps:
        label = _delay_document_stage_label(step)
        if (getattr(step, "mode", "") or "").strip().upper() == "PARALLEL_SYNC":
            tasks = tasks_by_step.get(int(step.step_order), [])
            if tasks:
                for task in tasks:
                    task_status = task.response if task.status == "RESPONDED" else task.status
                    approval_steps.append({
                        "label": label,
                        "name": _delay_document_user_name(task.assignee_user_id),
                        "status": _delay_document_status(task_status),
                        "note": (task.note or "").strip(),
                    })
                continue

        actor_id = getattr(step, "decided_by_id", None) or getattr(step, "approver_user_id", None)
        approval_steps.append({
            "label": label,
            "name": _delay_document_user_name(actor_id),
            "status": _delay_document_status(
                getattr(step, "status", None),
                employee_step=int(getattr(step, "step_order", 0) or 0) == 1,
            ),
            "note": (getattr(step, "note", None) or "").strip(),
            "employee_step": int(getattr(step, "step_order", 0) or 0) == 1,
        })
    data["approval_steps"] = approval_steps
    employee_action_note = next(
        (
            (row.get("note") or "").strip()
            for row in approval_steps
            if row.get("employee_step") and (row.get("note") or "").strip()
        ),
        "",
    )
    if not (data.get("reason") or "").strip() and employee_action_note:
        legacy_note = "تمت تعبئة نموذج تبرير غياب / تأخير"
        if legacy_note not in employee_action_note:
            data["reason"] = employee_action_note
    if not (data.get("note") or "").strip():
        data["note"] = (data.get("reason") or employee_action_note or "").strip()

    evidence_logs = (
        AuditLog.query
        .filter_by(
            request_id=req.id,
            action="WORKFLOW_ATTACHMENT_UPLOADED",
            target_type="ARCHIVE_FILE",
        )
        .filter(AuditLog.note.contains("source=ATTENDANCE_DELAY_EMPLOYEE_RESPONSE"))
        .order_by(AuditLog.id.asc())
        .all()
    )
    evidence_files = [
        db.session.get(ArchivedFile, row.target_id)
        for row in evidence_logs
        if row.target_id
    ]
    evidence_files = [row for row in evidence_files if row is not None]
    if evidence_files:
        data["has_document"] = "YES"
        if not (data.get("document_name") or "").strip():
            data["document_name"] = "، ".join(
                dict.fromkeys(
                    (getattr(row, "original_name", None) or "مرفق مؤيد").strip()
                    for row in evidence_files
                )
            )
    else:
        data["has_document"] = "NO"
        data["document_name"] = ""
        data["document_reference"] = ""

    data["administrative_affairs_comment"] = _delay_document_stage_comment(
        approval_steps,
        (
            ("الشؤون الإدارية",),
            ("الموارد البشرية", "الشؤون البشرية"),
        ),
    )
    data["secretary_general_comment"] = _delay_document_stage_comment(
        approval_steps,
        (("الأمين العام",),),
    )

    try:
        current_order = int(getattr(instance, "current_step_order", 1) or 1)
    except (TypeError, ValueError):
        current_order = 1
    current_step = next((step for step in steps if int(step.step_order) == current_order), None)
    data["current_step_order"] = current_order

    final_status = data["workflow_status"]
    if final_status == "APPROVED":
        data["current_stage_label"] = "تم الاعتماد النهائي للمعاملة"
    elif final_status == "REJECTED":
        data["current_stage_label"] = "تم رفض المعاملة"
    else:
        data["current_stage_label"] = _delay_document_stage_label(current_step)

    employee_name = _delay_document_user_name(getattr(case, "employee_id", None))
    data["signature_people"] = (
        [{"role": "الموظف", "name": employee_name}] if employee_name else []
    )
    return data


def archive_delay_workflow_snapshot(
    req: WorkflowRequest,
    *,
    owner_id: int | None = None,
) -> tuple[ArchivedFile, str] | None:
    """Archive one editable, stage-aware Word snapshot after a delay workflow action."""
    case = get_delay_case_for_request(getattr(req, "id", None))
    if not case:
        return None
    if not case.employee_responded_at:
        instance = WorkflowInstance.query.filter_by(request_id=req.id).first()
        employee_step = (
            WorkflowInstanceStep.query
            .filter_by(instance_id=instance.id, step_order=1)
            .first()
            if instance else None
        )
        if not employee_step or (
            (getattr(employee_step, "status", None) or "PENDING").strip().upper()
            == "PENDING"
        ):
            return None
    try:
        from services.official_request_forms import (
            build_attendance_delay_justification_docx,
            official_form_filename,
        )

        data = attendance_delay_workflow_form_data(req)
        if not data:
            return None
        employee_name = _delay_document_user_name(case.employee_id) or "موظف"
        stage_label = data.get("current_stage_label") or "تحديث المسار"
        current_step_order = int(data.get("current_step_order") or 1)
        filename = official_form_filename(
            employee_name,
            ATTENDANCE_DELAY_RESPONSE_LABEL,
            "docx",
        )
        payload = build_attendance_delay_justification_docx(data)
        archived = (
            case.completed_justification_archived_file
            or case.blank_justification_archived_file
        )
        path = ""
        if archived and (getattr(archived, "file_path", None) or "").strip():
            try:
                saved_path = Path(archived.file_path)
                saved_path.parent.mkdir(parents=True, exist_ok=True)
                saved_path.write_bytes(payload)
                archived.original_name = filename
                archived.description = f"النسخة الحالية من نموذج التبرير في مرحلة {stage_label}"
                archived.mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                archived.file_size = len(payload)
                db.session.add(archived)
                path = str(saved_path)
            except OSError:
                logger.exception(
                    "Failed to update attendance-delay Word snapshot file_id=%s",
                    getattr(archived, "id", None),
                )
                archived = None
        if archived is None:
            archived, path = archive_generated_docx(
                req,
                payload,
                filename,
                owner_id=int(owner_id or case.initiated_by_id),
                step_order=current_step_order,
                source="ATTENDANCE_DELAY_WORKFLOW_SNAPSHOT",
                description=f"النسخة الحالية من نموذج التبرير في مرحلة {stage_label}",
            )

        # Older deployments attached a blank form and then appended a new file
        # after every action. Keep those archive records for audit, but detach
        # stale Word copies so the workflow shows one current justification.
        stale_attachment_ids: set[int] = set()
        if (
            case.blank_justification_archived_file_id
            and int(case.blank_justification_archived_file_id) != int(archived.id)
        ):
            stale_attachment_ids.add(int(case.blank_justification_archived_file_id))
        old_snapshot_logs = (
            AuditLog.query
            .filter_by(
                request_id=req.id,
                action="WORKFLOW_ATTACHMENT_UPLOADED",
                target_type="ARCHIVE_FILE",
            )
            .filter(AuditLog.note.contains("source=ATTENDANCE_DELAY_WORKFLOW_SNAPSHOT"))
            .all()
        )
        stale_attachment_ids.update(
            int(row.target_id)
            for row in old_snapshot_logs
            if row.target_id and int(row.target_id) != int(archived.id)
        )
        if stale_attachment_ids:
            (
                RequestAttachment.query
                .filter_by(request_id=req.id)
                .filter(RequestAttachment.archived_file_id.in_(stale_attachment_ids))
                .delete(synchronize_session=False)
            )
        case.completed_justification_archived_file_id = archived.id
        case.blank_justification_archived_file_id = None
        db.session.add(case)
        return archived, path
    except Exception:
        logger.exception(
            "Failed to archive attendance-delay Word snapshot for request_id=%s",
            getattr(req, "id", None),
        )
        return None


def json_payload(value: dict) -> str:
    return json.dumps(value or {}, ensure_ascii=False, separators=(",", ":"))
