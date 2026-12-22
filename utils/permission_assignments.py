"""Resolve users granted a permission directly or through an assigned role.

This deliberately reads explicit permission assignments instead of
``User.has_perm`` so built-in administrator bypasses do not become workflow
recipients or approvers by accident.
"""

from extensions import db
from models import Role, RolePermission, User, UserPermission
from utils.role_codes import canonical_role_key


def permission_user_ids(permission: str, *, exclude_user_id: int | None = None) -> list[int]:
    key = (permission or "").strip().upper()
    if not key:
        return []

    user_ids = {
        int(user_id)
        for (user_id,) in (
            db.session.query(UserPermission.user_id)
            .filter(db.func.upper(UserPermission.key) == key)
            .filter(UserPermission.is_allowed.is_(True))
            .all()
        )
        if user_id
    }

    granted_role_keys = {
        canonical_role_key(role)
        for (role,) in (
            db.session.query(RolePermission.role)
            .filter(db.func.upper(RolePermission.permission) == key)
            .all()
        )
        if canonical_role_key(role)
    }
    if granted_role_keys:
        for role in Role.query.all():
            role_keys = {
                canonical_role_key(value)
                for value in (role.code, role.name_ar, role.name_en)
                if canonical_role_key(value)
            }
            if role_keys & granted_role_keys:
                granted_role_keys.update(role_keys)

        user_ids.update(
            int(user_id)
            for user_id, user_role in db.session.query(User.id, User.role).all()
            if user_id and canonical_role_key(user_role) in granted_role_keys
        )

    if exclude_user_id:
        user_ids.discard(int(exclude_user_id))
    return sorted(user_ids)


def user_has_explicit_permission(user, permission: str) -> bool:
    try:
        user_id = int(getattr(user, "id", 0) or 0)
    except (TypeError, ValueError):
        return False
    return bool(user_id and user_id in permission_user_ids(permission))
