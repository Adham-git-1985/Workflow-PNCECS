"""Employee accomplishment reports and responsible-manager review workflow."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from io import BytesIO
import ipaddress
import json
import mimetypes
from pathlib import Path
import shutil
import uuid
from urllib.parse import urlsplit

from flask import (
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    url_for,
)
from flask_login import current_user, login_required
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import and_, case, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased, load_only, noload

from extensions import db
from models import (
    AuditLog,
    EmployeeFile,
    EmployeeResponsibleAssignment,
    EmployeeFollowupAttachment,
    EmployeeFollowupItem,
    EmployeeFollowupReport,
    HRAttendanceDelayRequest,
    HRAttendanceScheduleChangeRequest,
    Notification,
    Organization,
    Directorate,
    Unit,
    Department,
    Section,
    Division,
    Team,
    OrgNode,
    OrgNodeAssignment,
    OrgUnitAssignment,
    SystemSetting,
    PortalMeeting,
    PortalMeetingParticipant,
    PortalMeetingTask,
    PortalMeetingTaskAssignee,
    User,
    WorkflowInstance,
    WorkflowInstanceStep,
    WorkflowTemplate,
    WorkflowRequest,
    WorkflowStepTask,
)
from services.followup_assistant import (
    build_followup_analysis,
    build_followup_item_content,
)
from services.followup_docx import (
    DOCX_MIME,
    build_followup_docx,
    build_followups_bundle_docx,
    extract_docx_report_items,
    extract_docx_text,
    is_valid_docx,
)
from services.followup_pdf import PDF_MIME, build_followups_bundle_pdf
from services.followup_operational_reports import (
    build_followup_operational_sections,
    get_followup_operational_options,
    get_followup_operational_visibility,
)
from services.hr_request_workflow import (
    resolve_responsible_managers,
    secretary_general_user_ids,
)
from utils.file_uploads import clean_original_filename, random_storage_name
from utils.delegation_privacy import COMPETENT_AUTHORITY_LABEL
from utils.notification_links import notification_target_path
from utils.role_codes import canonical_role_key
from utils.timezone import local_day_start_utc, to_local_time

from . import portal_bp


_FOLLOWUP_ORG_LEVELS = {
    "ORGANIZATION": 10,
    "UNIT": 20,
    "DIRECTORATE": 30,
    "DEPARTMENT": 40,
    "SECTION": 50,
    "DIVISION": 60,
    "TEAM": 70,
}
_FOLLOWUP_ORG_MODELS = {
    "ORGANIZATION": Organization,
    "UNIT": Unit,
    "DIRECTORATE": Directorate,
    "DEPARTMENT": Department,
    "SECTION": Section,
    "DIVISION": Division,
    "TEAM": Team,
}

# Consolidated reports are grouped by the organizational hierarchy, not by the
# Arabic spelling of each unit. Some legacy rows store assistant secretaries as
# DIRECTORATE nodes, so the label is also used to identify that level.
_FOLLOWUP_ASSISTANT_MARKERS = (
    "\u0645\u0633\u0627\u0639\u062f \u0627\u0644\u0623\u0645\u064a\u0646 \u0627\u0644\u0639\u0627\u0645",
    "\u0648\u0643\u064a\u0644 \u0627\u0644\u0623\u0645\u064a\u0646 \u0627\u0644\u0639\u0627\u0645",
)
_FOLLOWUP_GENERAL_ADMIN_MARKERS = (
    "\u0627\u0644\u0625\u062f\u0627\u0631\u0629 \u0627\u0644\u0639\u0627\u0645\u0629",
    "\u0627\u0644\u0627\u062f\u0627\u0631\u0629 \u0627\u0644\u0639\u0627\u0645\u0629",
    "\u0645\u062f\u064a\u0631 \u0639\u0627\u0645",
)


FOLLOWUPS_READ = "FOLLOWUPS_READ"
FOLLOWUPS_CREATE = "FOLLOWUPS_CREATE"
FOLLOWUPS_REVIEW = "FOLLOWUPS_REVIEW"
FOLLOWUPS_MANAGE = "FOLLOWUPS_MANAGE"

REPORT_STATUS_LABELS = {
    "DRAFT": "مسودة",
    "SUBMITTED": "مرسل للمدير",
    "NEEDS_REVISION": "يحتاج تعديل",
    "REVIEWED": "تمت المراجعة",
}
ITEM_STATUS_LABELS = {
    "COMPLETED": "منجز",
    "INCOMPLETE": "غير مكتمل",
    "IN_PROGRESS": "قيد التنفيذ",
}
RATING_LABELS = {
    "EXCELLENT": "ممتاز",
    "GOOD": "جيد",
    "NEEDS_SUPPORT": "يحتاج دعم",
}
WORKFLOW_ACCOMPLISHMENT_ACTIONS = {
    "WORKFLOW_STARTED": "بدء معاملة",
    "STEP_APPROVED": "متابعة واعتماد خطوة",
    "STEP_REJECTED": "اتخاذ قرار في خطوة",
    "PARALLEL_SYNC_RESPONDED": "متابعة خطوة متزامنة",
    "WORKFLOW_COMPLETED": "إكمال مسار معاملة",
    # A mention response is recorded as its own audit event.  It must be
    # imported for the mentioned employee even though it does not approve or
    # reject the workflow step itself.
    "WORKFLOW_MENTION_TASK_COMPLETED": "متابعة المنشن والاستجابة له",
}

_FOLLOWUP_ATTACHMENT_LINK_SALT = "employee-followup-attachment-link-v1"
_FOLLOWUP_ATTACHMENT_LINK_PURPOSE = "EMPLOYEE_FOLLOWUP_ATTACHMENT"
_FOLLOWUP_GLOBAL_LETTERHEAD_SETTING = "FOLLOWUPS_GLOBAL_LETTERHEAD_STORED_NAME"
_FOLLOWUP_GLOBAL_LETTERHEAD_NAME_SETTING = "FOLLOWUPS_GLOBAL_LETTERHEAD_ORIGINAL_NAME"


def _has_permission(permission: str) -> bool:
    try:
        return bool(current_user.has_perm(permission))
    except Exception:
        return False


def _can_create() -> bool:
    return _has_permission(FOLLOWUPS_CREATE) or _has_permission(FOLLOWUPS_MANAGE)


def _can_review() -> bool:
    return _has_permission(FOLLOWUPS_REVIEW) or _has_permission(FOLLOWUPS_MANAGE)


def _can_manage_all() -> bool:
    return _has_permission(FOLLOWUPS_MANAGE)


def _is_super_admin_account(user: User | None = None) -> bool:
    selected_user = user or current_user
    role_key = canonical_role_key(getattr(selected_user, "role", None))
    if role_key.startswith("SUPER") or role_key in {"ROOT", "SYSADMIN", "SYSTEMADMIN"}:
        return True
    try:
        return bool(
            selected_user.has_role("SUPER_ADMIN")
            or selected_user.has_role("SUPERADMIN")
        )
    except Exception:
        return False


def _has_secretary_general_role(user: User | None = None) -> bool:
    selected_user = user or current_user
    role_key = canonical_role_key(getattr(selected_user, "role", None))
    return role_key in {"GENERALSECRETARY", "SECRETARYGENERAL"}


def _is_secretary_general_account(user: User | None = None) -> bool:
    selected_user = user or current_user
    if not selected_user or not getattr(selected_user, "id", None):
        return False
    if _has_secretary_general_role(selected_user):
        return True
    try:
        return int(selected_user.id) in {
            int(user_id) for user_id in secretary_general_user_ids() if user_id
        }
    except Exception:
        return False


def _can_view_secretary_reports() -> bool:
    return _is_super_admin_account() or _is_secretary_general_account()


def _followup_super_admin_user_ids() -> list[int]:
    """Return super-admin recipients without loading User relationships."""
    try:
        rows = User.query.with_entities(User.id, User.role).all()
    except Exception:
        return []
    return sorted({
        int(user_id)
        for user_id, role in rows
        if user_id
        and (
            canonical_role_key(role).startswith("SUPER")
            or canonical_role_key(role) in {"ROOT", "SYSADMIN", "SYSTEMADMIN"}
        )
    })


def _require_followups_access() -> None:
    if not (
        _has_permission(FOLLOWUPS_READ)
        or _can_create()
        or _can_review()
        or _can_view_secretary_reports()
    ):
        abort(403)


def _report_storage_dir(report_id: int) -> Path:
    directory = Path(current_app.instance_path) / "uploads" / "employee_followups" / str(int(report_id))
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _followup_global_letterhead_dir() -> Path:
    directory = Path(current_app.instance_path) / "uploads" / "employee_followups" / "_global"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _followup_setting_value(key: str) -> str:
    row = SystemSetting.query.filter_by(key=key).first()
    return (row.value or "").strip() if row else ""


def _followup_global_letterhead_path() -> Path | None:
    stored_name = _followup_setting_value(_FOLLOWUP_GLOBAL_LETTERHEAD_SETTING)
    if not stored_name or Path(stored_name).name != stored_name:
        return None
    path = _followup_global_letterhead_dir() / stored_name
    return path if path.is_file() and is_valid_docx(path) else None


def _followup_global_letterhead_name() -> str:
    return _followup_setting_value(_FOLLOWUP_GLOBAL_LETTERHEAD_NAME_SETTING) or "ترويسة تقارير الإنجاز.docx"


def _followup_global_letterhead_info() -> dict[str, object]:
    path = _followup_global_letterhead_path()
    return {
        "configured": bool(path),
        "name": _followup_global_letterhead_name() if path else "",
    }


def _can_manage_followup_letterhead() -> bool:
    """Only system administrators may replace the shared report letterhead."""
    if _is_super_admin_account():
        return True
    if _has_permission("PORTAL_ADMIN_PERMISSIONS_MANAGE"):
        return True
    try:
        return bool(current_user.has_role("ADMIN"))
    except Exception:
        return False


def _set_followup_setting(key: str, value: str) -> None:
    row = SystemSetting.query.filter_by(key=key).first()
    if row is None:
        db.session.add(SystemSetting(key=key, value=value))
    else:
        row.value = value


def _save_global_followup_letterhead(upload) -> tuple[str, str]:
    original_name = clean_original_filename(getattr(upload, "filename", None))
    if not original_name or not original_name.lower().endswith(".docx"):
        raise ValueError("docx_required")

    stored_name = random_storage_name(
        f"global-letterhead-{uuid.uuid4().hex}",
        original_name,
    )
    saved_path = _followup_global_letterhead_dir() / stored_name
    previous_name = _followup_setting_value(_FOLLOWUP_GLOBAL_LETTERHEAD_SETTING)
    upload.save(str(saved_path))
    try:
        if not is_valid_docx(saved_path):
            raise ValueError("invalid_docx")
        _set_followup_setting(_FOLLOWUP_GLOBAL_LETTERHEAD_SETTING, stored_name)
        _set_followup_setting(_FOLLOWUP_GLOBAL_LETTERHEAD_NAME_SETTING, original_name[:255])
        db.session.commit()
    except Exception:
        db.session.rollback()
        saved_path.unlink(missing_ok=True)
        raise

    if previous_name and previous_name != stored_name and Path(previous_name).name == previous_name:
        try:
            (_followup_global_letterhead_dir() / previous_name).unlink(missing_ok=True)
        except OSError:
            current_app.logger.warning("Failed to remove previous global followup letterhead")
    return stored_name, original_name


def _parse_date(value: str | None, *, fallback: date | None = None) -> date | None:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _followup_period_report(
    employee_user_id: int,
    period_start: date,
    period_end: date,
) -> EmployeeFollowupReport | None:
    """Return the employee's existing report for this exact period, if any."""
    return (
        EmployeeFollowupReport.query
        .filter(
            EmployeeFollowupReport.employee_user_id == int(employee_user_id),
            EmployeeFollowupReport.period_start == period_start,
            EmployeeFollowupReport.period_end == period_end,
        )
        .order_by(EmployeeFollowupReport.id.asc())
        .first()
    )


def _month_bounds(today: date | None = None) -> tuple[date, date]:
    current_day = today or date.today()
    return current_day.replace(day=1), current_day


def _display_user(user: User | None) -> str:
    if not user:
        return "-"
    return (getattr(user, "full_name", "") or getattr(user, "email", "") or f"#{user.id}").strip()


def _followup_employee_labels(reports) -> dict[int, str]:
    """Resolve employee labels for reminder messages with one set-based query."""
    employee_ids = {
        int(report.employee_user_id)
        for report in reports or []
        if getattr(report, "employee_user_id", None)
    }
    if not employee_ids:
        return {}

    employees = (
        User.query
        .options(
            load_only(User.id, User.name, User.username, User.email),
            noload("*"),
        )
        .filter(User.id.in_(employee_ids))
        .all()
    )
    labels = {int(employee.id): _display_user(employee) for employee in employees}
    return {
        employee_id: labels.get(employee_id, f"الموظف #{employee_id}")
        for employee_id in employee_ids
    }


def _followup_period_label(report: EmployeeFollowupReport) -> str:
    """Return the report period in a compact, unambiguous form."""
    period_start = getattr(report, "period_start", None)
    period_end = getattr(report, "period_end", None)
    if period_start and period_end:
        return f"من {period_start.isoformat()} إلى {period_end.isoformat()}"
    return "للفترة غير المحددة"


def _followup_manager_ids(report: EmployeeFollowupReport) -> list[int]:
    """Return the managers captured for a report, with legacy fallback."""
    raw = (getattr(report, "manager_user_ids", None) or "").strip()
    values: list[int] = []
    if raw:
        try:
            parsed = json.loads(raw)
            parsed = parsed if isinstance(parsed, list) else [parsed]
            values = [int(value) for value in parsed if str(value).strip().isdigit()]
        except (TypeError, ValueError, json.JSONDecodeError):
            values = [
                int(value.strip())
                for value in raw.split(",")
                if value.strip().isdigit()
            ]
    if not values and getattr(report, "manager_user_id", None):
        values = [int(report.manager_user_id)]
    return list(dict.fromkeys(values))


def _manager_snapshot_contains(column, user_id: int):
    """Match a manager id in both current JSON and legacy CSV snapshots."""
    value = str(int(user_id))
    return or_(
        column == value,
        column == f"[{value}]",
        column.like(f"[{value},%"),
        column.like(f"%,{value},%"),
        column.like(f"%,{value}]"),
        column.like(f"%, {value},%"),
        column.like(f"%, {value}]"),
        column.like(f"{value},%"),
        column.like(f"%,{value}"),
        column.like(f"%, {value}"),
    )


def _followup_summary_query():
    """Build a lightweight report list query with no report relationships."""
    employee = aliased(User)
    manager = aliased(User)
    return db.session.query(
        EmployeeFollowupReport.id.label("report_id"),
        EmployeeFollowupReport.period_start.label("period_start"),
        EmployeeFollowupReport.period_end.label("period_end"),
        EmployeeFollowupReport.status.label("status"),
        EmployeeFollowupReport.submitted_at.label("submitted_at"),
        EmployeeFollowupReport.reviewed_at.label("reviewed_at"),
        EmployeeFollowupReport.updated_at.label("updated_at"),
        func.coalesce(employee.name, employee.username, employee.email).label("employee_name"),
        employee.email.label("employee_email"),
        func.coalesce(manager.name, manager.username, manager.email).label("manager_name"),
        manager.email.label("manager_email"),
    ).select_from(EmployeeFollowupReport).join(
        employee,
        employee.id == EmployeeFollowupReport.employee_user_id,
    ).outerjoin(
        manager,
        manager.id == EmployeeFollowupReport.manager_user_id,
    )


def _followup_page_size() -> int:
    try:
        configured = int(current_app.config.get("FOLLOWUPS_PAGE_SIZE", 50))
    except (TypeError, ValueError):
        configured = 50
    return min(max(configured, 10), 100)


