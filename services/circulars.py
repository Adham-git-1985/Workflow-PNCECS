"""Audience resolution and access control for portal circulars."""

from __future__ import annotations

from sqlalchemy import and_, exists, or_, select

from extensions import db
from models import Department, PortalCircular, PortalCircularAudience, User


CIRCULAR_SCOPE_ALL = "ALL"
CIRCULAR_SCOPE_DIRECTORATE = "DIRECTORATE"
CIRCULAR_SCOPE_DEPARTMENT = "DEPARTMENT"
CIRCULAR_SCOPE_USERS = "USERS"
CIRCULAR_SCOPES = {
    CIRCULAR_SCOPE_ALL,
    CIRCULAR_SCOPE_DIRECTORATE,
    CIRCULAR_SCOPE_DEPARTMENT,
    CIRCULAR_SCOPE_USERS,
}


def normalize_circular_scope(value: str | None) -> str:
    """Normalize stored values; missing legacy values mean the full committee."""
    scope = (value or CIRCULAR_SCOPE_ALL).strip().upper()
    return scope if scope in CIRCULAR_SCOPES else ""


def _user_can_manage_circulars(user) -> bool:
    try:
        return bool(user and user.has_perm("PORTAL_CIRCULARS_MANAGE"))
    except Exception:
        return False


def user_directorate_ids(user) -> set[int]:
    """Return explicit and department-derived directorate memberships."""
    ids: set[int] = set()
    try:
        if getattr(user, "directorate_id", None):
            ids.add(int(user.directorate_id))
    except (TypeError, ValueError):
        pass

    try:
        department_id = int(user.department_id) if getattr(user, "department_id", None) else None
    except (TypeError, ValueError):
        department_id = None
    if department_id:
        directorate_id = db.session.scalar(
            select(Department.directorate_id).where(Department.id == department_id)
        )
        if directorate_id:
            ids.add(int(directorate_id))
    return ids


def _circular_audience_rows(row: PortalCircular) -> list[PortalCircularAudience]:
    """Return normalized audience rows, if the circular uses the new model."""
    try:
        return list(getattr(row, "audiences", None) or [])
    except Exception:
        # Keep legacy circulars usable if an old database is being upgraded and
        # the new table is not available until the next runtime schema sync.
        return []


def _audience_match_condition(user):
    """Build the SQL predicate for one user's audience membership."""
    conditions = [PortalCircularAudience.scope_type == CIRCULAR_SCOPE_ALL]

    try:
        user_id = int(getattr(user, "id", 0) or 0)
    except (TypeError, ValueError):
        user_id = 0
    if user_id:
        conditions.append(
            and_(
                PortalCircularAudience.scope_type == CIRCULAR_SCOPE_USERS,
                PortalCircularAudience.target_user_id == user_id,
            )
        )

    try:
        department_id = int(user.department_id) if getattr(user, "department_id", None) else None
    except (TypeError, ValueError):
        department_id = None
    if department_id:
        conditions.append(
            and_(
                PortalCircularAudience.scope_type == CIRCULAR_SCOPE_DEPARTMENT,
                PortalCircularAudience.target_department_id == department_id,
            )
        )

    directorate_ids = user_directorate_ids(user)
    if directorate_ids:
        conditions.append(
            and_(
                PortalCircularAudience.scope_type == CIRCULAR_SCOPE_DIRECTORATE,
                PortalCircularAudience.target_directorate_id.in_(directorate_ids),
            )
        )

    return or_(*conditions)


def circular_has_global_audience(row: PortalCircular) -> bool:
    """Whether a circular targets the whole committee and nothing narrower."""
    audiences = _circular_audience_rows(row)
    if audiences:
        return len(audiences) == 1 and normalize_circular_scope(audiences[0].scope_type) == CIRCULAR_SCOPE_ALL
    return normalize_circular_scope(getattr(row, "target_scope", None)) == CIRCULAR_SCOPE_ALL


def circular_visibility_filter(user, *, include_inactive_for_managers: bool = False):
    """SQL condition selecting circulars visible to ``user``."""
    if _user_can_manage_circulars(user):
        if include_inactive_for_managers:
            return True
        return PortalCircular.is_active.is_(True)

    legacy_conditions = [
        PortalCircular.target_scope.is_(None),  # compatibility before backfill
        PortalCircular.target_scope == "",
        PortalCircular.target_scope == CIRCULAR_SCOPE_ALL,
    ]

    try:
        department_id = int(user.department_id) if getattr(user, "department_id", None) else None
    except (TypeError, ValueError):
        department_id = None
    if department_id:
        legacy_conditions.append(
            (PortalCircular.target_scope == CIRCULAR_SCOPE_DEPARTMENT)
            & (PortalCircular.target_department_id == department_id)
        )

    directorate_ids = user_directorate_ids(user)
    if directorate_ids:
        legacy_conditions.append(
            (PortalCircular.target_scope == CIRCULAR_SCOPE_DIRECTORATE)
            & (PortalCircular.target_directorate_id.in_(directorate_ids))
        )

    audience_rows_exist = exists().where(
        PortalCircularAudience.circular_id == PortalCircular.id,
    )
    audience_matches = exists().where(
        PortalCircularAudience.circular_id == PortalCircular.id,
        _audience_match_condition(user),
    )
    return and_(
        PortalCircular.is_active.is_(True),
        or_(
            and_(audience_rows_exist, audience_matches),
            and_(~audience_rows_exist, or_(*legacy_conditions)),
        ),
    )


