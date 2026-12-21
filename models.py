from datetime import datetime, timedelta
import json
import secrets
import unicodedata

from extensions import db
from utils.role_codes import canonical_role_key, role_storage_variants, roles_equivalent
from werkzeug.security import generate_password_hash, check_password_hash
from flask_login import UserMixin
from sqlalchemy import event, func
from sqlalchemy.orm import Session, synonym


# ======================
# Roles (Master Data)
# ======================
class Role(db.Model):
    __tablename__ = "roles"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, index=True, nullable=False)
    name_ar = db.Column(db.String(200), nullable=True)
    name_en = db.Column(db.String(200), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def label(self):
        return (self.name_ar or self.name_en or self.code or "").strip() or self.code



# ======================
# Committees (Master Data)
# ======================
class Committee(db.Model):
    __tablename__ = "committees"

    id = db.Column(db.Integer, primary_key=True)
    name_ar = db.Column(db.String(255), nullable=False)
    name_en = db.Column(db.String(255), nullable=True)
    code = db.Column(db.String(50), nullable=True, index=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    assignees = db.relationship(
        "CommitteeAssignee",
        back_populates="committee",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="CommitteeAssignee.id",
    )

    @property
    def label(self):
        return (self.name_ar or self.name_en or self.code or f"Committee #{self.id}")


class CommitteeAssignee(db.Model):
    __tablename__ = "committee_assignees"

    id = db.Column(db.Integer, primary_key=True)

    committee_id = db.Column(db.Integer, db.ForeignKey("committees.id"), nullable=False, index=True)

    # USER or ROLE
    kind = db.Column(db.String(20), nullable=False)

    # When kind=USER
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    # When kind=ROLE
    role = db.Column(db.String(50), nullable=True, index=True)

    # CHAIR / SECRETARY / MEMBER (optional)
    member_role = db.Column(db.String(20), nullable=True)

    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    committee = db.relationship("Committee", back_populates="assignees")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")

    __table_args__ = (
        db.CheckConstraint("kind IN ('USER','ROLE')", name="ck_committee_assignee_kind"),
    )


# ======================
# Users
# ======================
def _selected_principal_for_current_account(user):
    """Return the selected principal when *user* is the real login account.

    Flask-Login deliberately remains bound to the technical executor so that
    auditing can retain it.  Permission and role checks, however, must be
    evaluated as the one identity the executor chose for this request.
    """
    try:
        from flask import has_request_context
        from flask_login import current_user
        from utils.permissions import (
            get_effective_user,
            is_delegated_identity_selected,
        )

        if not has_request_context() or not is_delegated_identity_selected():
            return None
        if not getattr(current_user, "is_authenticated", False):
            return None
        if int(getattr(user, "id", 0) or 0) != int(current_user.id):
            return None
        principal = get_effective_user()
        if principal is not None and int(principal.id) != int(current_user.id):
            return principal
    except Exception:
        return None
    return None


def _normalize_role_for_comparison(value: str | None) -> str:
    """Normalize a stored role value for safe code/label comparisons."""
    text = (value or "").strip().upper().replace("-", "_").replace(" ", "_")
    try:
        text = unicodedata.normalize("NFKC", text)
        text = "".join(character for character in text if (character.isalnum() or character == "_"))
    except Exception:
        pass
    return text


def _resolved_role_for_comparison(raw_role: str | None) -> str:
    """Resolve one stored role label to its canonical code once per request.

    The global navigation and approval screens perform many role checks for a
    regular account.  Repeating the same ``Role`` lookup for every check
    caused an avoidable N+1 query pattern, while administrator accounts often
    bypassed those checks.  The cached value only lives for the active request
    so permission or role changes are visible on the next request.
    """
    raw = (raw_role or "").strip()
    if not raw:
        return ""

    cache = _request_authorization_cache("_resolved_role_comparison_cache")
    if cache is not None and raw in cache:
        return cache[raw]

    resolved = _normalize_role_for_comparison(raw)
    try:
        # Match a code first.  Older installations may instead store either
        # display label, which is handled by the second lookup.
        role_row = Role.query.filter(func.upper(Role.code) == resolved).first()
        if not role_row:
            role_row = Role.query.filter(
                (Role.name_ar == raw) | (func.lower(Role.name_en) == raw.lower())
            ).first()
        if role_row and (role_row.code or "").strip():
            resolved = _normalize_role_for_comparison(role_row.code)
    except Exception:
        pass

    # Preserve the defensive aliases already supported by ``has_role``.
    try:
        raw_lower = raw.lower()
        if (("سوبر" in raw) and ("أدمن" in raw or "ادمن" in raw)) or (
            "super" in raw_lower and "admin" in raw_lower
        ):
            resolved = "SUPER_ADMIN"
        if ("SUPER" in resolved and "ADMIN" in resolved) or (
            "SYSTEM" in resolved and "ADMIN" in resolved
        ):
            resolved = "SUPER_ADMIN"
        if raw_lower in {
            "root", "superuser", "sysadmin", "systemadmin", "system_admin",
            "administrator", "admin_root",
        }:
            resolved = "SUPER_ADMIN"
        if ("مدير" in raw and "نظام" in raw) and any(
            marker in raw for marker in ("أعلى", "اعلى", "عليا", "الاعلى", "الأعلى")
        ):
            resolved = "SUPER_ADMIN"
    except Exception:
        pass

    if cache is not None:
        cache[raw] = resolved
    return resolved


def _request_authorization_cache(name: str) -> dict | None:
    """Return one request-local authorization cache when Flask is active.

    Permission checks are used throughout the navigation shell, which is
    rendered twice on desktop layouts (sidebar + off-canvas).  Keeping the
    final answers only for the current request avoids repeated role/alias
    work without hiding a permission change from the next page load.
    """
    try:
        from flask import g, has_request_context, request

        if not has_request_context():
            return None
        request_marker = request._get_current_object()
        markers = getattr(g, "_authorization_cache_request_markers", None)
        if markers is None:
            markers = {}
            g._authorization_cache_request_markers = markers
        cache = getattr(g, name, None)
        if cache is None or markers.get(name) is not request_marker:
            cache = {}
            setattr(g, name, cache)
            markers[name] = request_marker
        return cache
    except Exception:
        return None


def _request_authorization_cache_key(user, value: str) -> tuple[int, str] | None:
    try:
        user_id = int(getattr(user, "id", 0) or 0)
    except (TypeError, ValueError):
        return None
    return (user_id, value) if user_id else None


class User(db.Model, UserMixin):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    # Login identifier.  It starts as the email address for legacy accounts,
    # but remains independent so an account can work without an email address.
    username = db.Column(db.String(255), unique=True, index=True, nullable=True)
    email = db.Column(db.String(255), unique=True, index=True)
    name = db.Column(db.String(200), nullable=True)
    job_title = db.Column(db.String(200), nullable=True)
    avatar_filename = db.Column(db.String(255), nullable=True)  # profile photo
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(50), index=True)
    department_id = db.Column(db.Integer, nullable=True)
    # Optional explicit directorate assignment (useful for directorate heads)
    # If NULL, directorate is derived from department_id.
    directorate_id = db.Column(db.Integer, nullable=True, index=True)
    # Optional explicit Unit/Section/Division assignment (for richer org structure)
    unit_id = db.Column(db.Integer, db.ForeignKey("units.id"), nullable=True, index=True)
    section_id = db.Column(db.Integer, db.ForeignKey("sections.id"), nullable=True, index=True)
    division_id = db.Column(db.Integer, db.ForeignKey("divisions.id"), nullable=True, index=True)
    org_node_id = db.Column(db.Integer, db.ForeignKey("org_nodes.id"), nullable=True, index=True)

    # Last successful login tracking (Portal HR report)
    last_login_success_at = db.Column(db.DateTime, nullable=True, index=True)
    last_login_success_ip = db.Column(db.String(64), nullable=True)
    last_login_success_ua = db.Column(db.String(255), nullable=True)
    permissions = db.relationship(
        "UserPermission",
        backref="user",
        lazy="selectin",
        cascade="all, delete-orphan"
    )

    # Portal HR: EmployeeFile has (user_id) + (updated_by_id) FKs to users.
    # Defining this explicitly avoids AmbiguousForeignKeysError for the reverse join.
    employee_file = db.relationship(
        "EmployeeFile",
        uselist=False,
        foreign_keys="EmployeeFile.user_id",
        back_populates="user",
        lazy="selectin",
        cascade="all, delete-orphan",
        single_parent=True,
        passive_deletes=True,
    )

    def has_perm(self, key: str) -> bool:
        """Permission check with CRUD support + backward compatibility.

        Supported patterns:
          - <MODULE>_<ACTION> where ACTION in {READ, CREATE, UPDATE, DELETE}
          - Legacy: <MODULE>_MANAGE

        Backward compatibility rules:
          - If user has <MODULE>_MANAGE → all CRUD actions are allowed.
          - If user has all four CRUD actions → <MODULE>_MANAGE is treated as allowed.
        """

        key = (key or "").strip().upper()

        # The technical login account stays available in flask.g for audit,
        # but a selected delegated context is a single working identity.
        principal = _selected_principal_for_current_account(self)
        if principal is not None:
            return bool(principal.has_perm(key))

        result_cache = _request_authorization_cache("_permission_result_cache")
        cache_key = _request_authorization_cache_key(self, key)
        if result_cache is not None and cache_key is not None and cache_key in result_cache:
            return bool(result_cache[cache_key])

        def _cache_result(value: bool) -> bool:
            result = bool(value)
            if result_cache is not None and cache_key is not None:
                result_cache[cache_key] = result
            return result

        # SUPER/ADMIN can do everything (robust against naming variations), even if delegation is active.
        try:
            role_raw = (getattr(self, "role", "") or "").strip().upper().replace("-", "_").replace(" ", "_")
            role_raw = unicodedata.normalize("NFKC", role_raw)
            role_raw = "".join(ch for ch in role_raw if (ch.isalnum() or ch == "_"))
            if role_raw.startswith("SUPER"):
                return _cache_result(True)
            if role_raw in ("ADMIN",):
                return _cache_result(True)
        except Exception:
            pass

        if not key:
            return _cache_result(False)

        if key == "HR_PAYSLIP_VIEW":
            return _cache_result(True)

        def _eval(perms_list) -> bool:
            if key in perms_list:
                return True
            actions = ("READ", "CREATE", "UPDATE", "DELETE")
            for act in actions:
                suffix = "_" + act
                if key.endswith(suffix):
                    base = key[: -len(suffix)]
                    return f"{base}_MANAGE" in perms_list
            if key.endswith("_MANAGE"):
                base = key[: -len("_MANAGE")]
                return all(f"{base}_{act}" in perms_list for act in actions)
            return False

        role_raw = (getattr(self, "role", "") or "").strip()
        effective_permission_cache = _request_authorization_cache(
            "_effective_permission_keys"
        )
        effective_cache_key = (
            (cache_key[0], role_raw)
            if effective_permission_cache is not None and cache_key is not None
            else None
        )
        effective_permissions = (
            effective_permission_cache.get(effective_cache_key)
            if effective_permission_cache is not None and effective_cache_key is not None
            else None
        )
        if effective_permissions is not None:
            return _cache_result(_eval(effective_permissions))

        perms = [
            (p.key or "").strip().upper()
            for p in (self.permissions or [])
            if getattr(p, "is_allowed", False)
        ]

        # Merge ROLE permissions (RolePermission) so role-based permissions are honored
        # This keeps template checks (current_user.has_perm) and perm_required consistent with /admin/permissions.
        try:
            role = role_raw.lower()
            if role:
                role_variants = role_storage_variants(role_raw) or {role}
                role_cache_key = canonical_role_key(role_raw) or role
                role_permission_cache = _request_authorization_cache("_role_permission_keys")

                role_perms = (
                    role_permission_cache.get(role_cache_key)
                    if role_permission_cache is not None
                    else None
                )
                if role_perms is None:
                    role_rows = (
                        RolePermission.query
                        .filter(func.lower(RolePermission.role).in_(sorted(role_variants)))
                        .all()
                    )
                    if not role_rows:
                        try:
                            resolved_role = (
                                Role.query
                                .filter(func.lower(Role.code) == role)
                                .first()
                            )
                            if not resolved_role and role_raw:
                                resolved_role = (
                                    Role.query
                                    .filter(func.lower(Role.name_en) == role)
                                    .first()
                                )
                            if not resolved_role and role_raw:
                                resolved_role = Role.query.filter(Role.name_ar == role_raw).first()
                            if resolved_role and (resolved_role.code or "").strip():
                                resolved_variants = role_storage_variants(resolved_role.code)
                                if resolved_variants and not resolved_variants.issubset(role_variants):
                                    role_variants.update(resolved_variants)
                                    role_rows = (
                                        RolePermission.query
                                        .filter(func.lower(RolePermission.role).in_(sorted(role_variants)))
                                        .all()
                                    )
                        except Exception:
                            pass
                    role_perms = tuple(
                        (role_permission.permission or "").strip().upper()
                        for role_permission in role_rows
                    )
                    if role_permission_cache is not None:
                        role_permission_cache[role_cache_key] = role_perms

                if role_perms:
                    perms = list(set(perms + list(role_perms)))
        except Exception:
            pass
        # Backward-compatibility aliases for Portal permissions (old keys -> new CRUD-like keys)
        try:
            from portal.perm_defs import ALIASES as _PORTAL_ALIASES
            _extra = []
            for _k in list(perms):
                _alias = _PORTAL_ALIASES.get(_k)
                if _alias and _alias not in perms:
                    _extra.append(_alias)
            if _extra:
                perms = list(set(perms + _extra))
        except Exception:
            pass
        # Implicit READ: إذا امتلك المستخدم CREATE/UPDATE/DELETE/EXPORT لموديول ما، اعتبر READ متاحًا أيضًا
        try:
            _derived = []
            for _k in list(perms):
                for _suffix in ("_CREATE", "_UPDATE", "_DELETE", "_EXPORT"):
                    if _k.endswith(_suffix):
                        _base = _k[: -len(_suffix)]
                        _read = f"{_base}_READ"
                        if _read not in perms:
                            _derived.append(_read)
            if _derived:
                perms = list(set(perms + _derived))
        except Exception:
            pass

        effective_permissions = frozenset(perms)
        if effective_permission_cache is not None and effective_cache_key is not None:
            effective_permission_cache[effective_cache_key] = effective_permissions
        return _cache_result(_eval(effective_permissions))

    def has_role(self, role_name):
        """Return True if the user has the given role.

        Robustness:
        - Some deployments store User.role as Role.code (e.g., SUPER_ADMIN)
        - Others may store the Arabic/English display name (Role.name_ar / Role.name_en)
        This method resolves to the Role.code when possible.

        Compatibility notes:
        - SUPERADMIN and SUPER_ADMIN are treated the same.
        - SUPERADMIN inherits ADMIN privileges.
        """

        principal = _selected_principal_for_current_account(self)
        if principal is not None:
            return bool(principal.has_role(role_name))

        want = _normalize_role_for_comparison(role_name)
        if not want:
            return False

        raw = (self.role or "").strip()
        if not raw:
            return False

        mine = _resolved_role_for_comparison(raw)

        # SUPERADMIN synonyms
        if mine in ("SUPERADMIN", "SUPER_ADMIN") and want in ("SUPERADMIN", "SUPER_ADMIN"):
            return True

        # SUPERADMIN inherits ADMIN
        if mine in ("SUPERADMIN", "SUPER_ADMIN") and want == "ADMIN":
            return True

        # Direct match
        if mine == want or roles_equivalent(mine, want):
            return True

        return False

    def has_role_perm(self, permission: str) -> bool:
        """Role-based permissions (RolePermission table).

        - ADMIN (and SUPER_ADMIN via has_role('ADMIN')) always allowed.
        - Otherwise: checks RolePermission where role matches current user's role (case-insensitive)
          and permission matches (case-insensitive stored as upper).
        """
        principal = _selected_principal_for_current_account(self)
        if principal is not None:
            return bool(principal.has_role_perm(permission))

        perm = (permission or "").strip().upper()
        result_cache = _request_authorization_cache("_role_permission_result_cache")
        cache_key = _request_authorization_cache_key(self, perm)
        if result_cache is not None and cache_key is not None and cache_key in result_cache:
            return bool(result_cache[cache_key])

        def _cache_result(value: bool) -> bool:
            result = bool(value)
            if result_cache is not None and cache_key is not None:
                result_cache[cache_key] = result
            return result

        # SUPERADMIN can do everything
        if self.has_role("SUPERADMIN") or self.has_role("SUPER_ADMIN"):
            return _cache_result(True)

        # ADMIN: system-wide (highest) access.
        if self.has_role("ADMIN"):
            return _cache_result(True)

        if not perm:
            return _cache_result(False)

        raw_role = (self.role or "").strip()
        if not raw_role:
            return _cache_result(False)

        role_norm = _resolved_role_for_comparison(raw_role)
        role_variants = role_storage_variants(role_norm or raw_role)
        if not role_variants:
            return _cache_result(False)

        return _cache_result(
            RolePermission.query
            .filter(func.lower(RolePermission.role).in_(sorted(role_variants)))
            .filter(func.upper(RolePermission.permission) == perm)
            .first()
            is not None
        )


    @property
    def full_name(self):
        return (self.name or "").strip() or self.username or self.email or f"User #{self.id}"

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def unread_notifications_count(self):
        # يتم تنفيذها وقت الاستدعاء، فمسموح حتى لو Notification أسفل الملف
        return Notification.query.filter_by(
            user_id=self.id,
            is_read=False,
            is_visible=True,
        ).count()


@event.listens_for(User, "before_insert")
def _default_username_from_email(mapper, connection, target):
    """Keep programmatic user creation compatible with the new login field."""
    username = str(getattr(target, "username", "") or "").strip()
    email = str(getattr(target, "email", "") or "").strip()
    if not username and email:
        target.username = email


class UserPresence(db.Model):
    """Latest browser heartbeat for determining who is currently online."""

    __tablename__ = "user_presence"

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    last_seen_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        nullable=False,
        index=True,
    )
    last_path = db.Column(db.String(500), nullable=True)


# ======================
# Workflow Core
# ======================

# ======================
# Delegations (تفويض الصلاحيات)
# ======================
class Delegation(db.Model):
    __tablename__ = "delegations"

    __table_args__ = (
        db.Index("ix_delegations_to_active_window", "to_user_id", "is_active", "starts_at", "expires_at"),
        db.Index("ix_delegations_from_active_window", "from_user_id", "is_active", "starts_at", "expires_at"),
    )

    id = db.Column(db.Integer, primary_key=True)

    # Delegator (الأصيل) -> Delegatee (المفوّض إليه)
    from_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    to_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    starts_at = db.Column(db.DateTime, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)

    # "is_active" هنا تعني: لم يتم إلغاء التفويض (حتى لو انتهت المدة)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    note = db.Column(db.Text, nullable=True)

    from_user = db.relationship("User", foreign_keys=[from_user_id], lazy="joined")
    to_user = db.relationship("User", foreign_keys=[to_user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    @property
    def is_effective_now(self) -> bool:
        if not self.is_active:
            return False
        now = datetime.now()
        return self.starts_at <= now <= self.expires_at

    def __repr__(self) -> str:
        return f"<Delegation id={self.id} from={self.from_user_id} to={self.to_user_id} active={self.is_active}>"


# ======================
# Acting permissions and formal delegations
# ======================
class ActingPermission(db.Model):
    """A scoped operational permission exercised by another user.

    This table is deliberately separate from :class:`Delegation` and from
    ``formal_delegations``.  An acting permission does not transfer the
    principal's account or administrative authority; it only grants the
    explicitly selected operational actions for a bounded scope and period.

    ``created_by`` and ``revoked_by`` keep the proposal's column names while
    the ``*_id`` attributes follow the naming convention used by the rest of
    this application.  The aliases make both forms convenient for callers.
    """

    __tablename__ = "acting_permissions"

    __table_args__ = (
        db.Index(
            "ix_acting_permissions_actor_window",
            "acting_user_id",
            "status",
            "start_at",
            "end_at",
        ),
        db.Index(
            "ix_acting_permissions_principal_window",
            "principal_user_id",
            "status",
            "start_at",
            "end_at",
        ),
        db.CheckConstraint(
            "principal_user_id <> acting_user_id",
            name="ck_acting_permissions_not_self",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)

    principal_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False,
        index=True,
    )
    acting_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False,
        index=True,
    )

    # Module and scope are intentionally string based.  The application has
    # several module families and some installations use numeric IDs while
    # others use stable codes (CORR, HR, INVENTORY, ...).
    module_id = db.Column(db.String(120), nullable=True, index=True)
    module_name = db.Column(db.String(120), nullable=True)
    scope_type = db.Column(db.String(50), nullable=True, default="ALL", index=True)
    scope_id = db.Column(db.String(255), nullable=True)
    transaction_type = db.Column(db.String(120), nullable=True, index=True)
    request_type = db.Column(db.String(120), nullable=True, index=True)

    # Operational actions.  Approval is retained as an explicit, disabled-by-
    # default field for compatibility with old forms, but the authorization
    # service never treats it as a formal delegation.
    can_view = db.Column(db.Boolean, nullable=False, default=False)
    can_create = db.Column(db.Boolean, nullable=False, default=False)
    can_edit = db.Column(db.Boolean, nullable=False, default=False)
    can_forward = db.Column(db.Boolean, nullable=False, default=False)
    can_follow_up = db.Column(db.Boolean, nullable=False, default=False)
    can_reject = db.Column(db.Boolean, nullable=False, default=False)
    can_cancel = db.Column(db.Boolean, nullable=False, default=False)
    can_close = db.Column(db.Boolean, nullable=False, default=False)
    can_reopen = db.Column(db.Boolean, nullable=False, default=False)
    can_approve = db.Column(db.Boolean, nullable=False, default=False)

    start_at = db.Column(db.DateTime, nullable=False, index=True)
    end_at = db.Column(db.DateTime, nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="ACTIVE", index=True)

    reason = db.Column(db.Text, nullable=True)
    reference_number = db.Column(db.String(120), nullable=True)
    notes = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(
        "created_by",
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True,
        index=True,
    )
    created_by = synonym("created_by_id")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    revoked_by_id = db.Column(
        "revoked_by",
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True,
        index=True,
    )
    revoked_by = synonym("revoked_by_id")
    revoked_at = db.Column(db.DateTime, nullable=True)

    principal_user = db.relationship("User", foreign_keys=[principal_user_id], lazy="joined")
    acting_user = db.relationship("User", foreign_keys=[acting_user_id], lazy="joined")
    created_by_user = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    revoked_by_user = db.relationship("User", foreign_keys=[revoked_by_id], lazy="joined")

    @property
    def principal(self):
        return self.principal_user

    @property
    def actor(self):
        return self.acting_user

    @property
    def starts_at(self):
        """Backward-compatible alias used by older date-picker code."""
        return self.start_at

    @starts_at.setter
    def starts_at(self, value):
        self.start_at = value

    @property
    def expires_at(self):
        """Backward-compatible alias used by older date-picker code."""
        return self.end_at

    @expires_at.setter
    def expires_at(self, value):
        self.end_at = value

    @property
    def is_active(self) -> bool:
        return (self.status or "").strip().upper() == "ACTIVE"

    @is_active.setter
    def is_active(self, value):
        self.status = "ACTIVE" if value else "REVOKED"

    def is_effective_at(self, at=None) -> bool:
        at = at or datetime.utcnow()
        return bool(
            self.is_active
            and self.start_at
            and self.end_at
            and self.start_at <= at <= self.end_at
        )

    @property
    def is_effective_now(self) -> bool:
        return self.is_effective_at()

    def __repr__(self) -> str:
        return (
            f"<ActingPermission id={self.id} principal={self.principal_user_id} "
            f"actor={self.acting_user_id} status={self.status}>"
        )


class FormalDelegation(db.Model):
    """A legally/administratively supported delegation.

    Formal delegations are never inferred from an acting permission.  A
    caller must select a valid row and the authorization service validates its
    type, scope, dates and reference before allowing a delegated action.
    """

    __tablename__ = "formal_delegations"

    __table_args__ = (
        db.Index(
            "ix_formal_delegations_delegate_window",
            "delegate_user_id",
            "status",
            "start_at",
            "end_at",
        ),
        db.Index(
            "ix_formal_delegations_delegator_window",
            "delegator_user_id",
            "status",
            "start_at",
            "end_at",
        ),
        db.CheckConstraint(
            "delegator_user_id <> delegate_user_id",
            name="ck_formal_delegations_not_self",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)

    delegator_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False,
        index=True,
    )
    delegate_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False,
        index=True,
    )

    delegation_type = db.Column(db.String(80), nullable=False, index=True)
    module_id = db.Column(db.String(120), nullable=True, index=True)
    module_name = db.Column(db.String(120), nullable=True)
    scope_type = db.Column(db.String(50), nullable=True, default="ALL", index=True)
    scope_id = db.Column(db.String(255), nullable=True)
    transaction_type = db.Column(db.String(120), nullable=True, index=True)
    request_type = db.Column(db.String(120), nullable=True, index=True)

    legal_reference = db.Column(db.Text, nullable=True)
    decision_number = db.Column(db.String(120), nullable=True, index=True)
    decision_date = db.Column(db.Date, nullable=True)
    issuing_authority = db.Column(db.String(255), nullable=True)
    attachment_id = db.Column(
        db.Integer,
        db.ForeignKey("archived_file.id"),
        nullable=True,
        index=True,
    )

    start_at = db.Column(db.DateTime, nullable=False, index=True)
    end_at = db.Column(db.DateTime, nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="ACTIVE", index=True)
    notes = db.Column(db.Text, nullable=True)
    allow_redelegation = db.Column(db.Boolean, nullable=False, default=False)

    created_by_id = db.Column(
        "created_by",
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True,
        index=True,
    )
    created_by = synonym("created_by_id")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    revoked_by_id = db.Column(
        "revoked_by",
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True,
        index=True,
    )
    revoked_by = synonym("revoked_by_id")
    revoked_at = db.Column(db.DateTime, nullable=True)

    delegator_user = db.relationship("User", foreign_keys=[delegator_user_id], lazy="joined")
    delegate_user = db.relationship("User", foreign_keys=[delegate_user_id], lazy="joined")
    created_by_user = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    revoked_by_user = db.relationship("User", foreign_keys=[revoked_by_id], lazy="joined")
    attachment = db.relationship("ArchivedFile", foreign_keys=[attachment_id], lazy="joined")

    # Common aliases used by the legacy delegation screens and API payloads.
    from_user_id = synonym("delegator_user_id")
    to_user_id = synonym("delegate_user_id")

    @property
    def from_user(self):
        return self.delegator_user

    @property
    def to_user(self):
        return self.delegate_user

    @property
    def starts_at(self):
        return self.start_at

    @starts_at.setter
    def starts_at(self, value):
        self.start_at = value

    @property
    def expires_at(self):
        return self.end_at

    @expires_at.setter
    def expires_at(self, value):
        self.end_at = value

    @property
    def is_active(self) -> bool:
        return (self.status or "").strip().upper() == "ACTIVE"

    @is_active.setter
    def is_active(self, value):
        self.status = "ACTIVE" if value else "REVOKED"

    @property
    def reference_number(self):
        return self.decision_number

    @reference_number.setter
    def reference_number(self, value):
        self.decision_number = value

    def is_effective_at(self, at=None) -> bool:
        at = at or datetime.utcnow()
        return bool(
            self.is_active
            and self.start_at
            and self.end_at
            and self.start_at <= at <= self.end_at
        )

    @property
    def is_effective_now(self) -> bool:
        return self.is_effective_at()

    def __repr__(self) -> str:
        return (
            f"<FormalDelegation id={self.id} delegator={self.delegator_user_id} "
            f"delegate={self.delegate_user_id} type={self.delegation_type}>"
        )

class WorkflowRequest(db.Model):
    # NOTE: no __tablename__ => default table name will be "workflow_request"
    id = db.Column(db.Integer, primary_key=True)

    title = db.Column(db.String(200))
    description = db.Column(db.Text)
    status = db.Column(db.String(50))
    priority = db.Column(
        db.String(20), nullable=False, default="NORMAL", index=True
    )

    requester_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    requester = db.relationship("User", backref="requests")

    # Confidential correspondence keeps its security classification after it
    # is handed off to Workflow.  The source reference lets every workflow and
    # archive access check consult the correspondence ACL as the single source
    # of truth, including later changes made by the correspondence creator.
    confidentiality = db.Column(
        db.String(20), nullable=False, default="NORMAL", index=True
    )
    source_corr_kind = db.Column(db.String(10), nullable=True, index=True)
    source_corr_id = db.Column(db.Integer, nullable=True, index=True)

    # A correspondence can receive more replies after its original workflow
    # has finished (or while it is still in progress).  Each reply starts a
    # new workflow request, but the requests remain grouped under the same
    # parent path so the UI can present them as coloured cycles/tabs without
    # reopening or resetting an older cycle.
    parent_request_id = db.Column(
        db.Integer,
        db.ForeignKey("workflow_request.id"),
        nullable=True,
        index=True,
    )
    cycle_number = db.Column(db.Integer, nullable=False, default=1, index=True)
    cycle_color = db.Column(db.String(30), nullable=True)
    cycle_opened_at = db.Column(db.DateTime, nullable=True, index=True)

    parent_request = db.relationship(
        "WorkflowRequest",
        remote_side=[id],
        backref=db.backref(
            "child_cycles",
            lazy="selectin",
            order_by="WorkflowRequest.cycle_number",
        ),
    )

    # Request Type (optional)
    request_type_id = db.Column(db.Integer, db.ForeignKey("request_types.id"), nullable=True)
    request_type = db.relationship("RequestType")

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    is_escalated = db.Column(db.Boolean, default=False)
    escalated_at = db.Column(db.DateTime, nullable=True)

    current_role = db.Column(db.String(50), default="dept_head")

    # Runtime instance (مسار منفّذ فعلياً)
    workflow_instance = db.relationship(
        "WorkflowInstance",
        backref="request",
        uselist=False
    )

    # Attachments linking to archive
    attachments = db.relationship(
        "RequestAttachment",
        backref="request",
        cascade="all, delete-orphan"
    )

    __table_args__ = (
        db.Index(
            "ix_workflow_request_source_corr",
            "source_corr_kind",
            "source_corr_id",
        ),
        db.Index("ix_workflow_request_status_id", "status", "id"),
        db.Index("ix_workflow_request_created_id", "created_at", "id"),
    )


class UserCalendarEvent(db.Model):
    """A private calendar entry, optionally linked to one workflow request.

    Meetings and their follow-up tasks deliberately remain in their existing
    tables.  The calendar screen reads those sources directly, avoiding a
    duplicate event row for every meeting participant.
    """

    __tablename__ = "user_calendar_events"
    __table_args__ = (
        db.Index(
            "ix_user_calendar_events_owner_start",
            "owner_user_id",
            "start_at",
        ),
        db.Index(
            "ix_user_calendar_events_workflow",
            "workflow_request_id",
            "workflow_step_order",
        ),
        db.Index(
            "ix_user_calendar_events_reminder",
            "start_at",
            "reminder_sent_for_start_at",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    owner_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=True)
    event_type = db.Column(db.String(30), nullable=False, default="PERSONAL")
    start_at = db.Column(db.DateTime, nullable=False)
    end_at = db.Column(db.DateTime, nullable=True)
    all_day = db.Column(db.Boolean, nullable=False, default=False)
    # ``None`` explicitly disables a reminder.  The default is one day before
    # the event, while ``reminder_sent_for_start_at`` lets a rescheduled event
    # become eligible for one new reminder without duplicating the old one.
    reminder_minutes_before = db.Column(db.Integer, nullable=True, default=1440)
    reminder_sent_at = db.Column(db.DateTime, nullable=True)
    reminder_sent_for_start_at = db.Column(db.DateTime, nullable=True)

    # A linked workflow entry remains a personal calendar item: changing or
    # removing it never changes the workflow itself.
    workflow_request_id = db.Column(
        db.Integer,
        db.ForeignKey("workflow_request.id", ondelete="SET NULL"),
        nullable=True,
    )
    workflow_step_order = db.Column(db.Integer, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )

    owner = db.relationship("User", foreign_keys=[owner_user_id], lazy="joined")
    workflow_request = db.relationship(
        "WorkflowRequest",
        foreign_keys=[workflow_request_id],
        lazy="joined",
    )


class Approval(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("workflow_request.id"))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))

    action = db.Column(db.String(20))
    note = db.Column(db.Text)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class AuditLog(db.Model):
    __tablename__ = "audit_log"
    __table_args__ = (
        db.Index("ix_audit_request_created", "request_id", "created_at"),
        db.Index(
            "ix_audit_request_action_target",
            "request_id",
            "action",
            "target_type",
            "target_id",
        ),
        db.Index(
            "ix_audit_target_action_request",
            "target_type",
            "target_id",
            "action",
            "request_id",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)

    request_id = db.Column(db.Integer, db.ForeignKey("workflow_request.id"))

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True
    )

    # Delegation context (when an action is performed by a delegatee on behalf of another user)
    on_behalf_of_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    delegation_id = db.Column(db.Integer, db.ForeignKey("delegations.id"), nullable=True)

    # Canonical execution identity fields.  ``user_id`` and
    # ``on_behalf_of_id`` remain for compatibility with existing log readers.
    actual_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    acting_for_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    acting_permission_id = db.Column(
        db.Integer,
        db.ForeignKey("acting_permissions.id"),
        nullable=True,
        index=True,
    )
    formal_delegation_id = db.Column(
        db.Integer,
        db.ForeignKey("formal_delegations.id"),
        nullable=True,
        index=True,
    )
    execution_context = db.Column(db.String(30), nullable=True, default="SELF", index=True)
    action_type = db.Column(db.String(100), nullable=True, index=True)
    module_name = db.Column(db.String(120), nullable=True, index=True)
    object_type = db.Column(db.String(80), nullable=True, index=True)
    object_id = db.Column(db.Integer, nullable=True, index=True)
    ip_address = db.Column(db.String(64), nullable=True)
    user_agent = db.Column(db.String(500), nullable=True)

    note = db.Column(db.Text, nullable=True)
    action = db.Column(db.String(100), nullable=False)

    old_status = db.Column(db.String(50))
    new_status = db.Column(db.String(50))

    created_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        nullable=False,
        index=True
    )

    user = db.relationship("User", foreign_keys=[user_id])
    on_behalf_of_user = db.relationship("User", foreign_keys=[on_behalf_of_id], lazy="joined")
    actual_user = db.relationship("User", foreign_keys=[actual_user_id], lazy="joined")
    acting_for_user = db.relationship("User", foreign_keys=[acting_for_user_id], lazy="joined")
    delegation = db.relationship("Delegation", foreign_keys=[delegation_id], lazy="joined")
    acting_permission = db.relationship("ActingPermission", foreign_keys=[acting_permission_id], lazy="joined")
    formal_delegation = db.relationship("FormalDelegation", foreign_keys=[formal_delegation_id], lazy="joined")
    request = db.relationship("WorkflowRequest")

    # target reference (موجود عندك)
    target_type = db.Column(db.String(50))
    target_id = db.Column(db.Integer)