def _paginate_followup_summary(query, page_arg: str, *order_by):
    page = max(request.args.get(page_arg, type=int, default=1), 1)
    per_page = _followup_page_size()
    total = int(query.order_by(None).count() or 0)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    rows = (
        query
        .order_by(*order_by)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    return rows, page, pages, total


def _secretary_followup_reports_page():
    query = _followup_summary_query().filter(
        EmployeeFollowupReport.status == "REVIEWED"
    )
    return _paginate_followup_summary(
        query,
        "secretary_page",
        EmployeeFollowupReport.reviewed_at.desc(),
        EmployeeFollowupReport.id.desc(),
    )


def _super_admin_followup_reports_page():
    # A draft is private to its employee, including for the super admin.  The
    # admin queue starts only after the employee has sent the report onward.
    return _paginate_followup_summary(
        _followup_summary_query().filter(EmployeeFollowupReport.status != "DRAFT"),
        "admin_page",
        EmployeeFollowupReport.updated_at.desc(),
        EmployeeFollowupReport.id.desc(),
    )


def _approved_followup_item_counts() -> tuple[int, int]:
    """Count approved-report items in SQL, without materializing report rows."""
    completed_count, total_items = db.session.query(
        func.coalesce(
            func.sum(case((EmployeeFollowupItem.status == "COMPLETED", 1), else_=0)),
            0,
        ),
        func.count(EmployeeFollowupItem.id),
    ).join(
        EmployeeFollowupReport,
        EmployeeFollowupReport.id == EmployeeFollowupItem.report_id,
    ).filter(
        EmployeeFollowupReport.status == "REVIEWED",
        EmployeeFollowupItem.is_included.is_(True),
    ).one()
    return int(completed_count or 0), int(total_items or 0)


def _followup_item_counts_for_reports(report_ids) -> tuple[int, int]:
    """Count included items for a report list without loading item text."""
    normalized_ids = []
    for report_id in report_ids or ():
        try:
            normalized_id = int(report_id)
        except (TypeError, ValueError):
            continue
        if normalized_id > 0:
            normalized_ids.append(normalized_id)
    if not normalized_ids:
        return 0, 0

    completed_count, total_items = db.session.query(
        func.coalesce(
            func.sum(case((EmployeeFollowupItem.status == "COMPLETED", 1), else_=0)),
            0,
        ),
        func.count(EmployeeFollowupItem.id),
    ).filter(
        EmployeeFollowupItem.report_id.in_(set(normalized_ids)),
        EmployeeFollowupItem.is_included.is_(True),
    ).one()
    return int(completed_count or 0), int(total_items or 0)


def _access_level(report: EmployeeFollowupReport) -> str | None:
    user_id = int(current_user.id)
    is_employee = int(report.employee_user_id) == user_id

    # DRAFT is a private editing state.  Check it before elevated roles so no
    # manager, secretary, super admin, or other workflow stage can open the
    # report until the employee submits it.
    if report.status == "DRAFT":
        return "employee" if is_employee else None
    if _is_super_admin_account():
        return "super_admin"
    if _is_secretary_general_account() and report.status == "REVIEWED":
        return "secretary_general"
    if is_employee:
        return "employee"
    if (
        _can_review()
        and report.status != "DRAFT"
        and user_id in _followup_manager_ids(report)
    ):
        return "manager"
    return None


def _selected_direct_manager(
    manager_user_id: int | str | None,
    manager_options: list[User],
) -> User | None:
    try:
        selected_user_id = int(manager_user_id)
    except (TypeError, ValueError):
        return None
    return next(
        (manager for manager in manager_options if int(manager.id) == selected_user_id),
        None,
    )


def _get_report_or_abort(report_id: int) -> tuple[EmployeeFollowupReport, str]:
    report = EmployeeFollowupReport.query.get_or_404(report_id)
    level = _access_level(report)
    if not level:
        abort(403)
    return report, level


def _employee_can_edit(report: EmployeeFollowupReport) -> bool:
    return (
        int(report.employee_user_id) == int(current_user.id)
        and report.status in {"DRAFT", "NEEDS_REVISION"}
        and _can_create()
    )


def _can_delete_followup_reports(access_level: str | None = None) -> bool:
    # The Secretary General has read-only visibility. Existing FOLLOWUPS_READ
    # users retain the legacy delete capability, while the super admin is
    # explicitly allowed to delete every report.
    if access_level == "secretary_general":
        return False
    return _has_permission(FOLLOWUPS_READ) or _is_super_admin_account()


def _remove_report_storage(report_id: int) -> None:
    storage_root = (
        Path(current_app.instance_path) / "uploads" / "employee_followups"
    ).resolve()
    storage_directory = (storage_root / str(int(report_id))).resolve()
    if storage_directory.parent != storage_root or not storage_directory.is_dir():
        return
    try:
        shutil.rmtree(storage_directory)
    except OSError:
        current_app.logger.warning("Failed to remove followup storage for report %s", report_id)


def _meeting_task_exclusion_ids(report: EmployeeFollowupReport) -> set[int]:
    return _meeting_source_exclusion_ids(report, "MEETING_TASK")


def _meeting_source_exclusion_ids(
    report: EmployeeFollowupReport,
    source_type: str,
) -> set[int]:
    raw = getattr(report, "excluded_meeting_task_ids_json", None)
    if not raw:
        return set()
    if isinstance(raw, (list, tuple, set)):
        payload = raw
    else:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return set()
    if isinstance(payload, dict):
        key = "meeting_ids" if source_type == "MEETING" else "task_ids"
        payload = payload.get(key, [])
    elif source_type != "MEETING_TASK":
        # Older reports stored task exclusions as a bare JSON list.
        return set()
    if not isinstance(payload, (list, tuple, set)):
        return set()
    excluded = set()
    for value in payload:
        try:
            task_id = int(value)
        except (TypeError, ValueError):
            continue
        if task_id > 0:
            excluded.add(task_id)
    return excluded


def _normalize_meeting_source_ids(values) -> set[int]:
    normalized = set()
    for value in values or ():
        try:
            task_id = int(value)
        except (TypeError, ValueError):
            continue
        if task_id > 0:
            normalized.add(task_id)
    return normalized


def _set_meeting_exclusion_ids(
    report: EmployeeFollowupReport,
    task_ids: set[int],
    meeting_ids: set[int] | None = None,
) -> None:
    normalized_tasks = _normalize_meeting_source_ids(task_ids)
    normalized_meetings = (
        _meeting_source_exclusion_ids(report, "MEETING")
        if meeting_ids is None
        else _normalize_meeting_source_ids(meeting_ids)
    )
    if normalized_meetings:
        payload = {
            "task_ids": sorted(normalized_tasks),
            "meeting_ids": sorted(normalized_meetings),
        }
        report.excluded_meeting_task_ids_json = json.dumps(
            payload,
            separators=(",", ":"),
        )
        return
    report.excluded_meeting_task_ids_json = (
        json.dumps(sorted(normalized_tasks), separators=(",", ":"))
        if normalized_tasks else None
    )


def _set_meeting_task_exclusion_ids(report: EmployeeFollowupReport, task_ids: set[int]) -> None:
    """Backward-compatible writer for callers that only handle task rows."""
    _set_meeting_exclusion_ids(report, task_ids)


def _extract_completed_meeting_tasks(report: EmployeeFollowupReport) -> int:
    start_at = datetime.combine(report.period_start, time.min)
    end_at = datetime.combine(report.period_end + timedelta(days=1), time.min)
    due_in_period = and_(
        PortalMeetingTask.due_date.isnot(None),
        PortalMeetingTask.due_date >= report.period_start,
        PortalMeetingTask.due_date <= report.period_end,
    )
    completed_in_period = and_(
        PortalMeetingTask.completed_at.isnot(None),
        PortalMeetingTask.completed_at >= start_at,
        PortalMeetingTask.completed_at < end_at,
    )
    # Overdue tasks are intentionally not bounded by period_start.  A task
    # that missed its due date before the selected reporting period is still
    # an open meeting obligation and must remain visible until the employee
    # removes it from this report.
    overdue_through_period_end = and_(
        PortalMeetingTask.status.in_(("OPEN", "IN_PROGRESS")),
        PortalMeetingTask.due_date.isnot(None),
        PortalMeetingTask.due_date <= report.period_end,
        PortalMeetingTask.due_date < date.today(),
    )
    tasks = (
        PortalMeetingTask.query
        .filter(or_(
            PortalMeetingTask.assignee_user_id == report.employee_user_id,
            PortalMeetingTask.assignee_links.any(
                PortalMeetingTaskAssignee.user_id == report.employee_user_id,
            ),
        ))
        .filter(or_(
            and_(
                PortalMeetingTask.status == "DONE",
                or_(completed_in_period, due_in_period),
            ),
            overdue_through_period_end,
        ))
        .order_by(
            PortalMeetingTask.due_date.desc(),
            PortalMeetingTask.completed_at.desc(),
            PortalMeetingTask.id.desc(),
        )
        .all()
    )
    existing_items = {
        int(item.source_id): item
        for item in EmployeeFollowupItem.query.filter_by(
            report_id=report.id,
            source_type="MEETING_TASK",
        ).filter(EmployeeFollowupItem.source_id.isnot(None)).all()
    }
    excluded_task_ids = _meeting_task_exclusion_ids(report)
    synchronized = 0
    for task in tasks:
        if int(task.id) in excluded_task_ids:
            continue
        existing = existing_items.get(int(task.id))
        is_completed = (task.status or "").upper() == "DONE"
        task_status = "COMPLETED" if is_completed else (
            "IN_PROGRESS" if (task.status or "").upper() == "IN_PROGRESS" else "INCOMPLETE"
        )
        completed_on = (
            task.completed_at.date()
            if task.completed_at and start_at.date() <= task.completed_at.date() <= report.period_end
            else task.due_date
        )
        description = (task.description or "").strip()
        if not is_completed and task.due_date:
            overdue_note = f"تجاوزت المهمة موعدها المحدد في {task.due_date.isoformat()}."
            description = f"{description}\n{overdue_note}".strip()
        values = {
            "title": task.title or "مهمة من اجتماع",
            "description": description[:5000] or None,
            "completed_on": completed_on,
            "status": task_status,
        }
        if existing:
            # An unchecked meeting item is an explicit employee choice.  Do
            # not let a later report refresh silently put it back in the
            # report or overwrite the user's removal.
            if not existing.is_included:
                continue
            changed = any(
                getattr(existing, field) != value
                for field, value in values.items()
            )
            existing.title = values["title"]
            existing.description = values["description"]
            existing.completed_on = values["completed_on"]
            existing.status = values["status"]
            if changed:
                synchronized += 1
            continue
        db.session.add(EmployeeFollowupItem(
            report_id=report.id,
            source_type="MEETING_TASK",
            source_id=task.id,
            is_included=True,
            **values,
        ))
        synchronized += 1
    return synchronized


def _extract_completed_meetings(report: EmployeeFollowupReport) -> int:
    """Import past meetings attended by invitation into the report items.

    A meeting does not need a follow-up task to count as work performed.  The
    meeting itself is therefore a completed report item when its start falls
    inside the selected period and the employee was the organizer or an
    explicitly invited participant.
    """
    start_at = datetime.combine(report.period_start, time.min)
    end_at = datetime.combine(report.period_end + timedelta(days=1), time.min)
    now = datetime.utcnow()
    participant_meeting_ids = db.session.query(
        PortalMeetingParticipant.meeting_id,
    ).filter(
        PortalMeetingParticipant.user_id == report.employee_user_id,
    )
    meetings = (
        PortalMeeting.query
        .filter(
            PortalMeeting.start_at >= start_at,
            PortalMeeting.start_at < end_at,
            PortalMeeting.start_at < now,
            PortalMeeting.status != "CANCELLED",
            or_(
                PortalMeeting.created_by_user_id == report.employee_user_id,
                PortalMeeting.id.in_(participant_meeting_ids),
            ),
        )
        .order_by(PortalMeeting.start_at.desc(), PortalMeeting.id.desc())
        .all()
    )
    existing_items = {
        int(item.source_id): item
        for item in EmployeeFollowupItem.query.filter_by(
            report_id=report.id,
            source_type="MEETING",
        ).filter(EmployeeFollowupItem.source_id.isnot(None)).all()
    }
    excluded_meeting_ids = _meeting_source_exclusion_ids(report, "MEETING")
    synchronized = 0
    for meeting in meetings:
        meeting_id = int(meeting.id)
        if meeting_id in excluded_meeting_ids:
            continue
        is_organizer = (
            meeting.created_by_user_id is not None
            and int(meeting.created_by_user_id) == int(report.employee_user_id)
        )
        description_parts = []
        if (meeting.description or "").strip():
            description_parts.append(f"الوصف: {meeting.description.strip()}")
        if (meeting.location or "").strip():
            description_parts.append(f"المكان: {meeting.location.strip()}")
        if (meeting.decisions_text or "").strip():
            description_parts.append(f"القرارات: {meeting.decisions_text.strip()}")
        values = {
            # Organising a meeting and participating in one are separate
            # accomplishments in the employee report.
            "title": (
                f"الدعوة إلى اجتماع: {meeting.title or 'اجتماع'}"
                if is_organizer
                else f"المشاركة في اجتماع: {meeting.title or 'اجتماع'}"
            ),
            "description": "\n".join(description_parts)[:5000] or None,
            "completed_on": meeting.start_at.date() if meeting.start_at else report.period_start,
            "status": "COMPLETED",
        }
        existing = existing_items.get(meeting_id)
        if existing:
            if not existing.is_included:
                continue
            changed = any(
                getattr(existing, field) != value
                for field, value in values.items()
            )
            existing.title = values["title"]
            existing.description = values["description"]
            existing.completed_on = values["completed_on"]
            existing.status = values["status"]
            if changed:
                synchronized += 1
            continue
        db.session.add(EmployeeFollowupItem(
            report_id=report.id,
            source_type="MEETING",
            source_id=meeting_id,
            is_included=True,
            **values,
        ))
        synchronized += 1
    return synchronized


def _is_workflow_mention_task(task: WorkflowStepTask) -> bool:
    note = (getattr(task, "note", None) or "").strip()
    return (
        note == "MENTION_TASK"
        or note.startswith("MENTION_TASK")
        or note == "تمت الإضافة عبر المنشن"
    )


def _excluded_workflow_request_ids() -> set[int]:
    """Return administrative HR paths that must never be accomplishments."""
    excluded = {
        int(request_id)
        for request_id, in db.session.query(
            HRAttendanceDelayRequest.workflow_request_id,
        ).filter(HRAttendanceDelayRequest.workflow_request_id.isnot(None)).all()
        if request_id
    }
    excluded.update(
        int(request_id)
        for request_id, in db.session.query(
            HRAttendanceScheduleChangeRequest.workflow_request_id,
        ).filter(
            HRAttendanceScheduleChangeRequest.workflow_request_id.isnot(None),
        ).all()
        if request_id
    )
    return excluded


def _remove_excluded_workflow_items(report: EmployeeFollowupReport) -> int:
    """Remove old imported HR paths from reports created before the rule."""
    excluded_request_ids = _excluded_workflow_request_ids()
    if not excluded_request_ids:
        return 0
    items = EmployeeFollowupItem.query.filter_by(
        report_id=report.id,
        source_type="WORKFLOW_AUDIT",
    ).all()
    if not items:
        return 0
    audit_ids = {
        int(item.source_id)
        for item in items
        if item.source_id is not None and int(item.source_id) not in excluded_request_ids
    }
    audit_request_ids = {
        int(audit_log.id): int(audit_log.request_id)
        for audit_log in AuditLog.query.filter(AuditLog.id.in_(audit_ids)).all()
        if audit_log.request_id is not None
    } if audit_ids else {}
    removed = 0
    for item in items:
        try:
            source_id = int(item.source_id) if item.source_id is not None else None
        except (TypeError, ValueError):
            source_id = None
        request_id = source_id if source_id in excluded_request_ids else audit_request_ids.get(source_id)
        if request_id in excluded_request_ids:
            db.session.delete(item)
            removed += 1
    return removed


def _active_workflow_requests_for_employee(
    report: EmployeeFollowupReport,
    end_at: datetime,
    excluded_request_ids,
) -> tuple[dict[int, WorkflowRequest], set[int]]:
    """Return open paths associated with the employee.

    Audit rows are enough for completed actions, but an open path can have no
    action by this employee during the selected period yet: it may still be
    waiting for their step, or they may be following a current mention task.
    Include those live assignments so the report can show them as in progress.
    """
    active_rows = (
        db.session.query(WorkflowRequest, WorkflowInstance)
        .join(WorkflowInstance, WorkflowInstance.request_id == WorkflowRequest.id)
        .filter(
            or_(
                WorkflowInstance.is_completed.is_(False),
                WorkflowInstance.is_completed.is_(None),
            ),
            or_(
                WorkflowRequest.status.is_(None),
                ~WorkflowRequest.status.in_(
                    ("APPROVED", "REJECTED", "CLOSED", "CANCELLED"),
                ),
            ),
            or_(
                WorkflowRequest.created_at.is_(None),
                WorkflowRequest.created_at < end_at,
            ),
            ~WorkflowRequest.id.in_(excluded_request_ids),
        )
        .all()
    )
    if not active_rows:
        return {}, set()

    instance_ids = [int(instance.id) for _request, instance in active_rows]
    steps_by_instance: dict[int, list[WorkflowInstanceStep]] = {}
    for step in (
        WorkflowInstanceStep.query
        .filter(WorkflowInstanceStep.instance_id.in_(instance_ids))
        .order_by(WorkflowInstanceStep.instance_id.asc(), WorkflowInstanceStep.step_order.asc())
        .all()
    ):
        steps_by_instance.setdefault(int(step.instance_id), []).append(step)

    employee_tasks = (
        WorkflowStepTask.query
        .filter(
            WorkflowStepTask.instance_id.in_(instance_ids),
            WorkflowStepTask.assignee_user_id == report.employee_user_id,
        )
        .all()
    )
    tasks_by_step: dict[tuple[int, int], list[WorkflowStepTask]] = {}
    for task in employee_tasks:
        tasks_by_step.setdefault(
            (int(task.instance_id), int(task.step_order)),
            [],
        ).append(task)

    from workflow.engine import resolve_step_approver_user_ids

    step_assignee_cache: dict[tuple, set[int]] = {}

    def regular_assignees(step: WorkflowInstanceStep) -> set[int]:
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
        if signature not in step_assignee_cache:
            try:
                step_assignee_cache[signature] = set(
                    resolve_step_approver_user_ids(step),
                )
            except Exception:
                step_assignee_cache[signature] = set()
        return step_assignee_cache[signature]

    employee_id = int(report.employee_user_id)
    active_requests: dict[int, WorkflowRequest] = {}
    mention_request_ids: set[int] = set()
    for workflow_request, instance in active_rows:
        request_id = int(workflow_request.id)
        if int(getattr(workflow_request, "requester_id", 0) or 0) == employee_id:
            active_requests[request_id] = workflow_request

        for step in steps_by_instance.get(int(instance.id), []):
            if employee_id in regular_assignees(step):
                active_requests[request_id] = workflow_request

            for task in tasks_by_step.get(
                (int(instance.id), int(step.step_order)),
                [],
            ):
                active_requests[request_id] = workflow_request
                if _is_workflow_mention_task(task):
                    mention_request_ids.add(request_id)

    return active_requests, mention_request_ids


def _extract_workflow_accomplishments(report: EmployeeFollowupReport) -> int:
    start_at = datetime.combine(report.period_start, time.min)
    end_at = datetime.combine(report.period_end + timedelta(days=1), time.min)
    excluded_request_ids = _excluded_workflow_request_ids()
    # Attendance-delay and schedule-change paths are administrative HR
    # procedures, not employee accomplishments. The exclusion is based on the
    # workflow request itself, not the audit actor: a path may be routed to
    # this employee or started by this employee for another user.
    audit_logs = (
        AuditLog.query
        .filter(AuditLog.user_id == report.employee_user_id)
        .filter(AuditLog.request_id.isnot(None))
        .filter(AuditLog.action.in_(WORKFLOW_ACCOMPLISHMENT_ACTIONS))
        .filter(AuditLog.created_at >= start_at, AuditLog.created_at < end_at)
        .filter(~AuditLog.request_id.in_(excluded_request_ids))
        .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        .all()
    )

    # A path can generate several audit rows while one request is being
    # processed.  The follow-up report represents the path as one task, so
    # group all of its steps by the workflow request instead of creating one
    # report item per audit row.
    grouped_logs: dict[int, list[AuditLog]] = {}
    for audit_log in audit_logs:
        request_id = int(audit_log.request_id)
        grouped_logs.setdefault(request_id, []).append(audit_log)

    active_requests, active_mention_request_ids = _active_workflow_requests_for_employee(
        report,
        end_at,
        excluded_request_ids,
    )
    request_ids = set(grouped_logs).union(active_requests)
    request_by_id = {
        request_id: request
        for request_id, request in active_requests.items()
    }
    for audit_log in audit_logs:
        if audit_log.request_id and getattr(audit_log, "request", None) is not None:
            request_by_id.setdefault(int(audit_log.request_id), audit_log.request)

    workflow_path_names: dict[int, str] = {}
    if request_ids:
        path_rows = (
            db.session.query(
                WorkflowInstance.request_id,
                WorkflowInstance.template_id,
                WorkflowTemplate.name,
            )
            .outerjoin(
                WorkflowTemplate,
                WorkflowTemplate.id == WorkflowInstance.template_id,
            )
            .filter(WorkflowInstance.request_id.in_(request_ids))
            .all()
        )
        for request_id, template_id, template_name in path_rows:
            path_name = (template_name or "").strip()
            if not path_name and template_id is None:
                path_name = "مسار ديناميكي"
            if path_name:
                workflow_path_names[int(request_id)] = path_name

    workflow_items = EmployeeFollowupItem.query.filter_by(
        report_id=report.id,
        source_type="WORKFLOW_AUDIT",
    ).all()
    legacy_audit_ids = {
        int(item.source_id)
        for item in workflow_items
        if item.source_id is not None
        and int(item.source_id) not in request_ids
    }
    legacy_request_by_audit_id = {}
    if legacy_audit_ids:
        legacy_request_by_audit_id = {
            int(audit_log.id): int(audit_log.request_id)
            for audit_log in AuditLog.query.filter(
                AuditLog.id.in_(legacy_audit_ids),
            ).all()
            if audit_log.request_id is not None
        }

    # Reuse an existing item when possible so manual inclusion choices and
    # manager notes survive the migration from the old per-step format.  Any
    # duplicate legacy rows for the same request are removed.
    existing_by_request: dict[int, EmployeeFollowupItem] = {}
    for item in workflow_items:
        source_id = int(item.source_id) if item.source_id is not None else None
        request_id = (
            source_id
            if source_id in request_ids
            else legacy_request_by_audit_id.get(source_id)
        )
        if request_id not in request_ids:
            db.session.delete(item)
            continue
        current_item = existing_by_request.get(request_id)
        if current_item is None:
            existing_by_request[request_id] = item
        elif source_id == request_id and current_item.source_id != request_id:
            db.session.delete(current_item)
            existing_by_request[request_id] = item
        else:
            db.session.delete(item)
    db.session.flush()

    synchronized = 0
    for request_id in sorted(request_ids):
        request_audit_logs = grouped_logs.get(request_id, [])
        workflow_request = request_by_id.get(request_id)
        if workflow_request is None:
            workflow_request = db.session.get(WorkflowRequest, request_id)
        if workflow_request is None:
            continue

        request_title = (getattr(workflow_request, "title", None) or "").strip()
        request_label = request_title or f"معاملة #{request_id}"
        request_description = (
            getattr(workflow_request, "description", None) or ""
        ).strip()
        action_codes = {
            (audit_log.action or "").strip().upper()
            for audit_log in request_audit_logs
        }
        is_requester = (
            getattr(workflow_request, "requester_id", None) is not None
            and int(workflow_request.requester_id) == int(report.employee_user_id)
        )
        if is_requester or "WORKFLOW_STARTED" in action_codes:
            title_prefix = "تم إنشاء المسار"
        elif (
            request_id in active_mention_request_ids
            or "WORKFLOW_MENTION_TASK_COMPLETED" in action_codes
        ):
            title_prefix = "العمل على المسار"
        else:
            title_prefix = "متابعة العمل على المسار"

        # Keep the source description persisted for traceability, but do not
        # copy comments, greetings, or internal action notes into the visible
        # accomplishment title. The report should contain one formal line.
        details = request_description[:5000] or None
        path_name = workflow_path_names.get(request_id)
        path_label = f" «{path_name}»" if path_name else ""
        title = f"{title_prefix} رقم #{request_id}{path_label}: {request_label}"
        activity_dates = [
            audit_log.created_at.date()
            for audit_log in request_audit_logs
            if audit_log.created_at
        ]
        # An open path may have started before the selected period and still
        # needs to appear as in progress. Do not leak its historical creation
        # date into the report; when there is no activity in this period, use
        # the period end as the report-facing date.
        completed_on = max(activity_dates) if activity_dates else report.period_end
        request_status = (getattr(workflow_request, "status", None) or "").strip().upper()
        if request_status in {"APPROVED", "CLOSED"}:
            item_status = "COMPLETED"
        elif request_status in {"REJECTED", "CANCELLED"}:
            item_status = "INCOMPLETE"
        elif request_status:
            item_status = "IN_PROGRESS"
        else:
            item_status = (
                "COMPLETED"
                if "WORKFLOW_COMPLETED" in action_codes
                else "IN_PROGRESS"
            )
        existing = existing_by_request.get(request_id)
        if existing:
            changed = any(
                getattr(existing, field) != value
                for field, value in {
                    "source_id": request_id,
                    "title": title,
                    "description": details,
                    "completed_on": completed_on,
                    "status": item_status,
                }.items()
            )
            existing.source_id = request_id
            existing.title = title
            existing.description = details
            existing.completed_on = completed_on
            existing.status = item_status
            if changed:
                synchronized += 1
            continue
        db.session.add(EmployeeFollowupItem(
            report_id=report.id,
            source_type="WORKFLOW_AUDIT",
            source_id=request_id,
            title=title,
            description=details,
            completed_on=completed_on,
            status=item_status,
            is_included=True,
        ))
        synchronized += 1
    return synchronized


def _report_docx_filename(report: EmployeeFollowupReport) -> str:
    return (
        f"تقرير_انجاز_من_{report.period_start.isoformat()}"
        f"_الى_{report.period_end.isoformat()}.docx"
    )


def _save_attachment(report: EmployeeFollowupReport, upload, kind: str) -> EmployeeFollowupAttachment | None:
    original_name = clean_original_filename(getattr(upload, "filename", None))
    if not original_name:
        return None
    if kind in {"LETTERHEAD", "REPORT_DOCX"} and not original_name.lower().endswith(".docx"):
        raise ValueError("docx_required")

    stored_name = random_storage_name(uuid.uuid4().hex, original_name)
    saved_path = _report_storage_dir(report.id) / stored_name
    upload.save(str(saved_path))
    try:
        if kind in {"LETTERHEAD", "REPORT_DOCX"} and not is_valid_docx(saved_path):
            raise ValueError("invalid_docx")
        mime_type = (getattr(upload, "mimetype", None) or "").strip()
        if not mime_type:
            mime_type = mimetypes.guess_type(original_name)[0] or "application/octet-stream"
        attachment = EmployeeFollowupAttachment(
            report_id=report.id,
            kind=kind,
            original_name=original_name[:255],
            stored_name=stored_name,
            mime_type=mime_type[:120],
            file_size=saved_path.stat().st_size,
            uploaded_by_user_id=current_user.id,
            uploaded_at=datetime.utcnow(),
        )
        db.session.add(attachment)
        return attachment
    except Exception:
        try:
            saved_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _sync_report_docx_item(
    report: EmployeeFollowupReport,
    attachment: EmployeeFollowupAttachment,
    path: Path,
) -> bool:
    """Turn the uploaded revised report into editable report items.

    A report Word file may contain a ``البيان / التفاصيل`` table, a numbered
    list, or ordinary paragraphs. Keep each detected accomplishment separate
    so the employee can edit it before the report is submitted.
    """
    extracted_items = extract_docx_report_items(path)
    if not extracted_items:
        extracted_text = extract_docx_text(path)
        if extracted_text:
            extracted_items = [{
                "title": "محتوى ملف الإنجاز",
                "detail": extracted_text,
                "status": "COMPLETED",
                "completed_on": report.period_end,
            }]
    if not extracted_items:
        return False

    for old_item in EmployeeFollowupItem.query.filter_by(
        report_id=report.id,
        source_type="REPORT_DOCX",
    ).all():
        db.session.delete(old_item)

    for index, extracted_item in enumerate(extracted_items, start=1):
        title = str(extracted_item.get("title") or "إنجاز مستخرج من ملف التقرير").strip()
        detail = str(extracted_item.get("detail") or "").strip() or None
        status = str(extracted_item.get("status") or "COMPLETED").strip().upper()
        if status not in ITEM_STATUS_LABELS:
            status = "COMPLETED"
        completed_on = extracted_item.get("completed_on") or report.period_end
        db.session.add(EmployeeFollowupItem(
            report_id=report.id,
            source_type="REPORT_DOCX",
            # Only the first row needs the attachment identity. NULL source
            # ids are intentionally allowed for the remaining rows so one
            # uploaded file can produce multiple accomplishments.
            source_id=attachment.id if index == 1 else None,
            title=title,
            description=detail,
            report_title=title,
            report_detail=detail,
            completed_on=completed_on,
            status=status,
            is_included=True,
        ))
    return True


def _notify(
    user_ids,
    message: str,
    level: str,
    report: EmployeeFollowupReport,
    *,
    event_key: str | None = None,
    created_at: datetime | None = None,
) -> int:
    link_url = notification_target_path("EMPLOYEE_FOLLOWUP_REPORT", report.id)
    now = created_at or datetime.utcnow()
    try:
        actor_id = int(getattr(current_user, "id", 0) or 0)
    except Exception:
        actor_id = 0
    recipient_ids = set()
    for value in user_ids or []:
        try:
            user_id = int(value)
        except (TypeError, ValueError):
            continue
        if user_id > 0 and user_id != actor_id:
            recipient_ids.add(user_id)

    if event_key and recipient_ids:
        existing_recipient_ids = {
            int(user_id)
            for (user_id,) in (
                db.session.query(Notification.user_id)
                .filter(
                    Notification.event_key == event_key,
                    Notification.user_id.in_(recipient_ids),
                    Notification.is_mirror.is_(False),
                )
                .all()
            )
        }
        recipient_ids.difference_update(existing_recipient_ids)

    for user_id in sorted(recipient_ids):
        db.session.add(Notification(
            user_id=user_id,
            message=message[:255],
            type=level,
            source="portal",
            link_url=link_url,
            event_key=event_key,
            is_read=False,
            is_mirror=False,
            target_type="EMPLOYEE_FOLLOWUP_REPORT",
            target_id=report.id,
            created_at=now,
        ))
    return len(recipient_ids)


def _notify_approved_report_observers(
    report: EmployeeFollowupReport,
    approver_label: str,
) -> None:
    """Notify Secretary-General and super-admin accounts after approval."""
    recipient_ids = set()
    try:
        recipient_ids.update(secretary_general_user_ids())
    except Exception:
        current_app.logger.exception(
            "Failed to resolve Secretary-General recipients for followup %s",
            report.id,
        )
    recipient_ids.update(_followup_super_admin_user_ids())
    _notify(
        recipient_ids,
        (
            f"تم اعتماد تقرير إنجاز الموظف {_display_user(report.employee)} "
            f"بواسطة {approver_label}، وأصبح متاحاً للاطلاع."
        ),
        "FOLLOWUP_REVIEWED",
        report,
    )


def _apply_employee_changes(report: EmployeeFollowupReport) -> None:
    report.employee_summary = (request.form.get("employee_summary") or "").strip() or None
    report.challenges = (request.form.get("challenges") or "").strip() or None
    report.manager_request = (request.form.get("manager_request") or "").strip() or None
    action = (request.form.get("action") or "save").strip().lower()

    # The visibility form is deliberately marked so older integrations and
    # existing tests that post only the report fields keep legacy defaults.
    if request.form.get("operational_visibility_form") == "1":
        visibility = get_followup_operational_visibility(report)
        for option in get_followup_operational_options(report):
            visibility[option["key"]] = "1" in request.form.getlist(
                f"show_operational_{option['key']}"
            )
        report.operational_sections_json = json.dumps(
            visibility,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    excluded_meeting_task_ids = _meeting_task_exclusion_ids(report)
    excluded_meeting_ids = _meeting_source_exclusion_ids(report, "MEETING")
    # A few integrations save only the report-level fields.  Do not interpret
    # a missing checkbox in that kind of request as an explicit removal.  The
    # full editor posts wording fields for each item, so an omitted checkbox
    # there still means that the employee unchecked the item.
    item_editor_submission = any(
        key.startswith(("included_", "report_title_", "report_detail_"))
        for key in request.form
    )
    for item in report.items or []:
        item.title = (request.form.get(f"title_{item.id}") or "").strip() or item.title
        report_title_field = f"report_title_{item.id}"
        had_report_wording = any(
            getattr(item, field, None) is not None
            for field in ("report_title", "report_detail", "ai_title", "ai_detail", "ai_suggestion")
        )
        if report_title_field in request.form:
            item.report_title = (request.form.get(report_title_field) or "").strip() or None
            # Once the user saves a wording field, it becomes the editable
            # report wording rather than a pending suggestion.  The AI action
            # recreates a fresh suggestion after this function returns.
            if action != "ai":
                item.ai_title = None
                item.ai_detail = None
        report_detail_field = f"report_detail_{item.id}"
        if report_detail_field in request.form:
            submitted_detail = (request.form.get(report_detail_field) or "").strip()
            # Keep an explicit empty value when wording already exists so the
            # user can intentionally omit a detail.  For a never-reviewed
            # item, preserve the deterministic fallback until the employee
            # actually generates or writes a professional detail.
            item.report_detail = submitted_detail or ("" if had_report_wording else None)
        suggestion_field = f"ai_suggestion_{item.id}"
        if suggestion_field in request.form:
            # User edits are intentional; generated workflow suggestions are
            # normalised before they reach the form, but a later edit should
            # be stored exactly as entered.
            item.ai_suggestion = (request.form.get(suggestion_field) or "").strip() or None
            if report_title_field not in request.form:
                item.ai_title = None
                item.ai_detail = None
                item._followup_legacy_ai_override = True
            elif action != "ai":
                item.ai_suggestion = None
        description_field = f"description_{item.id}"
        if description_field in request.form:
            item.description = (request.form.get(description_field) or "").strip() or None
        item_date = _parse_date(request.form.get(f"completed_on_{item.id}"), fallback=item.completed_on)
        if request.form.get(f"completed_on_{item.id}") and not item_date:
            raise ValueError("invalid_item_date")
        item.completed_on = item_date
        requested_status = (request.form.get(f"status_{item.id}") or item.status).strip().upper()
        if requested_status in ITEM_STATUS_LABELS:
            item.status = requested_status
        # Manual accomplishments are part of the report as soon as they are
        # added. Only system/path items are optional selections.
        if item.source_type == "MANUAL":
            item.is_included = True
        elif item_editor_submission or item.source_type != "REPORT_DOCX":
            item.is_included = request.form.get(f"included_{item.id}") == "1"
        if item.source_type in {"MEETING_TASK", "MEETING"} and item.source_id:
            task_id = int(item.source_id)
            exclusion_ids = (
                excluded_meeting_ids
                if item.source_type == "MEETING"
                else excluded_meeting_task_ids
            )
            if item.is_included:
                exclusion_ids.discard(task_id)
            else:
                exclusion_ids.add(task_id)

    _set_meeting_exclusion_ids(
        report,
        excluded_meeting_task_ids,
        excluded_meeting_ids,
    )


def _run_followup_assistant(report: EmployeeFollowupReport) -> None:
    """Prepare review-first rewrites without changing the original titles."""
    analysis = build_followup_analysis(report.items, user=current_user)
    report.ai_summary = str(analysis["summary"])
    report.ai_notes = str(analysis["notes"])
    suggestions = analysis["suggestions"]
    structured_suggestions = analysis.get("structured_suggestions", {})
    duplicate_ids = analysis["duplicate_ids"]
    for item in report.items or []:
        item.ai_suggestion = suggestions.get(item.id)
        wording = structured_suggestions.get(item.id) or {}
        item.ai_title = wording.get("title") or None
        item.ai_detail = wording.get("detail")
        item.duplicate_hint = "قد يكون هذا البند مكرراً." if item.id in duplicate_ids else None


def _apply_assistant_suggestions(report: EmployeeFollowupReport) -> int:
    applied = 0
    for item in report.items or []:
        if getattr(item, "_followup_legacy_ai_override", False):
            suggestion = (item.ai_suggestion or "").strip()
        else:
            suggestion = (
                getattr(item, "ai_title", None)
                or getattr(item, "report_title", None)
                or item.ai_suggestion
                or ""
            ).strip()
        if not suggestion:
            continue
        item.report_title = suggestion
        if getattr(item, "ai_detail", None) is not None:
            item.report_detail = (item.ai_detail or "").strip()
        # Preserve the legacy behaviour for existing reports and integrations;
        # the dedicated report fields remain the source used by exports.
        item.title = suggestion
        item.ai_title = None
        item.ai_detail = None
        item.ai_suggestion = None
        item.duplicate_hint = None
        applied += 1
    return applied


def _followup_attachment_for_kind(report: EmployeeFollowupReport, kind: str) -> EmployeeFollowupAttachment | None:
    return next((attachment for attachment in (report.attachments or []) if attachment.kind == kind), None)


def _followup_attachment_link_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        current_app.config["SECRET_KEY"],
        salt=_FOLLOWUP_ATTACHMENT_LINK_SALT,
    )


def _followup_attachment_link_token(report_id: int, attachment_id: int) -> str:
    return _followup_attachment_link_serializer().dumps({
        "purpose": _FOLLOWUP_ATTACHMENT_LINK_PURPOSE,
        "report_id": int(report_id),
        "attachment_id": int(attachment_id),
    })


def _decode_followup_attachment_link(token: str) -> dict | None:
    try:
        max_age = int(
            current_app.config.get("FOLLOWUP_ATTACHMENT_LINK_MAX_AGE")
            or (365 * 24 * 60 * 60)
        )
        payload = _followup_attachment_link_serializer().loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("purpose") != _FOLLOWUP_ATTACHMENT_LINK_PURPOSE:
        return None
    try:
        report_id = int(payload["report_id"])
        attachment_id = int(payload["attachment_id"])
    except (KeyError, TypeError, ValueError):
        return None
    if report_id <= 0 or attachment_id <= 0:
        return None
    return {
        "report_id": report_id,
        "attachment_id": attachment_id,
    }


def _followup_public_base_url() -> str:
    """Resolve a browser-reachable base URL for links embedded in documents.

    The same installation is reachable through the private server address and
    through the public DNS name.  Prefer the host visible to the browser so a
    link created inside the committee does not send the browser back through
    the public name.  Forwarded headers are checked first because a reverse
    proxy may receive the request on the private listener while exposing the
    public host to the browser.
    """
    configured = (current_app.config.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    configured_parts = urlsplit(configured) if configured else None
    if not (
        configured_parts
        and configured_parts.scheme in {"http", "https"}
        and configured_parts.netloc
    ):
        configured = ""

    forwarded_host = (
        request.headers.get("X-Forwarded-Host")
        or request.headers.get("X-Original-Host")
        or ""
    ).split(",", 1)[0].strip()
    forwarded_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip()
    if not forwarded_host or not forwarded_proto:
        forwarded_header = request.headers.get("Forwarded") or ""
        for forwarded_part in forwarded_header.split(";"):
            key, separator, value = forwarded_part.partition("=")
            if not separator:
                continue
            key = key.strip().lower()
            value = value.strip().strip('"')
            if key == "host" and not forwarded_host:
                forwarded_host = value
            elif key == "proto" and not forwarded_proto:
                forwarded_proto = value
    if forwarded_host and not forwarded_proto:
        forwarded_proto = request.scheme
    if forwarded_host and forwarded_proto in {"http", "https"}:
        forwarded_url = f"{forwarded_proto}://{forwarded_host}".rstrip("/")
        parsed = urlsplit(forwarded_url)
        if parsed.netloc:
            return forwarded_url

    request_root = request.url_root.rstrip("/")
    parsed = urlsplit(request_root)
    hostname = (parsed.hostname or "").lower()

    internal_base = (
        current_app.config.get("INTERNAL_BASE_URL")
        or "http://10.10.10.204"
    ).strip().rstrip("/")
    internal_parts = urlsplit(internal_base)
    internal_hostname = (internal_parts.hostname or "").lower()
    is_loopback_host = False
    try:
        hostname_ip = ipaddress.ip_address(hostname)
        is_loopback_host = hostname_ip.is_loopback
        is_private_host = (
            (hostname_ip.is_private and not hostname_ip.is_loopback)
            or hostname_ip.is_link_local
        )
    except ValueError:
        is_loopback_host = hostname in {"localhost", "localhost.localdomain"}
        is_private_host = False

    # A private request must stay on the private host even when a public base
    # URL is configured. This is important for Word/PDF links opened inside the
    # institution, where the public DNS name may not resolve or may be blocked.
    if (internal_hostname and hostname == internal_hostname) or is_private_host:
        return request_root

    if current_app.debug or current_app.testing:
        return request_root

    # The server can receive a local/loopback request while the browser is on
    # the internal network. Prefer the configured internal listener here; the
    # public fallback is only used when no usable internal address exists.
    if (
        is_loopback_host
        and internal_parts.scheme in {"http", "https"}
        and internal_parts.netloc
        and internal_hostname not in {"127.0.0.1", "localhost", "::1", "localhost.localdomain"}
    ):
        return internal_base

    if configured:
        return configured

    if not is_loopback_host:
        return request_root

    fallback = (
        current_app.config.get("PUBLIC_FALLBACK_BASE_URL")
        or "http://masar.plo.ps"
    ).strip().rstrip("/")
    fallback_parts = urlsplit(fallback)
    if fallback_parts.scheme in {"http", "https"} and fallback_parts.netloc:
        return fallback
    return request_root


def _followup_public_url(endpoint: str, **values) -> str:
    return f"{_followup_public_base_url()}{url_for(endpoint, **values)}"


def _followup_attachment_links(
    report: EmployeeFollowupReport,
    *,
    supporting_only: bool = False,
) -> list[dict[str, str | int]]:
    """Return safe, fully-qualified links used by the page and Word export."""
    links = []
    for attachment in report.attachments or []:
        if supporting_only and attachment.kind != "SUPPORTING":
            continue
        if report.status == "DRAFT":
            # Drafts are private to the employee.  Use the authenticated
            # download route while editing; public signed links are enabled
            # only after the report leaves the employee.
            attachment_url = _followup_public_url(
                "portal.followups_download_attachment",
                report_id=report.id,
                attachment_id=attachment.id,
                inline=1,
            )
        else:
            attachment_url = _followup_public_url(
                "portal.followups_download_attachment_link",
                token=_followup_attachment_link_token(report.id, attachment.id),
                inline=1,
            )
        links.append({
            "id": int(attachment.id),
            "name": attachment.original_name,
            "kind": attachment.kind,
            "mime_type": attachment.mime_type or "application/octet-stream",
            "url": attachment_url,
        })
    return links


def _followup_attachment_files(
    report: EmployeeFollowupReport,
    *,
    supporting_only: bool = False,
) -> list[tuple[str, Path]]:
    """Return existing attachment files for native Word embedding."""
    files: list[tuple[str, Path]] = []
    for attachment in report.attachments or []:
        if supporting_only and attachment.kind != "SUPPORTING":
            continue
        path = _report_storage_dir(report.id) / attachment.stored_name
        if path.is_file():
            files.append((attachment.original_name, path))
    return files


def _followup_report_letterhead_path(report: EmployeeFollowupReport) -> Path | None:
    """Prefer the administrator's shared template, with legacy fallback."""
    global_path = _followup_global_letterhead_path()
    if global_path:
        return global_path
    legacy = _followup_attachment_for_kind(report, "LETTERHEAD")
    if not legacy:
        return None
    path = _report_storage_dir(report.id) / legacy.stored_name
    return path if path.is_file() and is_valid_docx(path) else None


def _followup_item_open_url(item: EmployeeFollowupItem) -> str | None:
    """Return the originating system link for an imported follow-up item.

    The report tests register the portal blueprint without the workflow
    blueprint, so URL building is intentionally best-effort.  The detail
    page still renders normally when the originating module is unavailable.
    """
    source_type = (getattr(item, "source_type", None) or "").upper()
    try:
        source_id = int(getattr(item, "source_id", 0) or 0)
    except (TypeError, ValueError):
        source_id = 0
    if source_id <= 0:
        return None
    try:
        if source_type == "WORKFLOW_AUDIT":
            return url_for("workflow.view_request", request_id=source_id)
        if source_type == "MEETING":
            return url_for("portal.meeting_view", meeting_id=source_id)
        if source_type == "MEETING_TASK":
            task = db.session.get(PortalMeetingTask, source_id)
            meeting_id = getattr(task, "meeting_id", None) if task else None
            if meeting_id:
                return url_for("portal.meeting_view", meeting_id=int(meeting_id))
    except Exception:
        return None
    return None


def _followup_org_unit_label(unit) -> str:
    if not unit:
        return ""
    return (
        getattr(unit, "name_ar", None)
        or getattr(unit, "name_en", None)
        or getattr(unit, "label", None)
        or getattr(unit, "name", None)
        or str(getattr(unit, "id", ""))
    ).strip()


def _followup_org_level_sort(unit_type: str, label: str) -> int:
    """Return the report order for one organizational level."""
    normalized_type = (unit_type or "").strip().upper()
    normalized_label = " ".join((label or "").split()).casefold()
    if normalized_type == "ORGANIZATION":
        return 0
    if (
        normalized_type in {
            "SEC_GEN_ASSIST",
            "ASSISTANT_GENERAL_SECRETARY",
            "DEPUTY_GENERAL_SECRETARY",
            "ASSISTANT",
            "DEPUTY",
        }
        or any(marker in normalized_label for marker in _FOLLOWUP_ASSISTANT_MARKERS)
    ):
        return 10
    if any(marker in normalized_label for marker in _FOLLOWUP_GENERAL_ADMIN_MARKERS):
        return 20
    if normalized_type in {"DIRECTORATE", "UNIT", "GENERAL_ADMINISTRATION"}:
        return 25
    if normalized_type == "DEPARTMENT":
        return 30
    if normalized_type == "SECTION":
        return 40
    if normalized_type == "DIVISION":
        return 50
    if normalized_type == "TEAM":
        return 60
    return 70


def _followup_org_parent(unit_type: str, unit):
    """Return the fixed-hierarchy parent for an organizational unit."""
    if not unit:
        return None, None
    unit_type = (unit_type or "").strip().upper()
    if unit_type == "TEAM":
        if getattr(unit, "division_id", None) and getattr(unit, "division", None):
            return "DIVISION", unit.division
        if getattr(unit, "section_id", None) and getattr(unit, "section", None):
            return "SECTION", unit.section
    elif unit_type == "DIVISION":
        if getattr(unit, "section_id", None) and getattr(unit, "section", None):
            return "SECTION", unit.section
        if getattr(unit, "department_id", None) and getattr(unit, "department", None):
            return "DEPARTMENT", unit.department
    elif unit_type == "SECTION":
        if getattr(unit, "department_id", None) and getattr(unit, "department", None):
            return "DEPARTMENT", unit.department
        if getattr(unit, "unit_id", None) and getattr(unit, "unit", None):
            return "UNIT", unit.unit
        if getattr(unit, "directorate_id", None) and getattr(unit, "directorate", None):
            return "DIRECTORATE", unit.directorate
    elif unit_type == "DEPARTMENT":
        if getattr(unit, "unit_id", None) and getattr(unit, "unit", None):
            return "UNIT", unit.unit
        if getattr(unit, "directorate_id", None) and getattr(unit, "directorate", None):
            return "DIRECTORATE", unit.directorate
    elif unit_type == "UNIT":
        if getattr(unit, "organization_id", None) and getattr(unit, "organization", None):
            return "ORGANIZATION", unit.organization
    elif unit_type == "DIRECTORATE":
        if getattr(unit, "organization_id", None) and getattr(unit, "organization", None):
            return "ORGANIZATION", unit.organization
    return None, None


def _followup_fixed_org_path(employee) -> list[tuple[str, str]]:
    """Resolve the legacy HR hierarchy used by the employee file."""
    employee_file = getattr(employee, "employee_file", None)
    candidates: dict[str, object] = {}
    if employee_file:
        for unit_type, attribute in (
            ("ORGANIZATION", "organization"),
            ("DIRECTORATE", "directorate"),
            ("DEPARTMENT", "department"),
            ("SECTION", "section"),
            ("DIVISION", "division"),
        ):
            unit = getattr(employee_file, attribute, None)
            if unit:
                candidates[unit_type] = unit

    # Older user rows keep only ids on users. Fill any missing placement from
    # those columns so historical employees still sort correctly.
    for unit_type, attribute in (
        ("UNIT", "unit_id"),
        ("DIRECTORATE", "directorate_id"),
        ("DEPARTMENT", "department_id"),
        ("SECTION", "section_id"),
        ("DIVISION", "division_id"),
    ):
        if unit_type in candidates:
            continue
        unit_id = getattr(employee, attribute, None)
        model = _FOLLOWUP_ORG_MODELS[unit_type]
        if unit_id:
            try:
                unit = db.session.get(model, int(unit_id))
            except (TypeError, ValueError):
                unit = None
            if unit:
                candidates[unit_type] = unit

    # The unified org-assignment table is another legacy-compatible source.
    if not candidates:
        try:
            assignment = (
                OrgUnitAssignment.query
                .filter_by(user_id=int(employee.id), is_primary=True)
                .order_by(OrgUnitAssignment.id.asc())
                .first()
                or OrgUnitAssignment.query
                .filter_by(user_id=int(employee.id))
                .order_by(OrgUnitAssignment.id.desc())
                .first()
            )
        except Exception:
            assignment = None
        if assignment:
            unit_type = (assignment.unit_type or "").strip().upper()
            model = _FOLLOWUP_ORG_MODELS.get(unit_type)
            if model:
                try:
                    unit = db.session.get(model, int(assignment.unit_id))
                except (TypeError, ValueError):
                    unit = None
                if unit:
                    candidates[unit_type] = unit

    if not candidates:
        return []

    deepest_type, deepest_unit = max(
        candidates.items(),
        key=lambda item: _FOLLOWUP_ORG_LEVELS.get(item[0], 0),
    )
    chain: list[tuple[str, str]] = []
    seen: set[tuple[str, int | str]] = set()
    current_type, current_unit = deepest_type, deepest_unit
    while current_type and current_unit:
        unit_id = getattr(current_unit, "id", None)
        key = (current_type, int(unit_id) if unit_id is not None else _followup_org_unit_label(current_unit))
        if key in seen:
            break
        seen.add(key)
        label = _followup_org_unit_label(current_unit)
        if label:
            chain.append((current_type, label))
        parent_type, parent_unit = _followup_org_parent(current_type, current_unit)
        if not parent_unit and parent_type in candidates:
            parent_unit = candidates[parent_type]
        current_type, current_unit = parent_type, parent_unit

    # If the database contains a partially populated fixed hierarchy, retain
    # the explicit labels that were not reachable through a relationship.
    existing_types = {unit_type for unit_type, _label in chain}
    for unit_type, unit in candidates.items():
        if unit_type not in existing_types:
            label = _followup_org_unit_label(unit)
            if label:
                chain.append((unit_type, label))
    chain.reverse()
    return chain


def _followup_dynamic_org_path(employee) -> list[tuple[str, str, int, int | None]]:
    """Resolve the newer, custom-depth organizational hierarchy."""
    node = None
    try:
        assignment = (
            OrgNodeAssignment.query
            .filter_by(user_id=int(employee.id))
            .order_by(OrgNodeAssignment.is_primary.desc(), OrgNodeAssignment.id.asc())
            .first()
        )
        node = getattr(assignment, "node", None) if assignment else None
    except Exception:
        node = None
    if not node and getattr(employee, "org_node_id", None):
        try:
            node = db.session.get(OrgNode, int(employee.org_node_id))
        except (TypeError, ValueError):
            node = None

    chain: list[tuple[str, str, int, int | None]] = []
    seen: set[int] = set()
    while node and getattr(node, "id", None) not in seen:
        node_id = int(node.id)
        seen.add(node_id)
        node_type_row = getattr(node, "type", None)
        node_type = getattr(node_type_row, "code", None) or "ORG"
        label = _followup_org_unit_label(node)
        if label:
            try:
                sort_order = int(getattr(node, "sort_order", 0) or 0)
            except (TypeError, ValueError):
                sort_order = 0
            try:
                type_sort_order = int(getattr(node_type_row, "sort_order"))
            except (TypeError, ValueError):
                type_sort_order = None
            # Keep both the configured level order and the configured sibling
            # order.  Falling back to the label here was the reason the
            # consolidated report became alphabetical for custom hierarchy
            # levels such as Chairperson/Secretary-General/Directorate.
            chain.append(
                (
                    str(node_type).upper(),
                    label,
                    sort_order,
                    type_sort_order,
                )
            )
        parent = getattr(node, "parent", None)
        if not parent and getattr(node, "parent_id", None):
            try:
                parent = db.session.get(OrgNode, int(node.parent_id))
            except (TypeError, ValueError):
                parent = None
        node = parent
    chain.reverse()
    return chain


def _followup_org_context(report: EmployeeFollowupReport) -> dict[str, object]:
    employee = getattr(report, "employee", None)
    dynamic_path = _followup_dynamic_org_path(employee) if employee else []
    path = dynamic_path or (_followup_fixed_org_path(employee) if employee else [])
    labels = [entry[1] for entry in path if len(entry) > 1 and entry[1]]
    label = " / ".join(labels) or "غير محدد تنظيمياً"
    sort_parts = []
    for entry in path:
        unit_type = entry[0] if entry else ""
        value = entry[1] if len(entry) > 1 else ""
        type_sort_order = entry[3] if len(entry) > 3 else None
        if type_sort_order is None:
            type_sort_order = _followup_org_level_sort(unit_type, value)
        try:
            type_sort_order = int(type_sort_order)
        except (TypeError, ValueError):
            type_sort_order = _followup_org_level_sort(unit_type, value)
        try:
            node_sort_order = int(entry[2]) if len(entry) > 2 else 0
        except (TypeError, ValueError):
            node_sort_order = 0
        sort_parts.append(
            (
                type_sort_order,
                node_sort_order,
                str(unit_type or "").casefold(),
                str(value or "").casefold(),
            )
        )
    return {
        "path": labels,
        "label": label,
        "sort_key": tuple(sort_parts) or ((999, 999999, "", "غير محدد تنظيمياً"),),
    }


def _followup_org_contexts(reports) -> dict[int, dict[str, object]]:
    contexts = {}
    employee_contexts = {}
    for report in reports:
        report_id = getattr(report, "id", None)
        if report_id is None:
            continue
        employee_id = getattr(report, "employee_user_id", None)
        try:
            employee_key = int(employee_id) if employee_id is not None else None
        except (TypeError, ValueError):
            employee_key = None
        if employee_key is not None and employee_key in employee_contexts:
            context = employee_contexts[employee_key]
        else:
            context = _followup_org_context(report)
            if employee_key is not None:
                employee_contexts[employee_key] = context
        contexts[int(report_id)] = context
    return contexts


def _followup_filter_state() -> dict[str, object]:
    """Parse the small, shared filter set used by the consolidated report."""
    employee_id = request.args.get("employee_id", type=int)
    if employee_id is not None and employee_id <= 0:
        employee_id = None

    status = (request.args.get("status") or "").strip().upper()
    if status not in REPORT_STATUS_LABELS:
        status = ""

    period_value = (request.args.get("period") or "").strip()
    period_start = period_end = None
    if period_value:
        parts = period_value.split("|", 1)
        if len(parts) == 2:
            period_start = _parse_date(parts[0])
            period_end = _parse_date(parts[1])
        if not period_start or not period_end or period_end < period_start:
            period_value = ""
            period_start = period_end = None
        else:
            period_value = f"{period_start.isoformat()}|{period_end.isoformat()}"

    organization_path = " ".join(
        (request.args.get("organization") or "").split()
    ).strip()
    raw_latest = request.args.get("latest")
    # The useful default for a consolidated snapshot is one report per
    # employee. ``latest=0`` is the explicit escape hatch for the full history.
    latest_only = raw_latest != "0" if raw_latest is not None else True
    return {
        "employee_id": employee_id,
        "period": period_value,
        "period_start": period_start,
        "period_end": period_end,
        "status": status,
        "organization": organization_path,
        "latest_only": latest_only,
    }


def _followup_filter_query_args(filters: dict[str, object]) -> dict[str, str | int]:
    args: dict[str, str | int] = {}
    if filters.get("employee_id"):
        args["employee_id"] = int(filters["employee_id"])
    if filters.get("period"):
        args["period"] = str(filters["period"])
    if filters.get("status"):
        args["status"] = str(filters["status"])
    if filters.get("organization"):
        args["organization"] = str(filters["organization"])
    args["latest"] = "1" if filters.get("latest_only") else "0"
    return args


def _followup_apply_sql_filters(query, filters: dict[str, object] | None):
    filters = filters or {}
    if filters.get("employee_id"):
        query = query.filter(
            EmployeeFollowupReport.employee_user_id == int(filters["employee_id"])
        )
    if filters.get("period_start") and filters.get("period_end"):
        query = query.filter(
            EmployeeFollowupReport.period_start == filters["period_start"],
            EmployeeFollowupReport.period_end == filters["period_end"],
        )
    if filters.get("status"):
        query = query.filter(EmployeeFollowupReport.status == filters["status"])
    return query


def _consolidated_followup_query(
    *,
    reviewed_only: bool = False,
    load_details: bool = True,
    filters: dict[str, object] | None = None,
):
    """Build the permission-scoped query used by the page and both exports."""
    is_super_admin = _is_super_admin_account()
    is_secretary_general = _is_secretary_general_account()
    if not (is_super_admin or is_secretary_general or _can_review()):
        abort(403)

    if load_details:
        query = EmployeeFollowupReport.query
    else:
        query = EmployeeFollowupReport.query.options(
            load_only(
                EmployeeFollowupReport.id,
                EmployeeFollowupReport.employee_user_id,
                EmployeeFollowupReport.manager_user_id,
                EmployeeFollowupReport.manager_user_ids,
                EmployeeFollowupReport.period_start,
                EmployeeFollowupReport.period_end,
                EmployeeFollowupReport.status,
                EmployeeFollowupReport.submitted_at,
                EmployeeFollowupReport.reviewed_at,
                EmployeeFollowupReport.updated_at,
            ),
            noload(EmployeeFollowupReport.items),
            noload(EmployeeFollowupReport.attachments),
            noload(EmployeeFollowupReport.copy_recipients),
        )

    if reviewed_only or not is_super_admin:
        query = query.filter(EmployeeFollowupReport.status == "REVIEWED")
    else:
        query = query.filter(EmployeeFollowupReport.status != "DRAFT")
    if not is_super_admin and not is_secretary_general:
        user_id = int(current_user.id)
        query = query.filter(
            or_(
                EmployeeFollowupReport.manager_user_id == user_id,
                _manager_snapshot_contains(
                    EmployeeFollowupReport.manager_user_ids,
                    user_id,
                ),
            )
        )
    query = _followup_apply_sql_filters(query, filters)
    return query


def _followup_report_sort_key(report, contexts):
    context = contexts.get(int(report.id), {})
    return (
        tuple(context.get("sort_key") or ((999, 999999, "", "غير محدد تنظيمياً"),)),
        _display_user(getattr(report, "employee", None)).casefold(),
        getattr(report, "period_start", None) or date.min,
        getattr(report, "period_end", None) or date.min,
        int(report.id),
    )


def _followup_latest_report_key(report):
    return (
        getattr(report, "period_end", None) or date.min,
        getattr(report, "period_start", None) or date.min,
        getattr(report, "updated_at", None) or datetime.min,
        int(getattr(report, "id", 0) or 0),
    )


def _followup_filter_reports(reports, contexts, filters: dict[str, object] | None):
    filters = filters or {}
    reports = list(reports or [])
    organization_path = str(filters.get("organization") or "").strip()
    if organization_path:
        reports = [
            report
            for report in reports
            if str(
                contexts.get(int(report.id), {}).get("label") or ""
            ).strip() == organization_path
        ]

    if filters.get("latest_only"):
        latest_by_employee = {}
        for report in reports:
            employee_id = int(getattr(report, "employee_user_id", 0) or 0)
            current = latest_by_employee.get(employee_id)
            if current is None or _followup_latest_report_key(report) > _followup_latest_report_key(current):
                latest_by_employee[employee_id] = report
        reports = list(latest_by_employee.values())

    return sorted(reports, key=lambda report: _followup_report_sort_key(report, contexts))


def _paginate_followup_reports(reports, page_arg: str):
    per_page = _followup_page_size()
    reports = list(reports or [])
    total = len(reports)
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(request.args.get(page_arg, type=int, default=1), 1)
    page = min(page, pages)
    start = (page - 1) * per_page
    return reports[start:start + per_page], page, pages, total


def _followup_filter_catalog(reports, contexts) -> dict[str, list[dict[str, object]]]:
    """Build compact dropdown options from the actor's visible reports."""
    ordered_reports = sorted(
        reports or [],
        key=lambda report: _followup_report_sort_key(report, contexts),
    )
    employees = []
    seen_employee_ids = set()
    periods = {}
    organizations = {}
    status_values = set()
    for report in ordered_reports:
        employee_id = getattr(report, "employee_user_id", None)
        if employee_id and int(employee_id) not in seen_employee_ids:
            seen_employee_ids.add(int(employee_id))
            employees.append({
                "value": int(employee_id),
                "label": _display_user(getattr(report, "employee", None)),
            })
        period_start = getattr(report, "period_start", None)
        period_end = getattr(report, "period_end", None)
        if period_start and period_end:
            value = f"{period_start.isoformat()}|{period_end.isoformat()}"
            periods[value] = {
                "value": value,
                "label": f"{period_start.isoformat()} إلى {period_end.isoformat()}",
                "sort_key": (period_end, period_start),
            }
        status = getattr(report, "status", None)
        if status:
            status_values.add(status)
        context = contexts.get(int(report.id), {})
        organization = str(context.get("label") or "").strip()
        if organization:
            organizations.setdefault(
                organization,
                {"value": organization, "label": organization, "sort_key": context.get("sort_key")},
            )

    period_options = sorted(
        periods.values(),
        key=lambda item: item["sort_key"],
        reverse=True,
    )
    for item in period_options:
        item.pop("sort_key", None)
    organization_options = sorted(
        organizations.values(),
        key=lambda item: (tuple(item.get("sort_key") or ()), item["label"]),
    )
    for item in organization_options:
        item.pop("sort_key", None)
    status_options = [
        {"value": value, "label": REPORT_STATUS_LABELS[value]}
        for value in ("SUBMITTED", "NEEDS_REVISION", "REVIEWED", "DRAFT")
        if value in status_values
    ]
    return {
        "employees": employees,
        "periods": period_options,
        "statuses": status_options,
        "organizations": organization_options,
    }


def _consolidated_followup_reports(
    filters: dict[str, object] | None = None,
    *,
    reviewed_only: bool = False,
    load_details: bool = True,
) -> tuple[list[EmployeeFollowupReport], dict[int, dict[str, object]]]:
    """Return the consolidated reports visible to the current actor.

    The Secretary General and managers receive approved reports only. The
    super admin follows the admin queue, but employee drafts remain private
    until they are sent onward.
    """
    query = _consolidated_followup_query(
        reviewed_only=reviewed_only,
        load_details=load_details,
        filters=filters,
    )
    reports = query.all()
    contexts = _followup_org_contexts(reports)
    reports = _followup_filter_reports(reports, contexts, filters)
    return reports, contexts


def _consolidated_followups_filename(extension: str) -> str:
    return f"تقرير_انجاز_موحد_للموظفين.{extension}"


def send_followup_reminders(
    today: date | None = None,
    *,
    now: datetime | None = None,
) -> int:
    """Send one pre-deadline employee reminder and one manager review reminder."""
    now = now or datetime.utcnow()
    current_day = today or to_local_time(now).date()
    current_day_start = local_day_start_utc(current_day)
    next_day_start = local_day_start_utc(current_day + timedelta(days=1))
    not_reminded_today_employee = or_(
        EmployeeFollowupReport.last_employee_reminder_at.is_(None),
        EmployeeFollowupReport.last_employee_reminder_at < current_day_start,
        EmployeeFollowupReport.last_employee_reminder_at >= next_day_start,
    )
    not_reminded_today_manager = or_(
        EmployeeFollowupReport.last_manager_reminder_at.is_(None),
        EmployeeFollowupReport.last_manager_reminder_at < current_day_start,
        EmployeeFollowupReport.last_manager_reminder_at >= next_day_start,
    )
    sent = 0
    changed = False
    reminder_load_options = (
        load_only(
            EmployeeFollowupReport.id,
            EmployeeFollowupReport.employee_user_id,
            EmployeeFollowupReport.manager_user_id,
            EmployeeFollowupReport.manager_user_ids,
            EmployeeFollowupReport.period_start,
            EmployeeFollowupReport.period_end,
            EmployeeFollowupReport.last_employee_reminder_at,
            EmployeeFollowupReport.last_manager_reminder_at,
        ),
        noload("*"),
    )
    draft_reports = (
        EmployeeFollowupReport.query
        .options(*reminder_load_options)
        .filter(
            EmployeeFollowupReport.status.in_(("DRAFT", "NEEDS_REVISION")),
            EmployeeFollowupReport.period_end >= current_day,
            EmployeeFollowupReport.period_end <= current_day + timedelta(days=3),
            not_reminded_today_employee,
        )
        .all()
    )
    pending_reports = (
        EmployeeFollowupReport.query
        .options(*reminder_load_options)
        .filter(
            EmployeeFollowupReport.status == "SUBMITTED",
            EmployeeFollowupReport.submitted_at.isnot(None),
            EmployeeFollowupReport.submitted_at <= now - timedelta(days=3),
            not_reminded_today_manager,
        )
        .all()
    )
    employee_labels = _followup_employee_labels(draft_reports + pending_reports)

    for report in draft_reports:
        last_reminder = to_local_time(report.last_employee_reminder_at)
        if last_reminder and last_reminder.date() == current_day:
            continue
        created = _notify(
            [report.employee_user_id],
            (
                f"تذكير: تقرير إنجازك {_followup_period_label(report)} "
                f"(رقم التقرير #{report.id}) يقترب موعده؛ يرجى مراجعته وإرساله للمدير."
            ),
            "REMINDER",
            report,
            event_key=f"followup-reminder:employee:{report.id}:{current_day.isoformat()}",
            created_at=now,
        )
        report.last_employee_reminder_at = now
        changed = True
        sent += int(bool(created))

    for report in pending_reports:
        manager_ids = _followup_manager_ids(report)
        if not manager_ids:
            continue
        last_reminder = to_local_time(report.last_manager_reminder_at)
        if last_reminder and last_reminder.date() == current_day:
            continue
        employee_label = employee_labels.get(
            report.employee_user_id,
            f"الموظف #{report.employee_user_id}",
        )
        created = _notify(
            manager_ids,
            (
                f"تذكير: تقرير إنجاز الموظف «{employee_label}» "
                f"{_followup_period_label(report)} (رقم التقرير #{report.id}) بانتظار مراجعتك."
            ),
            "REMINDER",
            report,
            event_key=f"followup-reminder:manager:{report.id}:{current_day.isoformat()}",
            created_at=now,
        )
        report.last_manager_reminder_at = now
        changed = True
        sent += int(bool(created))

    if changed:
        try:
            db.session.commit()
        except IntegrityError as exc:
            # A second worker may have emitted the same deterministic daily
            # event at the same instant. The database uniqueness guard keeps
            # that race from producing duplicate notifications.
            db.session.rollback()
            error_text = str(getattr(exc, "orig", exc)).lower()
            if not (
                "uq_notification_followup_reminder_event" in error_text
                or (
                    "notification.user_id" in error_text
                    and "notification.event_key" in error_text
                    and "notification.is_mirror" in error_text
                )
            ):
                raise
            return 0
    return sent


@portal_bp.route("/followups")
@login_required
def followups_dashboard():
    _require_followups_access()
    is_super_admin = _is_super_admin_account()
    is_secretary_general = _is_secretary_general_account()
    can_view_secretary_reports = is_super_admin or is_secretary_general

    # Secretary-General visibility is read-only. Keep the existing manager
    # queue separate so the two roles do not accidentally expose each other's
    # actions in the dashboard.
    manager_can_review = _can_review() and not is_super_admin and not is_secretary_general
    can_export_consolidated = manager_can_review or can_view_secretary_reports
    current_user_id = int(current_user.id)
    own_reports = (
        EmployeeFollowupReport.query
        .options(
            load_only(
                EmployeeFollowupReport.id,
                EmployeeFollowupReport.employee_user_id,
                EmployeeFollowupReport.manager_user_id,
                EmployeeFollowupReport.period_start,
                EmployeeFollowupReport.period_end,
                EmployeeFollowupReport.status,
                EmployeeFollowupReport.reviewed_at,
                EmployeeFollowupReport.updated_at,
            ),
            noload(EmployeeFollowupReport.items),
            noload(EmployeeFollowupReport.attachments),
            noload(EmployeeFollowupReport.copy_recipients),
        )
        .filter(EmployeeFollowupReport.employee_user_id == current_user.id)
        .order_by(EmployeeFollowupReport.period_end.desc(), EmployeeFollowupReport.id.desc())
        .all()
    )
    review_reports = []
    if manager_can_review:
        review_candidates = (
            EmployeeFollowupReport.query
            .options(
                load_only(
                    EmployeeFollowupReport.id,
                    EmployeeFollowupReport.employee_user_id,
                    EmployeeFollowupReport.manager_user_id,
                    EmployeeFollowupReport.manager_user_ids,
                    EmployeeFollowupReport.period_start,
                    EmployeeFollowupReport.period_end,
                    EmployeeFollowupReport.status,
                    EmployeeFollowupReport.submitted_at,
                    EmployeeFollowupReport.reviewed_at,
                ),
                noload(EmployeeFollowupReport.items),
                noload(EmployeeFollowupReport.attachments),
                noload(EmployeeFollowupReport.copy_recipients),
            )
            .filter(
                or_(
                    EmployeeFollowupReport.manager_user_id == current_user_id,
                    _manager_snapshot_contains(
                        EmployeeFollowupReport.manager_user_ids,
                        current_user_id,
                    ),
                )
            )
            .filter(EmployeeFollowupReport.status != "DRAFT")
            .order_by(
                EmployeeFollowupReport.submitted_at.desc(),
                EmployeeFollowupReport.id.desc(),
            )
            .all()
        )
        review_reports = [
            report for report in review_candidates
            if current_user_id in _followup_manager_ids(report)
        ]

    current_start, current_end = _month_bounds()
    secretary_reports = []
    secretary_page = secretary_pages = secretary_total = 0
    admin_reports = []
    admin_page = admin_pages = admin_total = 0
    followup_filters = _followup_filter_state()
    followup_filter_query = _followup_filter_query_args(followup_filters)
    followup_filter_options = {
        "employees": [],
        "periods": [],
        "statuses": [],
        "organizations": [],
    }
    filtered_consolidated_total = 0

    if can_export_consolidated:
        # Keep the filter catalog independent from the current selection so a
        # user can switch from one employee/period to another without losing
        # the other choices. Dashboard rows are lightweight; report details
        # are loaded only when a row is opened or exported.
        catalog_reports, catalog_contexts = _consolidated_followup_reports(
            reviewed_only=not is_super_admin,
            load_details=False,
        )
        followup_filter_options = _followup_filter_catalog(
            catalog_reports,
            catalog_contexts,
        )
        selected_reports, selected_contexts = _consolidated_followup_reports(
            filters=followup_filters,
            reviewed_only=not is_super_admin,
            load_details=False,
        )
        filtered_consolidated_total = len(selected_reports)

        if is_super_admin:
            (
                admin_reports,
                admin_page,
                admin_pages,
                admin_total,
            ) = _paginate_followup_reports(selected_reports, "admin_page")
            secretary_selected_reports, _secretary_contexts = _consolidated_followup_reports(
                filters=followup_filters,
                reviewed_only=True,
                load_details=False,
            )
            (
                secretary_reports,
                secretary_page,
                secretary_pages,
                secretary_total,
            ) = _paginate_followup_reports(
                secretary_selected_reports,
                "secretary_page",
            )
        elif can_view_secretary_reports:
            (
                secretary_reports,
                secretary_page,
                secretary_pages,
                secretary_total,
            ) = _paginate_followup_reports(selected_reports, "secretary_page")

    if can_view_secretary_reports:
        completed_count, total_items = _approved_followup_item_counts()
        incomplete_count = max(total_items - completed_count, 0)
        overdue_count = incomplete_count
        metric_scope_label = "الموظفين"
    else:
        metric_reports = review_reports if manager_can_review else own_reports
        completed_count, total_items = _followup_item_counts_for_reports(
            report.id for report in metric_reports
        )
        incomplete_count = max(total_items - completed_count, 0)
        if manager_can_review:
            overdue_count = incomplete_count
            metric_scope_label = "فريقك"
        else:
            overdue_count = PortalMeetingTask.query.filter(
                or_(
                    PortalMeetingTask.assignee_user_id == current_user.id,
                    PortalMeetingTask.assignee_links.any(
                        PortalMeetingTaskAssignee.user_id == current_user.id,
                    ),
                ),
                PortalMeetingTask.status.in_(("OPEN", "IN_PROGRESS")),
                PortalMeetingTask.due_date.isnot(None),
                PortalMeetingTask.due_date < date.today(),
            ).count()
            metric_scope_label = "مهامك"

    completion_rate = round((completed_count / total_items) * 100) if total_items else 0

    missing_reports = 0
    if manager_can_review:
        direct_employee_ids = {
            int(user_id) for (user_id,) in (
                EmployeeFile.query
                .filter(EmployeeFile.direct_manager_user_id == current_user.id)
                .with_entities(EmployeeFile.user_id)
                .all()
            ) if user_id
        }
        direct_employee_ids.update(
            int(user_id) for (user_id,) in (
                EmployeeResponsibleAssignment.query
                .filter_by(responsible_user_id=current_user.id, is_active=True)
                .with_entities(EmployeeResponsibleAssignment.employee_user_id)
                .all()
            ) if user_id
        )
        submitted_candidates = (
            EmployeeFollowupReport.query
            .filter(
                or_(
                    EmployeeFollowupReport.manager_user_id == current_user_id,
                    _manager_snapshot_contains(
                        EmployeeFollowupReport.manager_user_ids,
                        current_user_id,
                    ),
                )
            )
            .filter(EmployeeFollowupReport.period_start <= current_end)
            .filter(EmployeeFollowupReport.period_end >= current_start)
            .filter(EmployeeFollowupReport.status.in_((
                "SUBMITTED", "NEEDS_REVISION", "REVIEWED"
            )))
            .with_entities(
                EmployeeFollowupReport.employee_user_id,
                EmployeeFollowupReport.manager_user_id,
                EmployeeFollowupReport.manager_user_ids,
            )
            .all()
        )
        submitted_ids = {
            int(report.employee_user_id)
            for report in submitted_candidates
            if report.employee_user_id
            and current_user_id in _followup_manager_ids(report)
        }
        missing_reports = len(direct_employee_ids - submitted_ids)

    return render_template(
        "portal/followups/dashboard.html",
        own_reports=own_reports,
        review_reports=review_reports,
        report_status_labels=REPORT_STATUS_LABELS,
        completed_count=completed_count,
        incomplete_count=incomplete_count,
        completion_rate=completion_rate,
        overdue_count=overdue_count,
        missing_reports=missing_reports,
        metric_scope_label=metric_scope_label,
        can_create=_can_create(),
        can_review=manager_can_review,
        can_manage_followup_letterhead=_can_manage_followup_letterhead(),
        followup_letterhead=_followup_global_letterhead_info(),
        can_export_consolidated=can_export_consolidated,
        can_admin_review=is_super_admin,
        admin_reports=admin_reports,
        admin_page=admin_page,
        admin_pages=admin_pages,
        admin_total=admin_total,
        can_secretary_view=can_view_secretary_reports,
        secretary_reports=secretary_reports,
        secretary_page=secretary_page,
        secretary_pages=secretary_pages,
        secretary_total=secretary_total,
        followup_filters=followup_filters,
        followup_filter_query=followup_filter_query,
        followup_filter_options=followup_filter_options,
        filtered_consolidated_total=filtered_consolidated_total,
        can_delete_followup_reports=_can_delete_followup_reports(
            "secretary_general"
            if is_secretary_general and not is_super_admin
            else None
        ),
    )


@portal_bp.route("/followups/settings/letterhead", methods=["GET", "POST"])
@login_required
def followups_letterhead_settings():
    if not _can_manage_followup_letterhead():
        abort(403)
    if request.method == "POST":
        upload = request.files.get("letterhead_docx")
        if not upload or not getattr(upload, "filename", ""):
            flash("يرجى اختيار ملف Word للترويسة الموحدة.", "warning")
        else:
            try:
                _save_global_followup_letterhead(upload)
                db.session.add(AuditLog(
                    action="FOLLOWUPS_GLOBAL_LETTERHEAD_UPDATE",
                    user_id=current_user.id,
                    note=f"تحديث الترويسة الموحدة لتقارير الإنجاز: {Path(upload.filename).name}",
                    target_type="SYSTEM_SETTING",
                    created_at=datetime.utcnow(),
                ))
                db.session.commit()
                flash("تم حفظ الترويسة الموحدة، وستظهر تلقائياً في تقارير جميع الموظفين.", "success")
            except ValueError:
                db.session.rollback()
                flash("يرجى رفع ملف Word صالح بصيغة DOCX.", "warning")
            except Exception:
                db.session.rollback()
                current_app.logger.exception("Failed to save the global followup letterhead")
                flash("تعذر حفظ الترويسة الموحدة.", "danger")
        return redirect(url_for("portal.followups_letterhead_settings"))

    return render_template(
        "portal/followups/letterhead_settings.html",
        letterhead=_followup_global_letterhead_info(),
    )


@portal_bp.route("/followups/settings/letterhead/view")
@login_required
def followups_global_letterhead_view():
    if not _can_manage_followup_letterhead():
        _require_followups_access()
    path = _followup_global_letterhead_path()
    if not path:
        abort(404)
    return send_file(
        path,
        mimetype=DOCX_MIME,
        as_attachment=False,
        download_name=_followup_global_letterhead_name(),
        max_age=0,
    )


@portal_bp.route("/followups/new", methods=["GET", "POST"])
@login_required
def followups_new():
    _require_followups_access()
    if not _can_create():
        abort(403)
    default_start, default_end = _month_bounds()
    form = {
        "period_start": request.form.get("period_start") or default_start.isoformat(),
        "period_end": request.form.get("period_end") or default_end.isoformat(),
    }
    manager_options = resolve_responsible_managers(current_user.id)
    has_explicit_responsibles = EmployeeResponsibleAssignment.query.filter_by(
        employee_user_id=int(current_user.id),
        is_active=True,
    ).first() is not None
    manager_ids = [
        int(manager.id)
        for manager in manager_options
        if manager and int(manager.id) != int(current_user.id)
    ]
    form["manager_user_id"] = (
        request.form.get("manager_user_id")
        or (str(manager_ids[0]) if manager_ids else "")
    )
    manager = _selected_direct_manager(form["manager_user_id"], manager_options)
    period_start = _parse_date(form["period_start"])
    period_end = _parse_date(form["period_end"])
    existing_period_report = None
    if period_start and period_end and period_end >= period_start:
        existing_period_report = _followup_period_report(
            current_user.id,
            period_start,
            period_end,
        )
    if request.method == "POST":
        if not period_start or not period_end or period_end < period_start:
            flash("يرجى تحديد فترة تقرير صحيحة.", "warning")
        elif manager_options and not manager:
            flash("يرجى اختيار المدير المباشر لتوجيه التقرير عند إرساله للاعتماد.", "warning")
        elif existing_period_report:
            flash(
                "\u064a\u0648\u062c\u062f \u062a\u0642\u0631\u064a\u0631 \u0625\u0646\u062c\u0627\u0632 \u0645\u062d\u0641\u0648\u0638 \u0644\u0647\u0630\u0647 \u0627\u0644\u0641\u062a\u0631\u0629. \u0627\u062d\u0630\u0641 \u0627\u0644\u062a\u0642\u0631\u064a\u0631 \u0627\u0644\u0642\u062f\u064a\u0645 \u0623\u0648\u0644\u0627\u064b \u0644\u0625\u0646\u0634\u0627\u0621 \u062a\u0642\u0631\u064a\u0631 \u062c\u062f\u064a\u062f.",
                "warning",
            )
        else:
            report_manager_ids = (
                manager_ids
                if has_explicit_responsibles
                else ([int(manager.id)] if manager else [])
            )
            report = EmployeeFollowupReport(
                employee_user_id=current_user.id,
                manager_user_id=(manager.id if manager else (manager_ids[0] if manager_ids else None)),
                manager_user_ids=(
                    json.dumps(report_manager_ids, separators=(",", ":"))
                    if report_manager_ids else None
                ),
                period_start=period_start,
                period_end=period_end,
                status="DRAFT",
            )
            try:
                db.session.add(report)
                db.session.flush()
                extracted_count = (
                    _extract_completed_meetings(report)
                    + _extract_completed_meeting_tasks(report)
                    + _extract_workflow_accomplishments(report)
                )
                db.session.commit()
            except IntegrityError:
                # The unique database constraint closes the race where two
                # browser requests pass the application-level check together.
                db.session.rollback()
                existing_period_report = _followup_period_report(
                    current_user.id,
                    period_start,
                    period_end,
                )
                if not existing_period_report:
                    current_app.logger.exception(
                        "Failed to create followup report for %s",
                        current_user.id,
                    )
                    flash(
                        "\u062a\u0639\u0630\u0631 \u0625\u0646\u0634\u0627\u0621 \u062a\u0642\u0631\u064a\u0631 \u0627\u0644\u0625\u0646\u062c\u0627\u0632. \u062d\u0627\u0648\u0644 \u0645\u0631\u0629 \u0623\u062e\u0631\u0649.",
                        "danger",
                    )
                else:
                    flash(
                        "\u064a\u0648\u062c\u062f \u062a\u0642\u0631\u064a\u0631 \u0625\u0646\u062c\u0627\u0632 \u0645\u062d\u0641\u0648\u0638 \u0644\u0647\u0630\u0647 \u0627\u0644\u0641\u062a\u0631\u0629. \u0627\u062d\u0630\u0641 \u0627\u0644\u062a\u0642\u0631\u064a\u0631 \u0627\u0644\u0642\u062f\u064a\u0645 \u0623\u0648\u0644\u0627\u064b \u0644\u0625\u0646\u0634\u0627\u0621 \u062a\u0642\u0631\u064a\u0631 \u062c\u062f\u064a\u062f.",
                        "warning",
                    )
            else:
                flash(f"تم إنشاء التقرير وإضافة {extracted_count} بند تلقائي من أعمال النظام.", "success")
                return redirect(url_for("portal.followups_view", report_id=report.id))

    return render_template(
        "portal/followups/new.html",
        form=form,
        manager=manager,
        manager_options=manager_options,
        existing_period_report=existing_period_report,
    )


@portal_bp.route("/followups/<int:report_id>")
@login_required
def followups_view(report_id: int):
    _require_followups_access()
    report, access_level = _get_report_or_abort(report_id)
    # Meeting work can become reportable after the report was created. Only
    # refresh while the employee is editing; manager/secretary read views
    # should remain read-only and must not run two extraction scans.
    try:
        removed_admin_items = _remove_excluded_workflow_items(report)
        synchronized_items = 0
        if access_level == "employee" and report.status in {"DRAFT", "NEEDS_REVISION"}:
            synchronized_items = (
                _extract_completed_meetings(report)
                + _extract_completed_meeting_tasks(report)
            )
        if synchronized_items or removed_admin_items:
            db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Failed to synchronise followup source items for %s",
            report_id,
        )
    # Keep the super-admin decision form visible even if the super admin is
    # also the employee who owns this particular report.
    can_edit = _employee_can_edit(report) and access_level != "super_admin"
    can_review = _can_review() and (
        access_level == "super_admin"
        or (access_level == "manager" and report.status == "SUBMITTED")
    )
    item_open_urls = {
        int(item.id): _followup_item_open_url(item)
        for item in (report.items or [])
        if getattr(item, "id", None) is not None
    }
    item_report_contents = {
        int(item.id): build_followup_item_content(item, include_suggestions=can_edit)
        for item in (report.items or [])
        if getattr(item, "id", None) is not None
    }
    return render_template(
        "portal/followups/view.html",
        report=report,
        access_level=access_level,
        can_edit=can_edit,
        can_review=can_review,
        has_ai_suggestions=any(
            (
                (getattr(item, "ai_suggestion", None) or "").strip()
                or (getattr(item, "ai_title", None) or "").strip()
                or getattr(item, "ai_detail", None) is not None
            )
            for item in (report.items or [])
        ),
        can_delete_followup_reports=_can_delete_followup_reports(access_level),
        is_super_admin_review=access_level == "super_admin",
        report_status_labels=REPORT_STATUS_LABELS,
        item_status_labels=ITEM_STATUS_LABELS,
        rating_labels=RATING_LABELS,
        operational_sections=build_followup_operational_sections(report),
        operational_options=get_followup_operational_options(report),
        operational_visibility=get_followup_operational_visibility(report),
        attachment_links=_followup_attachment_links(report),
        global_letterhead=_followup_global_letterhead_info(),
        item_open_urls=item_open_urls,
        item_report_contents=item_report_contents,
    )


@portal_bp.route("/followups/<int:report_id>/operational-sections")
@login_required
def followups_operational_sections(report_id: int):
    """Render an unsaved operational-report preview for the editor."""
    _require_followups_access()
    report, _ = _get_report_or_abort(report_id)
    if not _employee_can_edit(report):
        abort(403)

    visibility = get_followup_operational_visibility(report)
    available_keys = {
        option["key"]
        for option in get_followup_operational_options(report)
    }
    for key in available_keys:
        values = request.args.getlist(f"show_operational_{key}")
        if values:
            visibility[key] = "1" in values

    return render_template(
        "portal/followups/_operational_sections.html",
        report=report,
        operational_sections=build_followup_operational_sections(
            report,
            visibility=visibility,
        ),
    )


@portal_bp.route("/followups/<int:report_id>/delete", methods=["POST"])
@login_required
def followups_delete_report(report_id: int):
    _require_followups_access()
    if _is_secretary_general_account() and not _is_super_admin_account():
        abort(403)
    if not _can_delete_followup_reports():
        abort(403)
    report = EmployeeFollowupReport.query.get_or_404(report_id)

    report_id_value = int(report.id)
    try:
        Notification.query.filter_by(
            link_url=notification_target_path("EMPLOYEE_FOLLOWUP_REPORT", report_id_value)
        ).delete(synchronize_session=False)
        db.session.delete(report)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Failed to delete followup report %s", report_id_value)
        flash("تعذر حذف تقرير الإنجاز حالياً.", "danger")
    else:
        _remove_report_storage(report_id_value)
        flash("تم حذف تقرير الإنجاز.", "success")

    return redirect(url_for("portal.followups_dashboard"))


@portal_bp.route("/followups/<int:report_id>/update", methods=["POST"])
@login_required
def followups_update(report_id: int):
    _require_followups_access()
    report, _ = _get_report_or_abort(report_id)
    if not _employee_can_edit(report):
        abort(403)
    action = (request.form.get("action") or "save").strip().lower()
    try:
        _apply_employee_changes(report)
        if action == "ai":
            _run_followup_assistant(report)
            db.session.commit()
            flash("تم إعداد عناوين وتفاصيل مهنية للأعمال. راجعها وعدّلها ثم احفظ التقرير.", "success")
        elif action == "apply_ai":
            applied_count = _apply_assistant_suggestions(report)
            # The generated summary is posted back in employee_summary from
            # the visible textarea. Once the user saves/applies it, it is no
            # longer a pending suggestion.
            report.ai_summary = None
            report.ai_notes = None
            db.session.commit()
            if applied_count:
                flash(f"تم تفريغ {applied_count} صياغة معتمدة على المهام وحفظها.", "success")
            else:
                flash("لا توجد صياغات مقترحة لتفريغها.", "info")
        elif action == "submit":
            manager_options = resolve_responsible_managers(current_user.id)
            has_explicit_responsibles = EmployeeResponsibleAssignment.query.filter_by(
                employee_user_id=int(current_user.id),
                is_active=True,
            ).first() is not None
            manager = _selected_direct_manager(
                report.manager_user_id,
                manager_options,
            )
            if not manager_options:
                raise ValueError("manager_not_found")
            if not manager:
                manager = manager_options[0]
            manager_ids = [
                int(candidate.id)
                for candidate in manager_options
                if candidate and int(candidate.id) != int(current_user.id)
            ]
            report_manager_ids = (
                manager_ids
                if has_explicit_responsibles
                else [int(manager.id)]
            )
            report.manager_user_id = manager.id
            report.manager_user_ids = (
                json.dumps(report_manager_ids, separators=(",", ":"))
                if report_manager_ids else None
            )
            report.status = "SUBMITTED"
            report.submitted_at = datetime.utcnow()
            report.reviewed_at = None
            report.ai_summary = None
            report.ai_notes = None
            recipients = set(report_manager_ids or [manager.id])
            _notify(recipients, f"تم إرسال تقرير إنجاز من {_display_user(report.employee)} للمراجعة.", "FOLLOWUP_SUBMITTED", report)
            db.session.commit()
            flash("تم إرسال التقرير إلى المدير المباشر.", "success")
        else:
            # Saving, submitting, or otherwise leaving the AI action means
            # the visible summary has been reviewed and can become the normal
            # employee summary instead of remaining a stale suggestion.
            report.ai_summary = None
            report.ai_notes = None
            db.session.commit()
            flash("تم حفظ المسودة.", "success")
    except ValueError as exc:
        db.session.rollback()
        messages = {
            "invalid_item_date": "يرجى إدخال تاريخ صحيح لبند الإنجاز.",
            "manager_not_found": "لا يوجد مدير مباشر محدد في الهيكل التنظيمي؛ حدّث بيانات المدير أولاً.",
        }
        flash(messages.get(str(exc), "تعذر حفظ التقرير."), "warning")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Failed to update followup report %s", report_id)
        flash("تعذر حفظ التقرير حالياً.", "danger")
    return redirect(url_for("portal.followups_view", report_id=report_id))


@portal_bp.route("/followups/<int:report_id>/import-workflow", methods=["POST"])
@login_required
def followups_import_workflow_accomplishments(report_id: int):
    _require_followups_access()
    report, _ = _get_report_or_abort(report_id)
    if not _employee_can_edit(report):
        abort(403)
    try:
        imported_count = _extract_workflow_accomplishments(report)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Failed to import Masar accomplishments for report %s", report_id)
        flash("تعذر استيراد أعمال مسار حالياً.", "danger")
    else:
        if imported_count:
            flash(f"تمت إضافة {imported_count} بند من أعمال مسار.", "success")
        else:
            flash("لا توجد أعمال جديدة من مسار ضمن فترة التقرير.", "info")
    return redirect(url_for("portal.followups_view", report_id=report.id))


@portal_bp.route("/followups/<int:report_id>/items", methods=["POST"])
@login_required
def followups_add_item(report_id: int):
    _require_followups_access()
    report, _ = _get_report_or_abort(report_id)
    if not _employee_can_edit(report):
        abort(403)
    wants_json = (
        request.headers.get("Accept", "").lower().find("application/json") >= 0
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.form.get("response_format") == "json"
    )
    title = (request.form.get("title") or "").strip()
    item_date = _parse_date(request.form.get("completed_on"))
    status = (request.form.get("status") or "COMPLETED").strip().upper()
    if not title:
        if wants_json:
            return jsonify(ok=False, message="عنوان الإنجاز مطلوب."), 400
        flash("عنوان الإنجاز مطلوب.", "warning")
    elif request.form.get("completed_on") and not item_date:
        if wants_json:
            return jsonify(ok=False, message="يرجى إدخال تاريخ صحيح."), 400
        flash("يرجى إدخال تاريخ صحيح.", "warning")
    else:
        try:
            item = EmployeeFollowupItem(
                report_id=report.id,
                source_type="MANUAL",
                title=title,
                description=None,
                completed_on=item_date,
                status=status if status in ITEM_STATUS_LABELS else "COMPLETED",
                is_included=True,
            )
            db.session.add(item)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Failed to add manual accomplishment to followup report %s",
                report_id,
            )
            if wants_json:
                return jsonify(ok=False, message="تعذرت إضافة الإنجاز حالياً."), 500
            flash("تعذرت إضافة الإنجاز حالياً.", "danger")
        else:
            if wants_json:
                return jsonify(
                    ok=True,
                    item={
                        "id": int(item.id),
                        "title": item.title,
                        "completed_on": item.completed_on.isoformat() if item.completed_on else "",
                        "status": item.status,
                        "status_label": ITEM_STATUS_LABELS.get(item.status, item.status),
                    },
                )
            flash("تمت إضافة البند.", "success")
    return redirect(url_for("portal.followups_view", report_id=report.id))