def visible_circulars_query(query, user, *, include_inactive_for_managers: bool = False):
    return query.filter(circular_visibility_filter(
        user,
        include_inactive_for_managers=include_inactive_for_managers,
    ))


def can_user_view_circular(row: PortalCircular, user) -> bool:
    """Object-level guard used by circular detail routes."""
    if _user_can_manage_circulars(user):
        return True

    if not bool(getattr(row, "is_active", True)):
        return False

    audiences = _circular_audience_rows(row)
    if audiences:
        try:
            user_id = int(getattr(user, "id", 0) or 0)
        except (TypeError, ValueError):
            user_id = 0
        try:
            department_id = int(user.department_id) if getattr(user, "department_id", None) else None
        except (TypeError, ValueError):
            department_id = None
        directorate_ids = user_directorate_ids(user)

        for audience in audiences:
            scope = normalize_circular_scope(getattr(audience, "scope_type", None))
            try:
                audience_user_id = int(getattr(audience, "target_user_id", 0) or 0)
            except (TypeError, ValueError):
                audience_user_id = 0
            try:
                audience_department_id = int(getattr(audience, "target_department_id", 0) or 0)
            except (TypeError, ValueError):
                audience_department_id = 0
            try:
                audience_directorate_id = int(getattr(audience, "target_directorate_id", 0) or 0)
            except (TypeError, ValueError):
                audience_directorate_id = 0

            if scope == CIRCULAR_SCOPE_ALL:
                return True
            if scope == CIRCULAR_SCOPE_USERS and user_id and audience_user_id == user_id:
                return True
            if scope == CIRCULAR_SCOPE_DEPARTMENT and department_id:
                if audience_department_id == department_id:
                    return True
            if scope == CIRCULAR_SCOPE_DIRECTORATE and directorate_ids:
                if audience_directorate_id in directorate_ids:
                    return True
        return False

    scope = normalize_circular_scope(getattr(row, "target_scope", None))
    if scope == CIRCULAR_SCOPE_ALL:
        return True
    if scope == CIRCULAR_SCOPE_DEPARTMENT:
        try:
            return int(row.target_department_id) == int(user.department_id)
        except (TypeError, ValueError):
            return False
    if scope == CIRCULAR_SCOPE_DIRECTORATE:
        try:
            return int(row.target_directorate_id) in user_directorate_ids(user)
        except (TypeError, ValueError):
            return False
    return False


def circular_recipient_user_ids(row: PortalCircular) -> list[int]:
    """Resolve the exact internal recipients for a circular audience."""
    if not bool(getattr(row, "is_active", True)):
        return []

    query = db.session.query(User.id)

    audiences = _circular_audience_rows(row)
    if audiences:
        recipient_ids: set[int] = set()
        for audience in audiences:
            scope = normalize_circular_scope(getattr(audience, "scope_type", None))
            if scope == CIRCULAR_SCOPE_ALL:
                recipient_ids.update(int(user_id) for (user_id,) in query.all() if user_id)
                continue
            if scope == CIRCULAR_SCOPE_USERS:
                try:
                    user_id = int(audience.target_user_id)
                except (TypeError, ValueError):
                    continue
                if user_id:
                    recipient_ids.add(user_id)
                continue
            if scope == CIRCULAR_SCOPE_DEPARTMENT:
                try:
                    target_id = int(audience.target_department_id)
                except (TypeError, ValueError):
                    continue
                recipient_ids.update(
                    int(user_id)
                    for (user_id,) in query.filter(User.department_id == target_id).all()
                    if user_id
                )
                continue
            if scope == CIRCULAR_SCOPE_DIRECTORATE:
                try:
                    target_id = int(audience.target_directorate_id)
                except (TypeError, ValueError):
                    continue
                department_ids = select(Department.id).where(Department.directorate_id == target_id)
                recipient_ids.update(
                    int(user_id)
                    for (user_id,) in query.filter(
                        or_(
                            User.directorate_id == target_id,
                            User.department_id.in_(department_ids),
                        )
                    ).all()
                    if user_id
                )
        return sorted(recipient_ids)

    scope = normalize_circular_scope(getattr(row, "target_scope", None))

    if scope == CIRCULAR_SCOPE_ALL:
        pass
    elif scope == CIRCULAR_SCOPE_DEPARTMENT:
        try:
            target_id = int(row.target_department_id)
        except (TypeError, ValueError):
            return []
        query = query.filter(User.department_id == target_id)
    elif scope == CIRCULAR_SCOPE_DIRECTORATE:
        try:
            target_id = int(row.target_directorate_id)
        except (TypeError, ValueError):
            return []
        department_ids = select(Department.id).where(Department.directorate_id == target_id)
        query = query.filter(
            or_(
                User.directorate_id == target_id,
                User.department_id.in_(department_ids),
            )
        )
    else:
        return []

    return sorted({int(user_id) for (user_id,) in query.all() if user_id})