@event.listens_for(AuditLog, "before_insert")
def _populate_execution_audit_fields(mapper, connection, target):
    """Fill canonical execution metadata for ORM-created audit rows.

    Domain modules still create ``AuditLog`` with the historic fields.  This
    listener makes the new identity columns consistent without requiring a
    risky rewrite of every existing action path.  It only reads request-local
    context; background jobs continue to use the explicitly supplied actor.
    """
    if getattr(target, "action_type", None) is None:
        target.action_type = getattr(target, "action", None)
    if getattr(target, "object_type", None) is None:
        target.object_type = getattr(target, "target_type", None)
    if getattr(target, "object_id", None) is None:
        target.object_id = getattr(target, "target_id", None)

    try:
        from flask import g, has_request_context, request
        from flask_login import current_user

        if not has_request_context():
            if getattr(target, "actual_user_id", None) is None:
                target.actual_user_id = getattr(target, "user_id", None)
            if getattr(target, "user_id", None) is None:
                target.user_id = getattr(target, "actual_user_id", None)
            return

        actual_id = getattr(current_user, "id", None) if getattr(current_user, "is_authenticated", False) else None
        context_actual_id = getattr(g, "actual_user_id", None) or actual_id
        # In a web request the logged-in account is the technical actor even
        # when a legacy caller populated ``user_id`` with the effective
        # principal.  Never let the displayed/effective identity replace it.
        if context_actual_id:
            target.actual_user_id = int(context_actual_id)
            target.user_id = int(context_actual_id)
        elif getattr(target, "actual_user_id", None) is None:
            target.actual_user_id = getattr(target, "user_id", None)
        elif getattr(target, "user_id", None) is None:
            target.user_id = getattr(target, "actual_user_id", None)

        # A selected legacy delegation is intentionally separate from the
        # scoped execution context.  It still needs the same canonical audit
        # identity, otherwise generic ORM inserts would expose the delegatee
        # as the public actor.
        legacy_delegation = getattr(g, "delegation", None)
        legacy_principal = getattr(g, "effective_user", None)
        legacy_principal_id = getattr(legacy_principal, "id", None) if legacy_delegation else None
        if legacy_principal_id and context_actual_id and int(legacy_principal_id) != int(context_actual_id):
            if getattr(target, "on_behalf_of_id", None) is None:
                target.on_behalf_of_id = int(legacy_principal_id)
            if getattr(target, "delegation_id", None) is None and getattr(legacy_delegation, "id", None):
                target.delegation_id = int(legacy_delegation.id)

        context_principal_id = getattr(g, "acting_for_user_id", None)
        if context_principal_id and context_actual_id and int(context_principal_id) == int(context_actual_id):
            context_principal_id = None
        acting_for_id = legacy_principal_id or context_principal_id
        acting_for_id = acting_for_id or getattr(target, "acting_for_user_id", None)
        acting_for_id = acting_for_id or getattr(target, "on_behalf_of_id", None)
        if acting_for_id and context_actual_id and int(acting_for_id) != int(context_actual_id):
            target.acting_for_user_id = int(acting_for_id)
            if getattr(target, "on_behalf_of_id", None) is None:
                target.on_behalf_of_id = int(acting_for_id)
        acting_permission_id = getattr(g, "acting_permission_id", None)
        if acting_permission_id and getattr(target, "acting_permission_id", None) is None:
            target.acting_permission_id = int(acting_permission_id)
        formal_delegation_id = getattr(g, "formal_delegation_id", None)
        if formal_delegation_id and getattr(target, "formal_delegation_id", None) is None:
            target.formal_delegation_id = int(formal_delegation_id)

        execution_context = getattr(g, "execution_context", None)
        if legacy_principal_id and context_actual_id and int(legacy_principal_id) != int(context_actual_id):
            execution_context = "ACTING"
        if (
            execution_context in (None, "SELF")
            and acting_for_id
            and context_actual_id
            and int(acting_for_id) != int(context_actual_id)
        ):
            execution_context = "ACTING"
        if execution_context:
            target.execution_context = execution_context
        elif getattr(target, "execution_context", None) is None:
            target.execution_context = "SELF"

        if getattr(target, "ip_address", None) is None:
            target.ip_address = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                                 or request.remote_addr or "")[:64] or None
        if getattr(target, "user_agent", None) is None:
            target.user_agent = (request.headers.get("User-Agent", "") or "")[:500] or None
    except Exception:
        # Audit metadata must never break the business operation.
        return


class SystemSetting(db.Model):
    __tablename__ = "system_setting"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.String(255), nullable=True)


# ======================
# Workflow quick endorsements
# ======================
class WorkflowQuickEndorsement(db.Model):
    """Prepared workflow comments, separated by their intended audience."""

    __tablename__ = "workflow_quick_endorsements"

    __table_args__ = (
        db.UniqueConstraint(
            "audience",
            "text",
            name="uq_workflow_quick_endorsements_audience_text",
        ),
        db.Index(
            "ix_workflow_quick_endorsements_audience_active_order",
            "audience",
            "is_active",
            "sort_order",
        ),
    )

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    # A wording may legitimately exist in both lists.  The audience keeps the
    # employee list independent from the Secretary-General list.
    audience = db.Column(
        db.String(20),
        nullable=False,
        default="SECRETARY",
        server_default="SECRETARY",
    )
    text = db.Column(db.String(160), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")


# ======================
# Portal Permission Presets (shortcuts)
# ======================
class PortalPermissionPreset(db.Model):
    __tablename__ = "portal_permission_preset"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    code = db.Column(db.String(50), unique=True, nullable=False)          # e.g. EMPLOYEE
    label = db.Column(db.String(120), nullable=False)                      # Arabic label
    category = db.Column(db.String(20), default="extra")                  # main / extra
    keys_json = db.Column(db.Text, nullable=False, default="[]")          # JSON list of permission keys
    sort_order = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)


# ======================
# Archive Models
# ======================
class ArchivedFile(db.Model):
    __tablename__ = "archived_file"

    id = db.Column(db.Integer, primary_key=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text)

    upload_date = db.Column(db.DateTime, default=datetime.utcnow)

    file_path = db.Column(db.String(500), nullable=False)
    mime_type = db.Column(db.String(100))
    file_size = db.Column(db.Integer)

    visibility = db.Column(db.String(30), default="owner")

    # Final deletion: hidden from everyone except SUPER_ADMIN (Super Trash)
    is_final_deleted = db.Column(db.Boolean, default=False)
    final_deleted_at = db.Column(db.DateTime)
    final_deleted_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    final_deleted_by_user = db.relationship(
        "User",
        foreign_keys=[final_deleted_by],
        backref="final_deleted_archived_files",
        lazy="joined"
    )

    owner_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False
    )

    deleted_by = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True
    )

    is_deleted = db.Column(db.Boolean, default=False)
    deleted_at = db.Column(db.DateTime)

    owner = db.relationship(
        "User",
        foreign_keys=[owner_id],
        backref="archived_files"
    )

    deleted_by_user = db.relationship(
        "User",
        foreign_keys=[deleted_by],
        backref="deleted_archived_files"
    )

    department_id = db.Column(db.Integer, nullable=True)
    is_signed = db.Column(db.Boolean, default=False)
    signed_at = db.Column(db.DateTime)

    signed_by = db.Column(db.Integer, db.ForeignKey("users.id"))

    @property
    def file_type(self):
        name = self.original_name or self.stored_name or ""
        if "." in name:
            ext = name.rsplit(".", 1)[1].upper()
            if ext == "JPEG":
                ext = "JPG"
            return ext
        if self.mime_type:
            mt = (self.mime_type or "").lower()
            if "pdf" in mt:
                return "PDF"
            if "png" in mt:
                return "PNG"
            if "jpeg" in mt or "jpg" in mt:
                return "JPG"
        return ""


class FilePermission(db.Model):
    __tablename__ = "file_permission"

    id = db.Column(db.Integer, primary_key=True)

    file_id = db.Column(
        db.Integer,
        db.ForeignKey("archived_file.id"),
        nullable=False
    )

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False
    )

    file = db.relationship(
        "ArchivedFile",
        backref="shared_with"   # list of FilePermission
    )

    # NOTE:
    # file_permission has TWO FKs to users (user_id, shared_by) so SQLAlchemy
    # needs an explicit foreign_keys to avoid AmbiguousForeignKeysError.
    user = db.relationship(
        "User",
        foreign_keys=[user_id],
        backref=db.backref(
            "shared_files",
            lazy="selectin",
            foreign_keys="FilePermission.user_id",
        ),
        lazy="joined",
    )

    can_download = db.Column(db.Boolean, default=True)
    can_share = db.Column(db.Boolean, default=False)
    delegated_by = db.Column(db.Integer, nullable=True)  # user_id
    shared_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    shared_by_user = db.relationship(
        "User",
        foreign_keys=[shared_by],
        lazy="joined"
    )
    expires_at = db.Column(db.DateTime, nullable=True)


# ======================
# Notifications
# ======================
class Notification(db.Model):
    # no __tablename__ => default is "notification"
    __table_args__ = (
        db.Index("ix_notification_user_read", "user_id", "is_read"),
        db.Index("ix_notification_created", "created_at"),
        db.Index("ix_notification_event_key", "event_key"),
        db.Index(
            "uq_notification_followup_reminder_event",
            "user_id",
            "event_key",
            "is_mirror",
            unique=True,
            sqlite_where=db.text("event_key LIKE 'followup-reminder:%'"),
            postgresql_where=db.text("event_key LIKE 'followup-reminder:%'"),
        ).ddl_if(dialect=("sqlite", "postgresql")),
        db.Index(
            "uq_notification_hr_request_event",
            "user_id",
            "event_key",
            "is_mirror",
            unique=True,
            sqlite_where=db.text("event_key LIKE 'hr-request:%'"),
            postgresql_where=db.text("event_key LIKE 'hr-request:%'"),
        ).ddl_if(dialect=("sqlite", "postgresql")),
        db.Index(
            "uq_notification_hr_deduction_event",
            "user_id",
            "event_key",
            "is_mirror",
            unique=True,
            sqlite_where=db.text("event_key LIKE 'hr-deduction:%'"),
            postgresql_where=db.text("event_key LIKE 'hr-deduction:%'"),
        ).ddl_if(dialect=("sqlite", "postgresql")),
        db.Index("ix_notification_user_mirror_read", "user_id", "is_mirror", "is_read"),
        db.Index("ix_notification_user_source_read", "user_id", "source", "is_read"),
        db.Index(
            "ix_notification_poll_unread",
            "user_id",
            "is_mirror",
            "is_visible",
            "is_read",
            "source",
        ),
        db.Index(
            "ix_notification_poll_latest",
            "user_id",
            "is_mirror",
            "is_visible",
            "id",
        ),
        db.Index(
            "ix_notification_admin_visible_users",
            "source",
            "is_mirror",
            "is_visible",
            "user_id",
        ),
        db.Index(
            "ix_notification_admin_user_latest",
            "user_id",
            "source",
            "is_mirror",
            "is_visible",
            "created_at",
            "id",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    message = db.Column(db.String(255))
    is_read = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    type = db.Column(db.String(50), default="INFO")
    role = db.Column(db.String(50), nullable=True)

    # source of notification: 'workflow' or 'portal' (helps UI separation)
    source = db.Column(db.String(20), default="workflow", nullable=True)
    link_url = db.Column(db.String(500), nullable=True)
    email_delivery_mode = db.Column(db.String(30), default="GENERAL", nullable=False)
    # Email-only notifications stay available to the delivery outbox without
    # appearing in the user-facing notification centre.
    is_visible = db.Column(db.Boolean, default=True, nullable=False)

    # ===== Read-receipts / tracking =====
    # event_key groups notifications that belong to the same emitted event.
    # A mirror notification (is_mirror=True) can be created for the actor (sender)
    # and will be auto-marked as read once all recipients have read their copies.
    event_key = db.Column(db.String(64), nullable=True)
    actor_id = db.Column(db.Integer, nullable=True)
    is_mirror = db.Column(db.Boolean, default=False, nullable=False)
    target_type = db.Column(db.String(80), nullable=True, index=True)
    target_id = db.Column(db.Integer, nullable=True, index=True)


# ======================
# Internal Messaging
# ======================
class ChatConversation(db.Model):
    """Real-time-style internal chat thread, optionally tied to a workflow request."""
    __tablename__ = "chat_conversation"

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=True)
    kind = db.Column(db.String(20), nullable=False, default="DIRECT", index=True)
    workflow_request_id = db.Column(db.Integer, db.ForeignKey("workflow_request.id"), nullable=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    # Lets open clients remove hard-deleted content without a page reload.
    cleared_at = db.Column(db.DateTime, nullable=True)

    participants = db.relationship("ChatParticipant", back_populates="conversation", cascade="all, delete-orphan")
    chat_messages = db.relationship("ChatMessage", back_populates="conversation", cascade="all, delete-orphan")
    workflow_request = db.relationship("WorkflowRequest", foreign_keys=[workflow_request_id])
    created_by = db.relationship("User", foreign_keys=[created_by_id])


class ChatParticipant(db.Model):
    __tablename__ = "chat_participant"

    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey("chat_conversation.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    joined_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    # Delivery and read are distinct: a participant may have received a
    # message in the browser without opening its conversation.
    last_delivered_at = db.Column(db.DateTime, nullable=True)
    last_read_at = db.Column(db.DateTime, nullable=True)
    is_muted = db.Column(db.Boolean, default=False, nullable=False)
    is_pinned = db.Column(db.Boolean, default=False, nullable=False)

    conversation = db.relationship("ChatConversation", back_populates="participants")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    __table_args__ = (db.UniqueConstraint("conversation_id", "user_id", name="uq_chat_participant"),)


class ChatMessage(db.Model):
    __tablename__ = "chat_message"

    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey("chat_conversation.id"), nullable=False, index=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    body = db.Column(db.Text, nullable=False)
    # A reply remains inside the same protected conversation.  The route
    # verifies that invariant before a value is stored.
    reply_to_id = db.Column(db.Integer, db.ForeignKey("chat_message.id"), nullable=True, index=True)
    # Kept for provenance only; the UI deliberately does not expose the
    # source conversation, which could be private to a different audience.
    forwarded_from_message_id = db.Column(db.Integer, db.ForeignKey("chat_message.id"), nullable=True, index=True)
    is_forwarded = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    is_deleted = db.Column(db.Boolean, default=False, nullable=False, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)

    conversation = db.relationship("ChatConversation", back_populates="chat_messages")
    sender = db.relationship("User", foreign_keys=[sender_id], lazy="joined")
    reply_to = db.relationship("ChatMessage", remote_side=[id], foreign_keys=[reply_to_id])
    forwarded_from = db.relationship("ChatMessage", remote_side=[id], foreign_keys=[forwarded_from_message_id])
    attachments = db.relationship("ChatAttachment", back_populates="message", cascade="all, delete-orphan", lazy="selectin")


class ChatAttachment(db.Model):
    __tablename__ = "chat_attachment"

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey("chat_message.id"), nullable=False, index=True)
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False, unique=True)
    mime_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=False, default=0)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    message = db.relationship("ChatMessage", back_populates="attachments")