@portal_bp.route("/followups/<int:report_id>/items/<int:item_id>/delete", methods=["POST"])
@login_required
def followups_delete_item(report_id: int, item_id: int):
    _require_followups_access()
    report, _ = _get_report_or_abort(report_id)
    if not _employee_can_edit(report):
        abort(403)
    item = EmployeeFollowupItem.query.filter_by(id=item_id, report_id=report.id).first_or_404()
    if item.source_type in {"MEETING_TASK", "MEETING"} and item.source_id:
        excluded_meeting_task_ids = _meeting_task_exclusion_ids(report)
        excluded_meeting_ids = _meeting_source_exclusion_ids(report, "MEETING")
        if item.source_type == "MEETING":
            excluded_meeting_ids.add(int(item.source_id))
        else:
            excluded_meeting_task_ids.add(int(item.source_id))
        _set_meeting_exclusion_ids(
            report,
            excluded_meeting_task_ids,
            excluded_meeting_ids,
        )
        # Keep the source meeting task intact.  Only remove it from this
        # report, so a user can still manage the meeting from its own screen.
        item.is_included = False
        db.session.commit()
        flash("تمت إزالة الاجتماع من التقرير دون حذف الاجتماع الأصلي.", "success")
        return redirect(url_for("portal.followups_view", report_id=report.id))
    db.session.delete(item)
    db.session.commit()
    flash("تم حذف البند.", "success")
    return redirect(url_for("portal.followups_view", report_id=report.id))


