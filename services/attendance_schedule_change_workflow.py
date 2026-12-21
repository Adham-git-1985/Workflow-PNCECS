"""Standalone workflow for employee attendance-schedule change requests.

The existing HR attendance schedule screens keep their own lifecycle.  This
module only owns the new, predefined workflow that employees use to request a
change.  No proposed schedule is written to the effective schedule tables
until the Secretary General completes the workflow.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from datetime import date, datetime, timedelta

from sqlalchemy import and_, or_

from extensions import db
from models import (
    AuditLog,
    EmployeeFile,
    EmployeeScheduleAssignment,
    HRAttendanceScheduleChangeRequest,
    HRAttendanceScheduleDay,
    HRAttendanceSchedulePlan,
    SystemSetting,
    User,
    WorkAssignment,
    WorkSchedule,
    WorkScheduleDay,
    WorkflowInstance,
    WorkflowInstanceStep,
    WorkflowTemplate,
    WorkflowTemplateStep,
)
from services.attendance_schedule import (
    ATTENDANCE_SCHEDULE_PERIOD_DAYS,
    ATTENDANCE_SCHEDULE_PUBLISHED_STATUSES,
    attendance_schedule_cycle_days,
    attendance_schedule_cycle_start,
    notify_attendance_schedule_stakeholders,
)
from services.hr_request_workflow import (
    hr_approval_user_ids,
    resolve_direct_manager,
    resolve_general_director,
    resolve_responsible_managers,
    secretary_general_user_ids,
)
from utils.notification_links import notification_target_path


SCHEDULE_CHANGE_TEMPLATE_NAME = "تعديل جدول الدوام"
SCHEDULE_CHANGE_REQUEST_TYPE = "تعديل جدول الدوام"
SCHEDULE_CHANGE_WARNING = "التعديل غير نافذ قبل موافقة الأمين العام."
SCHEDULE_CHANGE_REQUEST_TYPE_CODE = "ATTENDANCE_SCHEDULE_CHANGE_WORKFLOW"
SCHEDULE_CHANGE_SCOPE_WEEKLY = "WEEKLY"
SCHEDULE_CHANGE_SCOPE_PERMANENT = "PERMANENT"
SCHEDULE_CHANGE_DAY_TYPES = ("WORK", "REMOTE", "INTERNAL_MISSION", "OFF")
SCHEDULE_CHANGE_DAY_TYPE_LABELS = {
    "WORK": "دوام حضوري",
    "REMOTE": "عن بُعد",
    "INTERNAL_MISSION": "مهمة داخلية",
    "OFF": "لا يوجد دوام",
}
SCHEDULE_CHANGE_SCOPE_LABELS = {
    SCHEDULE_CHANGE_SCOPE_WEEKLY: "لمرة واحدة (أسبوع واحد)",
    SCHEDULE_CHANGE_SCOPE_PERMANENT: "دائم",
}
SCHEDULE_CHANGE_STATUS_LABELS = {
    "PENDING": "بانتظار الاعتماد",
    "ACTIVE": "نافذ تلقائياً بعد اعتماد الأمين العام",
    "REJECTED": "مرفوض — بقي الجدول الحالي كما هو",
}
_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_WEEKDAY_LABELS = {
    0: "الاثنين",
    1: "الثلاثاء",
    2: "الأربعاء",
    3: "الخميس",
    4: "الجمعة",
    5: "السبت",
    6: "الأحد",
}


class ScheduleChangeValidationError(ValueError):
    """A user-facing validation error for the compact schedule form."""


class ScheduleChangeConfigurationError(ValueError):
    """The required fixed approval chain is not configured."""


def _json_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_loads(value, default):
    try:
        parsed = json.loads(value or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        return deepcopy(default)
    return parsed if isinstance(parsed, type(default)) else deepcopy(default)


def _clean_text(value, *, max_length: int | None = None) -> str:
    result = " ".join(str(value or "").split()).strip()
    return result[:max_length] if max_length else result


def _schedule_time_for_day(schedule: WorkSchedule | None, work_day: date) -> tuple[str | None, str | None]:
    if not schedule:
        return None, None
    start_time = getattr(schedule, "start_time", None)
    end_time = getattr(schedule, "end_time", None)
    if (getattr(schedule, "kind", "") or "").strip().upper() == "SHIFT":
        day_config = WorkScheduleDay.query.filter_by(
            schedule_id=int(schedule.id),
            weekday=int(work_day.weekday()),
        ).first()
        if day_config:
            start_time = day_config.start_time or start_time
            end_time = day_config.end_time or end_time
    return start_time, end_time


def _setting_value(key: str) -> str | None:
    row = SystemSetting.query.filter_by(key=key).first()
    return (row.value or "").strip() if row and row.value is not None else None


def _weekly_holiday_mask() -> int:
    try:
        return int(_setting_value("HR_WEEKLY_HOLIDAYS_MASK") or 0)
    except (TypeError, ValueError):
        return 0


def _active_schedule_options() -> list[dict]:
    options = []
    for schedule in WorkSchedule.query.order_by(WorkSchedule.name.asc(), WorkSchedule.id.asc()).all():
        options.append({
            "id": int(schedule.id),
            "name": schedule.name,
            "kind": (schedule.kind or "FIXED").strip().upper(),
            "start_time": schedule.start_time,
            "end_time": schedule.end_time,
            "is_active": bool(schedule.is_active),
            "day_times": {
                str(weekday): {
                    "start_time": start_time,
                    "end_time": end_time,
                }
                for weekday in range(7)
                for start_time, end_time in [_schedule_time_for_day(
                    schedule,
                    date(2024, 1, 1) + timedelta(days=weekday),
                )]
            },
        })
    return options


def _published_effective_plan(user_id: int, effective_day: date) -> HRAttendanceSchedulePlan | None:
    effective_text = effective_day.isoformat()
    return (
        HRAttendanceSchedulePlan.query
        .filter(
            HRAttendanceSchedulePlan.user_id == int(user_id),
            HRAttendanceSchedulePlan.period_start <= effective_text,
            HRAttendanceSchedulePlan.status.in_(ATTENDANCE_SCHEDULE_PUBLISHED_STATUSES),
            or_(
                HRAttendanceSchedulePlan.change_scope != SCHEDULE_CHANGE_SCOPE_WEEKLY,
                HRAttendanceSchedulePlan.period_end >= effective_text,
            ),
        )
        .order_by(
            HRAttendanceSchedulePlan.period_start.desc(),
            HRAttendanceSchedulePlan.version_no.desc(),
            HRAttendanceSchedulePlan.id.desc(),
        )
        .first()
    )


def _plan_day(plan: HRAttendanceSchedulePlan | None, work_day: date) -> HRAttendanceScheduleDay | None:
    if not plan:
        return None
    exact = work_day.isoformat()
    weekday_match = None
    for row in getattr(plan, "days", None) or ():
        if row.work_date == exact:
            return row
        try:
            if date.fromisoformat(row.work_date).weekday() == work_day.weekday():
                weekday_match = weekday_match or row
        except (TypeError, ValueError):
            continue
    return weekday_match


def _legacy_schedule_for_day(user_id: int, work_day: date) -> WorkSchedule | None:
    day_text = work_day.isoformat()
    # Match the current attendance resolver's precedence before falling back
    # to the legacy per-user assignment: USER > ROLE > DEPARTMENT.
    try:
        user = db.session.get(User, int(user_id))
        employee_file = db.session.get(EmployeeFile, int(user_id))
        department_id = getattr(user, "department_id", None) or getattr(employee_file, "department_id", None)
        role = (getattr(user, "role", None) or "").strip()
        target_filters = [
            and_(
                WorkAssignment.target_type == "USER",
                WorkAssignment.target_user_id == int(user_id),
            )
        ]
        if role:
            target_filters.append(and_(
                WorkAssignment.target_type == "ROLE",
                WorkAssignment.target_role == role,
            ))
        if department_id:
            target_filters.append(and_(
                WorkAssignment.target_type == "DEPARTMENT",
                WorkAssignment.target_department_id == int(department_id),
            ))
        assignments = (
            WorkAssignment.query
            .filter(
                WorkAssignment.is_active.is_(True),
                or_(
                    WorkAssignment.start_date.is_(None),
                    WorkAssignment.start_date <= day_text,
                ),
                or_(
                    WorkAssignment.end_date.is_(None),
                    WorkAssignment.end_date >= day_text,
                ),
                or_(*target_filters),
            )
            .all()
        )
        priority = {"DEPARTMENT": 1, "ROLE": 2, "USER": 3}
        selected = max(
            assignments,
            key=lambda item: (
                priority.get((item.target_type or "").strip().upper(), 0),
                item.start_date or "",
                int(item.id),
            ),
            default=None,
        )
        if selected and selected.schedule:
            return selected.schedule
    except Exception:
        # The legacy assignment/default path below remains available on older
        # databases that do not have the optional assignment tables yet.
        pass

    assignment = (
        EmployeeScheduleAssignment.query
        .filter(
            EmployeeScheduleAssignment.user_id == int(user_id),
            EmployeeScheduleAssignment.is_active.is_(True),
            or_(EmployeeScheduleAssignment.start_date.is_(None), EmployeeScheduleAssignment.start_date <= day_text),
            or_(EmployeeScheduleAssignment.end_date.is_(None), EmployeeScheduleAssignment.end_date >= day_text),
        )
        .order_by(EmployeeScheduleAssignment.start_date.desc().nullslast(), EmployeeScheduleAssignment.id.desc())
        .first()
    )
    if assignment and assignment.schedule:
        return assignment.schedule

    default_id = _setting_value("HR_DEFAULT_SCHEDULE_ID")
    if default_id and default_id.isdigit():
        schedule = db.session.get(WorkSchedule, int(default_id))
        if schedule:
            return schedule
    return (
        WorkSchedule.query
        .filter_by(is_active=True)
        .order_by(WorkSchedule.id.asc())
        .first()
    )


def _schedule_row(
    work_day: date,
    *,
    plan_day: HRAttendanceScheduleDay | None,
    fallback_schedule: WorkSchedule | None,
) -> dict:
    if plan_day:
        day_type = (plan_day.day_type or "WORK").strip().upper()
        schedule_id = int(plan_day.schedule_id) if plan_day.schedule_id else None
        schedule = plan_day.schedule or (
            db.session.get(WorkSchedule, schedule_id) if schedule_id else None
        )
        start_time, end_time = _schedule_time_for_day(schedule, work_day)
        start_time = plan_day.start_time or start_time
        end_time = plan_day.end_time or end_time
        note = plan_day.note or ""
    else:
        schedule = fallback_schedule
        schedule_id = int(schedule.id) if schedule else None
        day_type = "OFF" if _weekly_holiday_mask() & (1 << work_day.weekday()) else (
            "REMOTE" if schedule and (schedule.kind or "").strip().upper() == "REMOTE" else "WORK"
        )
        start_time, end_time = _schedule_time_for_day(schedule, work_day)
        note = ""

    if day_type == "OFF":
        schedule_id = None
        start_time = None
        end_time = None

    schedule_name = getattr(schedule, "name", None) if schedule else None
    return {
        "work_date": work_day.isoformat(),
        "day_label": _WEEKDAY_LABELS.get(work_day.weekday(), work_day.strftime("%A")),
        "day_type": day_type if day_type in SCHEDULE_CHANGE_DAY_TYPES else "WORK",
        "schedule_id": schedule_id,
        "schedule_name": schedule_name,
        "start_time": start_time,
        "end_time": end_time,
        "note": note,
    }


def schedule_change_form_context(
    employee: User,
    period_start: date | str | None = None,
) -> dict:
    """Return the read-only current table and editable defaults for one week."""
    if not employee or not getattr(employee, "id", None):
        raise ScheduleChangeValidationError("تعذر تحديد الموظف صاحب الطلب.")

    if period_start is None:
        selected_start = attendance_schedule_cycle_start(date.today())
    elif isinstance(period_start, date):
        selected_start = attendance_schedule_cycle_start(period_start)
    else:
        try:
            selected_start = attendance_schedule_cycle_start(date.fromisoformat(str(period_start)))
        except (TypeError, ValueError):
            raise ScheduleChangeValidationError("بداية جدول الدوام غير صحيحة.")

    selected_days = attendance_schedule_cycle_days(selected_start)
    source_plan = _published_effective_plan(int(employee.id), selected_start)
    current_rows = [
        _schedule_row(
            work_day,
            plan_day=_plan_day(source_plan, work_day),
            fallback_schedule=_legacy_schedule_for_day(int(employee.id), work_day),
        )
        for work_day in selected_days
    ]
    approval_route_steps = []
    approval_route_error = None
    try:
        approvers = resolve_schedule_change_approvers(employee)
        runtime_steps = schedule_change_runtime_steps(approvers)
        approver_ids = {
            int(step["approver_user_id"])
            for step in runtime_steps
            if step.get("approver_user_id")
        }
        approver_names = {
            int(user.id): user.full_name
            for user in User.query.filter(User.id.in_(approver_ids)).all()
        } if approver_ids else {}
        approval_route_steps = [
            {
                "step_order": int(step["step_order"]),
                "label": step["label"],
                "approver_name": approver_names.get(
                    int(step["approver_user_id"]),
                    f"مستخدم #{int(step['approver_user_id'])}",
                ),
            }
            for step in runtime_steps
        ]
    except ScheduleChangeConfigurationError as exc:
        approval_route_error = str(exc)

    return {
        "period_start": selected_start.isoformat(),
        "period_end": (selected_start + timedelta(days=ATTENDANCE_SCHEDULE_PERIOD_DAYS - 1)).isoformat(),
        "source_plan_id": int(source_plan.id) if source_plan else None,
        "current_rows": current_rows,
        "requested_rows": deepcopy(current_rows),
        "approval_route_steps": approval_route_steps,
        "approval_route_error": approval_route_error,
        "schedule_options": _active_schedule_options(),
        "day_types": [
            {"value": value, "label": label}
            for value, label in SCHEDULE_CHANGE_DAY_TYPE_LABELS.items()
        ],
        "warning": SCHEDULE_CHANGE_WARNING,
    }


def _parse_period_start(form) -> date:
    raw = _clean_text(form.get("schedule_change_period_start"))
    try:
        parsed = date.fromisoformat(raw)
    except (TypeError, ValueError):
        raise ScheduleChangeValidationError("تعذر تحديد أسبوع جدول الدوام المطلوب.")
    normalized = attendance_schedule_cycle_start(parsed)
    if normalized != parsed:
        raise ScheduleChangeValidationError("بداية الجدول يجب أن تكون بداية أسبوع صحيحة.")
    return normalized


def _parse_time(value: str | None, label: str, *, required: bool = True) -> str | None:
    result = _clean_text(value)
    if not result and not required:
        return None
    if not _TIME_RE.fullmatch(result):
        raise ScheduleChangeValidationError(f"وقت {label} غير صحيح.")
    return result


def _row_signature(row: dict) -> tuple:
    return (
        (row.get("day_type") or "").strip().upper(),
        int(row["schedule_id"]) if str(row.get("schedule_id") or "").isdigit() else None,
        row.get("start_time") or None,
        row.get("end_time") or None,
        row.get("note") or "",
    )


def build_schedule_change_payload(employee: User, form) -> dict:
    """Validate the compact request form and build a server-side snapshot."""
    context = schedule_change_form_context(
        employee,
        period_start=_parse_period_start(form),
    )
    scope = _clean_text(form.get("schedule_change_scope")).upper()
    if scope not in {SCHEDULE_CHANGE_SCOPE_WEEKLY, SCHEDULE_CHANGE_SCOPE_PERMANENT}:
        raise ScheduleChangeValidationError("اختر ما إذا كان التعديل لمرة واحدة أم دائماً.")

    reason = _clean_text(form.get("schedule_change_reason"), max_length=2000)
    if not reason:
        raise ScheduleChangeValidationError("سبب تعديل جدول الدوام مطلوب.")

    active_options = {
        int(item["id"]): item
        for item in context["schedule_options"]
        if item.get("is_active")
    }
    requested_rows = []
    for index, current_row in enumerate(context["current_rows"]):
        day_type = _clean_text(form.get(f"schedule_change_requested_type_{index}")).upper()
        if day_type not in SCHEDULE_CHANGE_DAY_TYPES:
            raise ScheduleChangeValidationError(f"نوع الدوام في يوم {current_row['day_label']} غير صحيح.")

        schedule_raw = _clean_text(form.get(f"schedule_change_requested_schedule_{index}"))
        schedule_id = int(schedule_raw) if schedule_raw.isdigit() else None
        schedule = active_options.get(schedule_id) if schedule_id else None
        if day_type == "OFF":
            schedule_id = None
            schedule = None
            start_time = None
            end_time = None
        else:
            if not schedule:
                raise ScheduleChangeValidationError(
                    f"اختر جدولاً فعالاً ليوم {current_row['day_label']}."
                )
            day_times = schedule.get("day_times", {}).get(str(date.fromisoformat(current_row["work_date"]).weekday()), {})
            start_time = _parse_time(
                form.get(f"schedule_change_requested_start_{index}") or day_times.get("start_time"),
                f"البداية ليوم {current_row['day_label']}",
            )
            end_time = _parse_time(
                form.get(f"schedule_change_requested_end_{index}") or day_times.get("end_time"),
                f"النهاية ليوم {current_row['day_label']}",
            )
            if not start_time or not end_time or end_time <= start_time:
                raise ScheduleChangeValidationError(
                    f"يجب أن تكون نهاية الدوام بعد بدايته ليوم {current_row['day_label']}."
                )

        requested_rows.append({
            "work_date": current_row["work_date"],
            "day_label": current_row["day_label"],
            "day_type": day_type,
            "schedule_id": schedule_id,
            "schedule_name": schedule.get("name") if schedule else None,
            "start_time": start_time,
            "end_time": end_time,
            "note": _clean_text(
                form.get(f"schedule_change_requested_note_{index}"),
                max_length=255,
            ),
        })

    if all(
        _row_signature(current) == _row_signature(requested)
        for current, requested in zip(context["current_rows"], requested_rows)
    ):
        raise ScheduleChangeValidationError("حدد تعديلاً واحداً على الأقل في الجدول المطلوب.")

    approvers = resolve_schedule_change_approvers(employee)
    comparison_text = build_schedule_comparison(
        context["current_rows"],
        requested_rows,
        reason=reason,
        scope=scope,
        period_start=context["period_start"],
    )
    return {
        **context,
        "requested_rows": requested_rows,
        "reason": reason,
        "scope": scope,
        "comparison_text": comparison_text,
        "approvers": approvers,
        "runtime_steps": schedule_change_runtime_steps(approvers),
    }


def _format_schedule_row(row: dict) -> str:
    day_type = (row.get("day_type") or "WORK").upper()
    if day_type == "OFF":
        return "لا يوجد دوام"
    label = SCHEDULE_CHANGE_DAY_TYPE_LABELS.get(day_type, day_type)
    schedule_name = row.get("schedule_name") or "جدول غير محدد"
    times = ""
    if row.get("start_time") or row.get("end_time"):
        times = f" ({row.get('start_time') or '—'} - {row.get('end_time') or '—'})"
    note = f" — {row['note']}" if row.get("note") else ""
    return f"{label}: {schedule_name}{times}{note}"


def build_schedule_comparison(
    current_rows: list[dict],
    requested_rows: list[dict],
    *,
    reason: str,
    scope: str,
    period_start: str,
) -> str:
    lines = [
        "مقارنة طلب تعديل جدول الدوام",
        f"الفترة: {period_start} إلى {requested_rows[-1]['work_date'] if requested_rows else period_start}",
        f"نوع التغيير: {SCHEDULE_CHANGE_SCOPE_LABELS.get(scope, scope)}",
        "",
        "الجدول الحالي:",
    ]
    for row in current_rows:
        lines.append(f"- {row['day_label']} ({row['work_date']}): {_format_schedule_row(row)}")
    lines.append("")
    lines.append("الجدول المطلوب:")
    for row in requested_rows:
        lines.append(f"- {row['day_label']} ({row['work_date']}): {_format_schedule_row(row)}")
    lines.extend(("", f"سبب الطلب: {reason}", SCHEDULE_CHANGE_WARNING))
    return "\n".join(lines)


def resolve_schedule_change_approvers(employee: User) -> dict[str, int]:
    """Freeze one user for each required stage of the fixed path."""
    employee_id = int(employee.id)
    manager = resolve_direct_manager(employee_id)
    if not manager:
        responsible = resolve_responsible_managers(employee_id)
        manager = responsible[0] if responsible else None
    if not manager:
        raise ScheduleChangeConfigurationError(
            "لا يمكن إرسال الطلب قبل تحديد المدير المباشر للموظف."
        )

    general_director = resolve_general_director(
        employee_id,
        exclude_ids={int(manager.id)},
    )
    if not general_director:
        # A department head may report directly to the general director. In
        # that case the same person fills both roles, so one approval should
        # cover both stages instead of treating the director as missing.
        same_person_director = resolve_general_director(employee_id)
        if same_person_director and int(same_person_director.id) == int(manager.id):
            general_director = same_person_director
    if not general_director:
        raise ScheduleChangeConfigurationError(
            "لا يمكن إرسال الطلب قبل تحديد المدير العام المسؤول عن جهة الموظف."
        )

    hr_ids = []
    try:
        from services.attendance_delay_workflow import attendance_delay_hr_affairs_manager_user_ids

        hr_ids.extend(attendance_delay_hr_affairs_manager_user_ids())
    except Exception:
        pass
    hr_ids.extend(hr_approval_user_ids())
    hr_ids.extend(
        int(user.id)
        for user in User.query.filter(User.role.in_(("HR", "HRMANAGER", "HRADMIN"))).all()
        if user.id
    )
    hr_id = next((int(value) for value in hr_ids if value and int(value) != employee_id), None)
    if not hr_id:
        raise ScheduleChangeConfigurationError(
            "لا يمكن إرسال الطلب قبل تحديد معتمد من الشؤون البشرية."
        )

    secretary_id = next(
        (int(value) for value in secretary_general_user_ids() if value and int(value) != employee_id),
        None,
    )
    if not secretary_id:
        raise ScheduleChangeConfigurationError(
            "لا يمكن إرسال الطلب قبل تحديد حساب الأمين العام."
        )

    return {
        "manager_user_id": int(manager.id),
        "general_director_user_id": int(general_director.id),
        "hr_approver_user_id": hr_id,
        "secretary_general_user_id": secretary_id,
    }


def schedule_change_runtime_steps(approvers: dict[str, int]) -> list[dict]:
    same_approver = int(approvers["manager_user_id"]) == int(
        approvers["general_director_user_id"]
    )
    step_specs = [
        {
            "mode": "SEQUENTIAL",
            "approver_kind": "USER",
            "approver_user_id": approvers["manager_user_id"],
            "label": (
                "المدير المباشر والمدير العام"
                if same_approver
                else "المدير المباشر"
            ),
            "reason": (
                "مراجعة المدير المباشر والمدير العام لطلب الموظف باعتماد واحد."
                if same_approver
                else "مراجعة المدير المباشر لطلب الموظف."
            ),
            "sla_days": 3,
        },
    ]
    if not same_approver:
        step_specs.append({
            "mode": "SEQUENTIAL",
            "approver_kind": "USER",
            "approver_user_id": approvers["general_director_user_id"],
            "label": "المدير العام",
            "reason": "مراجعة المدير العام للجهة.",
            "sla_days": 3,
        })
    step_specs.extend([
        {
            "mode": "SEQUENTIAL",
            "approver_kind": "USER",
            "approver_user_id": approvers["hr_approver_user_id"],
            "label": "الشؤون البشرية",
            "reason": "مراجعة الشؤون البشرية للجدول المطلوب.",
            "sla_days": 3,
        },
        {
            "mode": "SEQUENTIAL",
            "approver_kind": "USER",
            "approver_user_id": approvers["secretary_general_user_id"],
            "label": "الأمين العام",
            "reason": "الاعتماد النهائي الذي يجعل التعديل نافذاً.",
            "sla_days": 3,
        },
    ])
    return [
        {"step_order": step_order, **step}
        for step_order, step in enumerate(step_specs, start=1)
    ]


def create_schedule_change_record(req, payload: dict) -> HRAttendanceScheduleChangeRequest:
    approvers = payload["approvers"]
    record = HRAttendanceScheduleChangeRequest(
        workflow_request_id=int(req.id),
        employee_id=int(req.requester_id),
        source_plan_id=payload.get("source_plan_id"),
        period_start=payload["period_start"],
        period_end=payload["period_end"],
        change_scope=payload["scope"],
        reason=payload["reason"],
        current_schedule_json=_json_dumps(payload["current_rows"]),
        requested_schedule_json=_json_dumps(payload["requested_rows"]),
        comparison_text=payload["comparison_text"],
        manager_user_id=approvers["manager_user_id"],
        general_director_user_id=approvers["general_director_user_id"],
        hr_approver_user_id=approvers["hr_approver_user_id"],
        secretary_general_user_id=approvers["secretary_general_user_id"],
        status="PENDING",
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db.session.add(record)
    db.session.flush()
    return record


def add_initial_schedule_change_comment(record, *, user_id: int) -> AuditLog:
    comment = AuditLog(
        request_id=int(record.workflow_request_id),
        user_id=int(user_id),
        action="WORKFLOW_COMMENT",
        note=record.comparison_text,
        target_type="SCHEDULE_CHANGE_SNAPSHOT",
        target_id=int(record.id),
        created_at=datetime.utcnow(),
    )
    db.session.add(comment)
    return comment


def ensure_schedule_change_workflow_template() -> WorkflowTemplate:
    """Create the predefined entry in an idempotent, non-destructive way."""
    template = (
        WorkflowTemplate.query
        .filter_by(name=SCHEDULE_CHANGE_TEMPLATE_NAME)
        .order_by(WorkflowTemplate.id.asc())
        .first()
    )
    if template is None:
        template = WorkflowTemplate(
            name=SCHEDULE_CHANGE_TEMPLATE_NAME,
            is_active=True,
            start_access_mode="ALL",
            sla_days_default=3,
        )
        db.session.add(template)
        db.session.flush()
    else:
        template.is_active = True
        template.start_access_mode = "ALL"

    existing = (
        WorkflowTemplateStep.query
        .filter_by(template_id=int(template.id))
        .order_by(WorkflowTemplateStep.step_order.asc())
        .all()
    )
    if len(existing) != 4:
        WorkflowTemplateStep.query.filter_by(template_id=int(template.id)).delete(
            synchronize_session=False
        )
        placeholder_roles = (
            "DIRECT_MANAGER",
            "GENERAL_DIRECTOR",
            "HR_SCHEDULE_CHANGE",
            "SECRETARY_GENERAL",
        )
        for step_order, role in enumerate(placeholder_roles, start=1):
            db.session.add(WorkflowTemplateStep(
                template_id=int(template.id),
                step_order=step_order,
                mode="SEQUENTIAL",
                approver_kind="ROLE",
                approver_role=role,
                sla_days=3,
            ))
        db.session.flush()
    return template


def is_schedule_change_template(template: WorkflowTemplate | None) -> bool:
    return bool(
        template
        and _clean_text(getattr(template, "name", "")) == SCHEDULE_CHANGE_TEMPLATE_NAME
    )


def schedule_change_request_title(employee: User | None) -> str:
    """Build the request title with the employee name for easy identification."""
    employee_name = _clean_text(getattr(employee, "full_name", None)) if employee else ""
    if not employee_name and employee:
        employee_name = _clean_text(getattr(employee, "email", None))
    if not employee_name:
        return SCHEDULE_CHANGE_TEMPLATE_NAME
    return f"{SCHEDULE_CHANGE_TEMPLATE_NAME} - {employee_name}"[:200]


def schedule_change_view_context(record: HRAttendanceScheduleChangeRequest | None) -> dict | None:
    if not record:
        return None
    current_rows = _json_loads(record.current_schedule_json, [])
    requested_rows = _json_loads(record.requested_schedule_json, [])
    current_by_date = {str(row.get("work_date") or ""): row for row in current_rows}
    requested_by_date = {str(row.get("work_date") or ""): row for row in requested_rows}
    changed_dates = {
        work_date
        for work_date in (set(current_by_date) | set(requested_by_date))
        if (
            work_date not in current_by_date
            or work_date not in requested_by_date
            or _row_signature(current_by_date[work_date])
            != _row_signature(requested_by_date[work_date])
        )
    }
    current_rows = [
        {**row, "is_changed": str(row.get("work_date") or "") in changed_dates}
        for row in current_rows
    ]
    requested_rows = [
        {**row, "is_changed": str(row.get("work_date") or "") in changed_dates}
        for row in requested_rows
    ]
    status = (record.status or "PENDING").strip().upper()
    return {
        "id": int(record.id),
        "period_start": record.period_start,
        "period_end": record.period_end,
        "scope": record.change_scope,
        "scope_label": SCHEDULE_CHANGE_SCOPE_LABELS.get(record.change_scope, record.change_scope),
        "reason": record.reason,
        "status": status,
        "status_label": SCHEDULE_CHANGE_STATUS_LABELS.get(status, status),
        "warning": SCHEDULE_CHANGE_WARNING,
        "current_rows": current_rows,
        "requested_rows": requested_rows,
        "has_changes": bool(changed_dates),
        "comparison_text": record.comparison_text,
    }


def _approval_step_times(workflow_request_id: int) -> dict[int, WorkflowInstanceStep]:
    instance = WorkflowInstance.query.filter_by(request_id=int(workflow_request_id)).first()
    if not instance:
        return {}
    return {
        int(step.step_order): step
        for step in WorkflowInstanceStep.query
        .filter_by(instance_id=int(instance.id))
        .all()
    }


def activate_schedule_change_request(
    workflow_request_id: int,
    actor_user_id: int,
    *,
    decided_at: datetime | None = None,
) -> HRAttendanceSchedulePlan | None:
    """Publish the requested schedule exactly once after final approval."""
    record = HRAttendanceScheduleChangeRequest.query.filter_by(
        workflow_request_id=int(workflow_request_id),
    ).first()
    if not record:
        return None
    if (record.status or "").upper() == "ACTIVE" and record.applied_plan_id:
        return db.session.get(HRAttendanceSchedulePlan, int(record.applied_plan_id))
    if (record.status or "").upper() == "REJECTED":
        raise ScheduleChangeValidationError("لا يمكن تفعيل طلب تعديل جدول مرفوض.")

    requested_rows = _json_loads(record.requested_schedule_json, [])
    if len(requested_rows) != ATTENDANCE_SCHEDULE_PERIOD_DAYS:
        raise ScheduleChangeValidationError("بيانات الجدول المطلوب غير مكتملة.")

    start_day = date.fromisoformat(record.period_start)
    effective_plan = _published_effective_plan(int(record.employee_id), start_day)
    latest_same_period = (
        HRAttendanceSchedulePlan.query
        .filter_by(user_id=int(record.employee_id), period_start=record.period_start)
        .order_by(HRAttendanceSchedulePlan.version_no.desc(), HRAttendanceSchedulePlan.id.desc())
        .first()
    )
    version_no = int(latest_same_period.version_no or 0) + 1 if latest_same_period else 1
    now = decided_at or datetime.utcnow()
    steps = _approval_step_times(int(workflow_request_id))
    manager_step = steps.get(1)
    same_approver = bool(
        record.manager_user_id
        and record.general_director_user_id
        and int(record.manager_user_id) == int(record.general_director_user_id)
    )
    second_step = steps.get(2)
    collapsed_manager_director_steps = bool(
        same_approver
        and second_step
        and _clean_text(getattr(second_step, "routing_label", "")) == "الشؤون البشرية"
    )
    if collapsed_manager_director_steps:
        director_step = manager_step
        hr_step = second_step
    else:
        # Keep correct attribution for requests created before the combined
        # manager/director stage was introduced.
        director_step = second_step
        hr_step = steps.get(3)
    plan = HRAttendanceSchedulePlan(
        user_id=int(record.employee_id),
        manager_user_id=record.manager_user_id,
        general_director_user_id=record.general_director_user_id,
        period_start=record.period_start,
        period_end=record.period_end,
        version_no=version_no,
        replaces_plan_id=(
            int(effective_plan.id) if effective_plan else (
                int(latest_same_period.id) if latest_same_period else None
            )
        ),
        status="FINAL_APPROVED",
        request_type="WORKFLOW_CHANGE",
        change_scope=record.change_scope,
        employee_note=record.reason,
        submitted_at=record.created_at,
        manager_approved_at=getattr(manager_step, "decided_at", None),
        manager_approved_by_id=getattr(manager_step, "decided_by_id", None),
        general_director_approved_at=getattr(director_step, "decided_at", None),
        general_director_approved_by_id=getattr(director_step, "decided_by_id", None),
        admin_approved_at=getattr(hr_step, "decided_at", None),
        admin_approved_by_id=getattr(hr_step, "decided_by_id", None),
        final_approved_at=now,
        final_approved_by_id=int(actor_user_id),
        created_at=datetime.utcnow(),
        updated_at=now,
        updated_by_id=int(actor_user_id),
    )
    db.session.add(plan)
    db.session.flush()

    for row in requested_rows:
        db.session.add(HRAttendanceScheduleDay(
            plan_id=int(plan.id),
            work_date=row["work_date"],
            day_type=(row.get("day_type") or "WORK").upper(),
            schedule_id=row.get("schedule_id"),
            start_time=row.get("start_time"),
            end_time=row.get("end_time"),
            note=row.get("note") or "",
            edit_source="WORKFLOW",
            updated_at=now,
            updated_by_id=int(actor_user_id),
        ))

    record.status = "ACTIVE"
    record.applied_plan_id = int(plan.id)
    record.activated_at = now
    record.activated_by_id = int(actor_user_id)
    record.updated_at = now
    db.session.add(record)
    db.session.add(AuditLog(
        request_id=int(workflow_request_id),
        user_id=int(actor_user_id),
        action="SCHEDULE_CHANGE_ACTIVATED",
        note="تم اعتماد الأمين العام، وأصبح الجدول المطلوب نافذاً تلقائياً.",
        target_type="HRAttendanceSchedulePlan",
        target_id=int(plan.id),
        created_at=now,
    ))

    employee = db.session.get(User, int(record.employee_id))
    if employee:
        manager = (
            db.session.get(User, int(record.manager_user_id))
            if record.manager_user_id
            else None
        )
        notify_attendance_schedule_stakeholders(
            employee,
            (
                "تم اعتماد طلب تعديل جدول دوامك نهائياً، وأصبح الجدول المطلوب نافذاً "
                f"للفترة من {record.period_start} إلى {record.period_end}."
            ),
            level="SUCCESS",
            link_url=notification_target_path("WorkflowRequest", workflow_request_id),
            manager=manager,
            event_key=f"attendance-schedule-change-approved:{record.id}",
            include_general_director=True,
            include_hr=True,
        )
    return plan


def reject_schedule_change_request(
    workflow_request_id: int,
    actor_user_id: int,
    *,
    decided_at: datetime | None = None,
) -> None:
    record = HRAttendanceScheduleChangeRequest.query.filter_by(
        workflow_request_id=int(workflow_request_id),
    ).first()
    if not record or (record.status or "").upper() == "ACTIVE":
        return
    now = decided_at or datetime.utcnow()
    record.status = "REJECTED"
    record.rejected_at = now
    record.rejected_by_id = int(actor_user_id)
    record.updated_at = now
    db.session.add(record)
    db.session.add(AuditLog(
        request_id=int(workflow_request_id),
        user_id=int(actor_user_id),
        action="SCHEDULE_CHANGE_REJECTED",
        note="تم رفض الطلب، وبقي الجدول الحالي نافذاً دون تغيير.",
        target_type="SCHEDULE_CHANGE_REQUEST",
        target_id=int(record.id),
        created_at=now,
    ))