class ChatTyping(db.Model):
    __tablename__ = "chat_typing"

    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey("chat_conversation.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    __table_args__ = (db.UniqueConstraint("conversation_id", "user_id", name="uq_chat_typing"),)


class Message(db.Model):
    __tablename__ = "messages"

    __table_args__ = (
        db.Index("ix_messages_created", "created_at"),
        db.Index("ix_messages_sender", "sender_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    subject = db.Column(db.String(200), nullable=True)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    # for traceability (who was the target user/department/directorate)
    target_kind = db.Column(db.String(20), nullable=False)  # USER / DEPARTMENT / DIRECTORATE
    target_id = db.Column(db.Integer, nullable=False)

    # Reply/thread support (optional)
    reply_to_id = db.Column(db.Integer, nullable=True)  # message_id being replied to

    # The internal correspondence mailbox is reserved for person-to-person
    # correspondence.  System-generated entries are retained for traceability
    # but are shown through the relevant notification/task screens instead.
    is_system_generated = db.Column(db.Boolean, default=False, nullable=False, index=True)

    # Soft delete flags
    sender_deleted = db.Column(db.Boolean, default=False, nullable=False)
    sender_deleted_at = db.Column(db.DateTime, nullable=True)

    sender = db.relationship("User", lazy="joined")
    attachments = db.relationship(
        "MessageAttachment",
        back_populates="message",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="MessageAttachment.uploaded_at",
    )


class MessageRecipient(db.Model):
    __tablename__ = "message_recipients"

    __table_args__ = (
        db.Index("ix_msgrec_user_read", "recipient_user_id", "is_read"),
        db.Index("ix_msgrec_message", "message_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey("messages.id"), nullable=False)
    recipient_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    is_read = db.Column(db.Boolean, default=False, nullable=False)
    read_at = db.Column(db.DateTime, nullable=True)

    # Soft delete per-recipient
    is_deleted = db.Column(db.Boolean, default=False, nullable=False)
    deleted_at = db.Column(db.DateTime, nullable=True)

    message = db.relationship("Message", backref=db.backref("recipients", lazy="selectin"))
    recipient = db.relationship("User", lazy="joined")


class MessageAttachment(db.Model):
    """A file attached to an internal message or one of its replies."""

    __tablename__ = "message_attachments"

    __table_args__ = (
        db.Index("ix_message_attachments_message_uploaded", "message_id", "uploaded_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey("messages.id"), nullable=False, index=True)
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False, unique=True)
    mime_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=False, default=0)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    message = db.relationship("Message", back_populates="attachments", lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")


# ======================
# Workflow Path (Templates + Instances)
# ======================
class WorkflowTemplate(db.Model):
    __tablename__ = "workflow_templates"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    is_active = db.Column(db.Boolean, default=True)

    # Who may start a request from this predefined workflow template.
    # NONE is the safe default: an administrator must explicitly choose who
    # may start a predefined path.
    start_access_mode = db.Column(
        db.String(20),
        nullable=False,
        default="NONE",
    )

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # SLA default for this template (optional)
    sla_days_default = db.Column(db.Integer, nullable=True)

    steps = db.relationship(
        "WorkflowTemplateStep",
        backref="template",
        cascade="all, delete-orphan",
        order_by="WorkflowTemplateStep.step_order"
    )

    start_access_rules = db.relationship(
        "WorkflowTemplateStartAccess",
        back_populates="template",
        cascade="all, delete-orphan",
        order_by="WorkflowTemplateStartAccess.audience_type, WorkflowTemplateStartAccess.audience_id",
    )


class WorkflowTemplateStartAccess(db.Model):
    """One selected audience entry allowed to start a workflow template.

    ``audience_id`` is polymorphic by design: its meaning is determined by
    ``audience_type`` (organization, directorate, department, section, or user).  The
    template's ``start_access_mode`` stores the special NONE/ALL cases.
    """

    __tablename__ = "workflow_template_start_access"

    id = db.Column(db.Integer, primary_key=True)
    template_id = db.Column(
        db.Integer,
        db.ForeignKey("workflow_templates.id"),
        nullable=False,
        index=True,
    )
    audience_type = db.Column(db.String(20), nullable=False)
    audience_id = db.Column(db.Integer, nullable=False)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    template = db.relationship("WorkflowTemplate", back_populates="start_access_rules")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint(
            "template_id",
            "audience_type",
            "audience_id",
            name="uq_workflow_template_start_access_audience",
        ),
        db.CheckConstraint(
            "audience_type IN ('ORGANIZATION','DIRECTORATE','DEPARTMENT','SECTION','USER')",
            name="ck_workflow_template_start_access_type",
        ),
        db.Index(
            "ix_workflow_template_start_access_template_type",
            "template_id",
            "audience_type",
        ),
    )


class UserDynamicWorkflowPreset(db.Model):
    __tablename__ = "user_dynamic_workflow_presets"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(160), nullable=False)
    target_refs_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    owner = db.relationship(
        "User",
        foreign_keys=[user_id],
        backref=db.backref("dynamic_workflow_presets", lazy="dynamic", cascade="all, delete-orphan"),
    )

    __table_args__ = (
        db.UniqueConstraint("user_id", "name", name="uq_user_dynamic_workflow_preset_name"),
        db.Index("ix_user_dynamic_workflow_preset_updated", "user_id", "updated_at"),
    )

    def target_refs(self) -> list[str]:
        try:
            values = json.loads(self.target_refs_json or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        if not isinstance(values, list):
            return []
        return [str(value).strip() for value in values if str(value).strip()]

    def set_target_refs(self, values) -> None:
        self.target_refs_json = json.dumps(
            [str(value).strip() for value in values or [] if str(value).strip()],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def as_dict(self) -> dict:
        return {
            "id": int(self.id),
            "name": self.name,
            "target_refs": self.target_refs(),
        }


class RequestEscalation(db.Model):
    __tablename__ = "request_escalation"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("workflow_request.id"), nullable=False)

    from_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    to_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    category = db.Column(db.String(50), nullable=False)
    description = db.Column(db.Text, nullable=False)

    # User-facing alert tier. Internal table/class names stay unchanged for
    # backward compatibility with existing reports and audit integrations.
    # 1: current assignees + directorate/general director
    # 2: the Assistant Secretary General resolved from the org hierarchy
    alert_level = db.Column(db.Integer, nullable=False, default=1)

    # Which workflow step was escalated (best-effort)
    step_order = db.Column(db.Integer, nullable=True)

    # Store recipients/CC for traceability (comma-separated user ids or emails)
    targets = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        # The admin list is ordered by this pair on every page load.
        db.Index("ix_request_escalation_created_id", "created_at", "id"),
        # Request/step views filter by request_id and optionally step_order.
        db.Index(
            "ix_request_escalation_request_step_created",
            "request_id",
            "step_order",
            "created_at",
            "id",
        ),
    )

    request = db.relationship("WorkflowRequest", backref="escalations")
    from_user = db.relationship("User", foreign_keys=[from_user_id], lazy="joined")
    to_user = db.relationship("User", foreign_keys=[to_user_id], lazy="joined")

    def __repr__(self):
        return f"<RequestEscalation #{self.id} req={self.request_id} step={getattr(self,'step_order',None)} {self.category}>"



class WorkflowTemplateStep(db.Model):
    __tablename__ = "workflow_template_steps"

    id = db.Column(db.Integer, primary_key=True)
    template_id = db.Column(db.Integer, db.ForeignKey("workflow_templates.id"), nullable=False)

    step_order = db.Column(db.Integer, nullable=False)  # 1..n

    # Execution mode:
    # - SEQUENTIAL: normal approval decision drives routing.
    # - PARALLEL_SYNC: distribute to multiple assignees at the same time;
    #   routing decision is NOT affected by approve/reject (responses are for documentation).
    mode = db.Column(db.String(20), nullable=False, default="SEQUENTIAL")

    # Approver target: USER / DEPARTMENT / ROLE
    approver_kind = db.Column(db.String(20), nullable=False)

    approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    approver_department_id = db.Column(db.Integer, nullable=True)
    approver_directorate_id = db.Column(db.Integer, nullable=True)  # no departments table in your schema
    # Extra org structure targets
    approver_unit_id = db.Column(db.Integer, db.ForeignKey("units.id"), nullable=True)
    approver_section_id = db.Column(db.Integer, db.ForeignKey("sections.id"), nullable=True)
    approver_division_id = db.Column(db.Integer, db.ForeignKey("divisions.id"), nullable=True)
    approver_org_node_id = db.Column(db.Integer, db.ForeignKey("org_nodes.id"), nullable=True)

    approver_role = db.Column(db.String(50), nullable=True)

    # Committee target
    approver_committee_id = db.Column(db.Integer, db.ForeignKey('committees.id'), nullable=True)
    committee_delivery_mode = db.Column(db.String(30), nullable=True)  # Committee_ALL / Committee_CHAIR / Committee_SECRETARY / Committee_MEMBERS

    committee = db.relationship('Committee', foreign_keys=[approver_committee_id], lazy='joined')

    # SLA override for this step (optional)
    sla_days = db.Column(db.Integer, nullable=True)


# Extra assignees for PARALLEL_SYNC steps (linked to step number)
class WorkflowTemplateParallelAssignee(db.Model):
    __tablename__ = 'workflow_template_parallel_assignees'

    id = db.Column(db.Integer, primary_key=True)

    template_step_id = db.Column(db.Integer, db.ForeignKey('workflow_template_steps.id'), nullable=False, index=True)

    # Denormalized for readability/reporting; source of truth is template_step_id
    template_id = db.Column(db.Integer, nullable=False, index=True)
    step_order = db.Column(db.Integer, nullable=False, index=True)

    approver_kind = db.Column(db.String(20), nullable=False)  # USER/ROLE/DEPARTMENT/DIRECTORATE/COMMITTEE

    approver_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    approver_department_id = db.Column(db.Integer, nullable=True)
    approver_directorate_id = db.Column(db.Integer, nullable=True)
    # Extra org structure targets
    approver_unit_id = db.Column(db.Integer, db.ForeignKey("units.id"), nullable=True)
    approver_section_id = db.Column(db.Integer, db.ForeignKey("sections.id"), nullable=True)
    approver_division_id = db.Column(db.Integer, db.ForeignKey("divisions.id"), nullable=True)
    approver_org_node_id = db.Column(db.Integer, db.ForeignKey("org_nodes.id"), nullable=True)


    approver_role = db.Column(db.String(50), nullable=True)

    # Committee target
    approver_committee_id = db.Column(db.Integer, db.ForeignKey('committees.id'), nullable=True)
    committee_delivery_mode = db.Column(db.String(30), nullable=True)  # Committee_ALL / Committee_CHAIR / Committee_SECRETARY / Committee_MEMBERS

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship('User', foreign_keys=[approver_user_id], lazy='joined')

    __table_args__ = (
        db.Index('ix_wf_par_assignee_step', 'template_id', 'step_order'),
    )


# Add relationship on WorkflowTemplateStep (declare after class exists)
WorkflowTemplateStep.parallel_assignees = db.relationship(
    'WorkflowTemplateParallelAssignee',
    primaryjoin='WorkflowTemplateStep.id==WorkflowTemplateParallelAssignee.template_step_id',
    cascade='all, delete-orphan',
    lazy='selectin',
    order_by='WorkflowTemplateParallelAssignee.id',
)


class WorkflowInstance(db.Model):
    __tablename__ = "workflow_instances"
    __table_args__ = (
        db.Index(
            "ix_workflow_instances_open_current",
            "is_completed",
            "current_step_order",
            "id",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)

    request_id = db.Column(
        db.Integer,
        db.ForeignKey("workflow_request.id"),
        nullable=False,
        unique=True
    )

    template_id = db.Column(db.Integer, db.ForeignKey("workflow_templates.id"), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    current_step_order = db.Column(db.Integer, default=1)
    is_completed = db.Column(db.Boolean, default=False)

    # For PARALLEL_SYNC bypass authority: who executed the previous step (effective user id)
    last_step_actor_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    last_step_actor = db.relationship("User", foreign_keys=[last_step_actor_id], lazy="joined")

    steps = db.relationship(
        "WorkflowInstanceStep",
        backref="instance",
        cascade="all, delete-orphan",
        order_by="WorkflowInstanceStep.step_order"
    )


class WorkflowRequestView(db.Model):
    """Last workflow step opened by a user for a request."""

    __tablename__ = "workflow_request_views"
    __table_args__ = (
        db.UniqueConstraint(
            "user_id",
            "request_id",
            name="uq_workflow_request_view_user_request",
        ),
        db.Index(
            "ix_workflow_request_views_user_step",
            "user_id",
            "step_order",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    request_id = db.Column(
        db.Integer,
        db.ForeignKey("workflow_request.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    step_order = db.Column(db.Integer, nullable=False, default=0)
    viewed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class WorkflowInstanceStep(db.Model):
    __tablename__ = "workflow_instance_steps"
    __table_args__ = (
        db.Index(
            "ix_workflow_instance_steps_instance_status_order",
            "instance_id",
            "status",
            "step_order",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    instance_id = db.Column(db.Integer, db.ForeignKey("workflow_instances.id"), nullable=False)

    step_order = db.Column(db.Integer, nullable=False)

    mode = db.Column(db.String(20), nullable=False, default="SEQUENTIAL")

    approver_kind = db.Column(db.String(20), nullable=False)
    approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    approver_department_id = db.Column(db.Integer, nullable=True)
    approver_directorate_id = db.Column(db.Integer, nullable=True)
    # Extra org structure targets
    approver_unit_id = db.Column(db.Integer, db.ForeignKey("units.id"), nullable=True)
    approver_section_id = db.Column(db.Integer, db.ForeignKey("sections.id"), nullable=True)
    approver_division_id = db.Column(db.Integer, db.ForeignKey("divisions.id"), nullable=True)
    approver_org_node_id = db.Column(db.Integer, db.ForeignKey("org_nodes.id"), nullable=True)

    # Frozen display context for dynamically generated routes.
    routing_label = db.Column(db.String(200), nullable=True)
    routing_job_title = db.Column(db.String(200), nullable=True)
    routing_node_label = db.Column(db.Text, nullable=True)
    routing_reason = db.Column(db.Text, nullable=True)


    approver_role = db.Column(db.String(50), nullable=True)

    # Committee target
    approver_committee_id = db.Column(db.Integer, db.ForeignKey('committees.id'), nullable=True)
    committee_delivery_mode = db.Column(db.String(30), nullable=True)  # Committee_ALL / Committee_CHAIR / Committee_SECRETARY / Committee_MEMBERS

    status = db.Column(db.String(30), default="PENDING")  # PENDING / APPROVED / REJECTED / SKIPPED

    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)
    note = db.Column(db.Text, nullable=True)

    # SLA
    # Freeze the effective SLA on the runtime step so dynamic workflows do not
    # depend on a template after they are created. The countdown (due_at) is
    # started only when the step becomes active.
    sla_days = db.Column(db.Integer, nullable=True)
    due_at = db.Column(db.DateTime, nullable=True)

    # PARALLEL_SYNC: ensure notifications are sent once when the step becomes active
    parallel_notified_at = db.Column(db.DateTime, nullable=True)


class WorkflowStepTask(db.Model):
    """Runtime tasks for PARALLEL_SYNC steps.

    A PARALLEL_SYNC step creates one task per assignee.
    The workflow moves to the next step only when all tasks are RESPONDED or BYPASSED.
    """

    __tablename__ = "workflow_step_tasks"

    id = db.Column(db.Integer, primary_key=True)

    instance_id = db.Column(db.Integer, db.ForeignKey("workflow_instances.id"), nullable=False, index=True)
    request_id = db.Column(db.Integer, db.ForeignKey("workflow_request.id"), nullable=False, index=True)
    step_order = db.Column(db.Integer, nullable=False, index=True)

    assignee_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    status = db.Column(db.String(20), nullable=False, default="PENDING")  # PENDING/RESPONDED/BYPASSED
    response = db.Column(db.String(20), nullable=False, default="NONE")  # APPROVE/REJECT/NONE
    note = db.Column(db.Text, nullable=True)

    responded_at = db.Column(db.DateTime, nullable=True)

    bypassed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    bypass_reason = db.Column(db.String(500), nullable=True)
    bypassed_at = db.Column(db.DateTime, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    assignee = db.relationship("User", foreign_keys=[assignee_user_id], lazy="joined")
    bypassed_by = db.relationship("User", foreign_keys=[bypassed_by_id], lazy="joined")
    instance = db.relationship(
        "WorkflowInstance",
        foreign_keys=[instance_id],
        backref=db.backref("step_tasks", lazy="selectin", cascade="all, delete-orphan"),
    )

    __table_args__ = (
        db.UniqueConstraint("instance_id", "step_order", "assignee_user_id", name="uq_workflow_step_task"),
        db.Index(
            "ix_workflow_step_tasks_instance_step_status_user",
            "instance_id",
            "step_order",
            "status",
            "assignee_user_id",
        ),
        db.Index(
            "ix_workflow_step_tasks_request_status",
            "request_id",
            "status",
        ),
    )

    # (No SLA fields yet for PARALLEL_SYNC tasks)


class WorkflowTaskEmailDelivery(db.Model):
    """Durable outgoing emails for workflow task assignments and reminders."""

    __tablename__ = "workflow_task_email_deliveries"

    id = db.Column(db.Integer, primary_key=True)

    request_id = db.Column(db.Integer, db.ForeignKey("workflow_request.id"), nullable=False, index=True)
    instance_id = db.Column(db.Integer, db.ForeignKey("workflow_instances.id"), nullable=False, index=True)
    step_order = db.Column(db.Integer, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # ASSIGNMENT is sent once when a task reaches the user. DAILY_REMINDER is
    # uniquely scoped to its ISO calendar date.
    delivery_kind = db.Column(db.String(20), nullable=False, default="ASSIGNMENT")
    delivery_date = db.Column(db.String(10), nullable=False, default="")
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)

    link_url = db.Column(db.String(500), nullable=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime, nullable=True, index=True)
    last_error = db.Column(db.String(500), nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    request = db.relationship("WorkflowRequest", foreign_keys=[request_id], lazy="joined")
    instance = db.relationship("WorkflowInstance", foreign_keys=[instance_id], lazy="joined")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint(
            "request_id",
            "instance_id",
            "step_order",
            "user_id",
            "delivery_kind",
            "delivery_date",
            name="uq_workflow_task_email_delivery",
        ),
        db.Index(
            "ix_workflow_task_email_delivery_pending",
            "status",
            "next_attempt_at",
            "created_at",
        ),
    )


class NotificationEmailDelivery(db.Model):
    """Durable outgoing emails for new non-task portal/workflow notifications."""

    __tablename__ = "notification_email_deliveries"

    id = db.Column(db.Integer, primary_key=True)
    notification_id = db.Column(db.Integer, db.ForeignKey("notification.id"), nullable=False, unique=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime, nullable=True, index=True)
    last_error = db.Column(db.String(500), nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    notification = db.relationship("Notification", foreign_keys=[notification_id], lazy="joined")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")

    __table_args__ = (
        db.Index(
            "ix_notification_email_delivery_pending",
            "status",
            "next_attempt_at",
            "created_at",
        ),
    )


@event.listens_for(Session, "before_flush")
def _apply_notification_visibility_control(session, flush_context, instances):
    """Hide newly created notifications when delivery is disabled globally.

    The row is retained for the independent email outbox, so switching off
    in-app notifications does not also suppress email delivery.
    """
    new_notifications = [
        obj for obj in session.new
        if isinstance(obj, Notification)
    ]
    if not new_notifications:
        return

    from services.delivery_controls import notifications_enabled

    if notifications_enabled(session=session):
        return
    for notification in new_notifications:
        notification.is_visible = False


@event.listens_for(Notification, "after_insert")
def _queue_notification_email_delivery(mapper, connection, target):
    """Keep notifications in-app only; email is reserved for task mail."""
    return


# ======================
# Attachments: link workflow requests to archived files
# ======================
class RequestAttachment(db.Model):
    __tablename__ = "workflow_request_attachments"

    id = db.Column(db.Integer, primary_key=True)

    # ✅ WorkflowRequest table is "workflow_request"
    request_id = db.Column(db.Integer, db.ForeignKey("workflow_request.id"), nullable=False)

    # ✅ ArchivedFile table is "archived_file"
    archived_file_id = db.Column(db.Integer, db.ForeignKey("archived_file.id"), nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    archived_file = db.relationship("ArchivedFile", backref="workflow_attachments")


# ======================
# Role permissions
# ======================
class RolePermission(db.Model):
    __tablename__ = "role_permission"

    id = db.Column(db.Integer, primary_key=True)
    role = db.Column(db.String(50), nullable=False)
    permission = db.Column(db.String(100), nullable=False)

    __table_args__ = (
        db.UniqueConstraint("role", "permission", name="uix_role_permission"),
    )



# ======================
# User permissions (per-user portal/service permissions)
# ======================
class UserPermission(db.Model):
    """Per-user permission keys.

    Used by the Portal and Admin Permissions screens.
    """

    __tablename__ = "user_permission"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # Permission key (stored uppercased, e.g. PORTAL_READ, CORR_CREATE)
    key = db.Column(db.String(120), nullable=False, index=True)

    # Soft toggle (keep row, allow deny)
    is_allowed = db.Column(db.Boolean, default=True, nullable=False, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("user_id", "key", name="uq_user_permission_user_key"),
        db.Index("ix_user_permission_user_allowed", "user_id", "is_allowed"),
        db.Index("ix_user_permission_key_allowed", "key", "is_allowed"),
    )


# Notification observers receive a copy of every in-app notification, while
# keeping the original source so workflow and portal notification centres stay
# completely separate.  This check deliberately does not call User.has_perm:
# ADMIN/SUPER_ADMIN inherit ordinary permissions there, but becoming a global
# notification observer must always be an explicit assignment.
GLOBAL_NOTIFICATION_OBSERVER_PERMISSION = "NOTIFICATIONS_GLOBAL_OBSERVER"


def _global_notification_observer_user_ids(session: Session) -> set[int]:
    """Resolve users explicitly granted the global-notification observer role."""
    permission_key = GLOBAL_NOTIFICATION_OBSERVER_PERMISSION
    observer_ids = {
        int(user_id)
        for (user_id,) in (
            session.query(UserPermission.user_id)
            .filter(func.upper(UserPermission.key) == permission_key)
            .filter(UserPermission.is_allowed.is_(True))
            .all()
        )
        if user_id
    }

    # Include a permission that is being granted in this same unit of work.
    # This keeps the resolver correct even before that UserPermission row has
    # reached the database.
    changed_direct_permissions = [
        row
        for row in list(session.new) + list(session.dirty)
        if isinstance(row, UserPermission)
        and (getattr(row, "key", "") or "").strip().upper() == permission_key
    ]
    for row in changed_direct_permissions:
        user_id = getattr(row, "user_id", None)
        if not user_id:
            continue
        if getattr(row, "is_allowed", False):
            observer_ids.add(int(user_id))
        else:
            observer_ids.discard(int(user_id))

    # The same explicit permission can be assigned to a role from the role
    # permissions screen.  Resolve role labels as well as codes for legacy
    # accounts that store a role name instead of the code.
    observer_roles = {
        (role or "").strip().casefold()
        for (role,) in (
            session.query(RolePermission.role)
            .filter(func.upper(RolePermission.permission) == permission_key)
            .all()
        )
        if (role or "").strip()
    }
    if not observer_roles:
        return observer_ids

    role_aliases = set(observer_roles)
    for role in session.query(Role).all():
        values = {
            (getattr(role, "code", None) or "").strip().casefold(),
            (getattr(role, "name_ar", None) or "").strip().casefold(),
            (getattr(role, "name_en", None) or "").strip().casefold(),
        }
        if values.intersection(observer_roles):
            role_aliases.update(value for value in values if value)

    observer_ids.update(
        int(user_id)
        for user_id, role in session.query(User.id, User.role).all()
        if user_id and (role or "").strip().casefold() in role_aliases
    )
    return observer_ids


def _is_hr_request_notification(notification: Notification) -> bool:
    """Private HR notifications must never reach global observers.

    Leave/permission requests and attendance-deduction receipts are addressed
    to a specific employee or workflow participant.  A deduction receipt must
    not be copied to users who hold the unrelated global-observer permission.
    """
    link_url = (getattr(notification, "link_url", None) or "").strip().lower()
    if link_url.startswith((
        "/portal/hr/approvals/leaves/",
        "/portal/hr/approvals/permissions/",
        "/portal/hr/me/balances-deductions",
    )):
        return True
    notification_type = (getattr(notification, "type", None) or "").strip().upper()
    email_mode = (getattr(notification, "email_delivery_mode", None) or "").strip().upper()
    return notification_type in {"HR_DEDUCTION_FINAL", "HR_DEDUCTION_REVERSED"} or email_mode == "HR_DEDUCTION"


@event.listens_for(Session, "before_flush")
def _copy_notifications_to_global_observers(session, flush_context, instances):
    """Give explicit observers one source-preserving copy per notification event."""
    source_groups: dict[tuple, list[Notification]] = {}
    for notification in list(session.new):
        if not isinstance(notification, Notification):
            continue
        if getattr(notification, "is_mirror", False) or getattr(
            notification, "_global_notification_observer_copy", False
        ):
            continue
        if _is_hr_request_notification(notification):
            continue

        source = (getattr(notification, "source", None) or "workflow").strip().lower()
        source = source if source in {"workflow", "portal"} else "workflow"
        event_key = (getattr(notification, "event_key", None) or "").strip()
        # Some older writers create notification rows directly without an
        # event key. Group matching rows so an observer does not receive the
        # same broadcast once for every original recipient.
        group_key = (
            source,
            event_key or (
                getattr(notification, "message", None),
                getattr(notification, "type", None),
                getattr(notification, "actor_id", None),
                getattr(notification, "link_url", None),
            ),
        )
        source_groups.setdefault(group_key, []).append(notification)

    if not source_groups:
        return

    observer_ids = _global_notification_observer_user_ids(session)
    if not observer_ids:
        return

    for (source, _event_key), notifications in source_groups.items():
        prototype = notifications[0]
        delivered_ids = {
            int(notification.user_id)
            for notification in notifications
            if getattr(notification, "user_id", None)
        }
        event_key = (getattr(prototype, "event_key", None) or "").strip()
        if event_key:
            with session.no_autoflush:
                delivered_ids.update(
                    int(user_id)
                    for (user_id,) in (
                        session.query(Notification.user_id)
                        .filter(
                            Notification.event_key == event_key,
                            Notification.user_id.in_(observer_ids),
                            Notification.is_mirror.is_(False),
                        )
                        .all()
                    )
                )
        for observer_id in sorted(observer_ids.difference(delivered_ids)):
            copied = Notification(
                user_id=int(observer_id),
                message=prototype.message,
                type=prototype.type,
                role=prototype.role,
                is_read=False,
                created_at=prototype.created_at,
                actor_id=prototype.actor_id,
                event_key=prototype.event_key,
                is_mirror=False,
                link_url=prototype.link_url,
                source=source,
                email_delivery_mode=prototype.email_delivery_mode,
                is_visible=prototype.is_visible,
                target_type=prototype.target_type,
                target_id=prototype.target_id,
            )
            copied._global_notification_observer_copy = True
            session.add(copied)


class Organization(db.Model):
    __tablename__ = "organizations"
    id = db.Column(db.Integer, primary_key=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    code = db.Column(db.String(50), unique=True, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class Directorate(db.Model):
    __tablename__ = "directorates"
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey("organizations.id"), nullable=False)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    code = db.Column(db.String(50), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    organization = db.relationship("Organization", backref=db.backref("directorates", lazy="selectin"))


class Unit(db.Model):
    __tablename__ = "units"

    id = db.Column(db.Integer, primary_key=True)

    # Units are top-level under Organization (not under Directorate)
    organization_id = db.Column(db.Integer, db.ForeignKey("organizations.id"), nullable=True, index=True)

    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    code = db.Column(db.String(50), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    organization = db.relationship("Organization", backref=db.backref("units", lazy="selectin"))

    def __repr__(self) -> str:
        return f"<Unit {self.name_ar}>"

    @property
    def label(self) -> str:
        return (self.name_ar or self.name_en or self.code or '').strip() or str(self.id)


class Department(db.Model):
    __tablename__ = "departments"
    __table_args__ = (
        db.CheckConstraint(
            "(directorate_id IS NOT NULL AND unit_id IS NULL) OR (directorate_id IS NULL AND unit_id IS NOT NULL)",
            name="ck_departments_parent_xor",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)

    # Department can belong either to a Directorate OR to a Unit (must choose one)
    directorate_id = db.Column(db.Integer, db.ForeignKey("directorates.id"), nullable=True, index=True)
    unit_id = db.Column(db.Integer, db.ForeignKey("units.id"), nullable=True, index=True)

    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    code = db.Column(db.String(50), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    directorate = db.relationship("Directorate", backref=db.backref("departments", lazy="selectin"))
    unit = db.relationship("Unit", backref=db.backref("departments", lazy="selectin"))

    @property
    def effective_directorate_id(self):
        # Department may be attached to a Directorate OR to a Unit.
        # If attached to a Unit, there is no directorate in the hierarchy (unit is under organization).
        return int(self.directorate_id) if self.directorate_id else None

    def __repr__(self) -> str:
        return f"<Department {self.name_ar}>"


# ======================
# Request Types + Workflow Routing Rules
# ======================
class RequestType(db.Model):
    __tablename__ = "request_types"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, index=True, nullable=False)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def label(self) -> str:
        return (self.name_ar or self.name_en or self.code or "").strip() or self.code

    def __repr__(self) -> str:
        return f"<RequestType {self.code}>"


class WorkflowRoutingRule(db.Model):
    __tablename__ = "workflow_routing_rules"

    id = db.Column(db.Integer, primary_key=True)

    request_type_id = db.Column(db.Integer, db.ForeignKey("request_types.id"), nullable=False, index=True)

    # Optional hierarchy match (NULL means 'any')
    organization_id = db.Column(db.Integer, db.ForeignKey("organizations.id"), nullable=True, index=True)
    directorate_id = db.Column(db.Integer, db.ForeignKey("directorates.id"), nullable=True, index=True)
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id"), nullable=True, index=True)

    # Optional dynamic OrgNode scope (overrides or complements fixed hierarchy).
    org_node_id = db.Column(db.Integer, db.ForeignKey("org_nodes.id"), nullable=True, index=True)
    match_subtree = db.Column(db.Boolean, default=True, nullable=False)

    template_id = db.Column(db.Integer, db.ForeignKey("workflow_templates.id"), nullable=False, index=True)

    priority = db.Column(db.Integer, default=100, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    request_type = db.relationship("RequestType", lazy="joined")
    organization = db.relationship("Organization", lazy="joined")
    directorate = db.relationship("Directorate", lazy="joined")
    department = db.relationship("Department", lazy="joined")
    org_node = db.relationship("OrgNode", lazy="joined")
    template = db.relationship("WorkflowTemplate", lazy="joined")

    __table_args__ = (
        db.Index(
            "ix_routing_rule_match",
            "request_type_id",
            "organization_id",
            "directorate_id",
            "department_id",
            "org_node_id",
            "is_active",
        ),
    )

    def specificity_score(self) -> int:
        score = 0
        # Dynamic node scope is considered the most specific match.
        if self.org_node_id is not None:
            score += 3
        if self.organization_id is not None:
            score += 1
        if self.directorate_id is not None:
            score += 1
        if self.department_id is not None:
            score += 1
        return score

    def __repr__(self) -> str:
        return (
            f"<WorkflowRoutingRule id={self.id} rt={self.request_type_id} "
            f"org={self.organization_id} dir={self.directorate_id} dept={self.department_id} "
            f"node={self.org_node_id} subtree={self.match_subtree} "
            f"tpl={self.template_id} pr={self.priority} active={self.is_active}>"
        )



class Section(db.Model):
    __tablename__ = "sections"
    __table_args__ = (
        db.CheckConstraint(
            "(department_id IS NOT NULL AND directorate_id IS NULL AND unit_id IS NULL) OR "
            "(department_id IS NULL AND directorate_id IS NOT NULL AND unit_id IS NULL) OR "
            "(department_id IS NULL AND directorate_id IS NULL AND unit_id IS NOT NULL)",
            name="ck_sections_parent_xor",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)

    # Section can belong either to a Department OR directly to a Directorate OR directly to a Unit (must choose one)
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id"), nullable=True, index=True)
    directorate_id = db.Column(db.Integer, db.ForeignKey("directorates.id"), nullable=True, index=True)
    unit_id = db.Column(db.Integer, db.ForeignKey("units.id"), nullable=True, index=True)

    name_ar = db.Column(db.String(200), nullable=False, index=True)
    name_en = db.Column(db.String(200), nullable=True, index=True)
    code = db.Column(db.String(50), nullable=True, index=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    department = db.relationship("Department", backref=db.backref("sections", lazy="dynamic"))
    directorate = db.relationship("Directorate", backref=db.backref("sections_direct", lazy="dynamic"))
    unit = db.relationship("Unit", backref=db.backref("sections_direct", lazy="dynamic"))

    def __repr__(self):
        return f"<Section {self.name_ar}>"

    def to_dict(self):
        parent_name = None
        parent_type = None
        if self.department_id and self.department:
            parent_type = "DEPARTMENT"
            parent_name = self.department.name_ar
        elif self.unit_id and self.unit:
            parent_type = "UNIT"
            parent_name = self.unit.name_ar
        elif self.directorate_id and self.directorate:
            parent_type = "DIRECTORATE"
            parent_name = self.directorate.name_ar

        return {
            "id": self.id,
            "department_id": self.department_id,
            "directorate_id": self.directorate_id,
            "unit_id": self.unit_id,
            "name_ar": self.name_ar,
            "name_en": self.name_en,
            "code": self.code,
            "is_active": self.is_active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "parent_type": parent_type,
            "parent_name": parent_name,
        }


class Division(db.Model):
    __tablename__ = "divisions"
    __table_args__ = (
        db.CheckConstraint(
            "section_id IS NOT NULL OR department_id IS NOT NULL",
            name="ck_divisions_parent",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)

    # Division can belong either to a Section (قسم) OR directly to a Department (دائرة)
    section_id = db.Column(db.Integer, db.ForeignKey("sections.id"), nullable=True, index=True)
    department_id = db.Column(db.Integer, db.ForeignKey("departments.id"), nullable=True, index=True)

    name_ar = db.Column(db.String(200), nullable=False, index=True)
    name_en = db.Column(db.String(200), nullable=True, index=True)
    code = db.Column(db.String(50), nullable=True, index=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    section = db.relationship("Section", backref=db.backref("divisions", lazy="dynamic"))
    department = db.relationship("Department", backref=db.backref("divisions", lazy="dynamic"))

    def __repr__(self):
        return f"<Division {self.name_ar}>"

    def to_dict(self):
        parent_name = None
        parent_type = None
        if self.section_id and self.section:
            parent_type = "SECTION"
            parent_name = self.section.name_ar
        elif self.department_id and self.department:
            parent_type = "DEPARTMENT"
            parent_name = self.department.name_ar

        return {
            "id": self.id,
            "section_id": self.section_id,
            "department_id": self.department_id,
            "name_ar": self.name_ar,
            "name_en": self.name_en,
            "code": self.code,
            "is_active": self.is_active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "parent_type": parent_type,
            "parent_name": parent_name,
        }


class Team(db.Model):
    """Team (فريق), optionally linked to the organizational hierarchy."""
    __tablename__ = "teams"

    id = db.Column(db.Integer, primary_key=True)
    section_id = db.Column(db.Integer, db.ForeignKey("sections.id"), nullable=True, index=True)
    division_id = db.Column(db.Integer, db.ForeignKey("divisions.id"), nullable=True, index=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    code = db.Column(db.String(50), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    section = db.relationship("Section", backref=db.backref("teams", lazy="selectin"))

    division = db.relationship("Division", backref=db.backref("teams", lazy="selectin"))
    memberships = db.relationship(
        "TeamMembership",
        back_populates="team",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    @property
    def label(self) -> str:
        return (self.name_ar or self.name_en or "").strip()


class TeamMembership(db.Model):
    """Independent team membership that does not change org placement."""
    __tablename__ = "team_memberships"

    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    team = db.relationship("Team", back_populates="memberships")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("team_id", "user_id", name="uq_team_membership_team_user"),
    )



class OrgNodeType(db.Model):
    """Dynamic organizational structure level/type.

    Allows administrators to add new hierarchy levels (types) with custom names
    and control where they appear (chart/routes/approvals) + allowed parent types.
    """
    __tablename__ = "org_node_types"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, nullable=False, index=True)  # stable key, e.g., ORGANIZATION
    name_ar = db.Column(db.String(200), nullable=False, index=True)
    name_en = db.Column(db.String(200), nullable=True, index=True)
    sort_order = db.Column(db.Integer, default=0, nullable=False, index=True)

    allow_in_approvals = db.Column(db.Boolean, default=True, nullable=False)
    show_in_chart = db.Column(db.Boolean, default=True, nullable=False)
    show_in_routes = db.Column(db.Boolean, default=True, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    # JSON list of parent type IDs allowed for nodes of this type. NULL/[] => root-eligible.
    allowed_parent_type_ids_json = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def allowed_parent_type_ids(self) -> list[int]:
        try:
            import json as _json
            if not self.allowed_parent_type_ids_json:
                return []
            v = _json.loads(self.allowed_parent_type_ids_json)
            return [int(x) for x in v if str(x).isdigit()]
        except Exception:
            return []

    def set_allowed_parent_type_ids(self, ids: list[int] | None):
        try:
            import json as _json
            ids = ids or []
            ids2 = []
            for x in ids:
                try:
                    ids2.append(int(x))
                except Exception:
                    continue
            self.allowed_parent_type_ids_json = _json.dumps(sorted(set(ids2)))
        except Exception:
            self.allowed_parent_type_ids_json = None


class OrgNode(db.Model):
    """Dynamic organizational node (instance of OrgNodeType)."""
    __tablename__ = "org_nodes"

    id = db.Column(db.Integer, primary_key=True)

    type_id = db.Column(db.Integer, db.ForeignKey("org_node_types.id"), nullable=False, index=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("org_nodes.id"), nullable=True, index=True)

    name_ar = db.Column(db.String(200), nullable=False, index=True)
    name_en = db.Column(db.String(200), nullable=True, index=True)
    code = db.Column(db.String(50), nullable=True, index=True)

    sort_order = db.Column(db.Integer, nullable=False, default=0)

    is_active = db.Column(db.Boolean, default=True, nullable=False)

    # Optional mapping to legacy fixed tables (Organization/Directorate/...)
    legacy_type = db.Column(db.String(50), nullable=True, index=True)  # e.g., ORGANIZATION, DIRECTORATE, ...
    legacy_id = db.Column(db.Integer, nullable=True, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    type = db.relationship("OrgNodeType", lazy="joined")
    parent = db.relationship("OrgNode", remote_side=[id], backref=db.backref("children", lazy="select"))

    __table_args__ = (
        db.UniqueConstraint("legacy_type", "legacy_id", name="uq_org_nodes_legacy"),
    )


class OrgNodeManager(db.Model):
    """Manager/deputy assignment for a dynamic OrgNode."""
    __tablename__ = "org_node_managers"

    id = db.Column(db.Integer, primary_key=True)
    node_id = db.Column(db.Integer, db.ForeignKey("org_nodes.id"), nullable=False, unique=True, index=True)

    manager_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    deputy_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    node = db.relationship("OrgNode", lazy="joined")
    manager_user = db.relationship("User", foreign_keys=[manager_user_id], lazy="joined")
    deputy_user = db.relationship("User", foreign_keys=[deputy_user_id], lazy="joined")
    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")


class OrgNodeAssignment(db.Model):
    """Assign a user to a dynamic OrgNode (supports 'primary' assignment)."""
    __tablename__ = "org_node_assignments"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    node_id = db.Column(db.Integer, db.ForeignKey("org_nodes.id"), nullable=False, index=True)

    title = db.Column(db.String(120), nullable=True)
    is_primary = db.Column(db.Boolean, default=False, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    node = db.relationship("OrgNode", lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("user_id", "node_id", name="uq_org_node_assign_user_node"),
        db.Index("ix_org_node_assign_user_primary", "user_id", "is_primary"),
    )



class OrgUnitManager(db.Model):
    """Direct manager/deputy assignment for org units.

    Keeps assignments separate from masterdata tables.
    """
    __tablename__ = "org_unit_manager"

    id = db.Column(db.Integer, primary_key=True)
    unit_type = db.Column(db.String(20), nullable=False, index=True)  # ORGANIZATION/DIRECTORATE/DEPARTMENT/SECTION/DIVISION/TEAM
    unit_id = db.Column(db.Integer, nullable=False, index=True)

    manager_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    deputy_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    manager_user = db.relationship("User", foreign_keys=[manager_user_id], lazy="joined")
    deputy_user = db.relationship("User", foreign_keys=[deputy_user_id], lazy="joined")
    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("unit_type", "unit_id", name="uq_org_unit_manager_type_id"),
    )


class OrgUnitAssignment(db.Model):
    """Portal HR: Assign users to org units (membership), separate from Workflow assignments.

    This is used to:
      - show each employee's direct manager and manager-of-manager chain in the org structure.
      - keep Portal org membership independent from Workflow org membership (User.department_id).

    Notes:
      - Managers/Deputies for units are still stored in OrgUnitManager.
      - Users can have multiple assignments; one may be marked as primary.
    """

    __tablename__ = "org_unit_assignment"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    unit_type = db.Column(db.String(20), nullable=False, index=True)  # ORGANIZATION/DIRECTORATE/DEPARTMENT/SECTION/DIVISION/TEAM
    unit_id = db.Column(db.Integer, nullable=False, index=True)

    # If user has multiple assignments, choose the primary one for reporting/manager chain.
    is_primary = db.Column(db.Boolean, default=False, nullable=False, index=True)

    title = db.Column(db.String(200), nullable=True)  # optional position label

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    __table_args__ = (
        db.UniqueConstraint("user_id", "unit_type", "unit_id", name="uq_org_unit_assignment_user_unit"),
        db.CheckConstraint("unit_type IN ('ORGANIZATION','DIRECTORATE','DEPARTMENT','SECTION','DIVISION','TEAM')", name="ck_org_unit_assignment_type"),
    )


class EmployeeResponsibleAssignment(db.Model):
    """An explicit, auditable responsible-person override for an employee.

    The organizational chart remains the source of the employee's location and
    manager chain. Each row is one dated assignment period; a later assignment
    deactivates the previous row without removing its history.
    """

    __tablename__ = "employee_responsible_assignment"

    id = db.Column(db.Integer, primary_key=True)

    employee_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False,
        index=True,
    )
    responsible_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False,
        index=True,
    )
    reason = db.Column(db.Text, nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    employee = db.relationship("User", foreign_keys=[employee_user_id], lazy="joined")
    responsible = db.relationship("User", foreign_keys=[responsible_user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")

    __table_args__ = (
        db.Index(
            "ix_employee_responsible_active_employee",
            "employee_user_id",
            "is_active",
            "id",
        ),
        db.CheckConstraint(
            "employee_user_id <> responsible_user_id",
            name="ck_employee_responsible_not_self",
        ),
    )



class HRLookupItem(db.Model):
    """Generic lookup item for HR employee file.

    Used for dropdowns that can be managed as CRUD and optionally imported/exported via Excel.
    """
    __tablename__ = "hr_lookup_item"

    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(80), nullable=False, index=True)
    code = db.Column(db.String(80), nullable=False)
    name_ar = db.Column(db.String(255), nullable=False, default="")
    name_en = db.Column(db.String(255), nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # For attachment types only (category=ATTACH_TYPE), this points to the
    # classification that should be applied automatically to uploaded files.
    attachment_classification_lookup_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_lookup_item.id"),
        nullable=True,
        index=True,
    )

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('category', 'code', name='uq_hr_lookup_category_code'),
    )

    @property
    def label(self) -> str:
        return (self.name_ar or '').strip() or (self.name_en or '').strip() or (self.code or '').strip()

    # Backward-compatibility: older templates/routes used `name`.
    # Keep it as an alias of the Arabic/English label.
    @property
    def name(self) -> str:
        return self.label

    attachment_classification_lookup = db.relationship(
        "HRLookupItem",
        foreign_keys=[attachment_classification_lookup_id],
        remote_side=[id],
        lazy="joined",
    )


class EmployeeFile(db.Model):
    """Employee file for HR portal (ملف الموظف).

    This model is intentionally wide (single row per user) to support the admin UX:
    save-progress and continue later.
    """
    __tablename__ = "employee_file"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)

    # Header
    employee_no = db.Column(db.String(50), nullable=True, index=True)
    full_name_quad = db.Column(db.String(255), nullable=True, index=True)

    # Attendance mapping
    timeclock_code = db.Column(db.String(20), nullable=True, index=True)  # numeric code; leading zeros are supported

    # -----------------------------
    # (1) Basic data - Section 1
    # -----------------------------
    identity_type_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    national_id = db.Column(db.String(50), nullable=True, index=True)
    gender_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    marital_status_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    birth_date = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD
    religion_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    disability_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    home_governorate_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    locality_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    address = db.Column(db.String(255), nullable=True)
    phone = db.Column(db.String(50), nullable=True)
    mobile = db.Column(db.String(50), nullable=True)
    email = db.Column(db.String(255), nullable=True)

    # -----------------------------
    # (1) Basic data - Section 2 (Work Data)
    # -----------------------------
    work_governorate_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    work_location_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    employee_status_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    status_date = db.Column(db.String(10), nullable=True)
    status_note = db.Column(db.String(255), nullable=True)
    shift_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    hourly_number = db.Column(db.Float, nullable=True)  # الرقم في الساعة

    # -----------------------------
    # (1) Basic data - Section 3 (Placement)
    # -----------------------------
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id'), nullable=True, index=True)
    directorate_id = db.Column(db.Integer, db.ForeignKey('directorates.id'), nullable=True, index=True)
    department_id = db.Column(db.Integer, db.ForeignKey('departments.id'), nullable=True, index=True)
    section_id = db.Column(db.Integer, db.ForeignKey('sections.id'), nullable=True, index=True)
    division_id = db.Column(db.Integer, db.ForeignKey('divisions.id'), nullable=True, index=True)

    direct_manager_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)

    project_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    appointment_type_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    hire_date = db.Column(db.String(10), nullable=True)
    last_promotion_date = db.Column(db.String(10), nullable=True)

    job_category_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    job_grade_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    job_title_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    admin_title_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)

    # -----------------------------
    # (1) Basic data - Section 4 (Bank)
    # -----------------------------
    bank_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    bank_account = db.Column(db.String(100), nullable=True)

    notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id], back_populates="employee_file")
    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")

    # Convenience relationships
    organization = db.relationship('Organization', foreign_keys=[organization_id], lazy='joined')
    directorate = db.relationship('Directorate', foreign_keys=[directorate_id], lazy='joined')
    department = db.relationship('Department', foreign_keys=[department_id], lazy='joined')
    section = db.relationship('Section', foreign_keys=[section_id], lazy='joined')
    division = db.relationship('Division', foreign_keys=[division_id], lazy='joined')

    direct_manager = db.relationship('User', foreign_keys=[direct_manager_user_id], lazy='joined')


class EmployeeEmploymentHistory(db.Model):
    """Dated snapshots of an employee's work and assignment information."""
    __tablename__ = "employee_employment_history"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    effective_from = db.Column(db.String(10), nullable=True, index=True)
    effective_to = db.Column(db.String(10), nullable=True, index=True)
    snapshot_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        db.Index("ix_employee_employment_history_user_period", "user_id", "effective_from", "effective_to"),
    )



class EmployeeAttachment(db.Model):
    __tablename__ = "employee_attachment"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # Main type buckets (kept for compatibility + special PAYSLIP handling)
    attachment_type = db.Column(db.String(50), nullable=False, default="OTHER")  # PAYSLIP/OTHER

    # Detailed attachment type via lookup (category=ATTACH_TYPE). Optional.
    attachment_type_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)

    # Independent classification for grouping/filtering (category=ATTACH_CLASSIFICATION).
    attachment_classification_lookup_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_lookup_item.id"),
        nullable=True,
        index=True,
    )

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    note = db.Column(db.String(255), nullable=True)

    # Every employee-file attachment has a private archive copy owned by the
    # employee.  Keeping the link lets replacement and deletion stay in sync
    # without relying on a filename or description match.
    archived_file_id = db.Column(
        db.Integer,
        db.ForeignKey("archived_file.id"),
        nullable=True,
        index=True,
    )

    # Payslip period (month/year) - optional for backwards compatibility.
    # Used when attachment_type == 'PAYSLIP'.
    payslip_year = db.Column(db.Integer, nullable=True, index=True)
    payslip_month = db.Column(db.Integer, nullable=True, index=True)

    # Publishing control for payslips (draft vs sent/published)
    # Default is False to avoid accidental publishing.
    is_published = db.Column(db.Boolean, default=False, nullable=False, index=True)
    # If True, published will be shown/announced only to employees who match the program conditions.
    published_at = db.Column(db.DateTime, nullable=True)
    published_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)

    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")
    published_by = db.relationship("User", foreign_keys=[published_by_id], lazy="joined")
    archived_file = db.relationship("ArchivedFile", foreign_keys=[archived_file_id], lazy="joined")

    attachment_type_lookup = db.relationship("HRLookupItem", foreign_keys=[attachment_type_lookup_id], lazy="joined")
    attachment_classification_lookup = db.relationship(
        "HRLookupItem",
        foreign_keys=[attachment_classification_lookup_id],
        lazy="joined",
    )

    @property
    def payslip_period_label(self) -> str:
        """Human-friendly month/year label for payslips."""
        try:
            if self.payslip_year and self.payslip_month:
                return f"{int(self.payslip_year):04d}-{int(self.payslip_month):02d}"
        except Exception:
            pass
        return "-"


class EmployeeDependent(db.Model):
    __tablename__ = 'employee_dependent'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    full_name = db.Column(db.String(255), nullable=False, default='')
    relation_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)

    national_id = db.Column(db.String(50), nullable=True)
    gender_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    birth_date = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD
    allowance = db.Column(db.Float, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)

    user = db.relationship('User', foreign_keys=[user_id], lazy='joined')
    relation_lookup = db.relationship('HRLookupItem', foreign_keys=[relation_lookup_id], lazy='joined')
    gender_lookup = db.relationship('HRLookupItem', foreign_keys=[gender_lookup_id], lazy='joined')
    updated_by = db.relationship('User', foreign_keys=[updated_by_id], lazy='joined')


class EmployeeQualification(db.Model):
    __tablename__ = 'employee_qualification'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    degree_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    specialization_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    grade_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)  # التقدير
    qualification_date = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD

    university_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    country_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)

    notes = db.Column(db.String(255), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)

    user = db.relationship('User', foreign_keys=[user_id], lazy='joined')
    degree_lookup = db.relationship('HRLookupItem', foreign_keys=[degree_lookup_id], lazy='joined')
    specialization_lookup = db.relationship('HRLookupItem', foreign_keys=[specialization_lookup_id], lazy='joined')
    grade_lookup = db.relationship('HRLookupItem', foreign_keys=[grade_lookup_id], lazy='joined')
    university_lookup = db.relationship('HRLookupItem', foreign_keys=[university_lookup_id], lazy='joined')
    country_lookup = db.relationship('HRLookupItem', foreign_keys=[country_lookup_id], lazy='joined')
    updated_by = db.relationship('User', foreign_keys=[updated_by_id], lazy='joined')


class EmployeeSecondment(db.Model):
    __tablename__ = 'employee_secondment'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    date_from = db.Column(db.String(10), nullable=True)
    date_to = db.Column(db.String(10), nullable=True)

    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id'), nullable=True, index=True)
    directorate_id = db.Column(db.Integer, db.ForeignKey('directorates.id'), nullable=True, index=True)
    department_id = db.Column(db.Integer, db.ForeignKey('departments.id'), nullable=True, index=True)
    division_id = db.Column(db.Integer, db.ForeignKey('divisions.id'), nullable=True, index=True)

    direct_manager_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)

    work_governorate_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    work_location_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)
    admin_title_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True)

    details = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)

    user = db.relationship('User', foreign_keys=[user_id], lazy='joined')
    organization = db.relationship('Organization', foreign_keys=[organization_id], lazy='joined')
    directorate = db.relationship('Directorate', foreign_keys=[directorate_id], lazy='joined')
    department = db.relationship('Department', foreign_keys=[department_id], lazy='joined')
    division = db.relationship('Division', foreign_keys=[division_id], lazy='joined')
    direct_manager = db.relationship('User', foreign_keys=[direct_manager_user_id], lazy='joined')

    work_governorate_lookup = db.relationship('HRLookupItem', foreign_keys=[work_governorate_lookup_id], lazy='joined')
    work_location_lookup = db.relationship('HRLookupItem', foreign_keys=[work_location_lookup_id], lazy='joined')
    admin_title_lookup = db.relationship('HRLookupItem', foreign_keys=[admin_title_lookup_id], lazy='joined')

    updated_by = db.relationship('User', foreign_keys=[updated_by_id], lazy='joined')


class EmployeeDataSubmission(db.Model):
    """Staged employee questionnaire awaiting an explicit HR review/apply step."""

    __tablename__ = "employee_data_submission"

    id = db.Column(db.Integer, primary_key=True)
    employee_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    submitted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    source = db.Column(db.String(20), nullable=False, default="ONLINE", index=True)  # ONLINE/OFFLINE
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)  # PENDING/APPLIED/REJECTED
    schema_version = db.Column(db.String(50), nullable=False, default="EMP-DATA-FORM/V1.1")
    payload_json = db.Column(db.Text, nullable=False)
    payload_sha256 = db.Column(db.String(64), nullable=False, index=True)
    original_filename = db.Column(db.String(255), nullable=True)

    submitted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    applied_at = db.Column(db.DateTime, nullable=True)
    review_note = db.Column(db.Text, nullable=True)
    apply_summary_json = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    employee = db.relationship("User", foreign_keys=[employee_user_id], lazy="joined")
    submitted_by = db.relationship("User", foreign_keys=[submitted_by_id], lazy="joined")
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint(
            "employee_user_id",
            "payload_sha256",
            name="uq_employee_data_submission_employee_hash",
        ),
        db.CheckConstraint(
            "source IN ('ONLINE','OFFLINE')",
            name="ck_employee_data_submission_source",
        ),
        db.CheckConstraint(
            "status IN ('PENDING','APPLIED','REJECTED')",
            name="ck_employee_data_submission_status",
        ),
    )

    def payload(self) -> dict:
        try:
            return json.loads(self.payload_json or "{}") or {}
        except Exception:
            return {}

    def apply_summary(self) -> dict:
        try:
            return json.loads(self.apply_summary_json or "{}") or {}
        except Exception:
            return {}


# =========================================================

# Portal HR: Self-Service Requests (Light Workflow - داخل HR فقط)
# =========================================================

class HRSSWorkflowDefinition(db.Model):
    """Definition for HR self-service request workflows."""
    __tablename__ = "hr_ss_workflow_definition"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, index=True, nullable=False)  # CERTIFICATE / UPDATE_PROFILE / UPLOAD_DOCUMENTS
    name_ar = db.Column(db.String(200), nullable=False, default="")
    name_en = db.Column(db.String(200), nullable=False, default="")
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
class HRSSWorkflowStepDefinition(db.Model):
    """A step inside a definition. Approver can be a role or a specific user."""
    __tablename__ = "hr_ss_workflow_step_definition"

    id = db.Column(db.Integer, primary_key=True)
    definition_id = db.Column(db.Integer, db.ForeignKey("hr_ss_workflow_definition.id"), nullable=False, index=True)
    step_no = db.Column(db.Integer, nullable=False)  # 1..N

    approver_role = db.Column(db.String(50), nullable=True)  # e.g. HR / HR_MANAGER / GENERAL_MANAGER
    approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    sla_hours = db.Column(db.Integer, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    definition = db.relationship("HRSSWorkflowDefinition", backref=db.backref("steps", lazy="selectin"))
    approver_user = db.relationship("User", foreign_keys=[approver_user_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("definition_id", "step_no", name="uq_hr_ss_step_no"),
    )

    # ---- Compatibility aliases (helps older code / quick refactors) ----
    # If any older code uses workflow_id/workflow, keep it working.
    @property
    def workflow_id(self):
        return self.definition_id

    @property
    def workflow(self):
        return self.definition


class HRSSRequest(db.Model):
    """An HR self-service request instance."""
    __tablename__ = "hr_ss_request"
    __table_args__ = (
        db.Index("ix_hr_ss_request_status_id", "status", "id"),
    )

    id = db.Column(db.Integer, primary_key=True)

    requester_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    type_code = db.Column(db.String(50), nullable=False, index=True)  # matches HRSSWorkflowDefinition.code

    status = db.Column(db.String(30), nullable=False, default="DRAFT")  # DRAFT/SUBMITTED/IN_REVIEW/APPROVED/REJECTED/RETURNED/CANCELLED
    current_step_no = db.Column(db.Integer, nullable=True)

    payload_json = db.Column(db.Text, nullable=True)  # JSON string (keep SQLite friendly)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    submitted_at = db.Column(db.DateTime, nullable=True)
    closed_at = db.Column(db.DateTime, nullable=True)

    requester = db.relationship("User", foreign_keys=[requester_id], lazy="joined")

    def payload(self) -> dict:
        try:
            return json.loads(self.payload_json or "{}") or {}
        except Exception:
            return {}


class HRSSRequestApproval(db.Model):
    __tablename__ = "hr_ss_request_approval"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("hr_ss_request.id"), nullable=False, index=True)
    step_no = db.Column(db.Integer, nullable=False, index=True)

    approver_role = db.Column(db.String(50), nullable=True)
    approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    status = db.Column(db.String(20), nullable=False, default="PENDING")  # PENDING/APPROVED/REJECTED/RETURNED/SKIPPED
    note = db.Column(db.Text, nullable=True)

    acted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    acted_at = db.Column(db.DateTime, nullable=True)

    request = db.relationship("HRSSRequest", backref=db.backref("approvals", lazy="selectin"))
    approver_user = db.relationship("User", foreign_keys=[approver_user_id], lazy="joined")
    acted_by = db.relationship("User", foreign_keys=[acted_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("request_id", "step_no", name="uq_hr_ss_req_step"),
        db.Index(
            "ix_hr_ss_approval_status_user_request",
            "status",
            "approver_user_id",
            "request_id",
        ),
        db.Index(
            "ix_hr_ss_approval_status_role_norm_request",
            "status",
            db.func.upper(
                db.func.replace(
                    db.func.replace(
                        db.func.replace(approver_role, "_", ""),
                        "-",
                        "",
                    ),
                    " ",
                    "",
                )
            ),
            "request_id",
        ).ddl_if(dialect=("sqlite", "postgresql")),
    )


class HRSSRequestAttachment(db.Model):
    __tablename__ = "hr_ss_request_attachment"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("hr_ss_request.id"), nullable=False, index=True)

    doc_type = db.Column(db.String(50), nullable=False, default="OTHER")  # ID_CARD/BANK/CERTIFICATE/OTHER
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    note = db.Column(db.String(255), nullable=True)


    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    # Optional: who "published"/approved the attachment for official use
    published_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)


    request = db.relationship("HRSSRequest", backref=db.backref("attachments", lazy="selectin"))
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")
    published_by = db.relationship("User", foreign_keys=[published_by_id], lazy="joined")


# =========================================================
# Portal HR: Discipline & Legal (خفيف)
# =========================================================

class HRDisciplinaryCase(db.Model):
    __tablename__ = "hr_disciplinary_case"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    attendance_delay_case_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_attendance_delay_request.id"),
        nullable=True,
    )
    category = db.Column(db.String(30), nullable=False, default="VIOLATION")  # VIOLATION/WARNING/INVESTIGATION
    severity = db.Column(db.String(10), nullable=False, default="LOW")  # LOW/MED/HIGH
    status = db.Column(db.String(20), nullable=False, default="OPEN")  # OPEN/UNDER_REVIEW/CLOSED

    title = db.Column(db.String(200), nullable=False, default="")
    description = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    assigned_to_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    # Work location (optional)
    work_governorate_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True)
    work_location_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    closed_at = db.Column(db.DateTime, nullable=True)

    employee = db.relationship("User", foreign_keys=[employee_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    work_governorate = db.relationship("HRLookupItem", foreign_keys=[work_governorate_lookup_id], lazy="joined")
    work_location = db.relationship("HRLookupItem", foreign_keys=[work_location_lookup_id], lazy="joined")
    assigned_to = db.relationship("User", foreign_keys=[assigned_to_id], lazy="joined")

    __table_args__ = (
        db.Index(
            "uq_hr_disciplinary_case_attendance_delay_case",
            "attendance_delay_case_id",
            unique=True,
        ),
    )


class HRDisciplinaryAction(db.Model):
    __tablename__ = "hr_disciplinary_action"

    id = db.Column(db.Integer, primary_key=True)
    case_id = db.Column(db.Integer, db.ForeignKey("hr_disciplinary_case.id"), nullable=False, index=True)
    action_type = db.Column(db.String(30), nullable=False, default="NOTE")  # WARNING/HEARING/DECISION/NOTE
    note = db.Column(db.Text, nullable=True)
    action_date = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    case = db.relationship("HRDisciplinaryCase", backref=db.backref("actions", lazy="selectin"))
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
class HRDisciplinaryAttachment(db.Model):
    __tablename__ = "hr_disciplinary_attachment"

    id = db.Column(db.Integer, primary_key=True)
    case_id = db.Column(db.Integer, db.ForeignKey("hr_disciplinary_case.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    note = db.Column(db.String(255), nullable=True)

    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    published_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    case = db.relationship("HRDisciplinaryCase", backref=db.backref("attachments", lazy="selectin"))
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")
    published_by = db.relationship("User", foreign_keys=[published_by_id], lazy="joined")


# =========================================================
# Portal HR: Documents Portal (سياسات/نماذج)
# =========================================================

class HRDoc(db.Model):
    __tablename__ = "hr_doc"

    id = db.Column(db.Integer, primary_key=True)
    title_ar = db.Column(db.String(200), nullable=False, default="")
    title_en = db.Column(db.String(200), nullable=False, default="")
    category = db.Column(db.String(30), nullable=False, default="POLICY")  # POLICY/FORM/PROCEDURE
    is_published = db.Column(db.Boolean, default=True, nullable=False)

    current_version_id = db.Column(db.Integer, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
class HRDocVersion(db.Model):
    __tablename__ = "hr_doc_version"

    id = db.Column(db.Integer, primary_key=True)
    doc_id = db.Column(db.Integer, db.ForeignKey("hr_doc.id"), nullable=False, index=True)

    version_no = db.Column(db.Integer, nullable=False, default=1)
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)

    change_log = db.Column(db.String(255), nullable=True)
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    effective_date = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    doc = db.relationship("HRDoc", backref=db.backref("versions", lazy="selectin"))
    approved_by = db.relationship("User", foreign_keys=[approved_by_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    __table_args__ = (
        db.UniqueConstraint("doc_id", "version_no", name="uq_hr_doc_version"),
    )


class WorkflowReportEmailDelivery(db.Model):
    """One scheduled or on-demand Masar workflow report email run."""

    __tablename__ = "workflow_report_email_delivery"

    id = db.Column(db.Integer, primary_key=True)
    report_key = db.Column(db.String(80), nullable=False, default="EMPLOYEE_WORKFLOW", index=True)
    slot_key = db.Column(db.String(120), nullable=False, unique=True, index=True)
    run_date = db.Column(db.String(10), nullable=False, index=True)
    scheduled_time = db.Column(db.String(20), nullable=False, default="10:00", index=True)
    trigger = db.Column(db.String(20), nullable=False, default="SCHEDULED", index=True)
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    recipient_count = db.Column(db.Integer, nullable=False, default=0)
    employee_count = db.Column(db.Integer, nullable=False, default=0)
    assignment_count = db.Column(db.Integer, nullable=False, default=0)
    sent_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.Index(
            "ix_workflow_report_email_delivery_report_date",
            "report_key",
            "run_date",
            "scheduled_time",
        ),
        db.Index(
            "ix_workflow_report_email_delivery_status_date",
            "status",
            "run_date",
        ),
    )



# =========================================================
# Portal HR: Attendance Masterdata (Schedules + Permissions + Leaves)
# =========================================================


class WorkSchedule(db.Model):
    """Work schedule definition.

    Times are stored as 'HH:MM' strings to keep migrations simple.
    For SHIFT schedules, define days in WorkScheduleDay rows.
    """
    __tablename__ = "work_schedule"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    kind = db.Column(db.String(20), nullable=False, default="FIXED")  # FIXED/FLEX/SHIFT/RAMADAN/REMOTE

    # For FIXED/FLEX/RAMADAN/REMOTE
    start_time = db.Column(db.String(5), nullable=True)  # HH:MM
    end_time = db.Column(db.String(5), nullable=True)  # HH:MM

    required_minutes = db.Column(db.Integer, nullable=True)  # for FLEX/REMOTE
    break_minutes = db.Column(db.Integer, default=0, nullable=False)
    grace_minutes = db.Column(db.Integer, default=0, nullable=False)
    # Separate grace windows. ``grace_minutes`` remains as a legacy fallback.
    start_grace_minutes = db.Column(db.Integer, nullable=True)
    end_grace_minutes = db.Column(db.Integer, nullable=True)
    overtime_threshold_minutes = db.Column(db.Integer, nullable=True)  # minutes after end_time to start overtime

    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
class WorkScheduleDay(db.Model):
    """Per-day configuration for SHIFT schedules."""
    __tablename__ = "work_schedule_day"

    id = db.Column(db.Integer, primary_key=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey("work_schedule.id"), nullable=False, index=True)
    weekday = db.Column(db.Integer, nullable=False, index=True)  # 0=Mon ... 6=Sun

    start_time = db.Column(db.String(5), nullable=True)
    end_time = db.Column(db.String(5), nullable=True)
    break_minutes = db.Column(db.Integer, default=0, nullable=False)
    grace_minutes = db.Column(db.Integer, default=0, nullable=False)

    schedule = db.relationship("WorkSchedule", backref=db.backref("days", lazy="selectin"))

    __table_args__ = (
        db.UniqueConstraint("schedule_id", "weekday", name="uq_schedule_day"),
    )


class EmployeeScheduleAssignment(db.Model):
    __tablename__ = "employee_schedule_assignment"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey("work_schedule.id"), nullable=False, index=True)
    start_date = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD
    end_date = db.Column(db.String(10), nullable=True, index=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    schedule = db.relationship("WorkSchedule", foreign_keys=[schedule_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    __table_args__ = (
        db.Index("ix_emp_schedule_user_active", "user_id", "is_active"),
    )


class HRAttendanceSchedulePlan(db.Model):
    """A versioned recurring schedule or change request for one employee.

    ``period_start`` is the date from which the seven-day pattern becomes
    effective.  The pattern remains in force until a later published plan
    replaces it.  ``BASELINE`` rows are created and published by HR, while
    ``CHANGE_REQUEST`` rows remain non-effective until the approval path
    reaches its final step.  A change request may be limited to its selected
    seven-day period (``WEEKLY``) or remain in force until a later approved
    plan (``PERMANENT``).
    """

    __tablename__ = "hr_attendance_schedule_plan"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    manager_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    general_director_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    period_start = db.Column(db.String(10), nullable=False, index=True)
    # Preserved for the stored seven-day template preview; it is not an
    # expiration date for the recurring schedule.
    period_end = db.Column(db.String(10), nullable=False, index=True)
    version_no = db.Column(db.Integer, nullable=False, default=1)
    replaces_plan_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_attendance_schedule_plan.id"),
        nullable=True,
        index=True,
    )
    status = db.Column(db.String(24), nullable=False, default="DRAFT", index=True)
    request_type = db.Column(db.String(24), nullable=False, default="BASELINE", index=True)
    change_scope = db.Column(db.String(16), nullable=False, default="PERMANENT", index=True)
    employee_note = db.Column(db.Text, nullable=True)
    manager_note = db.Column(db.Text, nullable=True)
    submitted_at = db.Column(db.DateTime, nullable=True)
    manager_approved_at = db.Column(db.DateTime, nullable=True)
    manager_approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    general_director_approved_at = db.Column(db.DateTime, nullable=True)
    general_director_approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    admin_approved_at = db.Column(db.DateTime, nullable=True)
    admin_approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    final_approved_at = db.Column(db.DateTime, nullable=True)
    final_approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    manager = db.relationship("User", foreign_keys=[manager_user_id], lazy="joined")
    general_director = db.relationship("User", foreign_keys=[general_director_user_id], lazy="joined")
    manager_approved_by = db.relationship("User", foreign_keys=[manager_approved_by_id], lazy="joined")
    general_director_approved_by = db.relationship("User", foreign_keys=[general_director_approved_by_id], lazy="joined")
    admin_approved_by = db.relationship("User", foreign_keys=[admin_approved_by_id], lazy="joined")
    final_approved_by = db.relationship("User", foreign_keys=[final_approved_by_id], lazy="joined")
    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint(
            "user_id",
            "period_start",
            "version_no",
            name="uq_hr_att_schedule_user_period_version",
        ),
        db.Index(
            "ix_hr_att_schedule_period_status",
            "period_start",
            "status",
        ),
        db.Index(
            "ix_hr_att_schedule_period_request_type",
            "period_start",
            "request_type",
        ),
        db.Index(
            "ix_hr_att_schedule_request_status_updated",
            "request_type",
            "status",
            "updated_at",
            "id",
        ),
    )


class HRAttendanceScheduleDay(db.Model):
    """One weekday template inside a versioned recurring attendance schedule."""

    __tablename__ = "hr_attendance_schedule_day"

    id = db.Column(db.Integer, primary_key=True)
    plan_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_attendance_schedule_plan.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    work_date = db.Column(db.String(10), nullable=False, index=True)
    day_type = db.Column(db.String(20), nullable=False, default="WORK")
    schedule_id = db.Column(db.Integer, db.ForeignKey("work_schedule.id"), nullable=True)
    start_time = db.Column(db.String(5), nullable=True)
    end_time = db.Column(db.String(5), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    edit_source = db.Column(db.String(24), nullable=False, default="EMPLOYEE")
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    plan = db.relationship(
        "HRAttendanceSchedulePlan",
        backref=db.backref(
            "days",
            lazy="selectin",
            cascade="all, delete-orphan",
            order_by="HRAttendanceScheduleDay.work_date",
        ),
    )
    schedule = db.relationship("WorkSchedule", foreign_keys=[schedule_id], lazy="joined")
    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("plan_id", "work_date", name="uq_hr_att_schedule_plan_day"),
        db.Index("ix_hr_att_schedule_day_date_type", "work_date", "day_type"),
    )


class HRAttendanceScheduleChangeRequest(db.Model):
    """Snapshot for the standalone workflow that changes an employee schedule.

    The current schedule is copied into JSON for an immutable comparison.  A
    requested schedule is kept here while the workflow is pending; an actual
    ``HRAttendanceSchedulePlan`` is created only after the final approval.
    """

    __tablename__ = "hr_attendance_schedule_change_request"

    id = db.Column(db.Integer, primary_key=True)
    workflow_request_id = db.Column(
        db.Integer,
        db.ForeignKey("workflow_request.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    employee_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    source_plan_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_attendance_schedule_plan.id"),
        nullable=True,
        index=True,
    )
    period_start = db.Column(db.String(10), nullable=False, index=True)
    period_end = db.Column(db.String(10), nullable=False, index=True)
    change_scope = db.Column(db.String(16), nullable=False, default="PERMANENT", index=True)
    reason = db.Column(db.Text, nullable=False)
    current_schedule_json = db.Column(db.Text, nullable=False)
    requested_schedule_json = db.Column(db.Text, nullable=False)
    comparison_text = db.Column(db.Text, nullable=False)

    # Freeze the concrete approval chain at submission time for auditability.
    manager_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    general_director_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    hr_approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    secretary_general_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)
    applied_plan_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_attendance_schedule_plan.id"),
        nullable=True,
        index=True,
    )
    activated_at = db.Column(db.DateTime, nullable=True)
    activated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    rejected_at = db.Column(db.DateTime, nullable=True)
    rejected_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    workflow_request = db.relationship(
        "WorkflowRequest",
        backref=db.backref(
            "attendance_schedule_change_request",
            uselist=False,
            cascade="all, delete-orphan",
            single_parent=True,
        ),
        foreign_keys=[workflow_request_id],
    )
    employee = db.relationship("User", foreign_keys=[employee_id], lazy="joined")
    source_plan = db.relationship(
        "HRAttendanceSchedulePlan",
        foreign_keys=[source_plan_id],
        lazy="joined",
    )
    applied_plan = db.relationship(
        "HRAttendanceSchedulePlan",
        foreign_keys=[applied_plan_id],
        lazy="joined",
    )
    manager = db.relationship("User", foreign_keys=[manager_user_id], lazy="joined")
    general_director = db.relationship("User", foreign_keys=[general_director_user_id], lazy="joined")
    hr_approver = db.relationship("User", foreign_keys=[hr_approver_user_id], lazy="joined")
    secretary_general = db.relationship("User", foreign_keys=[secretary_general_user_id], lazy="joined")
    activated_by = db.relationship("User", foreign_keys=[activated_by_id], lazy="joined")
    rejected_by = db.relationship("User", foreign_keys=[rejected_by_id], lazy="joined")

    __table_args__ = (
        db.Index(
            "ix_hr_att_schedule_change_status_period",
            "status",
            "period_start",
            "id",
        ),
        db.Index(
            "ix_hr_att_schedule_change_employee_status",
            "employee_id",
            "status",
            "updated_at",
        ),
    )


class WorkPolicy(db.Model):
    """Work policies control *days* and *place* rules.

    This is intentionally lightweight (no heavy rule engine):
      - days_policy: FIXED or HYBRID_WEEKLY_QUOTA
      - fixed_days_mask: bitmask for weekdays (0=Mon ... 6=Sun)
      - hybrid quotas: how many office/remote days per week
      - location_policy: ONSITE / REMOTE / HYBRID
    """
    __tablename__ = "work_policy"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)

    days_policy = db.Column(db.String(40), nullable=False, default="FIXED")
    fixed_days_mask = db.Column(db.Integer, nullable=True)  # bitmask (Mon..Sun)

    hybrid_office_days = db.Column(db.Integer, nullable=True)
    hybrid_remote_days = db.Column(db.Integer, nullable=True)
    # FLEXIBLE: any office days may satisfy the weekly quota.
    # FIXED: office days must match hybrid_fixed_days_mask.
    hybrid_selection_mode = db.Column(db.String(20), nullable=False, default="FLEXIBLE")
    hybrid_fixed_days_mask = db.Column(db.Integer, nullable=True)

    location_policy = db.Column(db.String(20), nullable=False, default="ONSITE")

    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
class WorkAssignment(db.Model):
    """Assign a schedule template + policy to a target (user/role/department) within a date range."""
    __tablename__ = "work_assignment"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=True)  # e.g. "اعتيادي" / "عن بعد"

    schedule_id = db.Column(db.Integer, db.ForeignKey("work_schedule.id"), nullable=False, index=True)
    policy_id = db.Column(db.Integer, db.ForeignKey("work_policy.id"), nullable=True, index=True)

    target_type = db.Column(db.String(20), nullable=False)  # USER / ROLE / DEPARTMENT
    target_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    target_role = db.Column(db.String(80), nullable=True, index=True)
    target_department_id = db.Column(db.Integer, db.ForeignKey("departments.id"), nullable=True, index=True)

    start_date = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD
    end_date = db.Column(db.String(10), nullable=True, index=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    schedule = db.relationship("WorkSchedule", foreign_keys=[schedule_id], lazy="joined")
    policy = db.relationship("WorkPolicy", foreign_keys=[policy_id], lazy="joined")
    user = db.relationship("User", foreign_keys=[target_user_id], lazy="joined")
    department = db.relationship("Department", foreign_keys=[target_department_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    __table_args__ = (
        db.Index("ix_work_assignment_active", "is_active", "target_type"),
    )


class HRPermissionType(db.Model):
    """Types of permissions/moghaderat (مغادرة/إذن)."""
    __tablename__ = "hr_permission_type"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), nullable=False, unique=True, index=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    requires_approval = db.Column(db.Boolean, default=True, nullable=False)
    max_hours = db.Column(db.Integer, nullable=True)
    counts_as_work = db.Column(db.Boolean, default=False, nullable=False)  # if true, doesn't reduce work minutes
    deduct_from_allowance = db.Column(db.Boolean, default=True, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
class HRLeaveType(db.Model):
    """Leave types (إجازات)."""
    __tablename__ = "hr_leave_type"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), nullable=False, unique=True, index=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    requires_approval = db.Column(db.Boolean, default=True, nullable=False)
    max_days = db.Column(db.Integer, nullable=True)
    # Default annual balance (days). Optional; used for leave balance reports/alerts.
    default_balance_days = db.Column(db.Integer, nullable=True)
    # Whether approved days from this type consume the employee's leave balance.
    # Examples: annual, sick, maternity and paternity leave normally consume a balance.
    deduct_from_balance = db.Column(db.Boolean, default=True, nullable=False)
    # Determines whether a new annual balance is made available automatically
    # for this leave type.  MANUAL is used for compensatory leave and ONCE for
    # Hajj; YEARLY is used by annual, sick, maternity and paternity balances.
    balance_renewal_policy = db.Column(
        db.String(20),
        default="YEARLY",
        nullable=False,
    )
    balance_source_leave_type_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_leave_type.id"),
        nullable=True,
        index=True,
    )
    # Basis for calculating the duration of this leave type.  Calendar days
    # include weekly holidays, while working days exclude them.
    day_count_basis = db.Column(db.String(20), default="WORKING_DAYS", nullable=False)
    # When enabled, official holidays are excluded from the duration in
    # addition to any handling of weekly holidays defined by day_count_basis.
    exclude_official_holidays = db.Column(db.Boolean, default=False, nullable=False)
    # Optional: exceptional maximum duration (e.g., chronic sick leave extension).
    # If set, a request may exceed max_days up to this limit, but typically requires HR approval.
    exception_max_days = db.Column(db.Integer, nullable=True)
    exception_requires_hr = db.Column(db.Boolean, default=True, nullable=False)
    # When approving an exceptional duration, require a decision note (useful for medical cases).
    exception_requires_note = db.Column(db.Boolean, default=False, nullable=False)
    # Supporting documents (e.g., medical report).
    requires_documents = db.Column(db.Boolean, default=False, nullable=False)
    documents_hint = db.Column(db.String(255), nullable=True)
    is_external = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    balance_source_leave_type = db.relationship(
        "HRLeaveType",
        foreign_keys=[balance_source_leave_type_id],
        remote_side=[id],
        lazy="selectin",
    )
class HRLeaveGradeEntitlement(db.Model):
    """Per-grade annual entitlement (allowed days) per leave type.

    Example: PERSONAL leave = 30/31/32 depending on administrative grade.
    """
    __tablename__ = "hr_leave_grade_entitlement"

    id = db.Column(db.Integer, primary_key=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey("hr_leave_type.id"), nullable=False, index=True)
    grade = db.Column(db.String(50), nullable=False, index=True)
    allowed_days = db.Column(db.Integer, nullable=False, default=0)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        db.UniqueConstraint("leave_type_id", "grade", name="uq_leave_grade_entitlement"),
    )


# =========================================================
# Portal HR: Employee Requests (Leaves / Permissions)
# =========================================================


class HRLeaveRequest(db.Model):
    """Employee leave request (طلب إجازة).

    Stored as simple strings (YYYY-MM-DD) to keep migrations easy.
    """

    __tablename__ = "hr_leave_request"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey("hr_leave_type.id"), nullable=False, index=True)

    start_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD
    end_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD
    days = db.Column(db.Integer, nullable=True)

    # --- Admin portal fields ---
    leave_place = db.Column(db.String(20), nullable=True, index=True)  # INTERNAL/EXTERNAL
    entered_by = db.Column(db.String(20), nullable=False, default='UNSPEC', index=True)  # SELF/ADMIN/UNSPEC
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)
    admin_status_id = db.Column(db.Integer, db.ForeignKey('hr_status_def.id'), nullable=True, index=True)

    # Machine-generated leave rows keep an explicit, queryable source instead
    # of relying on a note string.  ``source_attendance_day`` also makes the
    # daily reconciliation idempotent when the background job runs repeatedly.
    source = db.Column(db.String(30), nullable=True, index=True)  # ATTENDANCE_AUTO / NULL
    source_attendance_day = db.Column(db.String(10), nullable=True, index=True)

    # An automatically charged annual day may later be superseded by an
    # approved sick leave (or by an approved manual attendance correction).
    # Keeping the original row provides an auditable balance trail.
    replaced_by_leave_request_id = db.Column(
        db.Integer,
        db.ForeignKey('hr_leave_request.id'),
        nullable=True,
        index=True,
    )
    replaced_at = db.Column(db.DateTime, nullable=True, index=True)
    replacement_reason = db.Column(db.String(80), nullable=True)

    # External leave fields (optional)
    travel_country = db.Column(db.String(120), nullable=True)
    travel_city = db.Column(db.String(120), nullable=True)
    travel_address = db.Column(db.String(255), nullable=True)
    travel_contact_phone = db.Column(db.String(50), nullable=True)
    travel_purpose = db.Column(db.Text, nullable=True)
    border_crossing = db.Column(db.String(120), nullable=True)

    note = db.Column(db.Text, nullable=True)

    # DRAFT/SUBMITTED/APPROVED/REJECTED/CANCELLED
    status = db.Column(db.String(20), default="SUBMITTED", nullable=False, index=True)

    submitted_at = db.Column(db.DateTime, nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)

    approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    decision_note = db.Column(db.Text, nullable=True)
    # Filled by the direct manager before approving the official leave form.
    covering_employee_name = db.Column(db.String(200), nullable=True)
    # Reminders for pending approvals
    reminder_sent_at = db.Column(db.DateTime, nullable=True)
    reminder_count = db.Column(db.Integer, nullable=False, default=0)

    # Cancellation / stop future deduction
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancelled_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    cancelled_from_status = db.Column(db.String(20), nullable=True)
    cancel_note = db.Column(db.Text, nullable=True)
    # Inclusive last day to count as used when cancelled (YYYY-MM-DD).
    cancel_effective_date = db.Column(db.String(10), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    leave_type = db.relationship("HRLeaveType", foreign_keys=[leave_type_id], lazy="joined")
    approver_user = db.relationship("User", foreign_keys=[approver_user_id], lazy="joined")
    decided_by = db.relationship("User", foreign_keys=[decided_by_id], lazy="joined")
    cancelled_by_user = db.relationship("User", foreign_keys=[cancelled_by_id], lazy="joined")
    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy='joined')
    admin_status = db.relationship('HRStatusDef', foreign_keys=[admin_status_id], lazy='joined')
    replacement_request = db.relationship(
        'HRLeaveRequest',
        foreign_keys=[replaced_by_leave_request_id],
        remote_side=[id],
        lazy='joined',
    )

    attachments = db.relationship("HRLeaveAttachment", back_populates="request", cascade="all, delete-orphan", lazy="selectin")

    __table_args__ = (
        db.Index("ix_hr_leave_req_user_status", "user_id", "status"),
        db.Index("ix_hr_leave_req_approver_status", "approver_user_id", "status"),
        db.UniqueConstraint(
            "user_id",
            "source",
            "source_attendance_day",
            name="uq_hr_leave_attendance_auto_day",
        ),
    )




class HRLeaveAttachment(db.Model):
    """Attachments for leave requests (e.g., medical reports).

    Stored under instance/uploads/leaves/<request_id>/
    """

    __tablename__ = 'hr_leave_attachment'

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey('hr_leave_request.id'), nullable=False, index=True)

    doc_type = db.Column(db.String(50), nullable=True)  # e.g., REPORT
    original_name = db.Column(db.String(255), nullable=True)
    stored_name = db.Column(db.String(255), nullable=True)

    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)

    request = db.relationship('HRLeaveRequest', back_populates='attachments', lazy='joined')
    uploaded_by = db.relationship('User', foreign_keys=[uploaded_by_id], lazy='joined')

    __table_args__ = (
        db.Index('ix_hr_leave_att_req', 'request_id'),
    )



class HRLeaveBalance(db.Model):
    __tablename__ = 'hr_leave_balance'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey('hr_leave_type.id'), nullable=False, index=True)
    year = db.Column(db.Integer, nullable=False, index=True)

    # Entitlement days for the year
    total_days = db.Column(db.Integer, nullable=False, default=0)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship('User', lazy='selectin')
    leave_type = db.relationship('HRLeaveType', lazy='selectin')

    __table_args__ = (
        db.UniqueConstraint('user_id', 'leave_type_id', 'year', name='uq_hr_leave_balance_user_type_year'),
    )