@portal_bp.route("/followups/<int:report_id>/attachments", methods=["POST"])
@login_required
def followups_upload_attachments(report_id: int):
    _require_followups_access()
    report, _ = _get_report_or_abort(report_id)
    if not _employee_can_edit(report):
        abort(403)
    saved_paths: list[Path] = []
    replaced_paths: list[Path] = []
    report_docx_extracted = False
    try:
        uploads = (
            (request.files.get("report_docx"), "REPORT_DOCX"),
        )
        added = 0
        for upload, kind in uploads:
            if upload and getattr(upload, "filename", ""):
                # A report document and letterhead each have one current
                # version. Remove every previous version only after the new
                # upload has been saved and validated successfully.
                previous_attachments = EmployeeFollowupAttachment.query.filter_by(
                    report_id=report.id,
                    kind=kind,
                ).all()
                attachment = _save_attachment(report, upload, kind)
                if attachment:
                    saved_paths.append(_report_storage_dir(report.id) / attachment.stored_name)
                    if kind == "REPORT_DOCX":
                        # The attachment remains the original revised Word
                        # file, while its readable contents also become one
                        # completed item in the report.
                        db.session.flush()
                        report_docx_extracted = _sync_report_docx_item(
                            report,
                            attachment,
                            saved_paths[-1],
                        )
                    for previous_attachment in previous_attachments:
                        replaced_paths.append(
                            _report_storage_dir(report.id) / previous_attachment.stored_name
                        )
                        db.session.delete(previous_attachment)
                    added += 1
        for upload in request.files.getlist("supporting_files"):
            if upload and getattr(upload, "filename", ""):
                attachment = _save_attachment(report, upload, "SUPPORTING")
                if attachment:
                    saved_paths.append(_report_storage_dir(report.id) / attachment.stored_name)
                    added += 1
        if not added:
            flash("اختر ملفاً واحداً على الأقل للرفع.", "warning")
        else:
            db.session.commit()
            for replaced_path in replaced_paths:
                try:
                    replaced_path.unlink(missing_ok=True)
                except OSError:
                    current_app.logger.warning(
                        "Failed to remove replaced followup attachment %s",
                        replaced_path,
                    )
            message = f"تم رفع {added} مرفق."
            if report_docx_extracted:
                message += " وتم تفريغ النسخة المعدلة داخل مهمات التقرير."
            elif request.files.get("report_docx"):
                message += " لم يتضمن ملف DOCX نصاً قابلاً للتفريغ."
            flash(message, "success")
    except ValueError:
        db.session.rollback()
        for saved_path in saved_paths:
            try:
                saved_path.unlink(missing_ok=True)
            except OSError:
                pass
        flash("نسخة التقرير يجب أن تكون ملف Word بصيغة DOCX صالحة.", "warning")
    except Exception:
        db.session.rollback()
        for saved_path in saved_paths:
            try:
                saved_path.unlink(missing_ok=True)
            except OSError:
                pass
        current_app.logger.exception("Failed to upload followup attachments for %s", report_id)
        flash("تعذر رفع المرفق.", "danger")
    return redirect(url_for("portal.followups_view", report_id=report.id))


@portal_bp.route("/followups/<int:report_id>/attachments/<int:attachment_id>/download")
@login_required
def followups_download_attachment(report_id: int, attachment_id: int):
    _require_followups_access()
    report, _ = _get_report_or_abort(report_id)
    attachment = EmployeeFollowupAttachment.query.filter_by(id=attachment_id, report_id=report.id).first_or_404()
    inline = (request.args.get("inline") or "").strip().lower() in {"1", "true", "yes"}
    return send_from_directory(
        str(_report_storage_dir(report.id)),
        attachment.stored_name,
        mimetype=attachment.mime_type or None,
        as_attachment=not inline,
        download_name=attachment.original_name,
    )


@portal_bp.route("/followups/attachments/link/<token>")
def followups_download_attachment_link(token: str):
    """Serve a Word attachment directly through a signed, time-limited URL.

    Generated Word files are often opened outside the authenticated browser
    session.  The signed token is scoped to one report attachment and avoids
    sending the user to the HTML report page or the login page first.
    """
    payload = _decode_followup_attachment_link(token)
    if not payload:
        abort(404)
    report = EmployeeFollowupReport.query.get_or_404(payload["report_id"])
    # Signed links are intentionally anonymous because they are embedded in
    # exported documents.  Never let such a link disclose a private draft.
    if report.status == "DRAFT":
        abort(404)
    attachment = EmployeeFollowupAttachment.query.filter_by(
        id=payload["attachment_id"],
        report_id=report.id,
    ).first_or_404()
    inline = (request.args.get("inline") or "").strip().lower() in {"1", "true", "yes"}
    return send_from_directory(
        str(_report_storage_dir(report.id)),
        attachment.stored_name,
        mimetype=attachment.mime_type or None,
        as_attachment=not inline,
        download_name=attachment.original_name,
        max_age=0,
    )