class HRLeaveBalanceAdjustment(db.Model):
    __tablename__ = 'hr_leave_balance_adjustment'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey('hr_leave_type.id'), nullable=False, index=True)
    year = db.Column(db.Integer, nullable=False, index=True)
    days_delta = db.Column(db.Float, nullable=False)
    reason = db.Column(db.Text, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    user = db.relationship('User', foreign_keys=[user_id], lazy='joined')
    leave_type = db.relationship('HRLeaveType', foreign_keys=[leave_type_id], lazy='joined')
    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy='joined')

    __table_args__ = (
        db.Index(
            'ix_hr_leave_balance_adjustment_user_year_type',
            'user_id',
            'year',
            'leave_type_id',
        ),
    )


class HRLeaveRolloverDecision(db.Model):
    """A planned or effective annual-leave rollover decision.

    The decision can be recorded before its target year begins.  Balance
    adjustments are created only when the target year becomes effective, while
    later changes retain the original movement and add an auditable correction.
    """

    __tablename__ = 'hr_leave_rollover_decision'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey('hr_leave_type.id'), nullable=False, index=True)
    source_year = db.Column(db.Integer, nullable=False, index=True)
    target_year = db.Column(db.Integer, nullable=False, index=True)
    decision = db.Column(db.String(20), nullable=False)  # DELETE / TRANSFER / EXTEND
    transfer_days = db.Column(db.Float, nullable=False, default=0.0)
    # EXTEND keeps the old balance usable from 1 January of target_year for
    # this many calendar days.  It is removed automatically when the period
    # ends; transfer_days remains reserved for the current-year carryover.
    extension_days = db.Column(db.Integer, nullable=False, default=0)
    note = db.Column(db.Text, nullable=True)

    # Set only when the decision becomes effective on 1 January of target_year.
    applied_source_days = db.Column(db.Float, nullable=True)
    applied_transfer_days = db.Column(db.Float, nullable=True)
    applied_at = db.Column(db.DateTime, nullable=True, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    user = db.relationship('User', foreign_keys=[user_id], lazy='joined')
    leave_type = db.relationship('HRLeaveType', foreign_keys=[leave_type_id], lazy='joined')
    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy='joined')
    updated_by = db.relationship('User', foreign_keys=[updated_by_id], lazy='joined')

    __table_args__ = (
        db.UniqueConstraint(
            'user_id',
            'leave_type_id',
            'source_year',
            'target_year',
            name='uq_hr_leave_rollover_decision_scope',
        ),
        db.Index(
            'ix_hr_leave_rollover_due',
            'target_year',
            'applied_at',
        ),
    )