@portal_bp.route("/followups/<int:report_id>/export.docx")
@login_required
def followups_export_docx(report_id: int):
    _require_followups_access()
    report, _ = _get_report_or_abort(report_id)
    if _remove_excluded_workflow_items(report):
        db.session.commit()
    try:
        document_bytes = build_followup_docx(
            report,
            template_path=_followup_report_letterhead_path(report),
            attachment_links=_followup_attachment_links(report, supporting_only=True),
            embedded_attachments=_followup_attachment_files(report, supporting_only=True),
            operational_sections=build_followup_operational_sections(report),
        )
    except Exception:
        current_app.logger.exception("Failed to create followup docx for %s", report.id)
        flash("تعذر إنشاء ملف Word للتقرير.", "danger")
        return redirect(url_for("portal.followups_view", report_id=report.id))
    filename = _report_docx_filename(report)
    return send_file(
        BytesIO(document_bytes),
        mimetype=DOCX_MIME,
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )


@portal_bp.route("/followups/<int:report_id>/export.pdf")
@login_required
def followups_export_pdf(report_id: int):
    _require_followups_access()
    report, _ = _get_report_or_abort(report_id)
    if _remove_excluded_workflow_items(report):
        db.session.commit()
    try:
        pdf_bytes = build_followups_bundle_pdf(
            [report],
            title="تقرير الإنجاز",
            letterhead_path=_followup_global_letterhead_path(),
            attachment_names_by_report={
                int(report.id): [
                    attachment.original_name
                    for attachment in (report.attachments or [])
                    if attachment.kind == "SUPPORTING"
                ],
            },
            embedded_attachments_by_report={
                int(report.id): _followup_attachment_files(report, supporting_only=True),
            },
            operational_sections_by_report={
                int(report.id): build_followup_operational_sections(report),
            },
        )
    except Exception:
        current_app.logger.exception("Failed to create followup PDF for %s", report.id)
        flash("تعذر إنشاء ملف PDF للتقرير.", "danger")
        return redirect(url_for("portal.followups_view", report_id=report.id))
    filename = _report_docx_filename(report).rsplit(".", 1)[0] + ".pdf"
    return send_file(
        BytesIO(pdf_bytes),
        mimetype=PDF_MIME,
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )


@portal_bp.route("/followups/export-consolidated.docx")
@login_required
def followups_export_consolidated_docx():
    _require_followups_access()
    reports, organization_contexts = _consolidated_followup_reports(
        filters=_followup_filter_state(),
    )
    if not reports:
        flash("لا توجد تقارير إنجاز معتمدة ضمن نطاقك حالياً.", "info")
        return redirect(url_for("portal.followups_dashboard"))
    removed_items = sum(_remove_excluded_workflow_items(report) for report in reports)
    if removed_items:
        db.session.commit()
    try:
        operational_sections_by_report = {
            int(report.id): build_followup_operational_sections(report)
            for report in reports
        }
        attachment_links_by_report = {
            int(report.id): _followup_attachment_links(report, supporting_only=True)
            for report in reports
        }
        document_bytes = build_followups_bundle_docx(
            reports,
            organization_contexts=organization_contexts,
            template_path=_followup_global_letterhead_path(),
            operational_sections_by_report=operational_sections_by_report,
            attachment_links_by_report=attachment_links_by_report,
            embedded_attachments_by_report={
                int(report.id): _followup_attachment_files(report, supporting_only=True)
                for report in reports
            },
        )
    except Exception:
        current_app.logger.exception("Failed to create consolidated followup docx")
        flash("تعذر إنشاء ملف Word الموحّد لتقارير الإنجاز.", "danger")
        return redirect(url_for("portal.followups_dashboard"))
    return send_file(
        BytesIO(document_bytes),
        mimetype=DOCX_MIME,
        as_attachment=True,
        download_name=_consolidated_followups_filename("docx"),
        max_age=0,
    )


@portal_bp.route("/followups/export-consolidated.pdf")
@login_required
def followups_export_consolidated_pdf():
    _require_followups_access()
    reports, organization_contexts = _consolidated_followup_reports(
        filters=_followup_filter_state(),
    )
    if not reports:
        flash("لا توجد تقارير إنجاز معتمدة ضمن نطاقك حالياً.", "info")
        return redirect(url_for("portal.followups_dashboard"))
    removed_items = sum(_remove_excluded_workflow_items(report) for report in reports)
    if removed_items:
        db.session.commit()
    try:
        operational_sections_by_report = {
            int(report.id): build_followup_operational_sections(report)
            for report in reports
        }
        pdf_bytes = build_followups_bundle_pdf(
            reports,
            organization_contexts=organization_contexts,
            letterhead_path=_followup_global_letterhead_path(),
            attachment_names_by_report={
                int(report.id): [
                    attachment.original_name
                    for attachment in (report.attachments or [])
                    if attachment.kind == "SUPPORTING"
                ]
                for report in reports
            },
            embedded_attachments_by_report={
                int(report.id): _followup_attachment_files(report, supporting_only=True)
                for report in reports
            },
            operational_sections_by_report=operational_sections_by_report,
        )
    except Exception:
        current_app.logger.exception("Failed to create consolidated followup PDF")
        flash("تعذر إنشاء ملف PDF الموحّد لتقارير الإنجاز.", "danger")
        return redirect(url_for("portal.followups_dashboard"))
    return send_file(
        BytesIO(pdf_bytes),
        mimetype=PDF_MIME,
        as_attachment=True,
        download_name=_consolidated_followups_filename("pdf"),
        max_age=0,
    )


@portal_bp.route("/followups/<int:report_id>/review", methods=["POST"])
@login_required
def followups_review(report_id: int):
    _require_followups_access()
    report, level = _get_report_or_abort(report_id)
    is_super_admin_review = level == "super_admin" and _is_super_admin_account()
    if not _can_review() or (
        not is_super_admin_review
        and (level != "manager" or report.status != "SUBMITTED")
    ):
        abort(403)
    action = (request.form.get("action") or "review").strip().lower()
    if "manager_comment" in request.form:
        report.manager_comment = (request.form.get("manager_comment") or "").strip() or None
    if "manager_rating" in request.form:
        rating = (request.form.get("manager_rating") or "").strip().upper()
        report.manager_rating = rating if rating in RATING_LABELS else None
    for item in report.items or []:
        comment_field = f"manager_comment_{item.id}"
        if comment_field in request.form:
            item.manager_comment = (request.form.get(comment_field) or "").strip() or None
        rating_field = f"manager_rating_{item.id}"
        if rating_field in request.form:
            item_rating = (request.form.get(rating_field) or "").strip().upper()
            item.manager_rating = item_rating if item_rating in RATING_LABELS else None

    old_status = report.status
    now = datetime.utcnow()
    report.reviewed_at = now
    review_date_label = now.strftime("%Y-%m-%d %H:%M")
    reviewer_name = _display_user(current_user)
    if action == "return":
        report.status = "NEEDS_REVISION"
        actor_label = COMPETENT_AUTHORITY_LABEL if is_super_admin_review else "المدير"
        message = (
            f"قام {reviewer_name} ({actor_label}) بمراجعة تقرير الإنجاز وإعادته للتعديل "
            f"بتاريخ {review_date_label}."
        )
        flash_message = "تمت إعادة التقرير للموظف للتعديل."
        notification_type = "FOLLOWUP_REVISION"
    else:
        report.status = "REVIEWED"
        actor_label = COMPETENT_AUTHORITY_LABEL if is_super_admin_review else "المدير"
        message = (
            f"قام {reviewer_name} ({actor_label}) بمراجعة تقرير الإنجاز واعتماده إلكترونياً "
            f"بتاريخ {review_date_label}."
        )
        flash_message = "تمت مراجعة التقرير واعتماده إلكترونياً."
        notification_type = "FOLLOWUP_REVIEWED"
    _notify(
        [report.employee_user_id],
        message,
        notification_type,
        report,
        created_at=now,
    )
    if action != "return":
        _notify_approved_report_observers(report, actor_label)
    db.session.add(AuditLog(
        action=(
            "FOLLOWUP_SUPER_ADMIN_APPROVE"
            if is_super_admin_review and action != "return"
            else "FOLLOWUP_SUPER_ADMIN_RETURN"
            if is_super_admin_review
            else "FOLLOWUP_MANAGER_APPROVE"
            if action != "return"
            else "FOLLOWUP_MANAGER_RETURN"
        ),
        user_id=current_user.id,
        note=(
            f"Follow-up report decision by {actor_label}; "
            f"manager approval was {'present' if old_status == 'REVIEWED' else 'not required'}"
        ),
        old_status=old_status,
        new_status=report.status,
        target_type="EMPLOYEE_FOLLOWUP_REPORT",
        target_id=report.id,
        created_at=now,
    ))
    db.session.commit()
    flash(flash_message, "success")
    return redirect(url_for("portal.followups_view", report_id=report.id))