class HRPermissionRequest(db.Model):
    """Employee permission/moghadera request (طلب مغادرة/إذن)."""

    __tablename__ = "hr_permission_request"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    permission_type_id = db.Column(db.Integer, db.ForeignKey("hr_permission_type.id"), nullable=False, index=True)

    day = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD
    from_time = db.Column(db.String(5), nullable=True)  # HH:MM
    to_time = db.Column(db.String(5), nullable=True)  # HH:MM
    hours = db.Column(db.Integer, nullable=True)

    note = db.Column(db.Text, nullable=True)

    # DRAFT/SUBMITTED/APPROVED/REJECTED/CANCELLED
    status = db.Column(db.String(20), default="SUBMITTED", nullable=False, index=True)

    submitted_at = db.Column(db.DateTime, nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)

    approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    decision_note = db.Column(db.Text, nullable=True)

    # Cancellation (optional)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancelled_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    cancelled_from_status = db.Column(db.String(20), nullable=True)

    # Created by (admin who entered the permission on behalf of an employee, or the employee themselves)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    # Optional attachment
    attachment_name = db.Column(db.String(255), nullable=True)
    attachment_path = db.Column(db.String(400), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    permission_type = db.relationship("HRPermissionType", foreign_keys=[permission_type_id], lazy="joined")
    approver_user = db.relationship("User", foreign_keys=[approver_user_id], lazy="joined")
    decided_by = db.relationship("User", foreign_keys=[decided_by_id], lazy="joined")
    cancelled_by_user = db.relationship("User", foreign_keys=[cancelled_by_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    __table_args__ = (
        db.Index("ix_hr_perm_req_user_status", "user_id", "status"),
        db.Index("ix_hr_perm_req_status_day_user", "status", "day", "user_id"),
        db.Index("ix_hr_perm_req_approver_status", "approver_user_id", "status"),
    )


class HRPermissionRequestRevision(db.Model):
    """Immutable before/after snapshot when an approved departure is resubmitted.

    The main request deliberately keeps its identity so links, attendance
    reports, and the original approval remain connected.  This table supplies
    the missing audit trail needed to show approvers exactly what changed.
    """

    __tablename__ = "hr_permission_request_revision"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_permission_request.id"),
        nullable=False,
        index=True,
    )
    revision_no = db.Column(db.Integer, nullable=False)

    previous_permission_type_name = db.Column(db.String(255), nullable=True)
    current_permission_type_name = db.Column(db.String(255), nullable=True)
    previous_day = db.Column(db.String(10), nullable=True)
    current_day = db.Column(db.String(10), nullable=True)
    previous_from_time = db.Column(db.String(5), nullable=True)
    current_from_time = db.Column(db.String(5), nullable=True)
    previous_to_time = db.Column(db.String(5), nullable=True)
    current_to_time = db.Column(db.String(5), nullable=True)
    previous_note = db.Column(db.Text, nullable=True)
    current_note = db.Column(db.Text, nullable=True)

    reason = db.Column(db.Text, nullable=True)
    resubmitted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    resubmitted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    request = db.relationship(
        "HRPermissionRequest",
        foreign_keys=[request_id],
        backref=db.backref("revisions", lazy="selectin", cascade="all, delete-orphan"),
    )
    resubmitted_by = db.relationship("User", foreign_keys=[resubmitted_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("request_id", "revision_no", name="uq_hr_perm_revision_request_number"),
        db.Index("ix_hr_perm_revision_request_submitted", "request_id", "resubmitted_at"),
    )


class HRRequestApprovalStep(db.Model):
    """Runtime approval step for leave and permission requests.

    ``request_kind`` keeps the table independent from the two legacy request
    tables while the existing status/approver columns remain available for
    reports and older screens.
    """

    __tablename__ = "hr_request_approval_step"

    id = db.Column(db.Integer, primary_key=True)
    request_kind = db.Column(db.String(20), nullable=False, index=True)  # LEAVE/PERMISSION
    request_id = db.Column(db.Integer, nullable=False, index=True)
    # A request can be reopened after final approval.  The regular step order
    # remains globally unique for old SQLite databases, while this value groups
    # the visible history into its original and resubmitted approval rounds.
    flow_revision = db.Column(db.Integer, nullable=False, default=1, index=True)
    step_order = db.Column(db.Integer, nullable=False)
    stage_code = db.Column(db.String(40), nullable=False, index=True)
    approver_scope = db.Column(db.String(30), nullable=False, default="USER")  # USER/HR/SECRETARY_GENERAL
    approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    # JSON snapshot of parallel user approvers. ``approver_user_id`` remains
    # the first approver for compatibility with legacy reports/screens.
    approver_user_ids = db.Column(db.Text, nullable=True)
    # Immutable snapshot of the candidates assigned when this stage started.
    # Escalation changes ``approver_user_ids`` to the current escalation target,
    # but the original manager list must remain visible in the approval trail.
    initial_approver_user_ids = db.Column(db.Text, nullable=True)

    # WAITING/PENDING/VIEW_ONLY/APPROVED/REJECTED/SKIPPED/CANCELLED
    status = db.Column(db.String(20), nullable=False, default="WAITING", index=True)
    assigned_at = db.Column(db.DateTime, nullable=True)
    due_at = db.Column(db.DateTime, nullable=True, index=True)
    reminder_sent_at = db.Column(db.DateTime, nullable=True)
    reminder_count = db.Column(db.Integer, nullable=False, default=0)

    decided_at = db.Column(db.DateTime, nullable=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    decision_note = db.Column(db.Text, nullable=True)

    # A delayed manager request may be reassigned to a delegate/deputy or the
    # next organizational manager. This never represents automatic approval.
    escalated_at = db.Column(db.DateTime, nullable=True)
    escalated_from_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    escalation_count = db.Column(db.Integer, nullable=False, default=0)
    escalation_reason = db.Column(db.String(120), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    approver_user = db.relationship("User", foreign_keys=[approver_user_id], lazy="joined")
    decided_by = db.relationship("User", foreign_keys=[decided_by_id], lazy="joined")
    escalated_from_user = db.relationship("User", foreign_keys=[escalated_from_user_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("request_kind", "request_id", "step_order", name="uq_hr_req_step_kind_request_order"),
        db.Index("ix_hr_req_step_current", "request_kind", "status", "approver_user_id"),
    )


class HRRequestObserver(db.Model):
    """Read-only CC recipient recorded at submission or after final approval."""

    __tablename__ = "hr_request_observer"

    id = db.Column(db.Integer, primary_key=True)
    request_kind = db.Column(db.String(20), nullable=False, index=True)
    request_id = db.Column(db.Integer, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    observer_scope = db.Column(db.String(40), nullable=False)  # HR/GENERAL_DIRECTOR/SECRETARIAT/SECRETARY_GENERAL
    notified_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("request_kind", "request_id", "user_id", name="uq_hr_req_observer_kind_request_user"),
        db.Index("ix_hr_req_observer_user_kind", "user_id", "request_kind"),
    )


class HRMonthlyPermissionAllowance(db.Model):
    """Per-employee allowed permission hours per month.

    Used by the monthly leave report to exempt a number of hours from deduction.
    """

    __tablename__ = "hr_monthly_permission_allowance"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    year = db.Column(db.Integer, nullable=False, index=True)
    month = db.Column(db.Integer, nullable=False, index=True)

    allowed_hours = db.Column(db.Integer, nullable=False, default=0)

    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("user_id", "year", "month", name="uq_hr_perm_allow_user_year_month"),
        db.CheckConstraint("month >= 1 AND month <= 12", name="ck_hr_perm_allow_month"),
    )


class AttendanceDailySummary(db.Model):
    """Computed daily attendance KPIs per employee."""
    __tablename__ = "attendance_daily_summary"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # Date range (from/to). If day_to is NULL, it is a single-day record.
    day = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD (from)
    day_to = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD (to)

    # Target kind (future-proof). Currently we support USER only.
    target_kind = db.Column(db.String(20), nullable=True, default="USER")

    schedule_id = db.Column(db.Integer, db.ForeignKey("work_schedule.id"), nullable=True)

    first_in = db.Column(db.DateTime, nullable=True)
    last_out = db.Column(db.DateTime, nullable=True)

    work_minutes = db.Column(db.Integer, default=0, nullable=False)
    break_minutes = db.Column(db.Integer, default=0, nullable=False)
    late_minutes = db.Column(db.Integer, default=0, nullable=False)
    early_leave_minutes = db.Column(db.Integer, default=0, nullable=False)
    overtime_minutes = db.Column(db.Integer, default=0, nullable=False)

    status = db.Column(db.String(20), default="OK", nullable=False)  # OK/INCOMPLETE/ABSENT
    computed_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    schedule = db.relationship("WorkSchedule", foreign_keys=[schedule_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("user_id", "day", name="uq_att_daily_user_day"),
        db.Index("ix_att_daily_day", "day"),
        db.Index("ix_att_daily_day_status", "day", "status"),
    )


class AttendanceFollowup(db.Model):
    """One review per employee/day, or one recommendation per report scope."""
    __tablename__ = "attendance_followup"
    key = db.Column(db.String(90), primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    day = db.Column(db.String(10))
    counted = db.Column(db.Boolean, nullable=False, default=False)
    reply = db.Column(db.Text)
    note = db.Column(db.Text)
    proposal = db.Column(db.String(32))
    editor_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    version = db.Column(db.Integer, nullable=False)
    __mapper_args__ = {"version_id_col": version}


class AttendanceReportAssignment(db.Model):
    """Independent placement of an employee in the printed attendance report.

    This is deliberately separate from the employee's real organisational
    structure.  The same employee may be placed in more than one report
    group, which is useful for the compact printed roster requested by HR.
    """

    __tablename__ = "attendance_report_assignment"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    group_key = db.Column(db.String(64), nullable=False, index=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint(
            "user_id",
            "group_key",
            name="uq_attendance_report_assignment_user_group",
        ),
        db.Index(
            "ix_attendance_report_assignment_group_order",
            "group_key",
            "sort_order",
            "id",
        ),
    )


class HRAttendanceDelayRequest(db.Model):
    """Explanation notice for one employee's late day.

    The attendance summary remains the source of the measured delay. This row
    stores the immutable snapshot used by the official forms.  The
    ``workflow_request`` relation is retained as a stable archive/audit key for
    older installations, but new delay notices use the lightweight case state
    below instead of creating generic workflow steps.
    """

    __tablename__ = "hr_attendance_delay_request"

    id = db.Column(db.Integer, primary_key=True)
    workflow_request_id = db.Column(
        db.Integer,
        db.ForeignKey("workflow_request.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    attendance_summary_id = db.Column(
        db.Integer,
        db.ForeignKey("attendance_daily_summary.id"),
        nullable=True,
        index=True,
    )
    employee_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    initiated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # YYYY-MM-DD snapshot from AttendanceDailySummary.day.
    delay_day = db.Column(db.String(10), nullable=False, index=True)
    late_minutes = db.Column(db.Integer, nullable=False, default=0)
    early_leave_minutes = db.Column(db.Integer, nullable=False, default=0)
    first_in_time = db.Column(db.String(5), nullable=True)

    response_due_at = db.Column(db.DateTime, nullable=True, index=True)
    overdue_notified_at = db.Column(db.DateTime, nullable=True)
    employee_responded_at = db.Column(db.DateTime, nullable=True)
    response_payload_json = db.Column(db.Text, nullable=True)

    # New delay-notice flow.  Legacy rows with a generic WorkflowInstance keep
    # using the old path; new rows move through these explicit states.
    case_status = db.Column(
        db.String(32),
        nullable=False,
        default="PENDING_EMPLOYEE",
        server_default="PENDING_EMPLOYEE",
        index=True,
    )
    current_assignee_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True,
        index=True,
    )
    secretary_general_note = db.Column(db.Text, nullable=True)
    secretary_general_action_at = db.Column(db.DateTime, nullable=True)
    secretary_general_action_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True,
    )
    administrative_action_note = db.Column(db.Text, nullable=True)
    administrative_action_at = db.Column(db.DateTime, nullable=True)
    administrative_action_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True,
    )

    # Final decision is intentionally denormalized for reports and alerts;
    # the workflow steps remain the authoritative approval history.
    final_status = db.Column(db.String(20), nullable=True, index=True)
    final_decision_at = db.Column(db.DateTime, nullable=True)
    final_decision_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    rejection_year_count = db.Column(db.Integer, nullable=True)
    disciplinary_recommendation = db.Column(db.String(30), nullable=True)

    notice_archived_file_id = db.Column(db.Integer, db.ForeignKey("archived_file.id"), nullable=True)
    blank_justification_archived_file_id = db.Column(db.Integer, db.ForeignKey("archived_file.id"), nullable=True)
    completed_justification_archived_file_id = db.Column(db.Integer, db.ForeignKey("archived_file.id"), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    workflow_request = db.relationship("WorkflowRequest", foreign_keys=[workflow_request_id], lazy="joined")
    attendance_summary = db.relationship("AttendanceDailySummary", foreign_keys=[attendance_summary_id], lazy="joined")
    employee = db.relationship("User", foreign_keys=[employee_id], lazy="joined")
    initiated_by = db.relationship("User", foreign_keys=[initiated_by_id], lazy="joined")
    current_assignee = db.relationship("User", foreign_keys=[current_assignee_id], lazy="joined")
    delay_assignments = db.relationship(
        "HRAttendanceDelayAssignment",
        back_populates="case",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    secretary_general_action_by = db.relationship(
        "User",
        foreign_keys=[secretary_general_action_by_id],
        lazy="joined",
    )
    administrative_action_by = db.relationship(
        "User",
        foreign_keys=[administrative_action_by_id],
        lazy="joined",
    )
    final_decision_by = db.relationship("User", foreign_keys=[final_decision_by_id], lazy="joined")
    notice_archived_file = db.relationship("ArchivedFile", foreign_keys=[notice_archived_file_id], lazy="joined")
    blank_justification_archived_file = db.relationship(
        "ArchivedFile",
        foreign_keys=[blank_justification_archived_file_id],
        lazy="joined",
    )
    completed_justification_archived_file = db.relationship(
        "ArchivedFile",
        foreign_keys=[completed_justification_archived_file_id],
        lazy="joined",
    )

    __table_args__ = (
        db.UniqueConstraint(
            "employee_id",
            "delay_day",
            name="uq_hr_attendance_delay_employee_day",
        ),
        db.Index(
            "ix_hr_attendance_delay_pending_response",
            "employee_responded_at",
            "response_due_at",
        ),
        db.Index(
            "ix_hr_attendance_delay_case_status_assignee",
            "case_status",
            "current_assignee_id",
        ),
    )

    def response_payload(self) -> dict:
        try:
            value = json.loads(self.response_payload_json or "{}") or {}
        except Exception:
            value = {}
        return value if isinstance(value, dict) else {}


class HRAttendanceDelayAssignment(db.Model):
    """One Secretary-General assignment in one delay-notice round.

    ``HRAttendanceDelayRequest.current_assignee_id`` is retained as a
    compatibility pointer for older reports.  This table is the authoritative
    record when the Secretary-General directs a request to several people or
    sends it through more than one round of responses.
    """

    __tablename__ = "hr_attendance_delay_assignment"

    id = db.Column(db.Integer, primary_key=True)
    case_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_attendance_delay_request.id"),
        nullable=False,
        index=True,
    )
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    assigned_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    round_no = db.Column(db.Integer, nullable=False, default=1, server_default="1", index=True)
    status = db.Column(db.String(20), nullable=False, default="PENDING", server_default="PENDING", index=True)
    assignment_note = db.Column(db.Text, nullable=True)
    response_note = db.Column(db.Text, nullable=True)
    assigned_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    responded_at = db.Column(db.DateTime, nullable=True, index=True)

    case = db.relationship("HRAttendanceDelayRequest", back_populates="delay_assignments")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    assigned_by = db.relationship("User", foreign_keys=[assigned_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint(
            "case_id",
            "round_no",
            "user_id",
            name="uq_hr_attendance_delay_assignment_round_user",
        ),
        db.Index(
            "ix_hr_attendance_delay_assignment_case_round_status",
            "case_id",
            "round_no",
            "status",
        ),
    )


class HRAttendanceHRRecommendation(db.Model):
    """Immutable HR attendance analysis sent to the Secretary General.

    The report and analysis are stored as JSON snapshots so the incoming
    recommendation remains an accurate record of what HR reviewed and sent,
    even if the source attendance data is corrected later.
    """

    __tablename__ = "hr_attendance_hr_recommendation"

    id = db.Column(db.Integer, primary_key=True)
    recommendation_number = db.Column(db.String(32), nullable=False, unique=True, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    initiated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    from_date = db.Column(db.String(10), nullable=False)
    to_date = db.Column(db.String(10), nullable=False)
    month_label = db.Column(db.String(80), nullable=True)
    hr_recommendation = db.Column(db.Text, nullable=False)
    attendance_snapshot_json = db.Column(db.Text, nullable=False)
    analysis_snapshot_json = db.Column(db.Text, nullable=False)

    status = db.Column(
        db.String(32),
        nullable=False,
        default="PENDING_SECRETARY",
        server_default="PENDING_SECRETARY",
        index=True,
    )
    viewed_at = db.Column(db.DateTime, nullable=True)
    viewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    secretary_direction = db.Column(db.Text, nullable=True)
    secretary_action_at = db.Column(db.DateTime, nullable=True)
    secretary_action_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    employee = db.relationship("User", foreign_keys=[employee_id], lazy="joined")
    initiated_by = db.relationship("User", foreign_keys=[initiated_by_id], lazy="joined")
    viewed_by = db.relationship("User", foreign_keys=[viewed_by_id], lazy="joined")
    secretary_action_by = db.relationship("User", foreign_keys=[secretary_action_by_id], lazy="joined")

    __table_args__ = (
        db.Index(
            "ix_hr_attendance_hr_recommendation_status_created",
            "status",
            "created_at",
        ),
        db.Index(
            "ix_hr_attendance_hr_recommendation_employee_period",
            "employee_id",
            "from_date",
            "to_date",
        ),
    )

    def attendance_snapshot(self) -> dict:
        try:
            value = json.loads(self.attendance_snapshot_json or "{}") or {}
        except Exception:
            value = {}
        return value if isinstance(value, dict) else {}

    def analysis_snapshot(self) -> dict:
        try:
            value = json.loads(self.analysis_snapshot_json or "{}") or {}
        except Exception:
            value = {}
        return value if isinstance(value, dict) else {}


class AttendanceImportBatch(db.Model):
    """Raw timeclock import batch (manual upload or auto sync)."""

    __tablename__ = "attendance_import_batch"

    id = db.Column(db.Integer, primary_key=True)

    filename = db.Column(db.String(255), nullable=False)

    imported_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    imported_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    total_lines = db.Column(db.Integer, default=0, nullable=False)
    inserted = db.Column(db.Integer, default=0, nullable=False)
    skipped = db.Column(db.Integer, default=0, nullable=False)

    # Store a short error summary (first N lines) to keep the batch page useful.
    errors = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    imported_by = db.relationship("User", foreign_keys=[imported_by_id], lazy="joined")

    events = db.relationship(
        "AttendanceEvent",
        back_populates="batch",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    def __repr__(self) -> str:
        return f"<AttendanceImportBatch id={self.id} file={self.filename!r} at={self.imported_at}>"


class AttendanceEvent(db.Model):
    """Single raw timeclock event (IN/OUT) mapped to a user."""

    __tablename__ = "attendance_event"

    id = db.Column(db.Integer, primary_key=True)

    batch_id = db.Column(db.Integer, db.ForeignKey("attendance_import_batch.id"), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    event_dt = db.Column(db.DateTime, nullable=False, index=True)
    # Common values: I / O (or IN / OUT). Keep it flexible.
    event_type = db.Column(db.String(10), nullable=False, index=True)
    device_id = db.Column(db.String(20), nullable=True, index=True)

    raw_line = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    batch = db.relationship("AttendanceImportBatch", foreign_keys=[batch_id], back_populates="events", lazy="joined")

    __table_args__ = (
        # Prevent duplicates across sync/import
        db.UniqueConstraint("user_id", "event_dt", "event_type", "device_id", name="uq_att_event_key"),
        db.Index("ix_att_event_user_dt", "user_id", "event_dt"),
        db.Index("ix_att_event_user_dt_type", "user_id", "event_dt", "event_type"),
        db.Index("ix_att_event_batch_dt", "batch_id", "event_dt"),
    )

    def __repr__(self) -> str:
        return f"<AttendanceEvent id={self.id} user={self.user_id} dt={self.event_dt} type={self.event_type}>"


class HRAttendanceEmailReportDelivery(db.Model):
    """One scheduled HR attendance email run.

    The background worker polls once per minute, so a durable row keyed by the
    local run date and configured send time is used to make each daily slot
    idempotent across process restarts.
    Once a slot is attempted, including a failed attempt, it is not retried.
    """

    __tablename__ = "hr_attendance_email_report_delivery"

    id = db.Column(db.Integer, primary_key=True)
    run_date = db.Column(db.String(10), nullable=False, index=True)
    scheduled_time = db.Column(db.String(5), nullable=False, default="09:30", index=True)
    report_day = db.Column(db.String(10), nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    recipient_count = db.Column(db.Integer, nullable=False, default=0)
    sent_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint(
            "run_date",
            "scheduled_time",
            name="uq_hr_attendance_email_report_delivery_run_slot",
        ),
        db.Index(
            "ix_hr_attendance_email_delivery_status_date",
            "status",
            "run_date",
            "scheduled_time",
        ),
    )




# =========================================================
# Portal HR: Attendance Special Cases / Deductions / Holidays / Rooms
# =========================================================

class HRAttendanceSpecialCase(db.Model):
    """Manual overrides / special cases for attendance.

    Used by HR pages:
      - إدخال حالة (STATUS): overrides AttendanceDailySummary.status
      - إدخال استثناء (EXCEPTION): overrides a numeric field (late/early/work/overtime)

    Note: We keep this table flexible (no hard constraints) to avoid migration friction.
    """

    __tablename__ = "hr_att_special_case"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # Date range (from/to). If day_to is NULL, it is a single-day record.
    day = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD (from)
    day_to = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD (to)

    # Target kind (future-proof). Currently we support USER only.
    target_kind = db.Column(db.String(20), nullable=True, default="USER")

    kind = db.Column(db.String(20), nullable=False, default="STATUS")  # STATUS/EXCEPTION/MANUAL_ATTENDANCE

    # STATUS override
    status = db.Column(db.String(30), nullable=True)

    # Optional time window + allowances (as shown in the reference screens)
    start_time = db.Column(db.String(5), nullable=True)  # HH:MM
    end_time = db.Column(db.String(5), nullable=True)    # HH:MM
    allow_morning_minutes = db.Column(db.Integer, nullable=True)
    allow_evening_minutes = db.Column(db.Integer, nullable=True)

    # EXCEPTION override
    field = db.Column(db.String(40), nullable=True)  # LATE_MINUTES/EARLY_LEAVE_MINUTES/WORK_MINUTES/OVERTIME_MINUTES
    value_int = db.Column(db.Integer, nullable=True)

    note = db.Column(db.Text, nullable=True)
    applied = db.Column(db.Boolean, default=True, nullable=False)

    # Manual attendance corrections are submitted first, then become active
    # only after a holder of HR_ATTENDANCE_EDIT_APPROVE accepts them.
    # Other special-case kinds retain the default APPROVED state.
    approval_status = db.Column(db.String(20), nullable=False, default="APPROVED", index=True)
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    approved_at = db.Column(db.DateTime, nullable=True, index=True)
    approval_note = db.Column(db.Text, nullable=True)

    # Manual attendance corrections require two sequential decisions: first
    # Administrative Affairs/HR, then the Secretary General.  The legacy
    # ``approved_*`` columns hold the first decision for compatibility.
    final_approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    final_approved_at = db.Column(db.DateTime, nullable=True, index=True)
    final_approval_note = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    approved_by = db.relationship("User", foreign_keys=[approved_by_id], lazy="joined")
    final_approved_by = db.relationship("User", foreign_keys=[final_approved_by_id], lazy="joined")
    __table_args__ = (
        db.Index("ix_hr_att_special_user_day", "user_id", "day"),
        db.Index(
            "ix_hr_att_special_kind_approval_created",
            "kind",
            "approval_status",
            "created_at",
            "id",
        ),
    )


class HRAttendanceExemption(db.Model):
    """Permanent exclusion from attendance and leave reporting/accounting.

    The source attendance, leave, and departure records remain intact for
    audit purposes.  This row only tells Portal HR not to use the employee in
    attendance-facing reports or future attendance-based calculations.
    """

    __tablename__ = "hr_attendance_exemption"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("user_id", name="uq_hr_attendance_exemption_user"),
    )


class HRAttendanceClosing(db.Model):
    """Mass closing periods for attendance (الإغلاق الجماعي)."""

    __tablename__ = "hr_att_closing"

    id = db.Column(db.Integer, primary_key=True)

    day_from = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD
    day_to = db.Column(db.String(10), nullable=False, index=True)

    # Filters/scope (optional): match the reference system screens
    work_governorate_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)
    work_location_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)

    # Close which movements? (attendance + permissions)
    close_attendance = db.Column(db.Boolean, default=True, nullable=False)
    close_permissions = db.Column(db.Boolean, default=True, nullable=False)

    note = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    work_governorate = db.relationship("HRLookupItem", foreign_keys=[work_governorate_lookup_id], lazy="joined")
    work_location = db.relationship("HRLookupItem", foreign_keys=[work_location_lookup_id], lazy="joined")

class HRAttendanceDeductionConfig(db.Model):
    """Settings for attendance-based deductions (إعدادات الخصم)."""

    __tablename__ = "hr_att_deduction_config"

    id = db.Column(db.Integer, primary_key=True)

    # Monetary value per minute (legacy/simple model).
    late_minute_value = db.Column(db.Float, nullable=True)
    early_minute_value = db.Column(db.Float, nullable=True)

    # Optional: flat amount per absent day (legacy).
    absent_day_value = db.Column(db.Float, nullable=True)

    # Reference-system settings (the default is configurable; the product
    # default is 6.5 hours -> 1 leave day).
    deduction_style = db.Column(db.String(40), default="AGGREGATE", nullable=False)  # AGGREGATE / LATE_EARLY / PER_CATEGORY
    hours_per_day = db.Column(db.Float, default=6.5, nullable=False)

    # New leave-deduction policy fields.  Keep the older source/carry fields
    # below for backwards compatibility with existing installations.
    source_selection_json = db.Column(db.Text, nullable=True, default='["DEPARTURES"]')
    leave_type_selection_json = db.Column(db.Text, nullable=True)
    automatic_enabled = db.Column(db.Boolean, default=False, nullable=False)
    automatic_last_period = db.Column(db.String(7), nullable=True, index=True)
    default_carry_departures = db.Column(db.Boolean, default=False, nullable=False)
    default_carry_late = db.Column(db.Boolean, default=False, nullable=False)
    default_carry_early = db.Column(db.Boolean, default=False, nullable=False)

    late_source = db.Column(db.String(20), default="SALARY", nullable=False)
    early_source = db.Column(db.String(20), default="SALARY", nullable=False)
    special_permission_source = db.Column(db.String(20), default="SALARY", nullable=False)
    unauthorized_permission_source = db.Column(db.String(20), default="SALARY", nullable=False)

    # Source bucket(s) that receive the remainder after the selected grouping:
    # DEPARTURES_ONLY / LATE_EARLY_ONLY / ALL / NONE. The old
    # CARRY_TO_NEXT/WITHIN_MONTH values are read as legacy values.
    carry_method = db.Column(db.String(40), default="NONE", nullable=False)

    # Monthly permission allowance and the leave type consumed before salary.
    permission_allowance_hours = db.Column(db.Float, default=6.0, nullable=False)
    annual_leave_type_id = db.Column(db.Integer, db.ForeignKey("hr_leave_type.id"), nullable=True, index=True)
    deduction_sequence = db.Column(db.String(40), default="LEAVE_THEN_SALARY", nullable=False)
    require_approval = db.Column(db.Boolean, default=True, nullable=False)

    currency = db.Column(db.String(10), default="ILS", nullable=False)

    note = db.Column(db.Text, nullable=True)

    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")
    annual_leave_type = db.relationship("HRLeaveType", foreign_keys=[annual_leave_type_id], lazy="joined")


class HRAttendanceDeductionOverride(db.Model):
    """Optional threshold override by employee and/or leave type.

    A row may target a leave type for everyone, an employee for every leave
    type, or both for the most specific rule.  There is intentionally no
    destructive uniqueness constraint because SQLite treats NULL values as
    distinct; the resolver uses the newest active matching rule.
    """

    __tablename__ = "hr_att_deduction_override"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey("hr_leave_type.id"), nullable=True, index=True)
    hours_per_day = db.Column(db.Float, nullable=False, default=6.5)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    leave_type = db.relationship("HRLeaveType", foreign_keys=[leave_type_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")


class HRAttendanceDeductionRun(db.Model):
    """A single deduction execution (تنفيذ الخصم) for a month."""

    __tablename__ = "hr_att_deduction_run"

    __table_args__ = (
        db.Index(
            "ix_hr_att_deduction_run_status_period",
            "status",
            "year",
            "month",
            "id",
        ),
        db.Index(
            "uq_hr_att_deduction_auto_period",
            "year",
            "month",
            unique=True,
            sqlite_where=db.text("execution_mode = 'AUTO'"),
            postgresql_where=db.text("execution_mode = 'AUTO'"),
        ).ddl_if(dialect=("sqlite", "postgresql")),
    )

    id = db.Column(db.Integer, primary_key=True)

    year = db.Column(db.Integer, nullable=False, index=True)
    month = db.Column(db.Integer, nullable=False, index=True)

    status = db.Column(db.String(20), default="DRAFT", nullable=False)  # DRAFT/FINAL/REVERSED
    execution_mode = db.Column(db.String(24), default="MANUAL", nullable=False)  # MANUAL/AUTO/ADJUSTMENT
    operation_type = db.Column(db.String(24), default="NORMAL", nullable=False)  # NORMAL/REVERSAL/ITEM_REVERSAL/ADJUSTMENT
    note = db.Column(db.Text, nullable=True)

    config_snapshot_json = db.Column(db.Text, nullable=True)
    totals_json = db.Column(db.Text, nullable=True)  # summary JSON string

    approved_at = db.Column(db.DateTime, nullable=True, index=True)
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    approval_note = db.Column(db.Text, nullable=True)

    reversed_at = db.Column(db.DateTime, nullable=True, index=True)
    reversed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    reversal_note = db.Column(db.Text, nullable=True)
    reversal_of_run_id = db.Column(db.Integer, db.ForeignKey("hr_att_deduction_run.id"), nullable=True, index=True)
    replacement_of_run_id = db.Column(db.Integer, db.ForeignKey("hr_att_deduction_run.id"), nullable=True, index=True)

    carry_departures = db.Column(db.Boolean, default=False, nullable=False)
    carry_late = db.Column(db.Boolean, default=False, nullable=False)
    carry_early = db.Column(db.Boolean, default=False, nullable=False)
    needs_review = db.Column(db.Boolean, default=False, nullable=False, index=True)
    review_reason = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    approved_by = db.relationship("User", foreign_keys=[approved_by_id], lazy="joined")
    reversed_by = db.relationship("User", foreign_keys=[reversed_by_id], lazy="joined")
    reversal_of_run = db.relationship("HRAttendanceDeductionRun", foreign_keys=[reversal_of_run_id], remote_side=[id], uselist=False)
    replacement_of_run = db.relationship("HRAttendanceDeductionRun", foreign_keys=[replacement_of_run_id], remote_side=[id], uselist=False)
class HRAttendanceDeductionItem(db.Model):
    """Per-employee deduction totals linked to a run."""

    __tablename__ = "hr_att_deduction_item"

    id = db.Column(db.Integer, primary_key=True)

    run_id = db.Column(db.Integer, db.ForeignKey("hr_att_deduction_run.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    late_minutes = db.Column(db.Integer, default=0, nullable=False)
    early_leave_minutes = db.Column(db.Integer, default=0, nullable=False)
    absent_days = db.Column(db.Integer, default=0, nullable=False)

    approved_permission_minutes = db.Column(db.Integer, default=0, nullable=False)
    departure_minutes = db.Column(db.Integer, default=0, nullable=False)
    carried_departure_minutes = db.Column(db.Integer, default=0, nullable=False)
    carried_late_minutes = db.Column(db.Integer, default=0, nullable=False)
    carried_early_leave_minutes = db.Column(db.Integer, default=0, nullable=False)
    carry_departure_minutes = db.Column(db.Integer, default=0, nullable=False)
    carry_late_minutes = db.Column(db.Integer, default=0, nullable=False)
    carry_early_leave_minutes = db.Column(db.Integer, default=0, nullable=False)
    permission_allowance_minutes = db.Column(db.Integer, default=0, nullable=False)
    excluded_minutes = db.Column(db.Integer, default=0, nullable=False)
    chargeable_minutes = db.Column(db.Integer, default=0, nullable=False)
    deduction_leave_type_id = db.Column(db.Integer, db.ForeignKey("hr_leave_type.id"), nullable=True, index=True)
    leave_deduction_days = db.Column(db.Float, default=0.0, nullable=False)
    salary_deduction_days = db.Column(db.Float, default=0.0, nullable=False)
    remainder_minutes = db.Column(db.Integer, default=0, nullable=False)

    # Legacy-compatible field: salary deduction in work-day units.
    amount = db.Column(db.Float, default=0.0, nullable=False)

    note = db.Column(db.Text, nullable=True)
    details_json = db.Column(db.Text, nullable=True)

    # A finalized run may be reversed for one employee without reversing the
    # other employees in the same run.  Keep this state on the item so balance
    # usage and downstream reports can exclude only the reversed employee.
    reversed_at = db.Column(db.DateTime, nullable=True, index=True)
    reversed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    reversal_note = db.Column(db.Text, nullable=True)

    run = db.relationship("HRAttendanceDeductionRun", backref=db.backref("items", lazy="selectin", cascade="all, delete-orphan"))
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    reversed_by = db.relationship("User", foreign_keys=[reversed_by_id], lazy="joined")
    deduction_leave_type = db.relationship("HRLeaveType", foreign_keys=[deduction_leave_type_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("run_id", "user_id", name="uq_hr_att_deduct_run_user"),
        db.Index("ix_hr_att_deduction_item_user_run", "user_id", "run_id"),
    )


class HROfficialMission(db.Model):
    """Official mission/assignment that may impact attendance and reports."""

    __tablename__ = "hr_official_mission"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    title = db.Column(db.String(200), nullable=False, default="")
    start_day = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD
    end_day = db.Column(db.String(10), nullable=False, index=True)

    days = db.Column(db.Integer, nullable=True)
    entered_by = db.Column(db.String(20), nullable=False, default='UNSPEC', index=True)  # SELF/ADMIN/UNSPEC
    status_def_id = db.Column(db.Integer, db.ForeignKey('hr_status_def.id'), nullable=True, index=True)

    destination = db.Column(db.String(200), nullable=True)
    note = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    status_def = db.relationship('HRStatusDef', foreign_keys=[status_def_id], lazy='joined')
    attachments = db.relationship('HROfficialMissionAttachment', back_populates='mission', cascade='all, delete-orphan', lazy='selectin')
class HROfficialOccasion(db.Model):
    """Official occasions (holidays/events)."""

    __tablename__ = "hr_official_occasion"

    id = db.Column(db.Integer, primary_key=True)

    title = db.Column(db.String(200), nullable=False, default="")
    day = db.Column(db.String(10), nullable=False, unique=True, index=True)  # YYYY-MM-DD

    is_day_off = db.Column(db.Boolean, default=True, nullable=False)

    note = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
class HRRoom(db.Model):
    __tablename__ = "hr_room"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False, unique=True)
    location = db.Column(db.String(200), nullable=True)
    capacity = db.Column(db.Integer, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class HRRoomBooking(db.Model):
    __tablename__ = "hr_room_booking"

    id = db.Column(db.Integer, primary_key=True)

    room_id = db.Column(db.Integer, db.ForeignKey("hr_room.id"), nullable=False, index=True)
    booked_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    title = db.Column(db.String(200), nullable=False, default="")
    day = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD
    start_time = db.Column(db.String(5), nullable=True)  # HH:MM
    end_time = db.Column(db.String(5), nullable=True)

    status = db.Column(db.String(20), default="CONFIRMED", nullable=False)  # CONFIRMED/CANCELLED
    note = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    room = db.relationship("HRRoom", foreign_keys=[room_id], lazy="joined")
    booked_by = db.relationship("User", foreign_keys=[booked_by_id], lazy="joined")

# ======================
# Portal Store (Repository)
# ======================
class StoreCategory(db.Model):
    """Simple classification used by the Portal Store module."""
    __tablename__ = "store_category"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True)
    # Folder hierarchy (optional). Root categories have parent_id = NULL.
    parent_id = db.Column(db.Integer, db.ForeignKey("store_category.id"), nullable=True, index=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    parent = db.relationship("StoreCategory", remote_side=[id], lazy="joined")

    __table_args__ = (
        db.Index("ix_store_category_active", "is_active"),
    )


class StoreFile(db.Model):
    """A lightweight repository file record for the portal."""
    __tablename__ = "store_file"

    id = db.Column(db.Integer, primary_key=True)

    title = db.Column(db.String(255), nullable=True)
    description = db.Column(db.Text, nullable=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)

    mime_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=True)

    category_id = db.Column(db.Integer, db.ForeignKey("store_category.id"), nullable=True, index=True)
    uploader_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    is_deleted = db.Column(db.Boolean, default=False, nullable=False)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    category = db.relationship("StoreCategory", foreign_keys=[category_id], lazy="joined")
    uploader = db.relationship("User", foreign_keys=[uploader_id], lazy="joined")
    deleted_by_user = db.relationship("User", foreign_keys=[deleted_by], lazy="joined")

    @property
    def display_name(self) -> str:
        return (self.title or self.original_name or "")

    @property
    def file_ext(self) -> str:
        n = self.original_name or self.stored_name or ""
        if "." in n:
            return n.rsplit(".", 1)[1].upper()
        return ""


class StoreFilePermission(db.Model):
    """Share a store file with a user or a role.

    Notes:
    - If user_id is set, it applies to that specific user.
    - If role is set, it applies to users having that role.
    - Either user_id or role must be provided.
    """
    __tablename__ = "store_file_permission"

    id = db.Column(db.Integer, primary_key=True)

    file_id = db.Column(db.Integer, db.ForeignKey("store_file.id"), nullable=False, index=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    role = db.Column(db.String(64), nullable=True, index=True)  # normalized to upper

    can_download = db.Column(db.Boolean, default=True, nullable=False)

    shared_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    shared_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=True)

    file = db.relationship("StoreFile", foreign_keys=[file_id], lazy="joined")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    shared_by_user = db.relationship("User", foreign_keys=[shared_by], lazy="joined")

    __table_args__ = (
        db.Index("ix_store_file_perm_file_user", "file_id", "user_id"),
        db.Index("ix_store_file_perm_file_role", "file_id", "role"),
    )





# ======================
# Inventory Store (Warehouse Module)
# ======================
class InvWarehouse(db.Model):
    __tablename__ = "inv_warehouse"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, index=True)
    code = db.Column(db.String(50), nullable=True, index=True)
    note = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def label(self) -> str:
        return (self.name or self.code or str(self.id)).strip()


class InvItemCategory(db.Model):
    __tablename__ = "inv_item_category"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, index=True, unique=True)
    # ``AUTO`` retains the built-in routing for the legacy catalogue names;
    # administrators can explicitly override any category when its contents
    # need a different materials-request approval path.
    request_route = db.Column(
        db.String(30),
        nullable=False,
        default="AUTO",
        server_default="AUTO",
        index=True,
    )
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def label(self) -> str:
        return (self.name or str(self.id)).strip()


class InvItem(db.Model):
    __tablename__ = "inv_item"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False, index=True)
    code = db.Column(db.String(80), nullable=True, index=True)
    unit = db.Column(db.String(80), nullable=True)
    variant = db.Column(db.String(150), nullable=True)

    category_id = db.Column(db.Integer, db.ForeignKey("inv_item_category.id"), nullable=True, index=True)

    note = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    category = db.relationship("InvItemCategory", foreign_keys=[category_id], lazy="joined")
    attributes = db.relationship(
        "InvItemAttribute",
        back_populates="item",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="InvItemAttribute.sort_order",
    )

    @property
    def attributes_text(self) -> str:
        return "، ".join(
            f"{attribute.name}: {attribute.value}"
            for attribute in self.attributes
            if attribute.name and attribute.value
        )

    @property
    def label(self) -> str:
        base = (self.name or '').strip() or (self.code or '').strip() or str(self.id)
        if self.variant and self.variant.strip():
            base = f"{base} — {self.variant.strip()}"
        if self.attributes_text:
            base = f"{base} — {self.attributes_text}"
        if self.code and self.code.strip() and self.code.strip() not in base:
            return f"{base} ({self.code.strip()})"
        return base


class InvItemAttribute(db.Model):
    __tablename__ = "inv_item_attribute"

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    value = db.Column(db.String(200), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    item = db.relationship("InvItem", back_populates="attributes")

    __table_args__ = (
        db.UniqueConstraint("item_id", "name", name="uq_inv_item_attribute_name"),
    )


class InvIssueVoucher(db.Model):
    __tablename__ = "inv_issue_voucher"

    id = db.Column(db.Integer, primary_key=True)

    # ROOM / WAREHOUSE / EMPLOYEE
    issue_kind = db.Column(db.String(20), nullable=False, default="ROOM", index=True)

    voucher_no = db.Column(db.String(80), nullable=False, index=True)
    voucher_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD

    from_warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=False, index=True)
    to_warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=True, index=True)

    to_room_name = db.Column(db.String(200), nullable=True)

    note = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    from_warehouse = db.relationship("InvWarehouse", foreign_keys=[from_warehouse_id], lazy="joined")
    to_warehouse = db.relationship("InvWarehouse", foreign_keys=[to_warehouse_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_issue_voucher_date_no", "voucher_date", "voucher_no"),
    )


class InvIssueVoucherLine(db.Model):
    __tablename__ = "inv_issue_voucher_line"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_issue_voucher.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=False, index=True)

    qty = db.Column(db.Float, nullable=False, default=1.0)
    serial = db.Column(db.String(200), nullable=True)

    warranty_start = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD
    warranty_end = db.Column(db.String(10), nullable=True)

    details = db.Column(db.Text, nullable=True)

    voucher = db.relationship("InvIssueVoucher", foreign_keys=[voucher_id], lazy="joined")
    item = db.relationship("InvItem", foreign_keys=[item_id], lazy="joined")


class InvIssueVoucherAttachment(db.Model):
    __tablename__ = "inv_issue_voucher_attachment"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_issue_voucher.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)

    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    voucher = db.relationship("InvIssueVoucher", foreign_keys=[voucher_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")




# ----------------------
# Inventory: Inbound (Input) Vouchers
# ----------------------


class InvInboundVoucher(db.Model):
    __tablename__ = "inv_inbound_voucher"

    id = db.Column(db.Integer, primary_key=True)

    voucher_no = db.Column(db.String(80), nullable=False, index=True)
    voucher_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD

    to_warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=False, index=True)

    note = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    to_warehouse = db.relationship("InvWarehouse", foreign_keys=[to_warehouse_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_inbound_voucher_date_no", "voucher_date", "voucher_no"),
    )


class InvInboundVoucherLine(db.Model):
    __tablename__ = "inv_inbound_voucher_line"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_inbound_voucher.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=False, index=True)

    qty = db.Column(db.Float, nullable=False, default=1.0)
    serial = db.Column(db.String(200), nullable=True)

    warranty_start = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD
    warranty_end = db.Column(db.String(10), nullable=True)

    details = db.Column(db.Text, nullable=True)

    voucher = db.relationship("InvInboundVoucher", foreign_keys=[voucher_id], lazy="joined")
    item = db.relationship("InvItem", foreign_keys=[item_id], lazy="joined")


class InvInboundVoucherAttachment(db.Model):
    __tablename__ = "inv_inbound_voucher_attachment"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_inbound_voucher.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)

    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    voucher = db.relationship("InvInboundVoucher", foreign_keys=[voucher_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")


# ----------------------
# Inventory: Scrap (Destruction) Vouchers
# ----------------------


class InvScrapVoucher(db.Model):
    __tablename__ = "inv_scrap_voucher"

    id = db.Column(db.Integer, primary_key=True)

    voucher_no = db.Column(db.String(80), nullable=False, index=True)
    voucher_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD

    from_warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=False, index=True)
    note = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    from_warehouse = db.relationship("InvWarehouse", foreign_keys=[from_warehouse_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_scrap_voucher_date_no", "voucher_date", "voucher_no"),
    )


class InvScrapVoucherLine(db.Model):
    __tablename__ = "inv_scrap_voucher_line"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_scrap_voucher.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=False, index=True)

    qty = db.Column(db.Float, nullable=False, default=1.0)
    serial = db.Column(db.String(200), nullable=True)
    warranty_start = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD
    warranty_end = db.Column(db.String(10), nullable=True)
    details = db.Column(db.Text, nullable=True)

    voucher = db.relationship("InvScrapVoucher", foreign_keys=[voucher_id], lazy="joined")
    item = db.relationship("InvItem", foreign_keys=[item_id], lazy="joined")


class InvScrapVoucherAttachment(db.Model):
    __tablename__ = "inv_scrap_voucher_attachment"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_scrap_voucher.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)

    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    voucher = db.relationship("InvScrapVoucher", foreign_keys=[voucher_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")


# ----------------------
# Inventory: Return Vouchers
# ----------------------


class InvReturnVoucher(db.Model):
    __tablename__ = "inv_return_voucher"

    id = db.Column(db.Integer, primary_key=True)

    voucher_no = db.Column(db.String(80), nullable=False, index=True)
    voucher_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD

    to_warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=False, index=True)
    from_room_name = db.Column(db.String(200), nullable=False)

    # Optional links for returns generated from an employee materials request.
    # Generic room/party returns continue to work without these fields.
    source_request_id = db.Column(
        db.Integer,
        db.ForeignKey("inv_employee_request.id"),
        nullable=True,
        index=True,
    )
    source_issue_voucher_id = db.Column(
        db.Integer,
        db.ForeignKey("inv_issue_voucher.id"),
        nullable=True,
        index=True,
    )

    note = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    to_warehouse = db.relationship("InvWarehouse", foreign_keys=[to_warehouse_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    source_request = db.relationship("InvEmployeeRequest", foreign_keys=[source_request_id], lazy="joined")
    source_issue_voucher = db.relationship("InvIssueVoucher", foreign_keys=[source_issue_voucher_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_return_voucher_date_no", "voucher_date", "voucher_no"),
    )


class InvReturnVoucherLine(db.Model):
    __tablename__ = "inv_return_voucher_line"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_return_voucher.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=False, index=True)

    # When present, this line is an auditable reversal of the employee-request
    # line rather than an unlinked manual return.
    source_request_line_id = db.Column(
        db.Integer,
        db.ForeignKey("inv_employee_request_line.id"),
        nullable=True,
        index=True,
    )

    qty = db.Column(db.Float, nullable=False, default=1.0)
    serial = db.Column(db.String(200), nullable=True)
    warranty_start = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD
    warranty_end = db.Column(db.String(10), nullable=True)
    details = db.Column(db.Text, nullable=True)

    voucher = db.relationship("InvReturnVoucher", foreign_keys=[voucher_id], lazy="joined")
    item = db.relationship("InvItem", foreign_keys=[item_id], lazy="joined")
    source_request_line = db.relationship("InvEmployeeRequestLine", foreign_keys=[source_request_line_id], lazy="joined")


class InvReturnVoucherAttachment(db.Model):
    __tablename__ = "inv_return_voucher_attachment"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_return_voucher.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)

    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    voucher = db.relationship("InvReturnVoucher", foreign_keys=[voucher_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")


# ----------------------
# Inventory: Adjustment (Correction) Vouchers
# ----------------------


class InvAdjustmentVoucher(db.Model):
    __tablename__ = "inv_adjustment_voucher"

    id = db.Column(db.Integer, primary_key=True)

    voucher_no = db.Column(db.String(80), nullable=False, index=True)
    voucher_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD

    warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=False, index=True)
    reason = db.Column(db.Text, nullable=False)
    source_reference = db.Column(db.String(120), nullable=True)
    note = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    warehouse = db.relationship("InvWarehouse", foreign_keys=[warehouse_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_adjustment_voucher_date_no", "voucher_date", "voucher_no"),
    )


class InvAdjustmentVoucherLine(db.Model):
    __tablename__ = "inv_adjustment_voucher_line"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_adjustment_voucher.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=False, index=True)

    # Signed correction: positive adds to stock, negative subtracts from stock.
    delta_qty = db.Column(db.Float, nullable=False)
    serial = db.Column(db.String(200), nullable=True)
    warranty_start = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD
    warranty_end = db.Column(db.String(10), nullable=True)
    details = db.Column(db.Text, nullable=True)

    voucher = db.relationship("InvAdjustmentVoucher", foreign_keys=[voucher_id], lazy="joined")
    item = db.relationship("InvItem", foreign_keys=[item_id], lazy="joined")


class InvAdjustmentVoucherAttachment(db.Model):
    __tablename__ = "inv_adjustment_voucher_attachment"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_adjustment_voucher.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)

    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    voucher = db.relationship("InvAdjustmentVoucher", foreign_keys=[voucher_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")


class InvRequest(db.Model):
    __tablename__ = "inv_request"

    id = db.Column(db.Integer, primary_key=True)

    department_id = db.Column(db.Integer, db.ForeignKey("departments.id"), nullable=True, index=True)
    work_location_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)

    entered_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    request_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD

    items_text = db.Column(db.Text, nullable=True)  # "الطلبية تحتوي"

    status = db.Column(db.String(20), nullable=False, default="IN_PROGRESS", index=True)
    manager_approval = db.Column(db.String(20), nullable=False, default="PENDING", index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    department = db.relationship("Department", foreign_keys=[department_id], lazy="joined")
    work_location = db.relationship("HRLookupItem", foreign_keys=[work_location_lookup_id], lazy="joined")
    entered_by = db.relationship("User", foreign_keys=[entered_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_request_date", "request_date"),
    )


class InvEmployeeRequest(db.Model):
    __tablename__ = "inv_employee_request"

    id = db.Column(db.Integer, primary_key=True)
    requester_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    # Retained solely for historic requests created before manager approval was
    # removed from the materials-request route.
    manager_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    manager_user_ids = db.Column(db.Text, nullable=True)
    items_text = db.Column(db.Text, nullable=False)
    purpose = db.Column(db.String(255), nullable=False)
    note = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="SUBMITTED", index=True)
    # Snapshot the route selected when the request is submitted.  A later
    # category edit must not redirect an in-flight request unexpectedly.
    route_type = db.Column(
        db.String(30),
        nullable=False,
        default="NORMAL",
        server_default="NORMAL",
        index=True,
    )
    approval_stage = db.Column(db.String(20), nullable=False, default="WAREHOUSE", index=True)
    decided_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    requester = db.relationship("User", foreign_keys=[requester_user_id], lazy="joined")
    manager = db.relationship("User", foreign_keys=[manager_user_id], lazy="joined")

    __table_args__ = (
        db.Index(
            "ix_inv_employee_request_status_stage_created",
            "status",
            "approval_stage",
            "created_at",
        ),
    )


class InvEmployeeRequestLine(db.Model):
    __tablename__ = "inv_employee_request_line"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("inv_employee_request.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=False, index=True)
    requested_qty = db.Column(db.Float, nullable=False, default=1.0)
    approved_qty = db.Column(db.Float, nullable=True)
    warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=True, index=True)
    issue_voucher_id = db.Column(db.Integer, db.ForeignKey("inv_issue_voucher.id"), nullable=True, index=True)
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    request = db.relationship("InvEmployeeRequest", backref=db.backref("lines", lazy="selectin", cascade="all, delete-orphan", order_by="InvEmployeeRequestLine.id"))
    item = db.relationship("InvItem", foreign_keys=[item_id], lazy="joined")
    warehouse = db.relationship("InvWarehouse", foreign_keys=[warehouse_id], lazy="joined")
    issue_voucher = db.relationship("InvIssueVoucher", foreign_keys=[issue_voucher_id], lazy="joined")


class InvEmployeeRequestAction(db.Model):
    __tablename__ = "inv_employee_request_action"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("inv_employee_request.id"), nullable=False, index=True)
    stage = db.Column(db.String(20), nullable=False)
    action = db.Column(db.String(20), nullable=False)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    request = db.relationship("InvEmployeeRequest", backref=db.backref("actions", lazy="selectin", cascade="all, delete-orphan"))
    actor = db.relationship("User", foreign_keys=[actor_user_id], lazy="joined")



# ----------------------
# Inventory: Suppliers / Units / Rooms
# ----------------------

class InvSupplier(db.Model):
    __tablename__ = "inv_supplier"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False, index=True, unique=True)
    phone = db.Column(db.String(80), nullable=True)
    email = db.Column(db.String(120), nullable=True)
    address = db.Column(db.String(255), nullable=True)
    note = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def label(self) -> str:
        return (self.name or str(self.id)).strip()


class InvUnit(db.Model):
    __tablename__ = "inv_unit"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, index=True, unique=True)
    note = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def label(self) -> str:
        return (self.name or str(self.id)).strip()


class InvRoom(db.Model):
    __tablename__ = "inv_room"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, index=True)
    code = db.Column(db.String(80), nullable=True, index=True)

    unit_id = db.Column(db.Integer, db.ForeignKey("inv_unit.id"), nullable=True, index=True)

    note = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    unit = db.relationship("InvUnit", foreign_keys=[unit_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_room_name_code", "name", "code"),
    )

    @property
    def label(self) -> str:
        base = (self.name or '').strip() or (self.code or '').strip() or str(self.id)
        if self.code and self.code.strip() and self.code.strip() not in base:
            return f"{base} ({self.code.strip()})"
        return base


# ----------------------
# Inventory: Stocktake (Inventory Count) Vouchers
# ----------------------

class InvStocktakeVoucher(db.Model):
    __tablename__ = "inv_stocktake_voucher"

    id = db.Column(db.Integer, primary_key=True)

    voucher_no = db.Column(db.String(80), nullable=False, index=True)
    voucher_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD

    warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=False, index=True)
    note = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    warehouse = db.relationship("InvWarehouse", foreign_keys=[warehouse_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_stocktake_voucher_date_no", "voucher_date", "voucher_no"),
    )


class InvStocktakeVoucherLine(db.Model):
    __tablename__ = "inv_stocktake_voucher_line"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_stocktake_voucher.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=False, index=True)

    qty = db.Column(db.Float, nullable=False, default=0.0)
    serial = db.Column(db.String(200), nullable=True)
    warranty_start = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD
    warranty_end = db.Column(db.String(10), nullable=True)
    details = db.Column(db.Text, nullable=True)

    voucher = db.relationship("InvStocktakeVoucher", foreign_keys=[voucher_id], lazy="joined")
    item = db.relationship("InvItem", foreign_keys=[item_id], lazy="joined")


class InvStocktakeVoucherAttachment(db.Model):
    __tablename__ = "inv_stocktake_voucher_attachment"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_stocktake_voucher.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)

    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    voucher = db.relationship("InvStocktakeVoucher", foreign_keys=[voucher_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")


# ----------------------
# Inventory: Custody (عهدة)
# ----------------------

class InvCustodyVoucher(db.Model):
    __tablename__ = "inv_custody_voucher"

    id = db.Column(db.Integer, primary_key=True)

    holder_kind = db.Column(db.String(20), nullable=False, default="EMPLOYEE", index=True)  # EMPLOYEE / ROOM

    voucher_no = db.Column(db.String(80), nullable=False, index=True)
    voucher_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD

    holder_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    holder_room_id = db.Column(db.Integer, db.ForeignKey("inv_room.id"), nullable=True, index=True)

    note = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    holder_user = db.relationship("User", foreign_keys=[holder_user_id], lazy="joined")
    holder_room = db.relationship("InvRoom", foreign_keys=[holder_room_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_custody_voucher_date_no", "voucher_date", "voucher_no"),
    )


class InvCustodyVoucherLine(db.Model):
    __tablename__ = "inv_custody_voucher_line"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_custody_voucher.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=False, index=True)

    qty = db.Column(db.Float, nullable=False, default=1.0)
    serial = db.Column(db.String(200), nullable=True)
    warranty_start = db.Column(db.String(10), nullable=True)  # YYYY-MM-DD
    warranty_end = db.Column(db.String(10), nullable=True)
    details = db.Column(db.Text, nullable=True)

    voucher = db.relationship("InvCustodyVoucher", foreign_keys=[voucher_id], lazy="joined")
    item = db.relationship("InvItem", foreign_keys=[item_id], lazy="joined")


class InvCustodyVoucherAttachment(db.Model):
    __tablename__ = "inv_custody_voucher_attachment"

    id = db.Column(db.Integer, primary_key=True)
    voucher_id = db.Column(db.Integer, db.ForeignKey("inv_custody_voucher.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)

    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    voucher = db.relationship("InvCustodyVoucher", foreign_keys=[voucher_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")


# ----------------------
# Inventory: Control panel mappings
# ----------------------

class InvRoomRequester(db.Model):
    __tablename__ = "inv_room_requester"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    room_id = db.Column(db.Integer, db.ForeignKey("inv_room.id"), nullable=True, index=True)

    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    room = db.relationship("InvRoom", foreign_keys=[room_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_room_requester_user_room", "user_id", "room_id"),
    )


class InvWarehousePermission(db.Model):
    __tablename__ = "inv_warehouse_permission"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=False, index=True)

    can_view = db.Column(db.Boolean, default=True, nullable=False)
    can_issue = db.Column(db.Boolean, default=False, nullable=False)
    can_inbound = db.Column(db.Boolean, default=False, nullable=False)
    can_stocktake = db.Column(db.Boolean, default=False, nullable=False)
    can_manage = db.Column(db.Boolean, default=False, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    warehouse = db.relationship("InvWarehouse", foreign_keys=[warehouse_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("user_id", "warehouse_id", name="uq_inv_wh_perm_user_wh"),
    )


# ----------------------
# Inventory: Fixed assets and QR stocktaking
# ----------------------

class InvFixedAsset(db.Model):
    __tablename__ = "inv_fixed_asset"

    id = db.Column(db.Integer, primary_key=True)
    asset_tag = db.Column(db.String(80), nullable=False, unique=True, index=True)
    qr_token = db.Column(
        db.String(64),
        nullable=False,
        unique=True,
        index=True,
        default=lambda: secrets.token_urlsafe(24),
    )
    name = db.Column(db.String(255), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("inv_item.id"), nullable=True, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("inv_item_category.id"), nullable=True, index=True)
    serial_number = db.Column(db.String(200), nullable=True, index=True)
    manufacturer = db.Column(db.String(150), nullable=True)
    model = db.Column(db.String(150), nullable=True)
    image_filename = db.Column(db.String(255), nullable=True)
    description = db.Column(db.Text, nullable=True)
    acquisition_date = db.Column(db.String(10), nullable=True, index=True)
    purchase_cost = db.Column(db.Numeric(14, 2), nullable=True)
    asset_condition = db.Column(db.String(30), nullable=False, default="GOOD", index=True)
    lifecycle_status = db.Column(db.String(30), nullable=False, default="ACTIVE", index=True)
    warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=True, index=True)
    room_id = db.Column(db.Integer, db.ForeignKey("inv_room.id"), nullable=True, index=True)
    custodian_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    note = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        index=True,
    )

    item = db.relationship("InvItem", foreign_keys=[item_id], lazy="joined")
    category = db.relationship("InvItemCategory", foreign_keys=[category_id], lazy="joined")
    warehouse = db.relationship("InvWarehouse", foreign_keys=[warehouse_id], lazy="joined")
    room = db.relationship("InvRoom", foreign_keys=[room_id], lazy="joined")
    custodian = db.relationship("User", foreign_keys=[custodian_user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    updated_by = db.relationship("User", foreign_keys=[updated_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_fixed_asset_scope", "is_active", "lifecycle_status", "warehouse_id", "room_id"),
        db.Index("ix_inv_fixed_asset_name_serial", "name", "serial_number"),
    )

    @property
    def label(self) -> str:
        return f"{self.asset_tag} — {self.name}"

    @property
    def location_label(self) -> str:
        parts = []
        if self.warehouse:
            parts.append(self.warehouse.label)
        if self.room:
            parts.append(self.room.label)
        return " / ".join(parts) or "غير محدد"


class InvFixedAssetMobileDevice(db.Model):
    """A browser on a phone that was explicitly approved for stocktaking."""

    __tablename__ = "inv_fixed_asset_mobile_device"

    id = db.Column(db.Integer, primary_key=True)
    token_hash = db.Column(db.String(128), nullable=False, unique=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    device_label = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)
    requested_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    last_ip = db.Column(db.String(64), nullable=True)
    user_agent = db.Column(db.String(255), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    approved_by = db.relationship("User", foreign_keys=[approved_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_fixed_asset_mobile_device_status_requested", "status", "requested_at"),
    )


class InvFixedAssetCycle(db.Model):
    __tablename__ = "inv_fixed_asset_cycle"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(80), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False, index=True)
    inventory_date = db.Column(db.String(10), nullable=False, index=True)
    committee_id = db.Column(db.Integer, db.ForeignKey("committees.id"), nullable=True, index=True)
    committee_name = db.Column(db.String(255), nullable=True)
    previous_cycle_id = db.Column(
        db.Integer,
        db.ForeignKey("inv_fixed_asset_cycle.id"),
        nullable=True,
        index=True,
    )
    scope_warehouse_id = db.Column(
        db.Integer,
        db.ForeignKey("inv_warehouse.id"),
        nullable=True,
        index=True,
    )
    scope_room_id = db.Column(db.Integer, db.ForeignKey("inv_room.id"), nullable=True, index=True)
    status = db.Column(db.String(20), nullable=False, default="ACTIVE", index=True)
    note = db.Column(db.Text, nullable=True)
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    closed_at = db.Column(db.DateTime, nullable=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    closed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    finalized_at = db.Column(db.DateTime, nullable=True, index=True)
    finalized_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    successor_cycle_id = db.Column(
        db.Integer,
        db.ForeignKey("inv_fixed_asset_cycle.id"),
        nullable=True,
        index=True,
    )
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    previous_cycle = db.relationship(
        "InvFixedAssetCycle",
        remote_side=[id],
        foreign_keys=[previous_cycle_id],
        lazy="joined",
    )
    successor_cycle = db.relationship(
        "InvFixedAssetCycle",
        remote_side=[id],
        foreign_keys=[successor_cycle_id],
        lazy="joined",
    )
    committee = db.relationship("Committee", foreign_keys=[committee_id], lazy="joined")
    scope_warehouse = db.relationship("InvWarehouse", foreign_keys=[scope_warehouse_id], lazy="joined")
    scope_room = db.relationship("InvRoom", foreign_keys=[scope_room_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    closed_by = db.relationship("User", foreign_keys=[closed_by_id], lazy="joined")
    finalized_by = db.relationship("User", foreign_keys=[finalized_by_id], lazy="joined")
    members = db.relationship(
        "InvFixedAssetCycleMember",
        back_populates="cycle",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="InvFixedAssetCycleMember.id",
    )
    entries = db.relationship(
        "InvFixedAssetEntry",
        back_populates="cycle",
        cascade="all, delete-orphan",
        lazy="select",
        order_by="InvFixedAssetEntry.id",
    )
    committee_report = db.relationship(
        "InvFixedAssetCommitteeReport",
        back_populates="cycle",
        uselist=False,
        cascade="all, delete-orphan",
    )
    manual_previous_lines = db.relationship(
        "InvFixedAssetPreviousLine",
        back_populates="cycle",
        cascade="all, delete-orphan",
        lazy="select",
        order_by="InvFixedAssetPreviousLine.id",
    )

    __table_args__ = (
        db.Index("ix_inv_fixed_asset_cycle_date_status", "inventory_date", "status"),
        db.Index("ix_inv_fixed_asset_cycle_previous_successor", "previous_cycle_id", "successor_cycle_id"),
    )

    @property
    def scope_label(self) -> str:
        parts = []
        if self.scope_warehouse:
            parts.append(self.scope_warehouse.label)
        if self.scope_room:
            parts.append(self.scope_room.label)
        return " / ".join(parts) or "جميع الأصول"


class InvFixedAssetCycleMember(db.Model):
    __tablename__ = "inv_fixed_asset_cycle_member"

    id = db.Column(db.Integer, primary_key=True)
    cycle_id = db.Column(
        db.Integer,
        db.ForeignKey("inv_fixed_asset_cycle.id"),
        nullable=False,
        index=True,
    )
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    member_role = db.Column(db.String(20), nullable=False, default="MEMBER", index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    cycle = db.relationship("InvFixedAssetCycle", back_populates="members")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("cycle_id", "user_id", name="uq_inv_fixed_asset_cycle_member"),
    )


class InvFixedAssetEntry(db.Model):
    __tablename__ = "inv_fixed_asset_entry"

    id = db.Column(db.Integer, primary_key=True)
    cycle_id = db.Column(
        db.Integer,
        db.ForeignKey("inv_fixed_asset_cycle.id"),
        nullable=False,
        index=True,
    )
    asset_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset.id"), nullable=False, index=True)
    was_expected = db.Column(db.Boolean, nullable=False, default=True, index=True)
    previous_result_status = db.Column(db.String(40), nullable=True, index=True)

    expected_warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=True)
    expected_room_id = db.Column(db.Integer, db.ForeignKey("inv_room.id"), nullable=True)
    expected_custodian_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    expected_condition = db.Column(db.String(30), nullable=True)
    expected_lifecycle_status = db.Column(db.String(30), nullable=True)

    observed_warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=True)
    observed_room_id = db.Column(db.Integer, db.ForeignKey("inv_room.id"), nullable=True)
    observed_custodian_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    observed_condition = db.Column(db.String(30), nullable=True)
    observed_lifecycle_status = db.Column(db.String(30), nullable=True)

    result_status = db.Column(db.String(40), nullable=False, default="PENDING", index=True)
    scan_count = db.Column(db.Integer, nullable=False, default=0)
    last_scan_source = db.Column(db.String(20), nullable=True)
    note = db.Column(db.Text, nullable=True)
    scanned_at = db.Column(db.DateTime, nullable=True, index=True)
    scanned_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )

    cycle = db.relationship("InvFixedAssetCycle", back_populates="entries")
    asset = db.relationship("InvFixedAsset", foreign_keys=[asset_id], lazy="joined")
    expected_warehouse = db.relationship("InvWarehouse", foreign_keys=[expected_warehouse_id], lazy="joined")
    expected_room = db.relationship("InvRoom", foreign_keys=[expected_room_id], lazy="joined")
    expected_custodian = db.relationship("User", foreign_keys=[expected_custodian_user_id], lazy="joined")
    observed_warehouse = db.relationship("InvWarehouse", foreign_keys=[observed_warehouse_id], lazy="joined")
    observed_room = db.relationship("InvRoom", foreign_keys=[observed_room_id], lazy="joined")
    observed_custodian = db.relationship("User", foreign_keys=[observed_custodian_user_id], lazy="joined")
    scanned_by = db.relationship("User", foreign_keys=[scanned_by_id], lazy="joined")
    scans = db.relationship(
        "InvFixedAssetScanLog",
        back_populates="entry",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="InvFixedAssetScanLog.scanned_at.desc()",
    )

    __table_args__ = (
        db.UniqueConstraint("cycle_id", "asset_id", name="uq_inv_fixed_asset_entry_cycle_asset"),
        db.Index("ix_inv_fixed_asset_entry_cycle_result", "cycle_id", "result_status"),
    )

    @property
    def expected_location_label(self) -> str:
        parts = []
        if self.expected_warehouse:
            parts.append(self.expected_warehouse.label)
        if self.expected_room:
            parts.append(self.expected_room.label)
        return " / ".join(parts) or "غير محدد"

    @property
    def observed_location_label(self) -> str:
        parts = []
        if self.observed_warehouse:
            parts.append(self.observed_warehouse.label)
        if self.observed_room:
            parts.append(self.observed_room.label)
        return " / ".join(parts) or "غير محدد"


class InvFixedAssetScanLog(db.Model):
    __tablename__ = "inv_fixed_asset_scan_log"

    id = db.Column(db.Integer, primary_key=True)
    entry_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset_entry.id"), nullable=False, index=True)
    cycle_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset_cycle.id"), nullable=False, index=True)
    asset_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset.id"), nullable=False, index=True)
    scanned_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    scanned_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    source = db.Column(db.String(20), nullable=False, default="MANUAL")
    previous_result_status = db.Column(db.String(40), nullable=True)
    result_status = db.Column(db.String(40), nullable=False)
    observed_warehouse_id = db.Column(db.Integer, db.ForeignKey("inv_warehouse.id"), nullable=True)
    observed_room_id = db.Column(db.Integer, db.ForeignKey("inv_room.id"), nullable=True)
    observed_custodian_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    observed_condition = db.Column(db.String(30), nullable=True)
    observed_lifecycle_status = db.Column(db.String(30), nullable=True)
    note = db.Column(db.Text, nullable=True)
    device_info = db.Column(db.String(255), nullable=True)

    entry = db.relationship("InvFixedAssetEntry", back_populates="scans")
    cycle = db.relationship("InvFixedAssetCycle", foreign_keys=[cycle_id], lazy="joined")
    asset = db.relationship("InvFixedAsset", foreign_keys=[asset_id], lazy="joined")
    scanned_by = db.relationship("User", foreign_keys=[scanned_by_id], lazy="joined")
    observed_warehouse = db.relationship("InvWarehouse", foreign_keys=[observed_warehouse_id], lazy="joined")
    observed_room = db.relationship("InvRoom", foreign_keys=[observed_room_id], lazy="joined")
    observed_custodian = db.relationship("User", foreign_keys=[observed_custodian_user_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_inv_fixed_asset_scan_cycle_time", "cycle_id", "scanned_at"),
    )

# ======================
# Portal: Access Requests (Request permission within Portal)
# ======================
class InvAssetDocument(db.Model):
    """Versioned asset snapshots reviewed by the receiving employee."""
    __tablename__ = "inv_asset_document"
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="PENDING")
    cycle_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset_cycle.id"), index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    reviewed_at = db.Column(db.DateTime)
    issued_at = db.Column(db.DateTime)
    issued_by_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    reason = db.Column(db.Text)
    employee_response = db.Column(db.String(30), nullable=True, index=True)
    employee_response_note = db.Column(db.Text, nullable=True)
    response_at = db.Column(db.DateTime, nullable=True, index=True)
    response_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    revision_number = db.Column(db.Integer, nullable=False, default=0)
    committee_revision_note = db.Column(db.Text, nullable=True)
    committee_revised_at = db.Column(db.DateTime, nullable=True)
    committee_revised_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    rejection_escalated_at = db.Column(db.DateTime, nullable=True, index=True)
    rejection_escalated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    rejection_escalation_note = db.Column(db.Text, nullable=True)
    employee = db.relationship("User", foreign_keys=[employee_id])
    cycle = db.relationship("InvFixedAssetCycle", foreign_keys=[cycle_id])
    response_by = db.relationship("User", foreign_keys=[response_by_id], lazy="joined")
    committee_revised_by = db.relationship("User", foreign_keys=[committee_revised_by_id], lazy="joined")
    rejection_escalated_by = db.relationship("User", foreign_keys=[rejection_escalated_by_id], lazy="joined")
    lines = db.relationship("InvAssetDocumentLine", back_populates="document", cascade="all, delete-orphan", order_by="InvAssetDocumentLine.id")
    events = db.relationship(
        "InvAssetDocumentEvent",
        back_populates="document",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="InvAssetDocumentEvent.created_at",
    )


class InvAssetDocumentLine(db.Model):
    __tablename__ = "inv_asset_document_line"
    id = db.Column(db.Integer, primary_key=True)
    document_id = db.Column(db.Integer, db.ForeignKey("inv_asset_document.id"), nullable=False, index=True)
    asset_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset.id"), nullable=False, index=True)
    snapshot = db.Column(db.JSON, nullable=False)
    decision = db.Column(db.String(20), nullable=False, default="PENDING")
    employee_note = db.Column(db.Text)
    document = db.relationship("InvAssetDocument", back_populates="lines")
    asset = db.relationship("InvFixedAsset", foreign_keys=[asset_id])
    __table_args__ = (db.UniqueConstraint("document_id", "asset_id", name="uq_asset_document_line"),)


class InvAssetDocumentReservation(db.Model):
    __tablename__ = "inv_asset_document_reservation"
    asset_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset.id"), primary_key=True)
    document_id = db.Column(db.Integer, db.ForeignKey("inv_asset_document.id"), nullable=False, index=True)


class InvAssetDocumentEvent(db.Model):
    """Auditable actions taken on a fixed-asset custody document."""

    __tablename__ = "inv_asset_document_event"

    id = db.Column(db.Integer, primary_key=True)
    document_id = db.Column(db.Integer, db.ForeignKey("inv_asset_document.id"), nullable=False, index=True)
    action = db.Column(db.String(40), nullable=False, index=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    note = db.Column(db.Text, nullable=True)
    metadata_json = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    document = db.relationship("InvAssetDocument", back_populates="events")
    actor = db.relationship("User", foreign_keys=[actor_id], lazy="joined")


class InvFixedAssetCommitteeReport(db.Model):
    """The committee's consolidated report for one fixed-asset cycle."""

    __tablename__ = "inv_fixed_asset_committee_report"

    id = db.Column(db.Integer, primary_key=True)
    cycle_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset_cycle.id"), nullable=False, unique=True, index=True)
    status = db.Column(db.String(30), nullable=False, default="DRAFT", index=True)
    introduction = db.Column(db.Text, nullable=True)
    points = db.Column(db.Text, nullable=True)
    summary = db.Column(db.Text, nullable=True)
    header_filename = db.Column(db.String(255), nullable=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    submitted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    secretary_note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow, index=True)
    submitted_at = db.Column(db.DateTime, nullable=True, index=True)
    decided_at = db.Column(db.DateTime, nullable=True, index=True)

    cycle = db.relationship("InvFixedAssetCycle", foreign_keys=[cycle_id], back_populates="committee_report")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    submitted_by = db.relationship("User", foreign_keys=[submitted_by_id], lazy="joined")
    decided_by = db.relationship("User", foreign_keys=[decided_by_id], lazy="joined")


class InvFixedAssetPreviousLine(db.Model):
    """Optional manually entered previous-year snapshot for variance reporting."""

    __tablename__ = "inv_fixed_asset_previous_line"

    id = db.Column(db.Integer, primary_key=True)
    cycle_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset_cycle.id"), nullable=False, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    asset_id = db.Column(db.Integer, db.ForeignKey("inv_fixed_asset.id"), nullable=True, index=True)
    asset_tag = db.Column(db.String(255), nullable=False, index=True)
    snapshot = db.Column(db.JSON, nullable=False)
    source = db.Column(db.String(20), nullable=False, default="MANUAL")
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    cycle = db.relationship("InvFixedAssetCycle", foreign_keys=[cycle_id], back_populates="manual_previous_lines")
    employee = db.relationship("User", foreign_keys=[employee_id], lazy="joined")
    asset = db.relationship("InvFixedAsset", foreign_keys=[asset_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("cycle_id", "employee_id", "asset_tag", name="uq_inv_fixed_asset_previous_line"),
        db.Index("ix_inv_fixed_asset_previous_employee_cycle", "employee_id", "cycle_id"),
    )


class PortalAccessRequest(db.Model):
    """A lightweight workflow for employees to request portal permissions.

    - Created by an employee from the Portal home cards (disabled modules).
    - Reviewed by Portal Admin (PORTAL_ADMIN_PERMISSIONS_MANAGE).
    - When approved, requested permission keys are granted as UserPermission.
    """

    __tablename__ = "portal_access_request"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # Service identifier: corr / attendance / hr / store
    service = db.Column(db.String(40), nullable=False, index=True)

    # Comma-separated permission keys (uppercased)
    requested_keys = db.Column(db.String(800), nullable=False)

    note = db.Column(db.Text, nullable=True)

    # PENDING / APPROVED / REJECTED / CANCELLED
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    decided_at = db.Column(db.DateTime, nullable=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    decision_note = db.Column(db.Text, nullable=True)

    # Optional routing/assignment (helps distribute review load)
    assigned_to_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    assigned_role = db.Column(db.String(50), nullable=True, index=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    decided_by = db.relationship("User", foreign_keys=[decided_by_id], lazy="joined")
    assigned_to = db.relationship("User", foreign_keys=[assigned_to_user_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_portal_access_req_user_status", "user_id", "status"),
        db.Index("ix_portal_access_req_service_status", "service", "status"),
        db.Index("ix_portal_access_req_assigned_status", "assigned_to_user_id", "status"),
    )

    @property
    def keys_list(self) -> list[str]:
        raw = (self.requested_keys or "").strip()
        if not raw:
            return []
        return [k.strip().upper() for k in raw.split(",") if k.strip()]


class TroubleTicket(db.Model):
    """Support ticket submitted by an employee through the portal."""

    __tablename__ = "trouble_tickets"

    id = db.Column(db.Integer, primary_key=True)
    requester_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    assigned_to_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    subject = db.Column(db.String(250), nullable=False)
    category = db.Column(db.String(40), nullable=False, default="OTHER", index=True)
    priority = db.Column(db.String(20), nullable=False, default="NORMAL", index=True)
    status = db.Column(db.String(20), nullable=False, default="OPEN", index=True)
    description = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False, index=True)
    resolved_at = db.Column(db.DateTime, nullable=True)

    requester = db.relationship("User", foreign_keys=[requester_id], lazy="joined")
    assigned_to = db.relationship("User", foreign_keys=[assigned_to_id], lazy="joined")
    comments = db.relationship(
        "TroubleTicketComment",
        back_populates="ticket",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="TroubleTicketComment.created_at",
    )
    attachments = db.relationship(
        "TroubleTicketAttachment",
        back_populates="ticket",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="TroubleTicketAttachment.uploaded_at",
    )

    __table_args__ = (
        db.Index("ix_trouble_ticket_requester_status", "requester_id", "status"),
        db.Index("ix_trouble_ticket_assignee_status", "assigned_to_id", "status"),
    )


class TroubleTicketComment(db.Model):
    __tablename__ = "trouble_ticket_comments"

    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey("trouble_tickets.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    ticket = db.relationship("TroubleTicket", back_populates="comments")
    author = db.relationship("User", foreign_keys=[author_id], lazy="joined")


class TroubleTicketAttachment(db.Model):
    __tablename__ = "trouble_ticket_attachments"

    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey("trouble_tickets.id", ondelete="CASCADE"), nullable=False, index=True)
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False, unique=True)
    mime_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=False, default=0)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    ticket = db.relationship("TroubleTicket", back_populates="attachments")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")







# ======================
# Portal: Circulars (التعميمات)
# ======================
class PortalCircular(db.Model):
    __tablename__ = "portal_circulars"

    __table_args__ = (
        db.Index("ix_portal_circulars_created", "created_at"),
        db.Index("ix_portal_circulars_target_scope", "target_scope"),
        db.CheckConstraint(
            "target_scope IN ('ALL','DIRECTORATE','DEPARTMENT')",
            name="ck_portal_circulars_target_scope",
        ),
        db.CheckConstraint(
            "(target_scope='ALL' AND target_directorate_id IS NULL AND target_department_id IS NULL) OR "
            "(target_scope='DIRECTORATE' AND target_directorate_id IS NOT NULL AND target_department_id IS NULL) OR "
            "(target_scope='DEPARTMENT' AND target_department_id IS NOT NULL AND target_directorate_id IS NULL)",
            name="ck_portal_circulars_target_fields",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    is_urgent = db.Column(db.Boolean, default=True, nullable=False)
    is_active = db.Column(
        db.Boolean,
        default=True,
        server_default=db.true(),
        nullable=False,
        index=True,
    )

    # Audience: the whole national committee, one directorate (إدارة), or one
    # department (دائرة). Legacy circulars are backfilled to ALL by migration.
    target_scope = db.Column(db.String(20), nullable=False, default="ALL", server_default="ALL")
    target_directorate_id = db.Column(
        db.Integer,
        db.ForeignKey("directorates.id"),
        nullable=True,
        index=True,
    )
    target_department_id = db.Column(
        db.Integer,
        db.ForeignKey("departments.id"),
        nullable=True,
        index=True,
    )

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_user_id], lazy="joined")
    target_directorate = db.relationship("Directorate", foreign_keys=[target_directorate_id], lazy="joined")
    target_department = db.relationship("Department", foreign_keys=[target_department_id], lazy="joined")
    attachments = db.relationship(
        "PortalCircularAttachment",
        back_populates="circular",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PortalCircularAttachment.id",
    )
    audiences = db.relationship(
        "PortalCircularAudience",
        back_populates="circular",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PortalCircularAudience.id",
    )

    @property
    def audience_label(self) -> str:
        audiences = list(getattr(self, "audiences", None) or [])
        if audiences:
            labels = []
            user_labels = []
            for audience in audiences:
                scope = (getattr(audience, "scope_type", None) or "").strip().upper()
                if scope == "USERS":
                    user = getattr(audience, "target_user", None)
                    user_label = (
                        getattr(user, "name", None)
                        or getattr(user, "email", None)
                        or (f"مستخدم #{getattr(audience, 'target_user_id', '')}" if getattr(audience, "target_user_id", None) else "مستخدم محدد")
                    )
                    user_labels.append(str(user_label))
                else:
                    label = getattr(audience, "label", None)
                    if label:
                        labels.append(str(label))
            if user_labels:
                labels.append(f"مستخدمون: {', '.join(user_labels)}")
            if labels:
                return "، ".join(labels)

        scope = (self.target_scope or "ALL").strip().upper()
        if scope == "DIRECTORATE":
            name = getattr(self.target_directorate, "name_ar", None)
            return f"الإدارة: {name}" if name else "إدارة معنية"
        if scope == "DEPARTMENT":
            name = getattr(self.target_department, "name_ar", None)
            return f"الدائرة: {name}" if name else "دائرة معينة"
        return "جميع اللجنة الوطنية"


class PortalCircularAudience(db.Model):
    """One audience scope attached to a portal circular.

    A USERS scope is stored as one row per selected user.  Keeping the rows
    normalized makes visibility queries and recipient deduplication reliable
    when a circular combines departments, directorates and named users.
    """

    __tablename__ = "portal_circular_audiences"

    __table_args__ = (
        db.UniqueConstraint(
            "circular_id",
            "scope_type",
            "target_directorate_id",
            "target_department_id",
            "target_user_id",
            name="uq_portal_circular_audience_target",
        ),
        db.Index("ix_portal_circular_audiences_circular", "circular_id", "id"),
        db.Index("ix_portal_circular_audiences_user", "target_user_id", "scope_type"),
        db.CheckConstraint(
            "scope_type IN ('ALL','DIRECTORATE','DEPARTMENT','USERS')",
            name="ck_portal_circular_audience_scope_type",
        ),
        db.CheckConstraint(
            "(scope_type='ALL' AND target_directorate_id IS NULL AND target_department_id IS NULL AND target_user_id IS NULL) OR "
            "(scope_type='DIRECTORATE' AND target_directorate_id IS NOT NULL AND target_department_id IS NULL AND target_user_id IS NULL) OR "
            "(scope_type='DEPARTMENT' AND target_directorate_id IS NULL AND target_department_id IS NOT NULL AND target_user_id IS NULL) OR "
            "(scope_type='USERS' AND target_directorate_id IS NULL AND target_department_id IS NULL AND target_user_id IS NOT NULL)",
            name="ck_portal_circular_audience_target_fields",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    circular_id = db.Column(
        db.Integer,
        db.ForeignKey("portal_circulars.id"),
        nullable=False,
        index=True,
    )
    scope_type = db.Column(db.String(20), nullable=False)
    target_directorate_id = db.Column(
        db.Integer,
        db.ForeignKey("directorates.id"),
        nullable=True,
        index=True,
    )
    target_department_id = db.Column(
        db.Integer,
        db.ForeignKey("departments.id"),
        nullable=True,
        index=True,
    )
    target_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True,
        index=True,
    )

    circular = db.relationship("PortalCircular", back_populates="audiences", lazy="joined")
    target_directorate = db.relationship("Directorate", foreign_keys=[target_directorate_id], lazy="joined")
    target_department = db.relationship("Department", foreign_keys=[target_department_id], lazy="joined")
    target_user = db.relationship("User", foreign_keys=[target_user_id], lazy="joined")

    @property
    def label(self) -> str:
        scope = (self.scope_type or "").strip().upper()
        if scope == "DIRECTORATE":
            name = getattr(self.target_directorate, "name_ar", None)
            return f"الإدارة: {name}" if name else "إدارة معنية"
        if scope == "DEPARTMENT":
            name = getattr(self.target_department, "name_ar", None)
            return f"الدائرة: {name}" if name else "دائرة معينة"
        if scope == "USERS":
            user = self.target_user
            name = getattr(user, "name", None) or getattr(user, "email", None)
            return f"مستخدم: {name}" if name else "مستخدم محدد"
        return "جميع اللجنة الوطنية"


class PortalCircularAttachment(db.Model):
    __tablename__ = "portal_circular_attachments"

    __table_args__ = (
        db.Index(
            "ix_portal_circular_attachments_circular_uploaded",
            "circular_id",
            "uploaded_at",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    circular_id = db.Column(
        db.Integer,
        db.ForeignKey("portal_circulars.id"),
        nullable=False,
        index=True,
    )
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False, unique=True)
    mime_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=True)
    uploaded_by_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True,
        index=True,
    )
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    circular = db.relationship("PortalCircular", back_populates="attachments", lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_user_id], lazy="joined")


class PortalMeeting(db.Model):
    __tablename__ = "portal_meetings"

    __table_args__ = (
        db.Index("ix_portal_meetings_start", "start_at"),
        db.Index("ix_portal_meetings_status_start", "status", "start_at"),
        db.Index(
            "ix_portal_meetings_owner_start_id",
            "created_by_user_id",
            "start_at",
            "id",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    location = db.Column(db.String(200), nullable=True)

    start_at = db.Column(db.DateTime, nullable=False)
    end_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="SCHEDULED")

    reminder_minutes_before = db.Column(db.Integer, nullable=False, default=60)
    reminder_sent_at = db.Column(db.DateTime, nullable=True)

    minutes_text = db.Column(db.Text, nullable=True)
    decisions_text = db.Column(db.Text, nullable=True)

    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    created_by = db.relationship("User", foreign_keys=[created_by_user_id], lazy="joined")
    participants = db.relationship(
        "PortalMeetingParticipant",
        back_populates="meeting",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PortalMeetingParticipant.id",
    )
    agenda_items = db.relationship(
        "PortalMeetingAgendaItem",
        back_populates="meeting",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PortalMeetingAgendaItem.sort_order",
    )
    attachments = db.relationship(
        "PortalMeetingAttachment",
        back_populates="meeting",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PortalMeetingAttachment.uploaded_at.desc()",
    )
    permissions = db.relationship(
        "PortalMeetingPermission",
        back_populates="meeting",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PortalMeetingPermission.id",
    )
    minutes_file = db.relationship(
        "PortalMeetingMinutesFile",
        back_populates="meeting",
        cascade="all, delete-orphan",
        uselist=False,
        lazy="joined",
    )
    tasks = db.relationship(
        "PortalMeetingTask",
        back_populates="meeting",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PortalMeetingTask.created_at.desc()",
    )


class PortalMeetingPermission(db.Model):
    """Permission granted to a specific user for a specific meeting."""

    __tablename__ = "portal_meeting_permissions"

    __table_args__ = (
        db.UniqueConstraint(
            "meeting_id",
            "user_id",
            "permission",
            name="uq_portal_meeting_permission",
        ),
        db.Index("ix_portal_meeting_permissions_meeting", "meeting_id"),
        db.Index("ix_portal_meeting_permissions_user", "user_id"),
        db.Index(
            "ix_portal_meeting_permissions_user_permission_meeting",
            "user_id",
            "permission",
            "meeting_id",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    meeting_id = db.Column(db.Integer, db.ForeignKey("portal_meetings.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    permission = db.Column(db.String(80), nullable=False)
    granted_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    granted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    meeting = db.relationship("PortalMeeting", back_populates="permissions", lazy="joined")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    granted_by = db.relationship("User", foreign_keys=[granted_by_user_id], lazy="joined")


class PortalMeetingMinutesFile(db.Model):
    """The current user-uploaded official minutes file for a meeting."""

    __tablename__ = "portal_meeting_minutes_files"

    id = db.Column(db.Integer, primary_key=True)
    meeting_id = db.Column(
        db.Integer,
        db.ForeignKey("portal_meetings.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False, unique=True)
    mime_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=True)
    uploaded_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    meeting = db.relationship("PortalMeeting", back_populates="minutes_file", lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_user_id], lazy="joined")


class PortalMeetingParticipant(db.Model):
    __tablename__ = "portal_meeting_participants"

    __table_args__ = (
        db.UniqueConstraint("meeting_id", "user_id", name="uq_portal_meeting_participant"),
        db.Index("ix_portal_meeting_participants_meeting_id", "meeting_id"),
        db.Index("ix_portal_meeting_participants_user", "user_id"),
        db.Index(
            "ix_portal_meeting_participants_user_meeting",
            "user_id",
            "meeting_id",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    meeting_id = db.Column(db.Integer, db.ForeignKey("portal_meetings.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    role = db.Column(db.String(30), nullable=False, default="ATTENDEE")
    attendance_status = db.Column(db.String(20), nullable=False, default="INVITED")
    note = db.Column(db.String(300), nullable=True)

    meeting = db.relationship("PortalMeeting", back_populates="participants", lazy="joined")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")


class PortalMeetingAgendaItem(db.Model):
    __tablename__ = "portal_meeting_agenda_items"

    __table_args__ = (
        db.Index("ix_portal_meeting_agenda_meeting_order", "meeting_id", "sort_order"),
    )

    id = db.Column(db.Integer, primary_key=True)
    meeting_id = db.Column(db.Integer, db.ForeignKey("portal_meetings.id"), nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False)
    notes = db.Column(db.Text, nullable=True)
    owner_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    sort_order = db.Column(db.Integer, nullable=False, default=100)
    is_done = db.Column(db.Boolean, default=False, nullable=False)

    meeting = db.relationship("PortalMeeting", back_populates="agenda_items", lazy="joined")
    owner = db.relationship("User", foreign_keys=[owner_user_id], lazy="joined")


class PortalMeetingAttachment(db.Model):
    __tablename__ = "portal_meeting_attachments"

    __table_args__ = (
        db.Index("ix_portal_meeting_attachments_meeting", "meeting_id", "uploaded_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    meeting_id = db.Column(db.Integer, db.ForeignKey("portal_meetings.id"), nullable=False, index=True)
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False, unique=True)
    mime_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=True)
    uploaded_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    meeting = db.relationship("PortalMeeting", back_populates="attachments", lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_user_id], lazy="joined")


class PortalMeetingTask(db.Model):
    __tablename__ = "portal_meeting_tasks"

    __table_args__ = (
        db.Index("ix_portal_meeting_tasks_status_due", "status", "due_date"),
        db.Index("ix_portal_meeting_tasks_assignee_status", "assignee_user_id", "status"),
        db.Index(
            "ix_portal_meeting_tasks_meeting_status_due",
            "meeting_id",
            "status",
            "due_date",
        ),
        db.Index(
            "ix_portal_meeting_tasks_meeting_created",
            "meeting_id",
            "created_at",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    meeting_id = db.Column(db.Integer, db.ForeignKey("portal_meetings.id"), nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=True)
    assignee_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    due_date = db.Column(db.Date, nullable=True, index=True)
    status = db.Column(db.String(20), nullable=False, default="OPEN", index=True)

    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    completed_at = db.Column(db.DateTime, nullable=True)

    meeting = db.relationship("PortalMeeting", back_populates="tasks", lazy="joined")
    assignee = db.relationship("User", foreign_keys=[assignee_user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id], lazy="joined")
    assignee_links = db.relationship(
        "PortalMeetingTaskAssignee",
        back_populates="task",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PortalMeetingTaskAssignee.id",
    )

    @property
    def assigned_user_ids(self) -> list[int]:
        """Return legacy and current assignee ids without duplicates."""
        user_ids = []
        if self.assignee_user_id:
            user_ids.append(int(self.assignee_user_id))
        for link in self.assignee_links or []:
            if getattr(link, "user_id", None):
                user_ids.append(int(link.user_id))
        return list(dict.fromkeys(user_ids))

    @property
    def assigned_users(self) -> list["User"]:
        """Return all assignees while supporting tasks created before multi-assignment."""
        users_by_id = {}
        if self.assignee is not None and getattr(self.assignee, "id", None):
            users_by_id[int(self.assignee.id)] = self.assignee
        for link in self.assignee_links or []:
            user = getattr(link, "user", None)
            if user is not None and getattr(user, "id", None):
                users_by_id[int(user.id)] = user
        return list(users_by_id.values())


class PortalMeetingTaskAssignee(db.Model):
    """A user assigned to a post-meeting task.

    ``PortalMeetingTask.assignee_user_id`` remains populated for the first
    assignee so older integrations and databases continue to work.
    """

    __tablename__ = "portal_meeting_task_assignees"

    __table_args__ = (
        db.UniqueConstraint("task_id", "user_id", name="uq_portal_meeting_task_assignee"),
        db.Index("ix_portal_meeting_task_assignees_user_task", "user_id", "task_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(
        db.Integer,
        db.ForeignKey("portal_meeting_tasks.id"),
        nullable=False,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False,
        index=True,
    )
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    task = db.relationship("PortalMeetingTask", back_populates="assignee_links")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")


# ======================
# Employee follow-up reports
# ======================
class EmployeeFollowupReport(db.Model):
    """Employee accomplishment report reviewed by the responsible manager(s)."""

    __tablename__ = "employee_followup_reports"

    __table_args__ = (
        db.UniqueConstraint(
            "employee_user_id",
            "period_start",
            "period_end",
            name="uq_followup_employee_period",
        ),
        db.Index("ix_followup_manager_status", "manager_user_id", "status"),
        db.Index("ix_followup_status_reviewed_id", "status", "reviewed_at", "id"),
        db.Index("ix_followup_updated_id", "updated_at", "id"),
        db.Index(
            "ix_followup_employee_reminder_due",
            "status",
            "period_end",
            "last_employee_reminder_at",
        ),
        db.Index(
            "ix_followup_manager_reminder_due",
            "status",
            "submitted_at",
            "last_manager_reminder_at",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    employee_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    manager_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    # Frozen snapshot of all responsible managers for this submitted report.
    manager_user_ids = db.Column(db.Text, nullable=True)

    period_start = db.Column(db.Date, nullable=False, index=True)
    period_end = db.Column(db.Date, nullable=False, index=True)
    status = db.Column(db.String(30), nullable=False, default="DRAFT", index=True)

    challenges = db.Column(db.Text, nullable=True)
    manager_request = db.Column(db.Text, nullable=True)
    employee_summary = db.Column(db.Text, nullable=True)
    ai_summary = db.Column(db.Text, nullable=True)
    ai_notes = db.Column(db.Text, nullable=True)
    # JSON map of operational section keys to visibility booleans. NULL keeps
    # all optional warehouse/transport sections hidden until the employee
    # explicitly selects them.
    operational_sections_json = db.Column(db.Text, nullable=True)
    # JSON list/map of meeting and meeting-task IDs explicitly removed from
    # this report. A report is synchronised with past meetings when it is
    # opened, so the exclusion must survive that synchronisation. Older rows
    # may contain a bare task-ID list; newer rows may contain task_ids and
    # meeting_ids keys.
    excluded_meeting_task_ids_json = db.Column(db.Text, nullable=True)

    manager_comment = db.Column(db.Text, nullable=True)
    manager_rating = db.Column(db.String(20), nullable=True)
    submitted_at = db.Column(db.DateTime, nullable=True, index=True)
    reviewed_at = db.Column(db.DateTime, nullable=True, index=True)
    last_employee_reminder_at = db.Column(db.DateTime, nullable=True)
    last_manager_reminder_at = db.Column(db.DateTime, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    employee = db.relationship("User", foreign_keys=[employee_user_id], lazy="joined")
    manager = db.relationship("User", foreign_keys=[manager_user_id], lazy="joined")
    items = db.relationship(
        "EmployeeFollowupItem",
        back_populates="report",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="EmployeeFollowupItem.completed_on.desc(), EmployeeFollowupItem.id.desc()",
    )
    attachments = db.relationship(
        "EmployeeFollowupAttachment",
        back_populates="report",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="EmployeeFollowupAttachment.uploaded_at.desc()",
    )
    copy_recipients = db.relationship(
        "EmployeeFollowupCopyRecipient",
        back_populates="report",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class EmployeeFollowupItem(db.Model):
    """One accomplishment or unfinished item within an employee follow-up."""

    __tablename__ = "employee_followup_items"

    __table_args__ = (
        db.Index("ix_followup_item_report_status", "report_id", "status"),
        db.Index("ix_followup_item_report_included_status", "report_id", "is_included", "status"),
        db.UniqueConstraint("report_id", "source_type", "source_id", name="uq_followup_item_source"),
    )

    id = db.Column(db.Integer, primary_key=True)
    report_id = db.Column(db.Integer, db.ForeignKey("employee_followup_reports.id"), nullable=False, index=True)
    source_type = db.Column(db.String(40), nullable=False, default="MANUAL")
    source_id = db.Column(db.Integer, nullable=True)

    title = db.Column(db.Text, nullable=False)
    description = db.Column(db.Text, nullable=True)
    completed_on = db.Column(db.Date, nullable=True, index=True)
    status = db.Column(db.String(20), nullable=False, default="COMPLETED")
    is_included = db.Column(db.Boolean, nullable=False, default=True)

    ai_suggestion = db.Column(db.Text, nullable=True)
    # Report wording is kept separate from the source title/description so a
    # workflow refresh never destroys the employee's approved wording.
    report_title = db.Column(db.Text, nullable=True)
    report_detail = db.Column(db.Text, nullable=True)
    ai_title = db.Column(db.Text, nullable=True)
    ai_detail = db.Column(db.Text, nullable=True)
    duplicate_hint = db.Column(db.String(255), nullable=True)
    manager_comment = db.Column(db.Text, nullable=True)
    manager_rating = db.Column(db.String(20), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    report = db.relationship("EmployeeFollowupReport", back_populates="items", lazy="joined")


class EmployeeFollowupAttachment(db.Model):
    """A revised Word report or supporting file belonging to a follow-up.

    ``LETTERHEAD`` remains readable for legacy rows; new letterheads are
    managed centrally through ``SystemSetting``.
    """

    __tablename__ = "employee_followup_attachments"

    __table_args__ = (
        db.Index("ix_followup_attachment_report_kind", "report_id", "kind"),
    )

    id = db.Column(db.Integer, primary_key=True)
    report_id = db.Column(db.Integer, db.ForeignKey("employee_followup_reports.id"), nullable=False, index=True)
    kind = db.Column(db.String(30), nullable=False, default="OTHER")
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False, unique=True)
    mime_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=True)
    uploaded_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    report = db.relationship("EmployeeFollowupReport", back_populates="attachments", lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_user_id], lazy="joined")


class EmployeeFollowupCopyRecipient(db.Model):
    """Additional project or department managers copied on a report."""

    __tablename__ = "employee_followup_copy_recipients"

    __table_args__ = (
        db.UniqueConstraint("report_id", "user_id", name="uq_followup_copy_recipient"),
        db.Index("ix_followup_copy_recipient_user", "user_id", "report_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    report_id = db.Column(db.Integer, db.ForeignKey("employee_followup_reports.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    report = db.relationship("EmployeeFollowupReport", back_populates="copy_recipients", lazy="joined")
    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")

# ======================
# Portal: Saved Filters
# ======================
class SavedFilter(db.Model):
    """User-saved filters (query presets) for portal lists."""

    __tablename__ = "saved_filter"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    # Scope is a short module key, e.g. "HR", "CORR", "STORE"
    scope = db.Column(db.String(40), nullable=False, index=True)

    name = db.Column(db.String(120), nullable=False)

    # Local path within the app (must start with "/")
    path = db.Column(db.String(300), nullable=False)

    # Stored query string without leading '?'
    query_string = db.Column(db.String(4000), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    owner = db.relationship("User", foreign_keys=[owner_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("owner_id", "scope", "name", name="uq_saved_filter_owner_scope_name"),
        db.Index("ix_saved_filter_owner_scope", "owner_id", "scope"),
    )


# ======================
# Portal: Correspondence (Inbound / Outbound)
# ======================
class CorrCategory(db.Model):
    """Lookup table for correspondence categories."""

    __tablename__ = "corr_category"

    id = db.Column(db.Integer, primary_key=True)

    code = db.Column(db.String(50), nullable=False, unique=True, index=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)

    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    @property
    def label(self) -> str:
        return (self.name_ar or self.name_en or self.code or "").strip() or self.code


class CorrParty(db.Model):
    """Lookup table for correspondence parties (senders/recipients)."""

    __tablename__ = "corr_party"

    id = db.Column(db.Integer, primary_key=True)

    # SENDER / RECIPIENT / BOTH
    kind = db.Column(db.String(20), nullable=False, index=True)

    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)

    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    __table_args__ = (
        db.CheckConstraint("kind IN ('SENDER','RECIPIENT','BOTH')", name="ck_corr_party_kind"),
        db.Index("ix_corr_party_active_kind", "is_active", "kind"),
    )

    @property
    def label(self) -> str:
        return (self.name_ar or self.name_en or "").strip() or (self.name_en or "")


def _corr_competence_display_label(targets_json: str | None, legacy_label: str | None) -> str | None:
    """Return all correspondence competence labels, including legacy rows."""
    labels = []
    try:
        targets = json.loads(targets_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        targets = []
    if isinstance(targets, list):
        for target in targets:
            if not isinstance(target, dict):
                continue
            label = str(target.get("label") or "").strip()
            if label and label not in labels:
                labels.append(label)
    if labels:
        return "؛ ".join(labels)
    return (legacy_label or "").strip() or None


class InboundMail(db.Model):
    """Inbound correspondence register item."""

    __tablename__ = "corr_inbound"

    id = db.Column(db.Integer, primary_key=True)

    ref_no = db.Column(db.String(50), nullable=True, index=True)

    # Store category code (from CorrCategory.code) to keep the register independent.
    category = db.Column(db.String(50), nullable=False, default="GENERAL", index=True)

    sender = db.Column(db.String(200), nullable=True, index=True)

    competence_kind = db.Column(db.String(30), nullable=True, index=True)
    competence_id = db.Column(db.Integer, nullable=True, index=True)
    competence_label = db.Column(db.String(255), nullable=True, index=True)
    competence_targets_json = db.Column(db.Text, nullable=True)

    @property
    def competence_display_label(self) -> str | None:
        return _corr_competence_display_label(
            self.competence_targets_json,
            self.competence_label,
        )

    # Procedural correspondence state (general administration guide).
    status = db.Column(db.String(30), nullable=False, default="RECEIVED", index=True)
    route_mode = db.Column(db.String(30), nullable=False, default="DIRECT", index=True)
    mail_scope = db.Column(db.String(20), nullable=False, default="EXTERNAL", index=True)
    priority = db.Column(db.String(20), nullable=False, default="NORMAL", index=True)
    confidentiality = db.Column(db.String(20), nullable=False, default="NORMAL", index=True)
    workflow_template_id = db.Column(
        db.Integer,
        db.ForeignKey("workflow_templates.id"),
        nullable=True,
        index=True,
    )
    due_date = db.Column(db.String(10), nullable=True, index=True)
    current_target_kind = db.Column(db.String(30), nullable=True, index=True)
    current_target_id = db.Column(db.Integer, nullable=True, index=True)
    current_target_label = db.Column(db.String(255), nullable=True, index=True)
    current_assignee_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    closed_at = db.Column(db.DateTime, nullable=True, index=True)
    closed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    deadline_notified_on = db.Column(db.String(10), nullable=True, index=True)

    subject = db.Column(db.String(500), nullable=False)
    body = db.Column(db.Text, nullable=True)

    # Keep as string YYYY-MM-DD (matches portal forms & filtering)
    received_date = db.Column(db.String(10), nullable=False, index=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    workflow_template = db.relationship(
        "WorkflowTemplate",
        foreign_keys=[workflow_template_id],
        lazy="joined",
    )
    current_assignee = db.relationship("User", foreign_keys=[current_assignee_id], lazy="joined")
    closed_by = db.relationship("User", foreign_keys=[closed_by_id], lazy="joined")
    def __repr__(self) -> str:
        return f"<InboundMail id={self.id} ref={self.ref_no!r}>"


class OutboundMail(db.Model):
    """Outbound correspondence register item."""

    __tablename__ = "corr_outbound"

    id = db.Column(db.Integer, primary_key=True)

    ref_no = db.Column(db.String(50), nullable=True, index=True)

    category = db.Column(db.String(50), nullable=False, default="GENERAL", index=True)

    recipient = db.Column(db.String(200), nullable=True, index=True)

    competence_kind = db.Column(db.String(30), nullable=True, index=True)
    competence_id = db.Column(db.Integer, nullable=True, index=True)
    competence_label = db.Column(db.String(255), nullable=True, index=True)
    competence_targets_json = db.Column(db.Text, nullable=True)

    @property
    def competence_display_label(self) -> str | None:
        return _corr_competence_display_label(
            self.competence_targets_json,
            self.competence_label,
        )

    status = db.Column(db.String(30), nullable=False, default="DRAFT", index=True)
    route_mode = db.Column(db.String(30), nullable=False, default="DIRECT", index=True)
    mail_scope = db.Column(db.String(20), nullable=False, default="EXTERNAL", index=True)
    priority = db.Column(db.String(20), nullable=False, default="NORMAL", index=True)
    confidentiality = db.Column(db.String(20), nullable=False, default="NORMAL", index=True)
    workflow_template_id = db.Column(
        db.Integer,
        db.ForeignKey("workflow_templates.id"),
        nullable=True,
        index=True,
    )
    due_date = db.Column(db.String(10), nullable=True, index=True)
    current_target_kind = db.Column(db.String(30), nullable=True, index=True)
    current_target_id = db.Column(db.Integer, nullable=True, index=True)
    current_target_label = db.Column(db.String(255), nullable=True, index=True)
    current_assignee_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    # Official reply generated from an inbound correspondence record.
    source_inbound_id = db.Column(
        db.Integer,
        db.ForeignKey("corr_inbound.id"),
        nullable=True,
        index=True,
    )
    closed_at = db.Column(db.DateTime, nullable=True, index=True)
    closed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    deadline_notified_on = db.Column(db.String(10), nullable=True, index=True)

    subject = db.Column(db.String(500), nullable=False)
    body = db.Column(db.Text, nullable=True)

    # Keep as string YYYY-MM-DD
    sent_date = db.Column(db.String(10), nullable=False, index=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    workflow_template = db.relationship(
        "WorkflowTemplate",
        foreign_keys=[workflow_template_id],
        lazy="joined",
    )
    current_assignee = db.relationship("User", foreign_keys=[current_assignee_id], lazy="joined")
    source_inbound = db.relationship(
        "InboundMail",
        foreign_keys=[source_inbound_id],
        backref=db.backref("official_replies", lazy="dynamic"),
        lazy="joined",
    )
    closed_by = db.relationship("User", foreign_keys=[closed_by_id], lazy="joined")
    def __repr__(self) -> str:
        return f"<OutboundMail id={self.id} ref={self.ref_no!r}>"


class CorrConfidentialAccess(db.Model):
    """Explicit user-level access grant for a secret correspondence item."""

    __tablename__ = "corr_confidential_access"

    id = db.Column(db.Integer, primary_key=True)
    inbound_id = db.Column(db.Integer, db.ForeignKey("corr_inbound.id"), nullable=True, index=True)
    outbound_id = db.Column(db.Integer, db.ForeignKey("corr_outbound.id"), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    granted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    authorized_user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    granted_by = db.relationship("User", foreign_keys=[granted_by_id], lazy="joined")
    inbound = db.relationship(
        "InboundMail",
        foreign_keys=[inbound_id],
        backref=db.backref(
            "confidential_access_entries",
            lazy="selectin",
            cascade="all, delete-orphan",
        ),
        lazy="joined",
    )
    outbound = db.relationship(
        "OutboundMail",
        foreign_keys=[outbound_id],
        backref=db.backref(
            "confidential_access_entries",
            lazy="selectin",
            cascade="all, delete-orphan",
        ),
        lazy="joined",
    )

    __table_args__ = (
        db.CheckConstraint(
            "(inbound_id IS NOT NULL AND outbound_id IS NULL) OR "
            "(inbound_id IS NULL AND outbound_id IS NOT NULL)",
            name="ck_corr_confidential_access_parent",
        ),
        db.UniqueConstraint("inbound_id", "user_id", name="uq_corr_confidential_inbound_user"),
        db.UniqueConstraint("outbound_id", "user_id", name="uq_corr_confidential_outbound_user"),
    )


class CorrMovement(db.Model):
    """Immutable movement/action record for a correspondence item."""

    __tablename__ = "corr_movement"

    id = db.Column(db.Integer, primary_key=True)
    inbound_id = db.Column(db.Integer, db.ForeignKey("corr_inbound.id"), nullable=True, index=True)
    outbound_id = db.Column(db.Integer, db.ForeignKey("corr_outbound.id"), nullable=True, index=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    action = db.Column(db.String(40), nullable=False, index=True)
    from_status = db.Column(db.String(30), nullable=True, index=True)
    to_status = db.Column(db.String(30), nullable=True, index=True)
    target_kind = db.Column(db.String(30), nullable=True, index=True)
    target_id = db.Column(db.Integer, nullable=True, index=True)
    target_label = db.Column(db.String(255), nullable=True)
    target_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    note = db.Column(db.Text, nullable=True)
    is_internal = db.Column(db.Boolean, nullable=False, default=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    actor = db.relationship("User", foreign_keys=[actor_user_id], lazy="joined")
    target_user = db.relationship("User", foreign_keys=[target_user_id], lazy="joined")
    inbound = db.relationship(
        "InboundMail",
        foreign_keys=[inbound_id],
        backref=db.backref("procedure_movements", lazy="dynamic", cascade="all, delete-orphan"),
        lazy="joined",
    )
    outbound = db.relationship(
        "OutboundMail",
        foreign_keys=[outbound_id],
        backref=db.backref("procedure_movements", lazy="dynamic", cascade="all, delete-orphan"),
        lazy="joined",
    )

    __table_args__ = (
        db.CheckConstraint(
            "(inbound_id IS NOT NULL) OR (outbound_id IS NOT NULL)",
            name="ck_corr_movement_parent",
        ),
        db.Index("ix_corr_movement_inbound_created", "inbound_id", "created_at"),
        db.Index("ix_corr_movement_outbound_created", "outbound_id", "created_at"),
    )


class CorrAttachment(db.Model):
    """File attachment linked to inbound/outbound correspondence."""

    __tablename__ = "corr_attachment"

    id = db.Column(db.Integer, primary_key=True)

    inbound_id = db.Column(db.Integer, db.ForeignKey("corr_inbound.id"), nullable=True, index=True)
    outbound_id = db.Column(db.Integer, db.ForeignKey("corr_outbound.id"), nullable=True, index=True)

    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False)

    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    published_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    stamp_applied = db.Column(db.Boolean, default=False, nullable=False)
    stamp_kind = db.Column(db.String(10), nullable=True)
    stamp_ref_no = db.Column(db.String(50), nullable=True)
    stamp_date = db.Column(db.String(10), nullable=True)

    archive_file_id = db.Column(db.Integer, db.ForeignKey("archived_file.id"), nullable=True, index=True)
    workflow_request_id = db.Column(db.Integer, db.ForeignKey("workflow_request.id"), nullable=True, index=True)
    movement_id = db.Column(db.Integer, db.ForeignKey("corr_movement.id"), nullable=True, index=True)

    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")
    published_by = db.relationship("User", foreign_keys=[published_by_id], lazy="joined")
    archive_file = db.relationship("ArchivedFile", foreign_keys=[archive_file_id], lazy="joined")
    workflow_request = db.relationship("WorkflowRequest", foreign_keys=[workflow_request_id], lazy="joined")
    movement = db.relationship(
        "CorrMovement",
        foreign_keys=[movement_id],
        backref=db.backref("attachments", lazy="select"),
        lazy="joined",
    )

    inbound = db.relationship(
        "InboundMail",
        foreign_keys=[inbound_id],
        backref=db.backref("attachments", lazy="dynamic", cascade="all, delete-orphan"),
        lazy="joined",
    )
    outbound = db.relationship(
        "OutboundMail",
        foreign_keys=[outbound_id],
        backref=db.backref("attachments", lazy="dynamic", cascade="all, delete-orphan"),
        lazy="joined",
    )

    __table_args__ = (
        # At least one of inbound_id/outbound_id must be set.
        db.CheckConstraint(
            "(inbound_id IS NOT NULL) OR (outbound_id IS NOT NULL)",
            name="ck_corr_attachment_parent",
        ),
        db.Index("ix_corr_attachment_inbound", "inbound_id"),
        db.Index("ix_corr_attachment_outbound", "outbound_id"),
        db.Index("ix_corr_attachment_archive_file", "archive_file_id"),
        db.Index("ix_corr_attachment_workflow_request", "workflow_request_id"),
        db.Index("ix_corr_attachment_movement", "movement_id"),
    )


class CorrCounter(db.Model):
    """Reference number counter for correspondence.

    New references use the reserved SYSTEM category, producing one sequence
    per kind (IN/OUT) across every user and correspondence category.  The
    global sequence uses year ``0``; historical yearly rows are retained for
    backward compatibility.
    """

    __tablename__ = "corr_counter"

    id = db.Column(db.Integer, primary_key=True)

    kind = db.Column(db.String(5), nullable=False, index=True)  # IN / OUT
    year = db.Column(db.Integer, nullable=False, index=True)  # 0 for the global sequence
    category = db.Column(db.String(50), nullable=False, index=True)  # SYSTEM for global numbering

    last_no = db.Column(db.Integer, default=0, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("kind", "year", "category", name="uq_corr_counter_kind_year_cat"),
        db.Index("ix_corr_counter_kind_year", "kind", "year"),
    )


# =========================================================
# Portal HR: Performance & Evaluation (360)
# =========================================================

class HRPerformanceForm(db.Model):
    """Dynamic performance evaluation form (template).

    Admin can create forms with sections + questions.
    Used by cycles.
    """
    __tablename__ = 'hr_perf_form'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)

    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)

    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy='joined')


class HRPerformanceSection(db.Model):
    __tablename__ = 'hr_perf_section'

    id = db.Column(db.Integer, primary_key=True)
    form_id = db.Column(db.Integer, db.ForeignKey('hr_perf_form.id'), nullable=False, index=True)

    title = db.Column(db.String(200), nullable=False)
    order_no = db.Column(db.Integer, default=0, nullable=False)

    form = db.relationship('HRPerformanceForm', backref=db.backref('sections', lazy='selectin'))


class HRPerformanceQuestion(db.Model):
    """Question definition.

    q_type:
      - RATING_1_5: integer 1..5
      - TEXT: free text
      - YESNO: yes/no
      - NUMBER: numeric
    """
    __tablename__ = 'hr_perf_question'

    id = db.Column(db.Integer, primary_key=True)
    section_id = db.Column(db.Integer, db.ForeignKey('hr_perf_section.id'), nullable=False, index=True)

    prompt = db.Column(db.String(500), nullable=False)
    q_type = db.Column(db.String(20), nullable=False, default='RATING_1_5')
    is_required = db.Column(db.Boolean, default=False, nullable=False)

    weight = db.Column(db.Float, default=1.0, nullable=False)
    order_no = db.Column(db.Integer, default=0, nullable=False)

    section = db.relationship('HRPerformanceSection', backref=db.backref('questions', lazy='selectin'))

    __table_args__ = (
        db.CheckConstraint("q_type IN ('RATING_1_5','TEXT','YESNO','NUMBER')", name='ck_hr_perf_q_type'),
    )


class HRPerformanceCycle(db.Model):
    """Evaluation cycle based on a form.

    status: DRAFT / ACTIVE / CLOSED
    peer_count: how many peers to assign automatically (best-effort)
    """
    __tablename__ = 'hr_perf_cycle'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)

    form_id = db.Column(db.Integer, db.ForeignKey('hr_perf_form.id'), nullable=False, index=True)

    start_date = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD
    end_date = db.Column(db.String(10), nullable=True, index=True)

    status = db.Column(db.String(20), nullable=False, default='DRAFT', index=True)

    peer_count = db.Column(db.Integer, default=2, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)

    form = db.relationship('HRPerformanceForm', foreign_keys=[form_id], lazy='joined')
    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy='joined')

    __table_args__ = (
        db.CheckConstraint("status IN ('DRAFT','ACTIVE','CLOSED')", name='ck_hr_perf_cycle_status'),
    )


class HRPerformanceAssignment(db.Model):
    """An assignment from evaluator -> evaluatee within a cycle."""
    __tablename__ = 'hr_perf_assignment'

    id = db.Column(db.Integer, primary_key=True)

    cycle_id = db.Column(db.Integer, db.ForeignKey('hr_perf_cycle.id'), nullable=False, index=True)

    evaluatee_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    evaluator_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    evaluator_type = db.Column(db.String(20), nullable=False, default='PEER')  # SELF / MANAGER / PEER

    status = db.Column(db.String(20), nullable=False, default='PENDING', index=True)
    due_date = db.Column(db.String(10), nullable=True, index=True)

    submitted_at = db.Column(db.DateTime, nullable=True)

    # JSON payload: { question_id: {"value": ..., "comment": ...}, "overall_comment": "..." }
    answers_json = db.Column(db.Text, nullable=True)

    score_total = db.Column(db.Float, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)

    cycle = db.relationship('HRPerformanceCycle', foreign_keys=[cycle_id], lazy='joined')
    evaluatee = db.relationship('User', foreign_keys=[evaluatee_user_id], lazy='joined')
    evaluator = db.relationship('User', foreign_keys=[evaluator_user_id], lazy='joined')
    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy='joined')

    __table_args__ = (
        db.UniqueConstraint('cycle_id','evaluatee_user_id','evaluator_user_id','evaluator_type', name='uq_hr_perf_assign_unique'),
        db.CheckConstraint("evaluator_type IN ('SELF','MANAGER','PEER')", name='ck_hr_perf_assign_type'),
        db.CheckConstraint("status IN ('PENDING','SUBMITTED')", name='ck_hr_perf_assign_status'),
        db.Index('ix_hr_perf_assign_cycle_eval', 'cycle_id', 'evaluator_user_id'),
        db.Index('ix_hr_perf_assign_cycle_ee', 'cycle_id', 'evaluatee_user_id'),
    )
# Transport / Fleet Models (Portal)
# ======================
class TransportVehicle(db.Model):
    __tablename__ = "transport_vehicle"

    id = db.Column(db.Integer, primary_key=True)

    plate_no = db.Column(db.String(50), nullable=False, unique=True, index=True)
    label = db.Column(db.String(120), nullable=True)  # اسم/وصف المركبة
    vehicle_type = db.Column(db.String(30), nullable=True)  # CAR / VAN / BUS / ...
    model = db.Column(db.String(120), nullable=True)
    year = db.Column(db.Integer, nullable=True)
    chassis_no = db.Column(db.String(120), nullable=True, index=True)
    engine_no = db.Column(db.String(120), nullable=True, index=True)
    odometer_no = db.Column(db.String(120), nullable=True)
    assigned_to = db.Column(db.String(200), nullable=True)

    status = db.Column(db.String(20), nullable=False, default="ACTIVE", index=True)  # ACTIVE / INACTIVE / MAINTENANCE

    current_odometer = db.Column(db.Float, nullable=False, default=0.0)



    # Fleet fields (requirements)
    manufacture_day = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD
    fuel_card_no = db.Column(db.String(80), nullable=True, index=True)
    fuel_type_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True, index=True)
    service_start_day = db.Column(db.String(10), nullable=True, index=True)
    license_end_day = db.Column(db.String(10), nullable=True, index=True)
    # Stores the end date for which the pre-expiry reminder was emitted.
    # Clearing/updating the expiry date makes the next reminder eligible again.
    license_alert_sent_for = db.Column(db.String(10), nullable=True)
    insurance_end_day = db.Column(db.String(10), nullable=True, index=True)
    work_location_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True, index=True)

    consumption_rate = db.Column(db.Float, nullable=True)  # معدل الاستهلاك
    max_fuel_limit = db.Column(db.Float, nullable=True)    # الحد الأقصى للوقود
    # Tracking (Option C)
    tracking_device_uid = db.Column(db.String(120), nullable=True, index=True)  # IMEI / UnitId / TrackerId
    tracking_enabled = db.Column(db.Boolean, nullable=False, default=False)

    notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    fuel_type_lookup = db.relationship("HRLookupItem", foreign_keys=[fuel_type_lookup_id], lazy="joined")
    work_location_lookup = db.relationship("HRLookupItem", foreign_keys=[work_location_lookup_id], lazy="joined")
    __table_args__ = (
        db.CheckConstraint("status IN ('ACTIVE','INACTIVE','MAINTENANCE')", name="ck_transport_vehicle_status"),
    )


class TransportDriver(db.Model):
    __tablename__ = "transport_driver"

    id = db.Column(db.Integer, primary_key=True)

    # Optional link to system user (portal user)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    name = db.Column(db.String(200), nullable=False, index=True)
    phone = db.Column(db.String(50), nullable=True)
    license_no = db.Column(db.String(100), nullable=True)
    license_end_day = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD
    license_alert_sent_for = db.Column(db.String(10), nullable=True)

    status = db.Column(db.String(20), nullable=False, default="ACTIVE", index=True)  # ACTIVE / INACTIVE

    notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    __table_args__ = (
        db.CheckConstraint("status IN ('ACTIVE','INACTIVE')", name="ck_transport_driver_status"),
    )


class TransportZone(db.Model):
    __tablename__ = "transport_zone"

    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(200), nullable=False, unique=True, index=True)
    city = db.Column(db.String(120), nullable=True)

    is_active = db.Column(db.Boolean, nullable=False, default=True)

    notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
class TransportPermit(db.Model):
    __tablename__ = "transport_permit"

    id = db.Column(db.Integer, primary_key=True)

    ref_no = db.Column(db.String(50), nullable=True, index=True)  # optional human ref

    requester_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    vehicle_id = db.Column(db.Integer, db.ForeignKey("transport_vehicle.id"), nullable=True, index=True)
    driver_id = db.Column(db.Integer, db.ForeignKey("transport_driver.id"), nullable=True, index=True)

    origin_zone_id = db.Column(db.Integer, db.ForeignKey("transport_zone.id"), nullable=True, index=True)
    dest_zone_id = db.Column(db.Integer, db.ForeignKey("transport_zone.id"), nullable=True, index=True)

    origin_text = db.Column(db.String(255), nullable=True)
    dest_text = db.Column(db.String(255), nullable=True)

    purpose = db.Column(db.String(255), nullable=False)
    passengers_count = db.Column(db.Integer, nullable=True)

    depart_at = db.Column(db.DateTime, nullable=True, index=True)
    return_at = db.Column(db.DateTime, nullable=True, index=True)

    status = db.Column(db.String(20), nullable=False, default="DRAFT", index=True)  # DRAFT/SUBMITTED/APPROVED/REJECTED/CANCELLED/COMPLETED
    approval_stage = db.Column(db.String(30), nullable=False, default="TRANSPORT", index=True)
    manager_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    # Frozen snapshot of all responsible managers for a submitted movement.
    manager_user_ids = db.Column(db.Text, nullable=True)

    note = db.Column(db.Text, nullable=True)

    submitted_at = db.Column(db.DateTime, nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)

    approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    decision_note = db.Column(db.Text, nullable=True)

    # Soft delete
    is_deleted = db.Column(db.Boolean, nullable=False, default=False, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    requester = db.relationship("User", foreign_keys=[requester_user_id], lazy="joined")
    approver = db.relationship("User", foreign_keys=[approver_user_id], lazy="joined")
    manager = db.relationship("User", foreign_keys=[manager_user_id], lazy="joined")
    deleted_by = db.relationship("User", foreign_keys=[deleted_by_id], lazy="joined")

    vehicle = db.relationship("TransportVehicle", foreign_keys=[vehicle_id], lazy="joined")
    driver = db.relationship("TransportDriver", foreign_keys=[driver_id], lazy="joined")

    origin_zone = db.relationship("TransportZone", foreign_keys=[origin_zone_id], lazy="joined")
    dest_zone = db.relationship("TransportZone", foreign_keys=[dest_zone_id], lazy="joined")

    __table_args__ = (
        db.CheckConstraint("status IN ('DRAFT','SUBMITTED','APPROVED','REJECTED','CANCELLED','COMPLETED')", name="ck_transport_permit_status"),
        db.Index("ix_transport_permit_status_date", "status", "depart_at"),
    )


class TransportPermitAction(db.Model):
    __tablename__ = "transport_permit_action"

    id = db.Column(db.Integer, primary_key=True)
    permit_id = db.Column(db.Integer, db.ForeignKey("transport_permit.id"), nullable=False, index=True)
    stage = db.Column(db.String(30), nullable=False, index=True)
    action = db.Column(db.String(20), nullable=False)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    permit = db.relationship("TransportPermit", foreign_keys=[permit_id], backref=db.backref("actions", lazy="selectin", cascade="all, delete-orphan"))
    actor = db.relationship("User", foreign_keys=[actor_user_id], lazy="joined")


class TransportTrip(db.Model):
    __tablename__ = "transport_trip"

    id = db.Column(db.Integer, primary_key=True)

    permit_id = db.Column(db.Integer, db.ForeignKey("transport_permit.id"), nullable=True, index=True)

    vehicle_id = db.Column(db.Integer, db.ForeignKey("transport_vehicle.id"), nullable=False, index=True)
    driver_id = db.Column(db.Integer, db.ForeignKey("transport_driver.id"), nullable=True, index=True)

    started_at = db.Column(db.DateTime, nullable=False, index=True)
    ended_at = db.Column(db.DateTime, nullable=True, index=True)

    start_odometer = db.Column(db.Float, nullable=True)
    end_odometer = db.Column(db.Float, nullable=True)
    distance_km = db.Column(db.Float, nullable=True)

    note = db.Column(db.Text, nullable=True)

    order_no = db.Column(db.String(50), nullable=True, index=True)
    place_kind = db.Column(db.String(20), nullable=True, index=True)  # INTERNAL / EXTERNAL

    # Soft delete
    is_deleted = db.Column(db.Boolean, nullable=False, default=False, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    permit = db.relationship("TransportPermit", foreign_keys=[permit_id], lazy="joined")
    vehicle = db.relationship("TransportVehicle", foreign_keys=[vehicle_id], lazy="joined")
    driver = db.relationship("TransportDriver", foreign_keys=[driver_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    deleted_by = db.relationship("User", foreign_keys=[deleted_by_id], lazy="joined")
    __table_args__ = (
        db.Index("ix_transport_trip_vehicle_date", "vehicle_id", "started_at"),
    )


class TransportTripPoint(db.Model):
    __tablename__ = "transport_trip_point"

    id = db.Column(db.Integer, primary_key=True)

    trip_id = db.Column(db.Integer, db.ForeignKey("transport_trip.id"), nullable=False, index=True)

    seq = db.Column(db.Integer, nullable=False, default=0)

    recorded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    lat = db.Column(db.Float, nullable=True)
    lng = db.Column(db.Float, nullable=True)
    speed = db.Column(db.Float, nullable=True)
    heading = db.Column(db.Float, nullable=True)

    raw_json = db.Column(db.Text, nullable=True)

    trip = db.relationship("TransportTrip", foreign_keys=[trip_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_transport_trip_point_trip_seq", "trip_id", "seq"),
    )


class TransportDriverTask(db.Model):
    __tablename__ = "transport_driver_task"

    id = db.Column(db.Integer, primary_key=True)

    driver_id = db.Column(db.Integer, db.ForeignKey("transport_driver.id"), nullable=False, index=True)
    permit_id = db.Column(db.Integer, db.ForeignKey("transport_permit.id"), nullable=True, index=True)
    trip_id = db.Column(db.Integer, db.ForeignKey("transport_trip.id"), nullable=True, index=True)

    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=True)

    due_date = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)  # PENDING/IN_PROGRESS/DONE/CANCELLED

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    completed_at = db.Column(db.DateTime, nullable=True)

    driver = db.relationship("TransportDriver", foreign_keys=[driver_id], lazy="joined")
    permit = db.relationship("TransportPermit", foreign_keys=[permit_id], lazy="joined")
    trip = db.relationship("TransportTrip", foreign_keys=[trip_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    __table_args__ = (
        db.CheckConstraint("status IN ('PENDING','IN_PROGRESS','DONE','CANCELLED')", name="ck_transport_task_status"),
    )






# -------------------------
# Transport Extensions (Phase 1 - DB only)
# -------------------------
class TransportDestination(db.Model):
    __tablename__ = "transport_destination"
    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(255), nullable=False, unique=True, index=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")


class TransportTripDestination(db.Model):
    __tablename__ = "transport_trip_destination"
    id = db.Column(db.Integer, primary_key=True)

    trip_id = db.Column(db.Integer, db.ForeignKey("transport_trip.id"), nullable=False, index=True)
    destination_id = db.Column(db.Integer, db.ForeignKey("transport_destination.id"), nullable=False, index=True)

    seq = db.Column(db.Integer, nullable=False, default=0)
    note = db.Column(db.Text, nullable=True)

    trip = db.relationship("TransportTrip", foreign_keys=[trip_id], lazy="joined")
    destination = db.relationship("TransportDestination", foreign_keys=[destination_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_transport_trip_dest_trip_seq", "trip_id", "seq"),
        db.UniqueConstraint("trip_id", "destination_id", name="ux_transport_trip_dest_unique"),
    )


class TransportVehicleAttachment(db.Model):
    __tablename__ = "transport_vehicle_attachment"
    id = db.Column(db.Integer, primary_key=True)

    vehicle_id = db.Column(db.Integer, db.ForeignKey("transport_vehicle.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=True)
    stored_name = db.Column(db.String(255), nullable=True, index=True)
    content_type = db.Column(db.String(120), nullable=True)
    size_bytes = db.Column(db.Integer, nullable=True)

    attachment_type_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)
    note = db.Column(db.Text, nullable=True)

    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    vehicle = db.relationship("TransportVehicle", foreign_keys=[vehicle_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")
    attachment_type_lookup = db.relationship("HRLookupItem", foreign_keys=[attachment_type_lookup_id], lazy="joined")


class TransportMaintenance(db.Model):
    __tablename__ = "transport_maintenance"
    id = db.Column(db.Integer, primary_key=True)

    vehicle_id = db.Column(db.Integer, db.ForeignKey("transport_vehicle.id"), nullable=False, index=True)

    invoice_no = db.Column(db.String(120), nullable=True, index=True)
    invoice_day = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD

    garage_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)  # الكراج/الشركة
    notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    vehicle = db.relationship("TransportVehicle", foreign_keys=[vehicle_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    garage_lookup = db.relationship("HRLookupItem", foreign_keys=[garage_lookup_id], lazy="joined")


class TransportMaintenanceItem(db.Model):
    __tablename__ = "transport_maintenance_item"
    id = db.Column(db.Integer, primary_key=True)

    maintenance_id = db.Column(db.Integer, db.ForeignKey("transport_maintenance.id"), nullable=False, index=True)

    maintenance_type_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)
    quantity = db.Column(db.Float, nullable=True)
    unit_price = db.Column(db.Float, nullable=True)
    total_price = db.Column(db.Float, nullable=True)

    note = db.Column(db.Text, nullable=True)

    maintenance = db.relationship("TransportMaintenance", foreign_keys=[maintenance_id], lazy="joined")
    maintenance_type_lookup = db.relationship("HRLookupItem", foreign_keys=[maintenance_type_lookup_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_transport_maint_item_maint", "maintenance_id"),
    )


class TransportMaintenanceAttachment(db.Model):
    __tablename__ = "transport_maintenance_attachment"
    id = db.Column(db.Integer, primary_key=True)

    maintenance_id = db.Column(db.Integer, db.ForeignKey("transport_maintenance.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=True)
    stored_name = db.Column(db.String(255), nullable=True, index=True)
    content_type = db.Column(db.String(120), nullable=True)
    size_bytes = db.Column(db.Integer, nullable=True)

    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    maintenance = db.relationship("TransportMaintenance", foreign_keys=[maintenance_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")


class TransportFuelFill(db.Model):
    __tablename__ = "transport_fuel_fill"
    id = db.Column(db.Integer, primary_key=True)

    vehicle_id = db.Column(db.Integer, db.ForeignKey("transport_vehicle.id"), nullable=False, index=True)

    fill_day = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD
    payment_method_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)
    invoice_no = db.Column(db.String(120), nullable=True, index=True)

    liters = db.Column(db.Float, nullable=True)
    amount = db.Column(db.Float, nullable=True)

    station_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)  # محطة الوقود
    notes = db.Column(db.Text, nullable=True)

    odometer_value = db.Column(db.Float, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    vehicle = db.relationship("TransportVehicle", foreign_keys=[vehicle_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")
    payment_method_lookup = db.relationship("HRLookupItem", foreign_keys=[payment_method_lookup_id], lazy="joined")
    station_lookup = db.relationship("HRLookupItem", foreign_keys=[station_lookup_id], lazy="joined")


class TransportFuelFillAttachment(db.Model):
    __tablename__ = "transport_fuel_fill_attachment"
    id = db.Column(db.Integer, primary_key=True)

    fuel_fill_id = db.Column(db.Integer, db.ForeignKey("transport_fuel_fill.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=True)
    stored_name = db.Column(db.String(255), nullable=True, index=True)
    content_type = db.Column(db.String(120), nullable=True)
    size_bytes = db.Column(db.Integer, nullable=True)

    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    fuel_fill = db.relationship("TransportFuelFill", foreign_keys=[fuel_fill_id], lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")



# HR_LEAVES_MISSIONS_EVENTS_PATCH_V1

class HRStatusDef(db.Model):
    __tablename__ = "hr_status_def"
    id = db.Column(db.Integer, primary_key=True)
    entity = db.Column(db.String(20), nullable=False, index=True)  # LEAVE / MISSION
    code = db.Column(db.String(50), nullable=False, index=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=100)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ux_hr_status_def_entity_code", "entity", "code", unique=True),
    )


class HROfficialMissionAttachment(db.Model):
    __tablename__ = "hr_official_mission_attachment"
    id = db.Column(db.Integer, primary_key=True)
    mission_id = db.Column(db.Integer, db.ForeignKey("hr_official_mission.id"), nullable=False, index=True)

    original_name = db.Column(db.String(255), nullable=True)
    stored_name = db.Column(db.String(255), nullable=True)
    content_type = db.Column(db.String(120), nullable=True)
    size_bytes = db.Column(db.Integer, nullable=True)

    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    mission = db.relationship("HROfficialMission", back_populates="attachments", lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")


class HROfficialOccasionType(db.Model):
    __tablename__ = "hr_official_occasion_type"
    id = db.Column(db.Integer, primary_key=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200), nullable=True)
    is_day_off_default = db.Column(db.Boolean, default=True, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=100)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")


class HROfficialOccasionRange(db.Model):
    __tablename__ = "hr_official_occasion_range"
    id = db.Column(db.Integer, primary_key=True)

    work_governorate_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)
    work_location_lookup_id = db.Column(db.Integer, db.ForeignKey("hr_lookup_item.id"), nullable=True, index=True)

    type_id = db.Column(db.Integer, db.ForeignKey("hr_official_occasion_type.id"), nullable=False, index=True)

    title = db.Column(db.String(200), nullable=False, default="")
    note = db.Column(db.Text, nullable=True)

    start_day = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD
    end_day = db.Column(db.String(10), nullable=False, index=True)

    is_day_off = db.Column(db.Boolean, default=True, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    type = db.relationship("HROfficialOccasionType", foreign_keys=[type_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    work_governorate_lookup = db.relationship("HRLookupItem", foreign_keys=[work_governorate_lookup_id], lazy="joined")
    work_location_lookup = db.relationship("HRLookupItem", foreign_keys=[work_location_lookup_id], lazy="joined")


# ======================
# HR Training (التدريب)
# ======================

class HRTrainingCourse(db.Model):
    """Course list item under a category (تصنيف الدورات -> تفاصيل الدورة)."""

    __tablename__ = "hr_training_course"

    id = db.Column(db.Integer, primary_key=True)

    # Lookup category item from HRLookupItem(category='TRAINING_CATEGORY')
    category_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True, index=True)

    name_ar = db.Column(db.String(255), nullable=False, default="")
    name_en = db.Column(db.String(255), nullable=True)

    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=100)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)

    category_lookup = db.relationship('HRLookupItem', foreign_keys=[category_lookup_id], lazy='joined')
    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy='joined')


class HRTrainingProgram(db.Model):
    """Training program instance (تدريب مُدخل)."""

    __tablename__ = "hr_training_program"

    id = db.Column(db.Integer, primary_key=True)

    program_no = db.Column(db.String(50), nullable=False, default="", index=True)

    course_id = db.Column(db.Integer, db.ForeignKey('hr_training_course.id'), nullable=True, index=True)

    start_date = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD
    end_date = db.Column(db.String(10), nullable=True, index=True)    # YYYY-MM-DD

    country_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True, index=True)  # category=COUNTRY
    venue = db.Column(db.String(255), nullable=True)  # مكان الانعقاد

    sponsor_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True, index=True)  # category=TRAINING_SPONSOR

    hours = db.Column(db.Integer, nullable=True)

    is_hosted = db.Column(db.Boolean, default=False, nullable=False)

    trainer_name = db.Column(db.String(200), nullable=True)

    notes = db.Column(db.Text, nullable=True)

    # Circular settings
    is_published = db.Column(db.Boolean, default=False, nullable=False, index=True)
    # نشر حسب الشروط فقط: يظهر/يُعمَّم فقط لمن تنطبق عليهم الشروط
    publish_conditions_only = db.Column(db.Boolean, default=False, nullable=False, index=True)
    nomination_start = db.Column(db.String(10), nullable=True, index=True)
    nomination_end = db.Column(db.String(10), nullable=True, index=True)

    # Per-training overrides (None => use system settings)
    require_manager_approval = db.Column(db.Boolean, nullable=True)
    needs_training_needs_window = db.Column(db.Boolean, nullable=True)  # نافذة إدخال الاحتياجات التدريبية
    employee_notifications_enabled = db.Column(db.Boolean, nullable=True)
    apply_conditions_on_portal = db.Column(db.Boolean, nullable=True)
    apply_conditions_in_program = db.Column(db.Boolean, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)

    course = db.relationship('HRTrainingCourse', foreign_keys=[course_id], lazy='joined')

    country_lookup = db.relationship('HRLookupItem', foreign_keys=[country_lookup_id], lazy='joined')
    sponsor_lookup = db.relationship('HRLookupItem', foreign_keys=[sponsor_lookup_id], lazy='joined')

    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy='joined')
    updated_by = db.relationship('User', foreign_keys=[updated_by_id], lazy='joined')

    conditions = db.relationship('HRTrainingCondition', back_populates='program', cascade='all, delete-orphan', lazy='selectin')
    attachments = db.relationship('HRTrainingAttachment', back_populates='program', cascade='all, delete-orphan', lazy='selectin')
    enrollments = db.relationship('HRTrainingEnrollment', back_populates='program', cascade='all, delete-orphan', lazy='selectin')


class HRTrainingCondition(db.Model):
    __tablename__ = "hr_training_condition"

    id = db.Column(db.Integer, primary_key=True)

    program_id = db.Column(db.Integer, db.ForeignKey('hr_training_program.id'), nullable=False, index=True)

    # Lookup item from HRLookupItem(category='TRAINING_CONDITION_FIELD')
    field_lookup_id = db.Column(db.Integer, db.ForeignKey('hr_lookup_item.id'), nullable=True, index=True)

    operator = db.Column(db.String(20), nullable=False, default="EQ")  # EQ/GT/LT/GTE/LTE/NEQ/BETWEEN
    value1 = db.Column(db.String(255), nullable=True)
    value2 = db.Column(db.String(255), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    program = db.relationship('HRTrainingProgram', back_populates='conditions', lazy='joined')
    field_lookup = db.relationship('HRLookupItem', foreign_keys=[field_lookup_id], lazy='joined')


class HRTrainingAttachment(db.Model):
    __tablename__ = "hr_training_attachment"

    id = db.Column(db.Integer, primary_key=True)

    program_id = db.Column(db.Integer, db.ForeignKey('hr_training_program.id'), nullable=False, index=True)

    title = db.Column(db.String(200), nullable=True)

    original_name = db.Column(db.String(255), nullable=True)
    stored_name = db.Column(db.String(255), nullable=True)

    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)

    program = db.relationship('HRTrainingProgram', back_populates='attachments', lazy='joined')
    uploaded_by = db.relationship('User', foreign_keys=[uploaded_by_id], lazy='joined')


class HRTrainingEnrollment(db.Model):
    __tablename__ = "hr_training_enrollment"

    id = db.Column(db.Integer, primary_key=True)

    program_id = db.Column(db.Integer, db.ForeignKey('hr_training_program.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    status = db.Column(db.String(30), nullable=False, default="CANDIDATE", index=True)  # CANDIDATE/APPROVED/COMPLETED/WITHDRAWN
    notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    program = db.relationship('HRTrainingProgram', back_populates='enrollments', lazy='joined')
    user = db.relationship('User', foreign_keys=[user_id], lazy='joined')

    __table_args__ = (
        db.UniqueConstraint('program_id', 'user_id', name='uq_hr_training_enrollment_program_user'),
        db.Index('ix_hr_training_enroll_program_status', 'program_id', 'status'),
        db.Index('ix_hr_training_enroll_user_status', 'user_id', 'status'),
    )


# ======================
# Employee Evaluations
# ======================

class EmployeeEvaluationRun(db.Model):
    """System-generated evaluation snapshot for an employee.

    Period types:
      - MONTHLY: year + month
      - ANNUAL:  year only

    Stores both score_100 (0..100) and score_5 (0..5) rounded to 0.1.
    """

    __tablename__ = "employee_evaluation_run"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    period_type = db.Column(db.String(10), nullable=False, index=True)  # MONTHLY / ANNUAL
    year = db.Column(db.Integer, nullable=False, index=True)
    month = db.Column(db.Integer, nullable=True, index=True)  # only for MONTHLY

    start_date = db.Column(db.DateTime, nullable=False, index=True)
    end_date = db.Column(db.DateTime, nullable=False, index=True)

    score_100 = db.Column(db.Float, nullable=False, default=0.0)
    score_5 = db.Column(db.Float, nullable=False, default=0.0)

    # JSON string (breakdown / metrics / weights)
    breakdown_json = db.Column(db.Text, nullable=True)

    # Optional AI/summary text (can be generated later)
    summary = db.Column(db.Text, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    created_by = db.relationship("User", foreign_keys=[created_by_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("user_id", "period_type", "year", "month", name="uq_eval_user_period"),
        db.Index("ix_eval_period", "period_type", "year", "month"),
    )


class HREmployeeAchievement(db.Model):
    """A documented employee achievement reviewed before evaluation credit."""

    __tablename__ = "hr_employee_achievement"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    achievement_type = db.Column(db.String(30), nullable=False, default="OTHER", index=True)
    title = db.Column(db.String(250), nullable=False)
    description = db.Column(db.Text, nullable=True)
    achieved_on = db.Column(db.String(10), nullable=False, index=True)
    issuer = db.Column(db.String(250), nullable=True)
    evidence_reference = db.Column(db.String(500), nullable=True)

    distinction_level = db.Column(db.String(20), nullable=False, default="NOTABLE", index=True)
    evaluation_points = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)

    submitted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    review_note = db.Column(db.Text, nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id], lazy="joined")
    submitted_by = db.relationship("User", foreign_keys=[submitted_by_id], lazy="joined")
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id], lazy="joined")
    attachments = db.relationship(
        "HREmployeeAchievementAttachment",
        back_populates="achievement",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="HREmployeeAchievementAttachment.uploaded_at.asc()",
    )
    approval_steps = db.relationship(
        "HREmployeeAchievementApproval",
        back_populates="achievement",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="HREmployeeAchievementApproval.id.asc()",
    )

    __table_args__ = (
        db.CheckConstraint(
            "achievement_type IN ('AWARD','RESEARCH','INNOVATION','DEVELOPMENT','COMMUNITY','OTHER')",
            name="ck_hr_employee_achievement_type",
        ),
        db.CheckConstraint(
            "distinction_level IN ('NOTABLE','SIGNIFICANT','EXCEPTIONAL')",
            name="ck_hr_employee_achievement_level",
        ),
        db.CheckConstraint(
            "status IN ('PENDING','APPROVED','REJECTED')",
            name="ck_hr_employee_achievement_status",
        ),
        db.CheckConstraint(
            "evaluation_points >= 0 AND evaluation_points <= 3",
            name="ck_hr_employee_achievement_points",
        ),
        db.Index("ix_hr_achievement_user_date_status", "user_id", "achieved_on", "status"),
    )


class HREmployeeAchievementAttachment(db.Model):
    """A private file attached to an employee achievement submission."""

    __tablename__ = "hr_employee_achievement_attachment"

    id = db.Column(db.Integer, primary_key=True)
    achievement_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_employee_achievement.id"),
        nullable=False,
        index=True,
    )
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(255), nullable=False, unique=True)
    mime_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=True)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    achievement = db.relationship("HREmployeeAchievement", back_populates="attachments", lazy="joined")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id], lazy="joined")

    __table_args__ = (
        db.Index("ix_hr_achievement_attachment_achievement", "achievement_id", "uploaded_at"),
    )


class HREmployeeAchievementApproval(db.Model):
    """One direct-manager decision or Secretary General read-only copy."""

    __tablename__ = "hr_employee_achievement_approval"

    id = db.Column(db.Integer, primary_key=True)
    achievement_id = db.Column(
        db.Integer,
        db.ForeignKey("hr_employee_achievement.id"),
        nullable=False,
        index=True,
    )
    approver_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    approver_role = db.Column(db.String(30), nullable=False, default="SECRETARY_GENERAL", index=True)
    # SECRETARY_GENERAL rows are actionable; DIRECT_MANAGER rows are read-only.
    status = db.Column(db.String(20), nullable=False, default="PENDING", index=True)
    distinction_level = db.Column(db.String(20), nullable=True)
    evaluation_points = db.Column(db.Float, nullable=True, default=0.0)
    decision_note = db.Column(db.Text, nullable=True)
    assigned_at = db.Column(db.DateTime, nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)
    viewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    achievement = db.relationship("HREmployeeAchievement", back_populates="approval_steps", lazy="joined")
    approver = db.relationship("User", foreign_keys=[approver_user_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint(
            "achievement_id",
            "approver_user_id",
            "approver_role",
            name="uq_hr_achievement_approval_recipient",
        ),
        db.CheckConstraint(
            "approver_role IN ('DIRECT_MANAGER','SECRETARY_GENERAL')",
            name="ck_hr_achievement_approval_role",
        ),
        db.CheckConstraint(
            "status IN ('PENDING','APPROVED','REJECTED','SKIPPED','VIEW_ONLY')",
            name="ck_hr_achievement_approval_status",
        ),
        db.CheckConstraint(
            "evaluation_points IS NULL OR (evaluation_points >= 0 AND evaluation_points <= 3)",
            name="ck_hr_achievement_approval_points",
        ),
        db.Index(
            "ix_hr_achievement_approval_user_status",
            "approver_user_id",
            "approver_role",
            "status",
        ),
    )
