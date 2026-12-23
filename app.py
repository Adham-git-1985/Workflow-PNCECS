from flask import (
    Flask, render_template, request,
    redirect, url_for, flash, send_file
)
from flask_login import (
    login_user, login_required,
    current_user, logout_user
)
from werkzeug.security import check_password_hash
from urllib.parse import urlparse
from flask_migrate import Migrate
from flask_wtf.csrf import generate_csrf
from sqlalchemy import and_, func, event, or_
from sqlalchemy.engine import Engine
from sqlalchemy.orm import lazyload
from datetime import datetime, timedelta
from dotenv import load_dotenv
import io
import os
import time
import threading
from flask import session
import logging


# Load local server settings before reading APP_ENV or applying config classes.
# The real .env file is ignored by git; production may continue using OS variables.
load_dotenv()


from utils.events import emit_event
from admin.masterdata import masterdata_bp


# ======================
# Extensions
# ======================
from extensions import db, login_manager
from sqlalchemy import text

# ======================
# Models
# ======================
from models import (
    User, WorkflowRequest,
    Approval, AuditLog, Notification,
    Message, MessageRecipient, WorkflowInstance, WorkflowInstanceStep,
    Department, Directorate, Committee,
)

# ======================
# Blueprints
# ======================
# Blueprints
from workflow import workflow_bp
from portal import portal_bp
from admin.routes import admin_bp
from archive.routes import archive_bp
from audit.routes import audit_bp
from users.routes import users_bp
from messages import messages_bp
from chats import chats_bp
from delegation import delegation_bp
from store import store_bp
from assistant import assistant_bp


from filters.request_filters import apply_request_filters
from utils.permissions import get_effective_user, prepare_identity_choice, reset_identity_choice
from utils.acting_authorization import load_execution_context
from utils.request_audit import HIGH_FREQUENCY_REQUEST_ENDPOINTS, register_request_audit
from utils.ui_labels import ui_label, ui_text, workflow_status_label
from utils.delegation_privacy import (
    audit_display_actor,
    audit_display_note,
    can_view_delegation_details,
    redact_super_admin_references,
)
from utils.timezone import format_local_datetime
from utils.runtime_schema import should_run_runtime_schema_sync
from filters.request_filters import get_sla_state
from services.escalation_service import run_escalation_if_needed

from filters.request_filters import get_sla_days, get_escalation_days
from flask import g

# ======================
# logging
# ======================

import logging
import sys
from logging.handlers import RotatingFileHandler
from sqlalchemy.exc import SQLAlchemyError

# Ensure UTF-8 output on Windows services/console (prevents UnicodeEncodeError in logs)
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

logger = logging.getLogger(__name__)

# =========================
# Logging (Workflow)
# =========================
if not os.path.exists("logs"):
    os.mkdir("logs")

file_handler = RotatingFileHandler(
    "logs/workflow.log",
    maxBytes=1_000_000,   # 1MB
    backupCount=5,
    encoding="utf-8"
)

file_handler.setLevel(logging.INFO)

formatter = logging.Formatter(
    "%(asctime)s | %(levelname)s | %(message)s"
)

file_handler.setFormatter(formatter)

logging.getLogger().setLevel(logging.INFO)
logging.getLogger().addHandler(file_handler)


ESCALATION_BADGE_CACHE = {
    "value": None,
    "last_update": None,
    "user_id": None
}

ESCALATION_BADGE_TTL = 30  # seconds

UNREAD_CACHE = {}
UNREAD_TTL = 10  # seconds
ADMIN_BROADCAST_NOTIFICATION_TARGET_TYPES = (
    "ADMIN_BROADCAST",
    "ADMIN_BROADCAST_CORR_INBOUND",
    "ADMIN_BROADCAST_CORR_OUTBOUND",
)

# ======================
# App Init

# ======================
# Labels (Arabic)
# ======================
ESCALATION_CATEGORY_LABELS_AR = {
    "SLA_RISK": "خطر تجاوز SLA",
    "URGENT": "عاجل",
    "MISSING_INFO": "نقص معلومات",
    "BLOCKED": "معيق/متوقف",
    "CONFLICT": "تعارض/خلاف",
    "NEED_GUIDANCE": "بحاجة لتوجيه",
    "OTHER": "أخرى",
}

def esc_category_ar(code):
    if code is None:
        return ""
    try:
        key = str(code).strip().upper()
    except Exception:
        return code
    return ESCALATION_CATEGORY_LABELS_AR.get(key, code)

# ======================

app = Flask(__name__)
app.jinja_env.globals["csrf_token"] = generate_csrf
app.jinja_env.globals["get_sla_state"] = get_sla_state
app.jinja_env.filters["esc_category_ar"] = esc_category_ar
app.jinja_env.filters["ui_label"] = ui_label
app.jinja_env.filters["ui_text"] = ui_text
app.jinja_env.filters["workflow_status_label"] = workflow_status_label
app.jinja_env.filters["local_datetime"] = format_local_datetime
app.jinja_env.globals["audit_display_actor"] = audit_display_actor
app.jinja_env.globals["audit_display_note"] = audit_display_note
app.jinja_env.globals["can_view_delegation_details"] = can_view_delegation_details


@app.context_processor
def inject_working_identity():
    """Expose the selected public/working identity to base templates.

    ``current_user`` intentionally remains the technical login account so
    audit hooks can retain it.  Templates use this value only for the visible
    working persona; private notifications and account settings keep using the
    real account.
    """
    working_user = current_user
    try:
        if getattr(current_user, "is_authenticated", False):
            working_user = get_effective_user() or current_user
    except Exception:
        pass
    return {"working_user": working_user}

# Cache func
def get_unread_count(user_id, source="workflow"):
    """Count unread notifications for a user within a given source scope.

    source: 'workflow', 'portal', or 'all'
    """
    now = datetime.utcnow()
    cache_key = (int(user_id), (source or 'workflow').lower())
    cache = UNREAD_CACHE.get(cache_key)

    if cache and (now - cache['ts']).seconds < UNREAD_TTL:
        return cache['value']

    src = (source or 'workflow').lower()
    if src == 'portal':
        src_filter = (Notification.source == 'portal')
    elif src in {'all', 'unified'}:
        src_filter = None
    else:
        # Treat NULL as legacy workflow. System-update broadcasts originate
        # from the portal but open the shared internal inbox, so their badge
        # must also be visible in the main Masar shell.
        src_filter = or_(
            Notification.source.is_(None),
            Notification.source == 'workflow',
            and_(
                Notification.source == 'portal',
                Notification.target_type.in_(ADMIN_BROADCAST_NOTIFICATION_TARGET_TYPES),
            ),
        )

    query = db.session.query(func.count(Notification.id)).filter(
        Notification.user_id == user_id,
        Notification.is_mirror.is_(False),
        Notification.is_read.is_(False),
        Notification.is_visible.is_(True),
    )
    if src_filter is not None:
        query = query.filter(src_filter)
    count = query.scalar()

    UNREAD_CACHE[cache_key] = {'value': int(count or 0), 'ts': now}
    return int(count or 0)

app.jinja_env.globals["get_unread_count"] = get_unread_count


def get_unread_messages_count(user_id):
    """Count unread correspondence messages for the current user."""
    try:
        return (
            db.session.query(func.count(MessageRecipient.id))
            .join(Message, Message.id == MessageRecipient.message_id)
            .filter(
                MessageRecipient.recipient_user_id == user_id,
                MessageRecipient.is_deleted.is_(False),
                MessageRecipient.is_read.is_(False),
                Message.is_system_generated.is_(False),
            )
            .scalar()
        )
    except Exception:
        return 0


app.jinja_env.globals["get_unread_messages_count"] = get_unread_messages_count


def get_unread_chats_count(user_id):
    """Count unread chat conversations with one grouped query.

    This value is rendered in the global shell.  The former implementation
    issued one query per conversation on every page render, which grew with a
    user's chat history and made unrelated screens slower.
    """
    try:
        from models import ChatMessage, ChatParticipant
        normalized_user_id = int(user_id)
        total = (
            db.session.query(func.count(func.distinct(ChatMessage.conversation_id)))
            .join(
                ChatParticipant,
                and_(
                    ChatParticipant.conversation_id == ChatMessage.conversation_id,
                    ChatParticipant.user_id == normalized_user_id,
                ),
            )
            .filter(
                ChatMessage.sender_id != normalized_user_id,
                ChatMessage.is_deleted.is_(False),
                or_(
                    ChatParticipant.last_read_at.is_(None),
                    ChatMessage.created_at > ChatParticipant.last_read_at,
                ),
            )
            .scalar()
        )
        return int(total or 0)
    except Exception:
        return 0


app.jinja_env.globals["get_unread_chats_count"] = get_unread_chats_count


# تأكيد وجود instance
os.makedirs(app.instance_path, exist_ok=True)

# المسار المطلق لقاعدة البيانات
db_path = os.path.join(app.instance_path, "workflow.db")

app.config["SECRET_KEY"] = "super-secret-key"
app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# تحسين الأداء وتقليل البطء المتقطع مع SQLite (وخاصة مع SSE)
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "pool_size": 10,
    "max_overflow": 20,
    "pool_timeout": 30,
    "connect_args": {
        "timeout": 30,
        "check_same_thread": False,
    },
}


@event.listens_for(Engine, "connect")
def _set_sqlite_pragmas(dbapi_connection, connection_record):
    """Improve SQLite concurrency/perf to reduce intermittent slowness."""
    try:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA temp_store=MEMORY;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.close()
    except Exception:
        pass

_app_environment = os.getenv("APP_ENV", "production").strip().lower()
_config_class = "config.DevConfig" if _app_environment == "development" else "config.ProdConfig"
app.config.from_object(_config_class)




# ======================
# Extensions Init
# ======================
db.init_app(app)


def _ensure_runtime_schema():
    """Best-effort runtime schema sync for SQLite.

    - Creates new tables (e.g., Section) via create_all.
    - Adds new columns that are required for new features without forcing the user to reset the DB.

    Safe to run on every startup.
    """
    try:
        with app.app_context():
            # create new tables if missing
            try:
                db.create_all()
            except Exception:
                pass

            # Only handle ALTER TABLE for SQLite
            try:
                if getattr(db.engine.dialect, "name", "") != "sqlite":
                    return
            except Exception:
                return

            def _col_exists(table: str, col: str) -> bool:
                try:
                    rows = db.session.execute(text(f"PRAGMA table_info({table})")).all()
                    return any(r[1] == col for r in rows)
                except Exception:
                    return False

            def _add_column_retry(table: str, col: str, ctype: str, retries: int = 5) -> bool:
                """Best-effort ALTER TABLE ADD COLUMN with simple retry for Windows/SQLite locks."""
                for i in range(retries):
                    try:
                        db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ctype}"))
                        db.session.commit()
                        return True
                    except Exception as e:
                        try:
                            db.session.rollback()
                        except Exception:
                            pass

                        msg = str(e).lower()
                        if "locked" in msg or "busy" in msg:
                            time.sleep(0.15 * (i + 1))
                            continue
                        return False
                return False

            # The Workflow inbox reads correspondence competence targets too.
            # Keep older SQLite databases in sync at startup so that route
            # does not depend on visiting a correspondence page first.
            for _corr_table in ("corr_inbound", "corr_outbound"):
                for _corr_col, _corr_type in (
                    ("competence_kind", "VARCHAR(30)"),
                    ("competence_id", "INTEGER"),
                    ("competence_label", "VARCHAR(255)"),
                    ("competence_targets_json", "TEXT"),
                ):
                    if not _col_exists(_corr_table, _corr_col):
                        _add_column_retry(_corr_table, _corr_col, _corr_type)

            # Workflow request pages query attendance-delay cases whenever a
            # request is opened. Keep new nullable columns in sync on older
            # SQLite databases so a missing Alembic upgrade cannot break all
            # workflow detail pages.
            for _delay_col, _delay_type in (
                ("rejection_year_count", "INTEGER"),
                ("disciplinary_recommendation", "VARCHAR(30)"),
            ):
                if not _col_exists("hr_attendance_delay_request", _delay_col):
                    _add_column_retry(
                        "hr_attendance_delay_request",
                        _delay_col,
                        _delay_type,
                    )

            if not _col_exists("hr_disciplinary_case", "attendance_delay_case_id"):
                _add_column_retry(
                    "hr_disciplinary_case",
                    "attendance_delay_case_id",
                    "INTEGER",
                )

            # Employee attachment classifications are introduced as an
            # independent nullable column so existing SQLite installations
            # can start safely before the Alembic migration is run.
            if not _col_exists("employee_attachment", "attachment_classification_lookup_id"):
                _add_column_retry(
                    "employee_attachment",
                    "attachment_classification_lookup_id",
                    "INTEGER",
                )

            # Attachment types can carry their default classification.  This
            # is a nullable self-reference because HRLookupItem is also used
            # by all other employee-file lookup categories.
            if not _col_exists("hr_lookup_item", "attachment_classification_lookup_id"):
                _add_column_retry(
                    "hr_lookup_item",
                    "attachment_classification_lookup_id",
                    "INTEGER",
                )
            try:
                if _col_exists("hr_lookup_item", "attachment_classification_lookup_id"):
                    db.session.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS "
                            "ix_hr_lookup_item_attachment_classification_lookup_id "
                            "ON hr_lookup_item (attachment_classification_lookup_id)"
                        )
                    )
                    db.session.commit()
            except Exception:
                db.session.rollback()

            if _col_exists("hr_lookup_item", "category"):
                try:
                    _now = datetime.utcnow()
                    for _code, _name_ar, _name_en, _sort_order in (
                        ("PERSONAL_DATA", "بيانات شخصية", "Personal Data", 10),
                        ("WORK_DATA", "بيانات العمل", "Work Data", 20),
                    ):
                        _exists = db.session.execute(
                            text(
                                "SELECT 1 FROM hr_lookup_item "
                                "WHERE category = :category AND code = :code LIMIT 1"
                            ),
                            {"category": "ATTACH_CLASSIFICATION", "code": _code},
                        ).first()
                        if not _exists:
                            db.session.execute(
                                text(
                                    "INSERT INTO hr_lookup_item "
                                    "(category, code, name_ar, name_en, sort_order, is_active, created_at, updated_at) "
                                    "VALUES (:category, :code, :name_ar, :name_en, :sort_order, :is_active, :created_at, :updated_at)"
                                ),
                                {
                                    "category": "ATTACH_CLASSIFICATION",
                                    "code": _code,
                                    "name_ar": _name_ar,
                                    "name_en": _name_en,
                                    "sort_order": _sort_order,
                                    "is_active": True,
                                    "created_at": _now,
                                    "updated_at": _now,
                                },
                            )

                    # Keep the two employee-card slots and the work-decision
                    # type available on legacy installations as well as on
                    # fresh databases.  The Alembic migration carries the
                    # same seed for normal upgrades; this idempotent fallback
                    # is needed because older deployments bootstrap SQLite
                    # schema changes during application startup.
                    _personal_classification = db.session.execute(
                        text(
                            "SELECT id FROM hr_lookup_item "
                            "WHERE category = 'ATTACH_CLASSIFICATION' "
                            "AND code = 'PERSONAL_DATA' LIMIT 1"
                        )
                    ).scalar()
                    _work_classification = db.session.execute(
                        text(
                            "SELECT id FROM hr_lookup_item "
                            "WHERE category = 'ATTACH_CLASSIFICATION' "
                            "AND code = 'WORK_DATA' LIMIT 1"
                        )
                    ).scalar()
                    _seed_attachment_types = (
                        (
                            "EMPLOYEE_CARD_FRONT",
                            "بطاقة الموظف - الوجه الأمامي",
                            "Employee Card - Front",
                            5,
                            _personal_classification,
                        ),
                        (
                            "EMPLOYEE_CARD_BACK",
                            "بطاقة الموظف - الوجه الخلفي",
                            "Employee Card - Back",
                            6,
                            _personal_classification,
                        ),
                        (
                            "ASSIGNMENT",
                            "قرار/تكليف عمل",
                            "Work Decision/Assignment",
                            45,
                            _work_classification,
                        ),
                    )
                    for (
                        _type_code,
                        _type_name_ar,
                        _type_name_en,
                        _type_sort_order,
                        _type_classification_id,
                    ) in _seed_attachment_types:
                        _type_row = db.session.execute(
                            text(
                                "SELECT id, attachment_classification_lookup_id "
                                "FROM hr_lookup_item "
                                "WHERE category = 'ATTACH_TYPE' AND code = :code LIMIT 1"
                            ),
                            {"code": _type_code},
                        ).first()
                        if _type_row is None:
                            db.session.execute(
                                text(
                                    "INSERT INTO hr_lookup_item "
                                    "(category, code, name_ar, name_en, sort_order, is_active, "
                                    "created_at, updated_at, attachment_classification_lookup_id) "
                                    "VALUES ('ATTACH_TYPE', :code, :name_ar, :name_en, :sort_order, 1, "
                                    ":created_at, :updated_at, :classification_id)"
                                ),
                                {
                                    "code": _type_code,
                                    "name_ar": _type_name_ar,
                                    "name_en": _type_name_en,
                                    "sort_order": _type_sort_order,
                                    "created_at": _now,
                                    "updated_at": _now,
                                    "classification_id": _type_classification_id,
                                },
                            )
                        elif (
                            _type_row.attachment_classification_lookup_id is None
                            and _type_classification_id
                        ):
                            db.session.execute(
                                text(
                                    "UPDATE hr_lookup_item "
                                    "SET attachment_classification_lookup_id = :classification_id, "
                                    "updated_at = :updated_at WHERE id = :id"
                                ),
                                {
                                    "classification_id": _type_classification_id,
                                    "updated_at": _now,
                                    "id": _type_row.id,
                                },
                            )
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            if _col_exists("chat_participant", "is_pinned"):
                pass
            else:
                _add_column_retry("chat_participant", "is_pinned", "BOOLEAN NOT NULL DEFAULT 0")

            if not _col_exists("chat_participant", "last_delivered_at"):
                _add_column_retry("chat_participant", "last_delivered_at", "DATETIME")

            if not _col_exists("chat_conversation", "cleared_at"):
                _add_column_retry("chat_conversation", "cleared_at", "DATETIME")

            for _chat_notif_col, _chat_notif_type in (("target_type", "TEXT"), ("target_id", "INTEGER")):
                if not _col_exists("notification", _chat_notif_col):
                    _add_column_retry("notification", _chat_notif_col, _chat_notif_type)

            for _chat_message_col, _chat_message_type in (
                ("is_deleted", "BOOLEAN NOT NULL DEFAULT 0"),
                ("deleted_at", "DATETIME"),
                ("reply_to_id", "INTEGER"),
                ("forwarded_from_message_id", "INTEGER"),
                ("is_forwarded", "BOOLEAN NOT NULL DEFAULT 0"),
            ):
                if not _col_exists("chat_message", _chat_message_col):
                    _add_column_retry("chat_message", _chat_message_col, _chat_message_type)

            def _ensure_attendance_email_delivery_slots() -> bool:
                """Upgrade the legacy one-delivery-per-day table in place.

                The first attendance-email release enforced UNIQUE(run_date).
                Existing SQLite installations need a small table rebuild so
                they can safely store one idempotency row per day and send
                time.  Fresh databases are already created from the current
                model and only need the normal index checks below.
                """
                table = "hr_attendance_email_report_delivery"
                temporary_table = "hr_attendance_email_report_delivery__slot_upgrade"
                if not _col_exists(table, "id"):
                    return True

                if not _col_exists(table, "scheduled_time"):
                    if not _add_column_retry(
                        table,
                        "scheduled_time",
                        "TEXT NOT NULL DEFAULT '09:30'",
                    ):
                        return False

                try:
                    index_rows = db.session.execute(
                        text(f"PRAGMA index_list({table})")
                    ).all()
                    unique_signatures = []
                    for index_row in index_rows:
                        if not bool(index_row[2]):
                            continue
                        index_name = index_row[1]
                        index_columns = tuple(
                            row[2]
                            for row in db.session.execute(
                                text(f"PRAGMA index_info({index_name})")
                            ).all()
                        )
                        unique_signatures.append(index_columns)

                    has_slot_unique = ("run_date", "scheduled_time") in unique_signatures
                    has_legacy_unique = ("run_date",) in unique_signatures
                    if has_slot_unique and not has_legacy_unique:
                        db.session.execute(text(
                            "CREATE INDEX IF NOT EXISTS "
                            "ix_hr_attendance_email_report_delivery_scheduled_time "
                            f"ON {table} (scheduled_time)"
                        ))
                        db.session.commit()
                        return True

                    # A legacy UNIQUE(run_date) cannot be dropped from SQLite
                    # directly.  Recreate the table and preserve every row.
                    db.session.rollback()
                    connection = db.engine.raw_connection()
                    cursor = connection.cursor()
                    foreign_keys_enabled = int(
                        cursor.execute("PRAGMA foreign_keys").fetchone()[0] or 0
                    )
                    cursor.execute("PRAGMA foreign_keys=OFF")
                    cursor.execute("BEGIN IMMEDIATE")
                    cursor.execute(f"DROP TABLE IF EXISTS {temporary_table}")
                    cursor.execute(f"""
                        CREATE TABLE {temporary_table} (
                            id INTEGER NOT NULL PRIMARY KEY,
                            run_date VARCHAR(10) NOT NULL,
                            scheduled_time VARCHAR(5) NOT NULL DEFAULT '09:30',
                            report_day VARCHAR(10) NOT NULL,
                            status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
                            attempt_count INTEGER NOT NULL DEFAULT 0,
                            recipient_count INTEGER NOT NULL DEFAULT 0,
                            sent_at DATETIME,
                            last_error TEXT,
                            created_at DATETIME NOT NULL,
                            updated_at DATETIME NOT NULL,
                            CONSTRAINT uq_hr_attendance_email_report_delivery_run_slot
                                UNIQUE (run_date, scheduled_time)
                        )
                    """)
                    cursor.execute(f"""
                        INSERT INTO {temporary_table}
                            (id, run_date, scheduled_time, report_day, status,
                             attempt_count, recipient_count, sent_at, last_error,
                             created_at, updated_at)
                        SELECT id,
                               run_date,
                               COALESCE(NULLIF(TRIM(scheduled_time), ''), '09:30'),
                               report_day,
                               status,
                               COALESCE(attempt_count, 0),
                               COALESCE(recipient_count, 0),
                               sent_at,
                               last_error,
                               created_at,
                               updated_at
                          FROM {table}
                    """)
                    cursor.execute(f"DROP TABLE {table}")
                    cursor.execute(f"ALTER TABLE {temporary_table} RENAME TO {table}")
                    for index_sql in (
                        "CREATE INDEX IF NOT EXISTS ix_hr_attendance_email_report_delivery_run_date "
                        f"ON {table} (run_date)",
                        "CREATE INDEX IF NOT EXISTS ix_hr_attendance_email_report_delivery_scheduled_time "
                        f"ON {table} (scheduled_time)",
                        "CREATE INDEX IF NOT EXISTS ix_hr_attendance_email_report_delivery_report_day "
                        f"ON {table} (report_day)",
                        "CREATE INDEX IF NOT EXISTS ix_hr_attendance_email_report_delivery_status "
                        f"ON {table} (status)",
                        "CREATE INDEX IF NOT EXISTS ix_hr_attendance_email_delivery_status_date "
                        f"ON {table} (status, run_date, scheduled_time)",
                        "CREATE INDEX IF NOT EXISTS ix_hr_attendance_email_report_delivery_created_at "
                        f"ON {table} (created_at)",
                    ):
                        cursor.execute(index_sql)
                    connection.commit()
                    if foreign_keys_enabled:
                        cursor.execute("PRAGMA foreign_keys=ON")
                    return True
                except Exception:
                    try:
                        if "connection" in locals():
                            connection.rollback()
                    except Exception:
                        pass
                    app.logger.exception(
                        "Unable to upgrade attendance email delivery slots"
                    )
                    return False
                finally:
                    try:
                        if "cursor" in locals() and cursor is not None:
                            cursor.close()
                    except Exception:
                        pass
                    try:
                        if "connection" in locals() and connection is not None:
                            connection.close()
                    except Exception:
                        pass
                    try:
                        db.session.remove()
                    except Exception:
                        pass

            _ensure_attendance_email_delivery_slots()

            def _ensure_workflow_quick_endorsement_audiences() -> bool:
                """Split the legacy shared endorsement table without losing rows.

                Older SQLite databases have an anonymous ``UNIQUE(text)``
                constraint.  Adding an audience column alone would still
                prevent the same wording from being used independently by
                employees and the Secretary General, so this one-time rebuild
                replaces it with ``UNIQUE(audience, text)``.  All legacy rows
                deliberately remain in the Secretary-General list.
                """
                table = "workflow_quick_endorsements"
                temporary_table = "workflow_quick_endorsements__audience_upgrade"
                connection = None
                cursor = None
                try:
                    table_columns = db.session.execute(
                        text(f"PRAGMA table_info({table})")
                    ).all()
                    column_names = {row[1] for row in table_columns}
                    if "id" not in column_names:
                        return True

                    index_rows = db.session.execute(
                        text(f"PRAGMA index_list({table})")
                    ).all()
                    has_scoped_unique = False
                    has_legacy_text_unique = False
                    for index_row in index_rows:
                        index_name = index_row[1]
                        is_unique = bool(index_row[2])
                        if not is_unique:
                            continue
                        index_columns = tuple(
                            row[2]
                            for row in db.session.execute(
                                text(f"PRAGMA index_info({index_name})")
                            ).all()
                        )
                        if index_columns == ("audience", "text"):
                            has_scoped_unique = True
                        elif index_columns == ("text",):
                            has_legacy_text_unique = True

                    needs_rebuild = (
                        "audience" not in column_names
                        or not has_scoped_unique
                        or has_legacy_text_unique
                    )
                    if not needs_rebuild:
                        db.session.execute(text(
                            f"UPDATE {table} SET audience = 'SECRETARY' "
                            "WHERE audience IS NULL OR TRIM(audience) = ''"
                        ))
                        db.session.execute(text(
                            "CREATE INDEX IF NOT EXISTS "
                            "ix_workflow_quick_endorsements_audience_active_order "
                            f"ON {table} (audience, is_active, sort_order)"
                        ))
                        db.session.commit()
                        return True

                    # Use one raw SQLite transaction for the table swap.  No
                    # other table references this lookup table by FK, and the
                    # fixed temporary name makes retries safe after a failed
                    # prior startup attempt.
                    db.session.rollback()
                    connection = db.engine.raw_connection()
                    cursor = connection.cursor()
                    foreign_keys_enabled = int(
                        cursor.execute("PRAGMA foreign_keys").fetchone()[0] or 0
                    )
                    cursor.execute("PRAGMA foreign_keys=OFF")
                    cursor.execute("BEGIN IMMEDIATE")
                    cursor.execute(f"DROP TABLE IF EXISTS {temporary_table}")
                    cursor.execute(f"""
                        CREATE TABLE {temporary_table} (
                            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                            audience VARCHAR(20) NOT NULL DEFAULT 'SECRETARY',
                            text VARCHAR(160) NOT NULL,
                            sort_order INTEGER NOT NULL DEFAULT 0,
                            is_active BOOLEAN NOT NULL DEFAULT 1,
                            created_by_id INTEGER,
                            created_at DATETIME NOT NULL,
                            CONSTRAINT uq_workflow_quick_endorsements_audience_text
                                UNIQUE (audience, text),
                            FOREIGN KEY(created_by_id) REFERENCES users (id)
                        )
                    """)
                    audience_value = (
                        "COALESCE(NULLIF(TRIM(audience), ''), 'SECRETARY')"
                        if "audience" in column_names
                        else "'SECRETARY'"
                    )
                    cursor.execute(f"""
                        INSERT INTO {temporary_table}
                            (id, audience, text, sort_order, is_active, created_by_id, created_at)
                        SELECT id,
                               {audience_value},
                               text,
                               COALESCE(sort_order, 0),
                               COALESCE(is_active, 1),
                               created_by_id,
                               COALESCE(created_at, CURRENT_TIMESTAMP)
                          FROM {table}
                    """)
                    cursor.execute(f"DROP TABLE {table}")
                    cursor.execute(f"ALTER TABLE {temporary_table} RENAME TO {table}")
                    cursor.execute(
                        "CREATE INDEX IF NOT EXISTS "
                        "ix_workflow_quick_endorsements_is_active "
                        f"ON {table} (is_active)"
                    )
                    cursor.execute(
                        "CREATE INDEX IF NOT EXISTS "
                        "ix_workflow_quick_endorsements_audience_active_order "
                        f"ON {table} (audience, is_active, sort_order)"
                    )
                    connection.commit()
                    if foreign_keys_enabled:
                        cursor.execute("PRAGMA foreign_keys=ON")
                    return True
                except Exception:
                    try:
                        if connection is not None:
                            connection.rollback()
                    except Exception:
                        pass
                    app.logger.exception("Unable to split workflow quick endorsements by audience")
                    return False
                finally:
                    try:
                        if cursor is not None:
                            cursor.close()
                    except Exception:
                        pass
                    try:
                        if connection is not None:
                            connection.close()
                    except Exception:
                        pass
                    try:
                        db.session.remove()
                    except Exception:
                        pass

            _ensure_workflow_quick_endorsement_audiences()

            # Acting permissions/formal delegations and canonical execution
            # metadata.  ``create_all`` above creates the two new tables for
            # fresh databases; these guarded additions upgrade existing local
            # SQLite installations without requiring a destructive reset.
            if _col_exists("acting_permissions", "id") and not _col_exists("acting_permissions", "can_reopen"):
                _add_column_retry("acting_permissions", "can_reopen", "BOOLEAN NOT NULL DEFAULT 0")
            for _table, _col, _ctype in [
                ("audit_log", "actual_user_id", "INTEGER"),
                ("audit_log", "acting_for_user_id", "INTEGER"),
                ("audit_log", "acting_permission_id", "INTEGER"),
                ("audit_log", "formal_delegation_id", "INTEGER"),
                ("audit_log", "execution_context", "TEXT DEFAULT 'SELF'"),
                ("audit_log", "action_type", "TEXT"),
                ("audit_log", "module_name", "TEXT"),
                ("audit_log", "object_type", "TEXT"),
                ("audit_log", "object_id", "INTEGER"),
                ("audit_log", "ip_address", "TEXT"),
                ("audit_log", "user_agent", "TEXT"),
            ]:
                if not _col_exists(_table, _col):
                    _add_column_retry(_table, _col, _ctype)

            # Backfill the canonical identity for historical rows.  This is
            # intentionally idempotent and keeps ``user_id`` as the legacy
            # source of truth when it is available.
            try:
                if _col_exists("audit_log", "actual_user_id"):
                    db.session.execute(text(
                        "UPDATE audit_log SET actual_user_id = user_id "
                        "WHERE actual_user_id IS NULL AND user_id IS NOT NULL"
                    ))
                if _col_exists("audit_log", "action_type"):
                    db.session.execute(text(
                        "UPDATE audit_log SET action_type = action "
                        "WHERE action_type IS NULL AND action IS NOT NULL"
                    ))
                if _col_exists("audit_log", "acting_for_user_id") and _col_exists("audit_log", "on_behalf_of_id"):
                    db.session.execute(text(
                        "UPDATE audit_log SET acting_for_user_id = on_behalf_of_id "
                        "WHERE acting_for_user_id IS NULL AND on_behalf_of_id IS NOT NULL"
                    ))
                if _col_exists("audit_log", "execution_context"):
                    db.session.execute(text(
                        "UPDATE audit_log SET execution_context = "
                        "CASE WHEN on_behalf_of_id IS NOT NULL THEN 'ACTING' ELSE 'SELF' END "
                        "WHERE execution_context IS NULL OR TRIM(execution_context) = ''"
                    ))
                db.session.commit()
            except Exception:
                db.session.rollback()

            for _index_sql in [
                "CREATE INDEX IF NOT EXISTS ix_audit_actual_user_created ON audit_log (actual_user_id, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_audit_acting_for_created ON audit_log (acting_for_user_id, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_audit_execution_context_created ON audit_log (execution_context, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_audit_formal_delegation ON audit_log (formal_delegation_id, created_at)",
            ]:
                try:
                    db.session.execute(text(_index_sql))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            # Leave-type policy controls.  Keep existing SQLite deployments in
            # sync even when database migrations are not run manually.
            _new_leave_policy_columns = set()
            for _col, _ctype in [
                ("deduct_from_balance", "BOOLEAN NOT NULL DEFAULT 1"),
                ("day_count_basis", "TEXT NOT NULL DEFAULT 'WORKING_DAYS'"),
                ("exclude_official_holidays", "BOOLEAN NOT NULL DEFAULT 0"),
                ("balance_renewal_policy", "TEXT NOT NULL DEFAULT 'YEARLY'"),
            ]:
                if not _col_exists("hr_leave_type", _col):
                    if _add_column_retry("hr_leave_type", _col, _ctype):
                        _new_leave_policy_columns.add(_col)

            # Apply sensible values only when upgrading old databases that did
            # not have these controls.  Later administrator choices are never
            # overwritten at startup.
            if _new_leave_policy_columns:
                try:
                    if "day_count_basis" in _new_leave_policy_columns:
                        db.session.execute(text(
                            "UPDATE hr_leave_type SET day_count_basis = 'CALENDAR_DAYS' "
                            "WHERE UPPER(code) IN ('M', 'MATERNITY')"
                        ))
                    if "balance_renewal_policy" in _new_leave_policy_columns:
                        # The renewed-balance rule applies to the leave types
                        # named by the administrative policy.  This one-time
                        # upgrade does not overwrite later HR decisions.
                        db.session.execute(text(
                            "UPDATE hr_leave_type "
                            "SET balance_renewal_policy = 'YEARLY', deduct_from_balance = 1 "
                            "WHERE UPPER(code) IN ("
                            "'S', 'SICK', 'SICK_LEAVE', 'MEDICAL', "
                            "'M', 'MATERNITY', "
                            "'P', 'Y', 'PATERNITY', 'PATERNITY_LEAVE'"
                            ")"
                        ))
                        db.session.execute(text(
                            "UPDATE hr_leave_type SET balance_renewal_policy = 'MANUAL' "
                            "WHERE UPPER(code) IN ('COMPENSATORY', 'COMPENSATION')"
                        ))
                        db.session.execute(text(
                            "UPDATE hr_leave_type SET balance_renewal_policy = 'ONCE' "
                            "WHERE UPPER(code) IN ('H', 'HAJJ', 'HAJJ_LEAVE')"
                        ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            # ``create_all`` creates the rollover-decision table when it is
            # absent, but it cannot add fields to a table created by an
            # earlier application version.  Keep the runtime SQLite upgrade
            # path aligned with the extension migration so a normal restart
            # cannot leave the leave-balance screen querying a missing field.
            if (
                _col_exists("hr_leave_rollover_decision", "id")
                and not _col_exists("hr_leave_rollover_decision", "extension_days")
            ):
                _add_column_retry(
                    "hr_leave_rollover_decision",
                    "extension_days",
                    "INTEGER NOT NULL DEFAULT 0",
                )

            def _ensure_team_section_optional() -> bool:
                """Rebuild the SQLite teams table once so section_id may be NULL."""
                connection = None
                try:
                    rows = db.session.execute(text("PRAGMA table_info(teams)")).all()
                    section_column = next((row for row in rows if row[1] == "section_id"), None)
                    if not section_column or int(section_column[3] or 0) == 0:
                        return True
                    db.session.remove()
                    connection = db.engine.raw_connection()
                    cursor = connection.cursor()
                    foreign_keys_enabled = int(cursor.execute("PRAGMA foreign_keys").fetchone()[0] or 0)
                    cursor.execute("PRAGMA foreign_keys=OFF")
                    cursor.execute("BEGIN IMMEDIATE")
                    cursor.execute("DROP TABLE IF EXISTS teams__section_optional")
                    cursor.execute(
                        "CREATE TABLE teams__section_optional ("
                        "id INTEGER NOT NULL PRIMARY KEY, "
                        "section_id INTEGER, "
                        "division_id INTEGER, "
                        "name_ar VARCHAR(200) NOT NULL, "
                        "name_en VARCHAR(200), "
                        "code VARCHAR(50), "
                        "is_active BOOLEAN NOT NULL, "
                        "created_at DATETIME NOT NULL, "
                        "FOREIGN KEY(section_id) REFERENCES sections (id), "
                        "FOREIGN KEY(division_id) REFERENCES divisions (id)"
                        ")"
                    )
                    cursor.execute(
                        "INSERT INTO teams__section_optional "
                        "(id, section_id, division_id, name_ar, name_en, code, is_active, created_at) "
                        "SELECT id, section_id, division_id, name_ar, name_en, code, is_active, created_at FROM teams"
                    )
                    cursor.execute("DROP TABLE teams")
                    cursor.execute("ALTER TABLE teams__section_optional RENAME TO teams")
                    cursor.execute("CREATE INDEX IF NOT EXISTS ix_teams_section_id ON teams (section_id)")
                    cursor.execute("CREATE INDEX IF NOT EXISTS ix_teams_division_id ON teams (division_id)")
                    connection.commit()
                    if foreign_keys_enabled:
                        cursor.execute("PRAGMA foreign_keys=ON")
                    cursor.close()
                    connection.close()
                    return True
                except Exception:
                    try:
                        if connection is not None:
                            connection.rollback()
                            connection.close()
                    except Exception:
                        pass
                    app.logger.exception("Unable to make teams.section_id optional")
                    return False

            # users.directorate_id
            if not _col_exists("users", "directorate_id"):
                try:
                    db.session.execute(text("ALTER TABLE users ADD COLUMN directorate_id INTEGER"))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            # The correspondence inbox must not be shared with automatic
            # workflow, meeting, circular, and HR alert messages.  Keep the
            # lightweight SQLite deployment path in sync when Alembic is not
            # run manually on the server.
            if not _col_exists("messages", "is_system_generated"):
                _add_column_retry(
                    "messages",
                    "is_system_generated",
                    "BOOLEAN NOT NULL DEFAULT 0",
                )
            if _col_exists("messages", "is_system_generated"):
                try:
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_messages_is_system_generated "
                        "ON messages (is_system_generated)"
                    ))
                    db.session.execute(text("""
                        UPDATE messages
                           SET is_system_generated = 1
                         WHERE subject LIKE 'تعميم إداري:%'
                            OR subject LIKE 'تعميم إداري مستعجل:%'
                            OR subject LIKE 'دعوة اجتماع:%'
                            OR subject LIKE 'تذكير اجتماع:%'
                            OR subject LIKE 'رد على دعوة اجتماع:%'
                            OR subject LIKE 'إلغاء اجتماع:%'
                            OR subject LIKE 'محضر اجتماع:%'
                            OR subject LIKE 'قسيمة راتب %'
                            OR subject LIKE 'تمت إضافتك إلى مسار الطلب #%'
                            OR subject LIKE 'تنبيه تصعيد:%'
                            OR subject LIKE 'طلب حركة #% بانتظار الإجراء'
                            OR subject LIKE 'طلب مواد #%'
                    """))
                    db.session.commit()
                except Exception:
                    db.session.rollback()



            # users.unit_id / users.section_id / users.division_id (org structure)
            for _col in ("unit_id", "section_id", "division_id", "org_node_id"):
                if not _col_exists("users", _col):
                    try:
                        _add_column_retry("users", _col, "INTEGER")
                    except Exception:
                        try:
                            db.session.rollback()
                        except Exception:
                            pass

            # A username is the primary login identifier.  Existing accounts
            # keep their current login value by receiving their email as the
            # initial username.  Accounts without email get a stable local
            # identifier, so email can remain entirely optional.
            if not _col_exists("users", "username"):
                _add_column_retry("users", "username", "TEXT")
            if _col_exists("users", "username"):
                try:
                    rows = db.session.execute(
                        text("SELECT id, username, email FROM users ORDER BY id ASC")
                    ).all()
                    used_usernames: set[str] = set()
                    updates: list[dict[str, object]] = []
                    for user_id, username, email in rows:
                        current = str(username or "").strip()
                        key = current.casefold()
                        if not current or key in used_usernames:
                            candidate = str(email or "").strip() or f"user-{int(user_id)}"
                            suffix = 1
                            base = candidate
                            while candidate.casefold() in used_usernames:
                                suffix += 1
                                candidate = f"{base}-{suffix}"
                            current = candidate
                            updates.append({"id": int(user_id), "username": current})
                            key = current.casefold()
                        used_usernames.add(key)
                    for update in updates:
                        db.session.execute(
                            text("UPDATE users SET username = :username WHERE id = :id"),
                            update,
                        )
                    db.session.execute(
                        text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username ON users (username)")
                    )
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    app.logger.exception("Unable to initialize users.username")

            if not _col_exists("employee_file", "section_id"):
                _add_column_retry("employee_file", "section_id", "INTEGER")
            if _col_exists("employee_file", "section_id"):
                try:
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_employee_file_section_id "
                        "ON employee_file (section_id)"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            
            # users last successful login tracking (Portal HR reports)
            for _col, _ctype in [
                ("last_login_success_at", "TEXT"),
                ("last_login_success_ip", "TEXT"),
                ("last_login_success_ua", "TEXT"),
            ]:
                if not _col_exists("users", _col):
                    _add_column_retry("users", _col, _ctype)

            # request_escalation runtime metadata
            if not _col_exists("request_escalation", "step_order"):
                try:
                    db.session.execute(text("ALTER TABLE request_escalation ADD COLUMN step_order INTEGER"))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            if not _col_exists("request_escalation", "targets"):
                try:
                    db.session.execute(text("ALTER TABLE request_escalation ADD COLUMN targets TEXT"))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            if not _col_exists("request_escalation", "alert_level"):
                _add_column_retry(
                    "request_escalation",
                    "alert_level",
                    "INTEGER NOT NULL DEFAULT 1",
                )

            # Freeze the effective SLA on each runtime step. This lets dynamic
            # routes start their countdown when a step actually becomes active.
            if not _col_exists("workflow_instance_steps", "sla_days"):
                _add_column_retry("workflow_instance_steps", "sla_days", "INTEGER")

            # Optional request priority. Blank values in the creation form are
            # stored as NORMAL so existing requests and filters stay uniform.
            if not _col_exists("workflow_request", "priority"):
                _add_column_retry(
                    "workflow_request",
                    "priority",
                    "TEXT NOT NULL DEFAULT 'NORMAL'",
                )
            if _col_exists("workflow_request", "priority"):
                try:
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_workflow_request_priority "
                        "ON workflow_request (priority)"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            # Cover the high-traffic Workflow dashboard, inbox, audit follower,
            # and notification polling access paths on existing SQLite installs.
            performance_indexes = (
                (
                    "workflow_request",
                    ("status", "id"),
                    "CREATE INDEX IF NOT EXISTS ix_workflow_request_status_id "
                    "ON workflow_request (status, id)",
                ),
                (
                    "audit_log",
                    ("request_id", "created_at"),
                    "CREATE INDEX IF NOT EXISTS ix_audit_request_created "
                    "ON audit_log (request_id, created_at)",
                ),
                (
                    "audit_log",
                    ("request_id", "action", "target_type", "target_id"),
                    "CREATE INDEX IF NOT EXISTS ix_audit_request_action_target "
                    "ON audit_log (request_id, action, target_type, target_id)",
                ),
                (
                    "workflow_instances",
                    ("is_completed", "current_step_order", "id"),
                    "CREATE INDEX IF NOT EXISTS ix_workflow_instances_open_current "
                    "ON workflow_instances (is_completed, current_step_order, id)",
                ),
                (
                    "workflow_instance_steps",
                    ("instance_id", "status", "step_order"),
                    "CREATE INDEX IF NOT EXISTS ix_workflow_instance_steps_instance_status_order "
                    "ON workflow_instance_steps (instance_id, status, step_order)",
                ),
                (
                    "workflow_step_tasks",
                    ("instance_id", "step_order", "status", "assignee_user_id"),
                    "CREATE INDEX IF NOT EXISTS ix_workflow_step_tasks_instance_step_status_user "
                    "ON workflow_step_tasks (instance_id, step_order, status, assignee_user_id)",
                ),
                (
                    "workflow_step_tasks",
                    ("request_id", "status"),
                    "CREATE INDEX IF NOT EXISTS ix_workflow_step_tasks_request_status "
                    "ON workflow_step_tasks (request_id, status)",
                ),
                (
                    "notification",
                    ("user_id", "is_mirror", "is_visible", "is_read", "source"),
                    "CREATE INDEX IF NOT EXISTS ix_notification_poll_unread "
                    "ON notification (user_id, is_mirror, is_visible, is_read, source)",
                ),
                (
                    "notification",
                    ("user_id", "is_mirror", "is_visible", "id"),
                    "CREATE INDEX IF NOT EXISTS ix_notification_poll_latest "
                    "ON notification (user_id, is_mirror, is_visible, id)",
                ),
                (
                    "notification",
                    ("user_id", "event_key", "is_mirror"),
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "uq_notification_followup_reminder_event "
                    "ON notification (user_id, event_key, is_mirror) "
                    "WHERE event_key LIKE 'followup-reminder:%'",
                ),
                (
                    "notification",
                    ("user_id", "event_key", "is_mirror"),
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "uq_notification_hr_request_event "
                    "ON notification (user_id, event_key, is_mirror) "
                    "WHERE event_key LIKE 'hr-request:%'",
                ),
                (
                    "notification",
                    ("user_id", "event_key", "is_mirror"),
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "uq_notification_hr_deduction_event "
                    "ON notification (user_id, event_key, is_mirror) "
                    "WHERE event_key LIKE 'hr-deduction:%'",
                ),
                (
                    "hr_att_deduction_run",
                    ("status", "year", "month", "id"),
                    "CREATE INDEX IF NOT EXISTS ix_hr_att_deduction_run_status_period "
                    "ON hr_att_deduction_run (status, year, month, id)",
                ),
                (
                    "hr_att_deduction_item",
                    ("user_id", "run_id"),
                    "CREATE INDEX IF NOT EXISTS ix_hr_att_deduction_item_user_run "
                    "ON hr_att_deduction_item (user_id, run_id)",
                ),
                (
                    "hr_att_deduction_run",
                    ("year", "month", "execution_mode"),
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_hr_att_deduction_auto_period "
                    "ON hr_att_deduction_run (year, month) "
                    "WHERE execution_mode = 'AUTO'",
                ),
                (
                    "employee_followup_reports",
                    ("status", "reviewed_at", "id"),
                    "CREATE INDEX IF NOT EXISTS ix_followup_status_reviewed_id "
                    "ON employee_followup_reports (status, reviewed_at, id)",
                ),
                (
                    "employee_followup_reports",
                    ("updated_at", "id"),
                    "CREATE INDEX IF NOT EXISTS ix_followup_updated_id "
                    "ON employee_followup_reports (updated_at, id)",
                ),
                (
                    "employee_followup_items",
                    ("report_id", "is_included", "status"),
                    "CREATE INDEX IF NOT EXISTS ix_followup_item_report_included_status "
                    "ON employee_followup_items (report_id, is_included, status)",
                ),
            )
            try:
                for table_name, columns, statement in performance_indexes:
                    if all(_col_exists(table_name, column) for column in columns):
                        db.session.execute(text(statement))
                db.session.commit()
            except Exception:
                db.session.rollback()
                app.logger.exception("Unable to initialize performance indexes")

            # Backfill requests created before runtime SLA durations existed.
            # Existing due dates preserve the original duration when there is
            # no template value, then waiting steps have their clocks stopped.
            try:
                setting_row = db.session.execute(text(
                    "SELECT value FROM system_setting WHERE key = 'SLA_DAYS' LIMIT 1"
                )).first()
                try:
                    runtime_default_sla = int(setting_row[0]) if setting_row else 3
                    if runtime_default_sla <= 0:
                        runtime_default_sla = 3
                except (TypeError, ValueError):
                    runtime_default_sla = 3

                sla_rows = db.session.execute(text("""
                    SELECT s.id,
                           s.due_at,
                           i.created_at AS instance_created_at,
                           ts.sla_days AS template_step_sla,
                           t.sla_days_default AS template_default_sla
                      FROM workflow_instance_steps AS s
                      JOIN workflow_instances AS i ON i.id = s.instance_id
                 LEFT JOIN workflow_template_steps AS ts
                        ON ts.template_id = i.template_id
                       AND ts.step_order = s.step_order
                 LEFT JOIN workflow_templates AS t ON t.id = i.template_id
                     WHERE s.sla_days IS NULL
                """)).mappings().all()
                for sla_row in sla_rows:
                    effective_sla = None
                    for candidate in (
                        sla_row["template_step_sla"],
                        sla_row["template_default_sla"],
                    ):
                        try:
                            candidate = int(candidate)
                        except (TypeError, ValueError):
                            continue
                        if candidate > 0:
                            effective_sla = candidate
                            break

                    if effective_sla is None:
                        try:
                            due_at = datetime.fromisoformat(str(sla_row["due_at"]))
                            created_at = datetime.fromisoformat(str(sla_row["instance_created_at"]))
                            elapsed_days = (due_at - created_at).total_seconds() / 86400.0
                            if elapsed_days > 0:
                                effective_sla = max(1, int(round(elapsed_days)))
                        except (TypeError, ValueError):
                            pass
                    effective_sla = effective_sla or runtime_default_sla
                    db.session.execute(
                        text("UPDATE workflow_instance_steps SET sla_days = :days WHERE id = :id"),
                        {"days": effective_sla, "id": sla_row["id"]},
                    )

                db.session.execute(text("""
                    UPDATE workflow_instance_steps
                       SET due_at = NULL
                     WHERE status = 'PENDING'
                       AND EXISTS (
                           SELECT 1
                             FROM workflow_instances AS i
                            WHERE i.id = workflow_instance_steps.instance_id
                              AND COALESCE(i.is_completed, 0) = 0
                              AND i.current_step_order != workflow_instance_steps.step_order
                       )
                """))
                db.session.commit()
            except Exception:
                db.session.rollback()



            # workflow steps: committee columns (best-effort for existing DBs)
            # Confidential correspondence metadata on workflow requests.  The
            # source link is required so Workflow and Archive can enforce the
            # live correspondence ACL after a route is started.
            for col, ctype in [
                ("confidentiality", "TEXT NOT NULL DEFAULT 'NORMAL'"),
                ("source_corr_kind", "TEXT"),
                ("source_corr_id", "INTEGER"),
                # A correspondence path may contain several independent
                # workflow cycles.  Keep older requests as cycle 1 and add
                # only nullable/root-safe columns to existing SQLite files.
                ("parent_request_id", "INTEGER"),
                ("cycle_number", "INTEGER NOT NULL DEFAULT 1"),
                ("cycle_color", "TEXT"),
                ("cycle_opened_at", "DATETIME"),
            ]:
                if not _col_exists("workflow_request", col):
                    _add_column_retry("workflow_request", col, ctype)
            try:
                db.session.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_workflow_request_parent_request_id "
                    "ON workflow_request (parent_request_id)"
                ))
                db.session.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_workflow_request_cycle_group "
                    "ON workflow_request (parent_request_id, cycle_number)"
                ))
                db.session.commit()
            except Exception:
                db.session.rollback()

            # Official outbound replies keep a durable link to their source
            # inbound record.  Keep the lightweight SQLite deployment path in
            # sync even when Alembic is not run manually on the server.
            if not _col_exists("corr_outbound", "source_inbound_id"):
                _add_column_retry("corr_outbound", "source_inbound_id", "INTEGER")
            if _col_exists("corr_outbound", "source_inbound_id"):
                try:
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_corr_outbound_source_inbound_id "
                        "ON corr_outbound (source_inbound_id)"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            # Circular audience targeting. Existing circulars remain visible to
            # everyone, while new rows may target a directorate or department.
            for _col, _ctype in [
                ("is_active", "BOOLEAN NOT NULL DEFAULT 1"),
                ("target_scope", "TEXT NOT NULL DEFAULT 'ALL'"),
                ("target_directorate_id", "INTEGER"),
                ("target_department_id", "INTEGER"),
            ]:
                if not _col_exists("portal_circulars", _col):
                    _add_column_retry("portal_circulars", _col, _ctype)
            if _col_exists("portal_circulars", "target_scope"):
                try:
                    db.session.execute(text(
                        "UPDATE portal_circulars SET is_active=1 "
                        "WHERE is_active IS NULL"
                    ))
                    db.session.execute(text(
                        "UPDATE portal_circulars SET target_scope='ALL' "
                        "WHERE target_scope IS NULL OR TRIM(target_scope)=''"
                    ))
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_portal_circulars_target_scope "
                        "ON portal_circulars (target_scope)"
                    ))
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_portal_circulars_target_directorate_id "
                        "ON portal_circulars (target_directorate_id)"
                    ))
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_portal_circulars_target_department_id "
                        "ON portal_circulars (target_department_id)"
                    ))
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_portal_circulars_is_active "
                        "ON portal_circulars (is_active)"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            # Protect workflows that were already linked to correspondence
            # before the metadata columns existed.
            if (
                _col_exists("workflow_request", "source_corr_id")
                and _col_exists("corr_attachment", "workflow_request_id")
            ):
                try:
                    db.session.execute(text(
                        "UPDATE workflow_request SET source_corr_kind='IN', "
                        "source_corr_id=(SELECT ca.inbound_id FROM corr_attachment ca "
                        "WHERE ca.workflow_request_id=workflow_request.id "
                        "AND ca.inbound_id IS NOT NULL LIMIT 1) "
                        "WHERE source_corr_id IS NULL AND EXISTS (SELECT 1 FROM corr_attachment ca "
                        "WHERE ca.workflow_request_id=workflow_request.id AND ca.inbound_id IS NOT NULL)"
                    ))
                    db.session.execute(text(
                        "UPDATE workflow_request SET source_corr_kind='OUT', "
                        "source_corr_id=(SELECT ca.outbound_id FROM corr_attachment ca "
                        "WHERE ca.workflow_request_id=workflow_request.id "
                        "AND ca.outbound_id IS NOT NULL LIMIT 1) "
                        "WHERE source_corr_id IS NULL AND EXISTS (SELECT 1 FROM corr_attachment ca "
                        "WHERE ca.workflow_request_id=workflow_request.id AND ca.outbound_id IS NOT NULL)"
                    ))
                    db.session.execute(text(
                        "UPDATE workflow_request SET confidentiality=COALESCE((SELECT ci.confidentiality "
                        "FROM corr_inbound ci WHERE source_corr_kind='IN' AND ci.id=source_corr_id), "
                        "confidentiality, 'NORMAL') WHERE source_corr_kind='IN'"
                    ))
                    db.session.execute(text(
                        "UPDATE workflow_request SET confidentiality=COALESCE((SELECT co.confidentiality "
                        "FROM corr_outbound co WHERE source_corr_kind='OUT' AND co.id=source_corr_id), "
                        "confidentiality, 'NORMAL') WHERE source_corr_kind='OUT'"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            for table, col, ctype in [
                # Predefined workflow template start-access policy
                ("workflow_templates", "start_access_mode", "TEXT NOT NULL DEFAULT 'NONE'"),

                # Committee columns
                ("workflow_template_steps", "approver_committee_id", "INTEGER"),
                ("workflow_template_steps", "committee_delivery_mode", "TEXT"),
                ("workflow_template_parallel_assignees", "approver_committee_id", "INTEGER"),
                ("workflow_template_parallel_assignees", "committee_delivery_mode", "TEXT"),
                ("workflow_instance_steps", "approver_committee_id", "INTEGER"),
                ("workflow_instance_steps", "committee_delivery_mode", "TEXT"),

                # Org-structure routing targets (Units / Sections / Divisions)
                ("workflow_template_steps", "approver_unit_id", "INTEGER"),
                ("workflow_template_steps", "approver_section_id", "INTEGER"),
                ("workflow_template_steps", "approver_division_id", "INTEGER"),

                ("workflow_template_parallel_assignees", "approver_unit_id", "INTEGER"),
                ("workflow_template_parallel_assignees", "approver_section_id", "INTEGER"),
                ("workflow_template_parallel_assignees", "approver_division_id", "INTEGER"),

                ("workflow_instance_steps", "approver_unit_id", "INTEGER"),
                ("workflow_instance_steps", "approver_section_id", "INTEGER"),
                ("workflow_instance_steps", "approver_division_id", "INTEGER"),

                # Dynamic OrgNode target
                ("workflow_template_steps", "approver_org_node_id", "INTEGER"),
                ("workflow_template_parallel_assignees", "approver_org_node_id", "INTEGER"),
                ("workflow_instance_steps", "approver_org_node_id", "INTEGER"),

                # Frozen dynamic-route display context
                ("workflow_instance_steps", "routing_label", "TEXT"),
                ("workflow_instance_steps", "routing_job_title", "TEXT"),
                ("workflow_instance_steps", "routing_node_label", "TEXT"),
                ("workflow_instance_steps", "routing_reason", "TEXT"),
            ]:
                if not _col_exists(table, col):
                    try:
                        db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ctype}"))
                        db.session.commit()
                    except Exception:
                        db.session.rollback()

            _ensure_team_section_optional()

            try:
                db.session.execute(text(
                    "INSERT OR IGNORE INTO team_memberships "
                    "(team_id, user_id, title, is_active, created_at, created_by_id) "
                    "SELECT unit_id, user_id, title, 1, COALESCE(created_at, CURRENT_TIMESTAMP), created_by_id "
                    "FROM org_unit_assignment WHERE UPPER(unit_type)='TEAM'"
                ))
                db.session.commit()
            except Exception:
                db.session.rollback()


            # workflow_routing_rules: dynamic OrgNode scope
            for table, col, ctype in [
                ("workflow_routing_rules", "org_node_id", "INTEGER"),
                ("workflow_routing_rules", "match_subtree", "INTEGER"),  # stored as 0/1 in SQLite
            ]:
                if not _col_exists(table, col):
                    try:
                        db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ctype}"))
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
            # employee_attachment: payslip period (month/year) and private
            # archive link used to show employee-file attachments in Archive.
            for col, ctype in [
                ("payslip_year", "INTEGER"),
                ("payslip_month", "INTEGER"),
                ("archived_file_id", "INTEGER"),
            ]:
                if not _col_exists("employee_attachment", col):
                    _add_column_retry("employee_attachment", col, ctype)

            # archived_file: final deletion columns (Super Trash)
            for col, ctype in [
                ("is_final_deleted", "INTEGER DEFAULT 0"),
                ("final_deleted_at", "TEXT"),
                ("final_deleted_by", "INTEGER"),
            ]:
                if not _col_exists("archived_file", col):
                    _add_column_retry("archived_file", col, ctype)


            # portal_access_request: assignment/routing columns
            for col, ctype in [
                ("assigned_to_user_id", "INTEGER"),
                ("assigned_role", "TEXT"),
            ]:
                if not _col_exists("portal_access_request", col):
                    _add_column_retry("portal_access_request", col, ctype)

            # notification.source (separate Portal vs Workflow notifications)
            if not _col_exists("notification", "source"):
                _add_column_retry("notification", "source", "TEXT")

            # Backfill notification.source for existing rows (best-effort)
            if _col_exists("notification", "source"):
                try:
                    db.session.execute(text(
                        "UPDATE notification SET source='portal' "
                        "WHERE source IS NULL AND ("
                        "type='PORTAL' OR type LIKE 'HR_%' OR type LIKE 'CORR_%' OR "
                        "type LIKE 'STORE_%' OR type LIKE 'TRANSPORT_%' OR type LIKE 'TROUBLE_%' OR "
                        "message LIKE '%بوابة%' OR message LIKE '%HR Self-Service%' OR "
                        "message LIKE '%Self-Service%' OR message LIKE '%الطلبات الداخلية%' OR "
                        "message LIKE '%طلب حركة%' OR message LIKE '%المستودع%' OR "
                        "message LIKE '%المخزون%' OR message LIKE '%إجاز%' OR message LIKE '%دوام%' OR "
                        "message LIKE '%مراسلة%' OR message LIKE '%وارد%' OR message LIKE '%صادر%' OR "
                        "message LIKE '%اجتماع%' OR message LIKE '%تذكرة%' OR message LIKE '%صلاحية%' OR "
                        "message LIKE '%راتب%' OR message LIKE '%تدريب%' OR message LIKE '%عهدة%' OR "
                        "message LIKE '%الشؤون الإدارية%'"
                        ")"
                    ))
                    db.session.execute(text("UPDATE notification SET source='workflow' WHERE source IS NULL"))
                    db.session.commit()
                except Exception:
                    try:
                        db.session.rollback()
                    except Exception:
                        pass

            
            # HR leave types: mark external leave types
            if not _col_exists("hr_leave_type", "is_external"):
                _add_column_retry("hr_leave_type", "is_external", "INTEGER DEFAULT 0")
                try:
                    db.session.execute(text("UPDATE hr_leave_type SET is_external=0 WHERE is_external IS NULL"))
                    db.session.commit()
                except Exception:
                    try:
                        db.session.rollback()
                    except Exception:
                        pass

            # HR leave types: default annual balance
            if not _col_exists("hr_leave_type", "default_balance_days"):
                _add_column_retry("hr_leave_type", "default_balance_days", "INTEGER")

            if not _col_exists("hr_leave_type", "balance_source_leave_type_id"):
                _add_column_retry(
                    "hr_leave_type",
                    "balance_source_leave_type_id",
                    "INTEGER",
                )
            if _col_exists("hr_leave_type", "balance_source_leave_type_id"):
                try:
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_hr_leave_type_balance_source_leave_type_id "
                        "ON hr_leave_type (balance_source_leave_type_id)"
                    ))
                    db.session.execute(text(
                        "UPDATE hr_leave_type "
                        "SET balance_source_leave_type_id = ("
                        "SELECT annual.id FROM hr_leave_type AS annual "
                        "WHERE UPPER(annual.code) IN ('A', 'ANNUAL', 'ANNUAL_LEAVE', 'PERSONAL') "
                        "ORDER BY CASE UPPER(annual.code) "
                        "WHEN 'A' THEN 1 WHEN 'ANNUAL' THEN 2 WHEN 'ANNUAL_LEAVE' THEN 3 ELSE 4 END "
                        "LIMIT 1"
                        "), deduct_from_balance = 1 "
                        "WHERE balance_source_leave_type_id IS NULL "
                        "AND UPPER(code) IN ('O', 'EXTERNAL', 'EXTERNAL_LEAVE', 'OUTSIDE') "
                        "AND EXISTS ("
                        "SELECT 1 FROM hr_leave_type AS annual "
                        "WHERE UPPER(annual.code) IN ('A', 'ANNUAL', 'ANNUAL_LEAVE', 'PERSONAL')"
                        ")"
                    ))
                    db.session.commit()
                except Exception:
                    try:
                        db.session.rollback()
                    except Exception:
                        pass

            # HR leave types: exceptional max days (e.g., sick leave extension)
            if not _col_exists("hr_leave_type", "exception_max_days"):
                _add_column_retry("hr_leave_type", "exception_max_days", "INTEGER")
            if not _col_exists("hr_leave_type", "exception_requires_hr"):
                _add_column_retry("hr_leave_type", "exception_requires_hr", "INTEGER DEFAULT 1")
            if not _col_exists("hr_leave_type", "exception_requires_note"):
                _add_column_retry("hr_leave_type", "exception_requires_note", "INTEGER DEFAULT 0")

            # HR leave requests: optional external leave fields
            for col, ctype in [
                ("covering_employee_name", "VARCHAR(200)"),
                ("travel_country", "TEXT"),
                ("travel_city", "TEXT"),
                ("travel_address", "TEXT"),
                ("travel_contact_phone", "TEXT"),
                ("travel_purpose", "TEXT"),
                ("border_crossing", "TEXT"),
            ]:
                if not _col_exists("hr_leave_request", col):
                    _add_column_retry("hr_leave_request", col, ctype)

            # HR leave requests: reminders for pending approvals
            if not _col_exists("hr_leave_request", "reminder_sent_at"):
                _add_column_retry("hr_leave_request", "reminder_sent_at", "TEXT")
            if not _col_exists("hr_leave_request", "reminder_count"):
                _add_column_retry("hr_leave_request", "reminder_count", "INTEGER DEFAULT 0")

            # HR leave requests: cancellation tracking
            for col, ctype in [
                ("cancelled_at", "TEXT"),
                ("cancelled_by_id", "INTEGER"),
                ("cancelled_from_status", "TEXT"),
                ("cancel_note", "TEXT"),
                ("cancel_effective_date", "TEXT"),
            ]:
                if not _col_exists("hr_leave_request", col):
                    _add_column_retry("hr_leave_request", col, ctype)

            # HR permission requests: cancellation tracking
            for col, ctype in [
                ("cancelled_at", "TEXT"),
                ("cancelled_by_id", "INTEGER"),
                ("cancelled_from_status", "TEXT"),
            ]:
                if not _col_exists("hr_permission_request", col):
                    _add_column_retry("hr_permission_request", col, ctype)

            # Parallel hierarchy approvers for leave requests. Production
            # SQLite deployments use this runtime sync in addition to Alembic.
            if not _col_exists("hr_request_approval_step", "approver_user_ids"):
                _add_column_retry("hr_request_approval_step", "approver_user_ids", "TEXT")
            if not _col_exists("hr_request_approval_step", "initial_approver_user_ids"):
                _add_column_retry("hr_request_approval_step", "initial_approver_user_ids", "TEXT")
            if not _col_exists("hr_request_approval_step", "flow_revision"):
                _add_column_retry("hr_request_approval_step", "flow_revision", "INTEGER NOT NULL DEFAULT 1")
            if _col_exists("hr_request_approval_step", "approver_user_ids"):
                try:
                    db.session.execute(text(
                        "UPDATE hr_request_approval_step "
                        "SET approver_user_ids='[' || CAST(approver_user_id AS TEXT) || ']' "
                        "WHERE approver_user_ids IS NULL AND approver_user_id IS NOT NULL"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()
            if _col_exists("hr_request_approval_step", "initial_approver_user_ids"):
                try:
                    # Existing, non-escalated rows already contain the
                    # original candidate list in approver_user_ids.  Do not
                    # overwrite rows that have a snapshot or have already
                    # been escalated; their historical list may no longer be
                    # reconstructable from the current hierarchy.
                    db.session.execute(text(
                        "UPDATE hr_request_approval_step "
                        "SET initial_approver_user_ids=approver_user_ids "
                        "WHERE initial_approver_user_ids IS NULL "
                        "AND COALESCE(escalation_count, 0) = 0 "
                        "AND approver_user_ids IS NOT NULL"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()
            if _col_exists("hr_request_approval_step", "flow_revision"):
                try:
                    db.session.execute(text(
                        "UPDATE hr_request_approval_step SET flow_revision=1 "
                        "WHERE flow_revision IS NULL OR flow_revision < 1"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()



            # Transport (Fleet) columns
            for col, ctype in [
                ("manufacture_day", "TEXT"),
                ("fuel_card_no", "TEXT"),
                ("fuel_type_lookup_id", "INTEGER"),
                ("service_start_day", "TEXT"),
                ("license_end_day", "TEXT"),
                ("license_alert_sent_for", "TEXT"),
                ("insurance_end_day", "TEXT"),
                ("work_location_lookup_id", "INTEGER"),
                ("consumption_rate", "REAL"),
                ("max_fuel_limit", "REAL"),
            ]:
                if not _col_exists("transport_vehicle", col):
                    _add_column_retry("transport_vehicle", col, ctype)

            for col, ctype in [
                ("license_end_day", "TEXT"),
                ("license_alert_sent_for", "TEXT"),
            ]:
                if not _col_exists("transport_driver", col):
                    _add_column_retry("transport_driver", col, ctype)

            # Transport soft delete + trip extra fields
            for col, ctype in [
                ("is_deleted", "INTEGER DEFAULT 0"),
                ("deleted_at", "TEXT"),
                ("deleted_by_id", "INTEGER"),
            ]:
                if not _col_exists("transport_permit", col):
                    _add_column_retry("transport_permit", col, ctype)
                if not _col_exists("transport_trip", col):
                    _add_column_retry("transport_trip", col, ctype)

            for col, ctype in [
                ("approval_stage", "TEXT NOT NULL DEFAULT 'TRANSPORT'"),
                ("manager_user_id", "INTEGER"),
                ("manager_user_ids", "TEXT"),
            ]:
                if not _col_exists("transport_permit", col):
                    _add_column_retry("transport_permit", col, ctype)

            # Follow-up reports keep the same frozen multi-manager snapshot so
            # later HR responsibility changes do not rewrite already-submitted
            # reports, while new reports reach every active responsible person.
            if not _col_exists("employee_followup_reports", "manager_user_ids"):
                _add_column_retry("employee_followup_reports", "manager_user_ids", "TEXT")
            if not _col_exists("employee_followup_reports", "operational_sections_json"):
                _add_column_retry(
                    "employee_followup_reports",
                    "operational_sections_json",
                    "TEXT",
                )
            if not _col_exists("employee_followup_reports", "excluded_meeting_task_ids_json"):
                _add_column_retry(
                    "employee_followup_reports",
                    "excluded_meeting_task_ids_json",
                    "TEXT",
                )

            # Personal-calendar reminders were added after the initial
            # calendar table.  Keep existing SQLite deployments usable when
            # they rely on the runtime schema sync instead of Alembic.
            if _col_exists("user_calendar_events", "id"):
                for _col, _ctype in [
                    ("reminder_minutes_before", "INTEGER DEFAULT 1440"),
                    ("reminder_sent_at", "DATETIME"),
                    ("reminder_sent_for_start_at", "DATETIME"),
                ]:
                    if not _col_exists("user_calendar_events", _col):
                        _add_column_retry("user_calendar_events", _col, _ctype)
                try:
                    db.session.execute(text(
                        "CREATE INDEX IF NOT EXISTS ix_user_calendar_events_reminder "
                        "ON user_calendar_events (start_at, reminder_sent_for_start_at)"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            if not _col_exists("notification", "link_url"):
                _add_column_retry("notification", "link_url", "TEXT")

            # Portal links are authoritative for older rows whose source was
            # written before the source column was introduced (or was written
            # by a legacy caller with the workflow default).
            if _col_exists("notification", "source") and _col_exists("notification", "link_url"):
                try:
                    db.session.execute(text(
                        "UPDATE notification SET source='portal' "
                        "WHERE (source IS NULL OR source='workflow') "
                        "AND link_url LIKE '/portal/%'"
                    ))
                    db.session.commit()
                except Exception:
                    try:
                        db.session.rollback()
                    except Exception:
                        pass

            if not _col_exists("notification", "email_delivery_mode"):
                _add_column_retry(
                    "notification",
                    "email_delivery_mode",
                    "TEXT NOT NULL DEFAULT 'GENERAL'",
                )

            # Email-only notifications are retained for the outbox when the
            # super administrator turns off in-app notification delivery.
            if not _col_exists("notification", "is_visible"):
                _add_column_retry(
                    "notification",
                    "is_visible",
                    "INTEGER NOT NULL DEFAULT 1",
                )

            if not _col_exists("inv_item", "variant"):
                _add_column_retry("inv_item", "variant", "TEXT")

            # Optional fixed-asset photos are stored under instance/uploads and
            # linked to the same asset record that owns the system QR token.
            if not _col_exists("inv_fixed_asset", "image_filename"):
                _add_column_retry("inv_fixed_asset", "image_filename", "TEXT")

            # Fixed-asset committee custody/report workflow columns.  The
            # corresponding migration is the canonical upgrade path; these
            # small SQLite additions keep older local installations usable
            # when they start the application before running migrations.
            for _table, _col, _ctype in [
                ("inv_fixed_asset_cycle", "committee_id", "INTEGER"),
                ("inv_fixed_asset_cycle", "finalized_at", "DATETIME"),
                ("inv_fixed_asset_cycle", "finalized_by_id", "INTEGER"),
                ("inv_fixed_asset_cycle", "successor_cycle_id", "INTEGER"),
                ("inv_asset_document", "employee_response", "TEXT"),
                ("inv_asset_document", "employee_response_note", "TEXT"),
                ("inv_asset_document", "response_at", "DATETIME"),
                ("inv_asset_document", "response_by_id", "INTEGER"),
                ("inv_asset_document", "revision_number", "INTEGER NOT NULL DEFAULT 0"),
                ("inv_asset_document", "committee_revision_note", "TEXT"),
                ("inv_asset_document", "committee_revised_at", "DATETIME"),
                ("inv_asset_document", "committee_revised_by_id", "INTEGER"),
                ("inv_asset_document", "rejection_escalated_at", "DATETIME"),
                ("inv_asset_document", "rejection_escalated_by_id", "INTEGER"),
                ("inv_asset_document", "rejection_escalation_note", "TEXT"),
            ]:
                if not _col_exists(_table, _col):
                    _add_column_retry(_table, _col, _ctype)

            # Materials requests can follow a dedicated technology or
            # furniture/maintenance path.  Keep existing SQLite deployments
            # compatible without requiring a manual migration first.
            #
            # ``manager_user_ids`` is retained on the ORM model so historic
            # requests remain readable.  SQLAlchemy selects mapped columns
            # even when the current route no longer writes them, so legacy
            # databases missing this former snapshot column otherwise fail
            # every materials-request list query before the route can render.
            if not _col_exists("inv_employee_request", "manager_user_ids"):
                _add_column_retry(
                    "inv_employee_request",
                    "manager_user_ids",
                    "TEXT",
                )
            if not _col_exists("inv_item_category", "request_route"):
                _add_column_retry(
                    "inv_item_category",
                    "request_route",
                    "TEXT NOT NULL DEFAULT 'AUTO'",
                )
            if not _col_exists("inv_employee_request", "route_type"):
                _add_column_retry(
                    "inv_employee_request",
                    "route_type",
                    "TEXT NOT NULL DEFAULT 'NORMAL'",
                )
            for _index_sql in [
                "CREATE INDEX IF NOT EXISTS ix_inv_item_category_request_route "
                "ON inv_item_category (request_route)",
                "CREATE INDEX IF NOT EXISTS ix_inv_employee_request_route_type "
                "ON inv_employee_request (route_type)",
            ]:
                try:
                    db.session.execute(text(_index_sql))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            # Employee-request returns can be linked back to the original
            # request/issue without breaking legacy generic return vouchers.
            for _table, _col, _ctype in [
                ("inv_return_voucher", "source_request_id", "INTEGER"),
                ("inv_return_voucher", "source_issue_voucher_id", "INTEGER"),
                ("inv_return_voucher_line", "source_request_line_id", "INTEGER"),
            ]:
                if not _col_exists(_table, _col):
                    _add_column_retry(_table, _col, _ctype)
            for _index_sql in [
                "CREATE INDEX IF NOT EXISTS ix_inv_return_voucher_source_request_id "
                "ON inv_return_voucher (source_request_id)",
                "CREATE INDEX IF NOT EXISTS ix_inv_return_voucher_source_issue_voucher_id "
                "ON inv_return_voucher (source_issue_voucher_id)",
                "CREATE INDEX IF NOT EXISTS ix_inv_return_voucher_line_source_request_line_id "
                "ON inv_return_voucher_line (source_request_line_id)",
            ]:
                try:
                    db.session.execute(text(_index_sql))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            for col, ctype in [
                ("order_no", "TEXT"),
                ("place_kind", "TEXT"),
            ]:
                if not _col_exists("transport_trip", col):
                    _add_column_retry("transport_trip", col, ctype)

            # Units: ensure units.organization_id exists (Units are under Organization)
            if not _col_exists("units", "organization_id"):
                _add_column_retry("units", "organization_id", "INTEGER")

            # Backfill units.organization_id from legacy units.directorate_id (best-effort)
            if _col_exists("units", "organization_id") and _col_exists("units", "directorate_id"):
                try:
                    db.session.execute(text(
                        "UPDATE units SET organization_id = ("
                        "SELECT organization_id FROM directorates WHERE directorates.id = units.directorate_id"
                        ") WHERE organization_id IS NULL AND directorate_id IS NOT NULL"
                    ))
                    db.session.commit()
                except Exception:
                    try:
                        db.session.rollback()
                    except Exception:
                        pass


            # HR Training: publish_conditions_only (published by conditions only)
            if not _col_exists("hr_training_program", "publish_conditions_only"):
                _add_column_retry("hr_training_program", "publish_conditions_only", "INTEGER DEFAULT 0")

            # Unified HR attendance centre.  Some long-running local SQLite
            # installations predate Alembic and therefore have the tables but
            # not the newly introduced columns.  Keep those installations
            # usable on startup, just like the other runtime schema upgrades.
            for _table, _col, _ctype in [
                ("work_schedule", "start_grace_minutes", "INTEGER"),
                ("work_schedule", "end_grace_minutes", "INTEGER"),
                ("work_policy", "hybrid_selection_mode", "TEXT NOT NULL DEFAULT 'FLEXIBLE'"),
                ("work_policy", "hybrid_fixed_days_mask", "INTEGER"),
                ("hr_permission_type", "deduct_from_allowance", "INTEGER NOT NULL DEFAULT 1"),
                ("hr_att_deduction_config", "permission_allowance_hours", "REAL NOT NULL DEFAULT 6"),
                ("hr_att_deduction_config", "annual_leave_type_id", "INTEGER"),
                ("hr_att_deduction_config", "deduction_sequence", "TEXT NOT NULL DEFAULT 'LEAVE_THEN_SALARY'"),
                ("hr_att_deduction_config", "require_approval", "INTEGER NOT NULL DEFAULT 1"),
                ("hr_att_deduction_config", "source_selection_json", "TEXT DEFAULT '[\"DEPARTURES\"]'"),
                ("hr_att_deduction_config", "leave_type_selection_json", "TEXT"),
                ("hr_att_deduction_config", "automatic_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_config", "automatic_last_period", "TEXT"),
                ("hr_att_deduction_config", "default_carry_departures", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_config", "default_carry_late", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_config", "default_carry_early", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_run", "execution_mode", "TEXT NOT NULL DEFAULT 'MANUAL'"),
                ("hr_att_deduction_run", "operation_type", "TEXT NOT NULL DEFAULT 'NORMAL'"),
                ("hr_att_deduction_run", "config_snapshot_json", "TEXT"),
                ("hr_att_deduction_run", "approved_at", "TEXT"),
                ("hr_att_deduction_run", "approved_by_id", "INTEGER"),
                ("hr_att_deduction_run", "approval_note", "TEXT"),
                ("hr_att_deduction_run", "reversed_at", "TEXT"),
                ("hr_att_deduction_run", "reversed_by_id", "INTEGER"),
                ("hr_att_deduction_run", "reversal_note", "TEXT"),
                ("hr_att_deduction_run", "reversal_of_run_id", "INTEGER"),
                ("hr_att_deduction_run", "replacement_of_run_id", "INTEGER"),
                ("hr_att_deduction_run", "carry_departures", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_run", "carry_late", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_run", "carry_early", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_run", "needs_review", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_run", "review_reason", "TEXT"),
                ("hr_att_deduction_item", "approved_permission_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "departure_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "carried_departure_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "carried_late_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "carried_early_leave_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "carry_departure_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "carry_late_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "carry_early_leave_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "permission_allowance_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "excluded_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "chargeable_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "deduction_leave_type_id", "INTEGER"),
                ("hr_att_deduction_item", "leave_deduction_days", "REAL NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "salary_deduction_days", "REAL NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "remainder_minutes", "INTEGER NOT NULL DEFAULT 0"),
                ("hr_att_deduction_item", "details_json", "TEXT"),
                ("hr_att_deduction_item", "reversed_at", "TEXT"),
                ("hr_att_deduction_item", "reversed_by_id", "INTEGER"),
                ("hr_att_deduction_item", "reversal_note", "TEXT"),
                ("hr_leave_request", "source", "TEXT"),
                ("hr_leave_request", "source_attendance_day", "TEXT"),
                ("hr_leave_request", "replaced_by_leave_request_id", "INTEGER"),
                ("hr_leave_request", "replaced_at", "TEXT"),
                ("hr_leave_request", "replacement_reason", "TEXT"),
                ("hr_att_special_case", "approval_status", "TEXT NOT NULL DEFAULT 'APPROVED'"),
                ("hr_att_special_case", "approved_by_id", "INTEGER"),
                ("hr_att_special_case", "approved_at", "TEXT"),
                ("hr_att_special_case", "approval_note", "TEXT"),
                ("hr_att_special_case", "final_approved_by_id", "INTEGER"),
                ("hr_att_special_case", "final_approved_at", "TEXT"),
                ("hr_att_special_case", "final_approval_note", "TEXT"),
                ("hr_attendance_schedule_plan", "general_director_user_id", "INTEGER"),
                ("hr_attendance_schedule_plan", "request_type", "TEXT NOT NULL DEFAULT 'BASELINE'"),
                ("hr_attendance_schedule_plan", "change_scope", "TEXT NOT NULL DEFAULT 'PERMANENT'"),
                ("hr_attendance_schedule_plan", "general_director_approved_at", "TEXT"),
                ("hr_attendance_schedule_plan", "general_director_approved_by_id", "INTEGER"),
                ("hr_attendance_schedule_plan", "admin_approved_at", "TEXT"),
                ("hr_attendance_schedule_plan", "admin_approved_by_id", "INTEGER"),
            ]:
                if not _col_exists(_table, _col):
                    _add_column_retry(_table, _col, _ctype)

            # Runtime counterpart of migration j3c4d5e6f7g8.  Existing local
            # SQLite databases may have the tables already, so create the new
            # lookup/idempotency indexes separately from ``db.create_all``.
            # Keep each statement isolated: a legacy duplicate auto-leave row
            # must not prevent the ordinary lookup indexes from being added.
            for _index_sql in [
                "CREATE INDEX IF NOT EXISTS ix_hr_leave_request_source "
                "ON hr_leave_request (source)",
                "CREATE INDEX IF NOT EXISTS ix_hr_leave_request_source_attendance_day "
                "ON hr_leave_request (source_attendance_day)",
                "CREATE INDEX IF NOT EXISTS ix_hr_leave_request_replaced_by_leave_request_id "
                "ON hr_leave_request (replaced_by_leave_request_id)",
                "CREATE INDEX IF NOT EXISTS ix_hr_leave_request_replaced_at "
                "ON hr_leave_request (replaced_at)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_hr_leave_attendance_auto_day "
                "ON hr_leave_request (user_id, source, source_attendance_day)",
                "CREATE INDEX IF NOT EXISTS ix_hr_att_special_case_final_approved_by_id "
                "ON hr_att_special_case (final_approved_by_id)",
                "CREATE INDEX IF NOT EXISTS ix_hr_att_special_case_final_approved_at "
                "ON hr_att_special_case (final_approved_at)",
                "CREATE INDEX IF NOT EXISTS ix_hr_att_schedule_request_status_updated "
                "ON hr_attendance_schedule_plan (request_type, status, updated_at, id)",
                "CREATE INDEX IF NOT EXISTS ix_hr_att_special_kind_approval_created "
                "ON hr_att_special_case (kind, approval_status, created_at, id)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_hr_deduction_event "
                "ON notification (user_id, event_key, is_mirror) "
                "WHERE event_key LIKE 'hr-deduction:%'",
                "CREATE INDEX IF NOT EXISTS ix_hr_att_deduction_run_status_period "
                "ON hr_att_deduction_run (status, year, month, id)",
                "CREATE INDEX IF NOT EXISTS ix_hr_att_deduction_item_user_run "
                "ON hr_att_deduction_item (user_id, run_id)",
                "CREATE INDEX IF NOT EXISTS ix_hr_att_deduction_item_reversed_at "
                "ON hr_att_deduction_item (reversed_at)",
                "CREATE INDEX IF NOT EXISTS ix_hr_att_deduction_item_reversed_by_id "
                "ON hr_att_deduction_item (reversed_by_id)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_hr_att_deduction_auto_period "
                "ON hr_att_deduction_run (year, month) "
                "WHERE execution_mode = 'AUTO'",
                # Portal home/meeting read paths.  These indexes are also
                # shipped through Alembic, but the application supports
                # existing SQLite installations that rely on runtime sync.
                "CREATE INDEX IF NOT EXISTS ix_audit_target_action_request "
                "ON audit_log (target_type, target_id, action, request_id)",
                "CREATE INDEX IF NOT EXISTS ix_portal_meetings_owner_start_id "
                "ON portal_meetings (created_by_user_id, start_at, id)",
                "CREATE INDEX IF NOT EXISTS ix_portal_meeting_participants_user_meeting "
                "ON portal_meeting_participants (user_id, meeting_id)",
                "CREATE INDEX IF NOT EXISTS ix_portal_meeting_permissions_user_permission_meeting "
                "ON portal_meeting_permissions (user_id, permission, meeting_id)",
                "CREATE INDEX IF NOT EXISTS ix_portal_meeting_tasks_meeting_status_due "
                "ON portal_meeting_tasks (meeting_id, status, due_date)",
                "CREATE INDEX IF NOT EXISTS ix_portal_meeting_tasks_meeting_created "
                "ON portal_meeting_tasks (meeting_id, created_at)",
            ]:
                try:
                    db.session.execute(text(_index_sql))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            try:
                db.session.execute(text(
                    "UPDATE work_schedule SET "
                    "start_grace_minutes=COALESCE(start_grace_minutes, grace_minutes), "
                    "end_grace_minutes=COALESCE(end_grace_minutes, grace_minutes)"
                ))
                db.session.execute(text(
                    "UPDATE hr_att_deduction_item SET salary_deduction_days=amount "
                    "WHERE COALESCE(salary_deduction_days, 0)=0 AND COALESCE(amount, 0)>0"
                ))
                db.session.execute(text(
                    "UPDATE hr_permission_type SET deduct_from_allowance=FALSE "
                    "WHERE UPPER(COALESCE(code, '')) IN ('S', 'SICK', 'SICK_LEAVE', 'MEDICAL') "
                    "OR LOWER(COALESCE(code, '')) LIKE '%sick%' "
                    "OR COALESCE(name_ar, '') LIKE '%مرضي%' "
                    "OR COALESCE(name_ar, '') LIKE '%مرضية%'"
                ))
                db.session.commit()
            except Exception:
                db.session.rollback()


            # backfill directorate_id from department_id for existing users
            if _col_exists("users", "directorate_id"):
                try:
                    db.session.execute(text(
                        "UPDATE users SET directorate_id = (SELECT directorate_id FROM departments WHERE departments.id = users.department_id) "
                        "WHERE directorate_id IS NULL AND department_id IS NOT NULL"
                    ))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            # Seed dynamic org structure (types + one-time legacy sync)
            try:
                from utils.org_dynamic import ensure_dynamic_org_seed
                ensure_dynamic_org_seed()
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass

            # -------------------------
            # Seed "basic" permissions (RolePermission)
            # -------------------------
            # We keep SIGN_ARCHIVE as a permission hook, but make it available by default
            # for all active roles so any authenticated user can use the signing feature.
            try:
                from sqlalchemy import func
                from models import Role, RolePermission

                perm = "SIGN_ARCHIVE"
                roles = Role.query.filter_by(is_active=True).all()
                changed = 0
                for r in roles or []:
                    code = (getattr(r, "code", "") or "").strip()
                    if not code:
                        continue
                    exists = (
                        RolePermission.query
                        .filter(func.lower(RolePermission.role) == code.lower())
                        .filter(RolePermission.permission == perm)
                        .first()
                    )
                    if not exists:
                        db.session.add(RolePermission(role=code, permission=perm))
                        changed += 1
                if changed:
                    db.session.commit()
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass

            # Grant the sensitive, permanent approved-leave deletion capability
            # only to the two system administrator roles by default.
            try:
                from sqlalchemy import func
                from models import RolePermission

                perm = "HR_LEAVE_APPROVED_DELETE"
                changed = 0
                for role_code in ("ADMIN", "SUPER_ADMIN"):
                    exists = (
                        RolePermission.query
                        .filter(func.lower(RolePermission.role) == role_code.lower())
                        .filter(RolePermission.permission == perm)
                        .first()
                    )
                    if not exists:
                        db.session.add(RolePermission(role=role_code, permission=perm))
                        changed += 1
                if changed:
                    db.session.commit()
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass

            # Attendance-delay justification deletion is a dedicated
            # capability, granted by default only to system administrators.
            try:
                from sqlalchemy import func
                from models import RolePermission

                perm = "HR_ATTENDANCE_DELAY_JUSTIFICATION_DELETE"
                changed = 0
                for role_code in ("ADMIN", "SUPER_ADMIN"):
                    exists = (
                        RolePermission.query
                        .filter(func.lower(RolePermission.role) == role_code.lower())
                        .filter(RolePermission.permission == perm)
                        .first()
                    )
                    if not exists:
                        db.session.add(RolePermission(role=role_code, permission=perm))
                        changed += 1
                if changed:
                    db.session.commit()
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass

            try:
                from sqlalchemy import func
                from models import RolePermission

                perm = "WORKFLOW_REOPEN_TO_STEP"
                exists = (
                    RolePermission.query
                    .filter(func.lower(RolePermission.role) == "super_admin")
                    .filter(RolePermission.permission == perm)
                    .first()
                )
                if not exists:
                    db.session.add(RolePermission(role="SUPER_ADMIN", permission=perm))
                    db.session.commit()
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass

            # Manual attendance corrections use two independent permissions:
            # one to submit a correction and one to approve it.  Seed both
            # for the Secretary General and Super Admin roles so existing
            # deployments have the intended initial access immediately.
            try:
                from sqlalchemy import func
                from models import Role, RolePermission

                permission_keys = (
                    "HR_ATTENDANCE_EDIT",
                    "HR_ATTENDANCE_EDIT_APPROVE",
                )
                role_codes = [
                    (row.code or "").strip()
                    for row in Role.query.filter(
                        func.upper(Role.code).in_(("GENERAL_SECRETARY", "SUPER_ADMIN"))
                    ).all()
                    if (row.code or "").strip()
                ]
                changed = 0
                for role_code in role_codes:
                    for permission_key in permission_keys:
                        exists = (
                            RolePermission.query
                            .filter(func.lower(RolePermission.role) == role_code.lower())
                            .filter(RolePermission.permission == permission_key)
                            .first()
                        )
                        if not exists:
                            db.session.add(RolePermission(role=role_code, permission=permission_key))
                            changed += 1
                if changed:
                    db.session.commit()
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass

            # Administrative Affairs may enter a leave on behalf of an
            # employee.  Keep this as a dedicated permission while granting
            # it automatically to the HR/Administrative Affairs audience in
            # existing installations.  An explicit deny row is preserved.
            try:
                from sqlalchemy import func
                from models import RolePermission, UserPermission

                permission_key = "HR_LEAVE_ADMIN_ENTRY"
                administrative_roles = {
                    "HR",
                    "HR_ADMIN",
                    "HRADMIN",
                    "HR_MANAGER",
                    "HRMANAGER",
                    "ADMINISTRATIVE_AFFAIRS_MANAGER",
                    "ADMINISTRATIVEAFFAIRSMANAGER",
                }
                role_permission_codes = tuple(sorted(administrative_roles))
                administrative_department_ids = set()
                department_markers = (
                    "human resources",
                    "hr dept",
                    "hr department",
                    "administrative affairs",
                    "\u0627\u0644\u0645\u0648\u0627\u0631\u062f \u0627\u0644\u0628\u0634\u0631\u064a\u0629",
                    "\u0627\u0644\u0634\u0624\u0648\u0646 \u0627\u0644\u0625\u062f\u0627\u0631\u064a\u0629",
                    "\u0627\u0644\u0634\u0624\u0646 \u0627\u0644\u0625\u062f\u0627\u0631\u064a\u0629",
                )
                for department in Department.query.filter_by(is_active=True).all():
                    label = " ".join(
                        (
                            getattr(department, "name_ar", "") or "",
                            getattr(department, "name_en", "") or "",
                            getattr(department, "code", "") or "",
                        )
                    ).casefold()
                    if any(marker.casefold() in label for marker in department_markers):
                        administrative_department_ids.add(int(department.id))

                assigned_manager_ids = set()
                try:
                    from services.hr_request_workflow import administrative_affairs_manager_user_ids

                    assigned_manager_ids.update(administrative_affairs_manager_user_ids())
                except Exception:
                    pass

                changed = 0
                for user in User.query.all():
                    role_code = (getattr(user, "role", "") or "").strip().upper()
                    role_code = role_code.replace("-", "_").replace(" ", "_")
                    is_administrative_affairs_user = bool(
                        role_code in administrative_roles
                        or int(getattr(user, "id", 0) or 0) in assigned_manager_ids
                        or getattr(user, "department_id", None) in administrative_department_ids
                    )
                    if not is_administrative_affairs_user:
                        continue

                    row = UserPermission.query.filter_by(
                        user_id=user.id,
                        key=permission_key,
                    ).first()
                    if row is None:
                        db.session.add(
                            UserPermission(
                                user_id=user.id,
                                key=permission_key,
                                is_allowed=True,
                            )
                        )
                        changed += 1

                # Also cover future accounts that use the conventional HR
                # role codes instead of a department assignment.
                for role_code in role_permission_codes:
                    exists = (
                        RolePermission.query
                        .filter(func.lower(RolePermission.role) == role_code.lower())
                        .filter(RolePermission.permission == permission_key)
                        .first()
                    )
                    if not exists:
                        db.session.add(
                            RolePermission(
                                role=role_code,
                                permission=permission_key,
                            )
                        )
                        changed += 1

                if changed:
                    db.session.commit()
                    logger.info(
                        "Seeded %s for %s Administrative Affairs users/roles",
                        permission_key,
                        changed,
                    )
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass

            # Monthly leave deductions are a separate, sensitive capability.
            # Grant it on first startup to the Administrative Affairs/HR
            # audience while preserving any explicit deny rows already set by
            # an administrator.
            try:
                from sqlalchemy import func
                from models import RolePermission, UserPermission

                permission_key = "HR_ATTENDANCE_DEDUCTIONS_MANAGE"
                administrative_roles = {
                    "HR", "HR_ADMIN", "HRADMIN", "HR_MANAGER", "HRMANAGER",
                    "ADMINISTRATIVE_AFFAIRS_MANAGER", "ADMINISTRATIVEAFFAIRSMANAGER",
                }
                department_markers = (
                    "human resources", "hr dept", "hr department", "administrative affairs",
                    "\u0627\u0644\u0645\u0648\u0627\u0631\u062f \u0627\u0644\u0628\u0634\u0631\u064a\u0629",
                    "\u0627\u0644\u0634\u0624\u0648\u0646 \u0627\u0644\u0625\u062f\u0627\u0631\u064a\u0629",
                )
                department_ids = {
                    int(row.id)
                    for row in Department.query.filter_by(is_active=True).all()
                    if any(
                        marker.casefold() in " ".join((getattr(row, "name_ar", "") or "", getattr(row, "name_en", "") or "", getattr(row, "code", "") or "")).casefold()
                        for marker in department_markers
                    )
                }
                changed = 0
                normalized_role = func.upper(
                    func.replace(func.replace(User.role, "-", "_"), " ", "_")
                )
                audience_filter = [normalized_role.in_(sorted(administrative_roles))]
                if department_ids:
                    audience_filter.append(User.department_id.in_(sorted(department_ids)))
                audience_user_ids = {
                    int(user_id)
                    for (user_id,) in User.query.with_entities(User.id).filter(or_(*audience_filter)).all()
                    if user_id
                }
                existing_user_ids = set()
                if audience_user_ids:
                    existing_user_ids = {
                        int(user_id)
                        for (user_id,) in UserPermission.query.with_entities(UserPermission.user_id).filter(
                            UserPermission.key == permission_key,
                            UserPermission.user_id.in_(sorted(audience_user_ids)),
                        ).all()
                        if user_id
                    }
                for user_id in sorted(audience_user_ids.difference(existing_user_ids)):
                    db.session.add(UserPermission(user_id=user_id, key=permission_key, is_allowed=True))
                    changed += 1
                for role_code in sorted(administrative_roles):
                    if not RolePermission.query.filter(
                        func.lower(RolePermission.role) == role_code.lower(),
                        RolePermission.permission == permission_key,
                    ).first():
                        db.session.add(RolePermission(role=role_code, permission=permission_key))
                        changed += 1
                if changed:
                    db.session.commit()
                    logger.info("Seeded %s for Administrative Affairs/HR audience", permission_key)
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass

            # Employee self-service schedule changes used to be implicit.
            # Seed the new per-user grant for existing employee files once,
            # while preserving an administrator's explicit deny.
            try:
                from models import EmployeeFile, UserPermission

                permission_key = "HR_ATTENDANCE_SCHEDULE_CHANGE"
                employee_user_ids = {
                    int(user_id)
                    for (user_id,) in EmployeeFile.query.with_entities(EmployeeFile.user_id).all()
                    if user_id
                }
                existing_user_ids = set()
                if employee_user_ids:
                    existing_user_ids = {
                        int(user_id)
                        for (user_id,) in UserPermission.query.with_entities(UserPermission.user_id).filter(
                            UserPermission.key == permission_key,
                            UserPermission.user_id.in_(sorted(employee_user_ids)),
                        ).all()
                        if user_id
                    }
                changed = 0
                for user_id in sorted(employee_user_ids.difference(existing_user_ids)):
                    db.session.add(
                        UserPermission(
                            user_id=user_id,
                            key=permission_key,
                            is_allowed=True,
                        )
                    )
                    changed += 1
                if changed:
                    db.session.commit()
                    logger.info("Seeded %s for %s employee files", permission_key, changed)
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass
    except Exception:
        # do not block app startup
        try:
            db.session.rollback()
        except Exception:
            pass


# NOTE (Windows/SQLite): init_db.py may need to delete/replace the DB file.
# Importing this module previously triggered a connection to SQLite via
# _ensure_runtime_schema(), which locks the file on Windows and prevents removal.
# We allow scripts (like init_db.py) to skip this best-effort runtime schema sync
# by setting SKIP_RUNTIME_SCHEMA=1.
app.extensions["runtime_schema_sync"] = _ensure_runtime_schema


def _hide_legacy_chat_message_notifications():
    """Keep historical chat-message alerts out of Masar's notification inbox.

    Chat messages now use their own private delivery and sound channel.  Older
    rows are retained for database integrity, but are no longer visible or
    counted as general Masar notifications.
    """
    with app.app_context():
        try:
            changed = (
                Notification.query
                .filter(
                    Notification.target_type == "ChatConversation",
                    Notification.message == "رسالة محادثة جديدة",
                    Notification.is_visible.is_(True),
                )
                .update({Notification.is_visible: False}, synchronize_session=False)
            )
            db.session.commit()
            if changed:
                UNREAD_CACHE.clear()
        except Exception:
            db.session.rollback()
            logger.exception("Unable to hide legacy chat-message notifications")


if should_run_runtime_schema_sync():
    _ensure_runtime_schema()
    _hide_legacy_chat_message_notifications()
login_manager.init_app(app)
login_manager.login_view = "login"
migrate = Migrate(app, db)

# ======================
# Register Blueprints
# ======================
app.register_blueprint(admin_bp)
app.register_blueprint(audit_bp)
app.register_blueprint(users_bp)
app.register_blueprint(archive_bp)
app.register_blueprint(workflow_bp)
app.register_blueprint(portal_bp)
app.register_blueprint(store_bp)
app.register_blueprint(assistant_bp)


# ======================
# Error Handlers
# ======================

@app.errorhandler(401)
def _handle_401(err):
    """Redirect unauthenticated users to login (with next=...)."""
    try:
        # For API/AJAX calls, return JSON
        if request.accept_mimetypes.best == "application/json" or request.path.startswith("/api"):
            from flask import jsonify
            return jsonify({"error": "unauthorized", "message": "يجب تسجيل الدخول أولاً"}), 401
    except Exception:
        pass
    return redirect(url_for("login", next=request.full_path))


@app.errorhandler(403)
def _handle_403(err):
    """Show a friendly Arabic permission message instead of the default Werkzeug page."""
    try:
        if request.accept_mimetypes.best == "application/json" or request.path.startswith("/api"):
            from flask import jsonify
            return jsonify({"error": "forbidden", "message": "لا يوجد لديك صلاحية"}), 403
    except Exception:
        pass
    return render_template("errors/403.html"), 403


@app.errorhandler(404)
def _handle_404(err):
    """Show a useful Arabic response for missing pages and deleted records."""
    is_workflow_request = request.path.startswith("/workflow/request/")
    if is_workflow_request:
        page_title = "المسار غير موجود"
        message = "هذا المسار غير موجود أو تم حذفه."
    else:
        page_title = "الصفحة غير موجودة"
        message = "الصفحة المطلوبة غير موجودة أو ربما تم حذفها."

    try:
        if request.accept_mimetypes.best == "application/json" or request.path.startswith("/api"):
            from flask import jsonify
            return jsonify({"error": "not_found", "message": message}), 404
    except Exception:
        pass

    return render_template(
        "errors/404.html",
        page_title=page_title,
        message=message,
    ), 404


# ----------------------------
# Background jobs (in-process)
# ----------------------------
# Timeclock file auto-sync (optional): polls the configured server file and syncs
# attendance events when it changes. Can be controlled from Portal → Admin → Integrations.
#
# Flask 3 removed before_first_request; and some environments may not have
# before_serving.  The production entry point primes these workers before
# Waitress accepts traffic, while other launchers keep the first-request
# fallback below.
try:
    from portal.timeclock_auto import start_timeclock_auto_sync
    from portal.hr_alerts_job import start_hr_alerts_job
    from portal.corr_deadlines_job import start_correspondence_deadline_job
    from portal.transport_license_alerts_job import start_transport_license_alerts_job
    from jobs.backup_job import start_automatic_backup_job
    from jobs.workflow_task_email_job import start_workflow_task_email_job
    from jobs.workflow_delay_summary_job import start_workflow_delay_summary_job
    from jobs.user_calendar_reminder_job import start_user_calendar_reminder_job

    _jobs_started = False
    _background_jobs = (
        ("workflow task email", start_workflow_task_email_job),
        ("user calendar reminders", start_user_calendar_reminder_job),
        ("workflow delay summary", start_workflow_delay_summary_job),
        ("automatic backup", start_automatic_backup_job),
        ("timeclock sync", start_timeclock_auto_sync),
        ("HR alerts", start_hr_alerts_job),
        ("correspondence deadlines", start_correspondence_deadline_job),
        ("transport licence alerts", start_transport_license_alerts_job),
    )

    def start_background_jobs_once():
        """Start maintenance workers without making a user request wait."""
        global _jobs_started
        if _jobs_started:
            return
        _jobs_started = True
        # Start the workers outside the request path. Some workers perform an
        # initial database read immediately after their thread is created; if
        # they are launched synchronously here, the first page can wait on
        # SQLite locks before it is rendered. The short grace period also
        # ensures the first response has left the request transaction before
        # the workers touch the database.
        def _launch_background_jobs():
            # Start email delivery first and isolate every worker. A failure
            # in an unrelated maintenance/alerts worker must not prevent the
            # attendance report scheduler from starting in a long-lived WSGI
            # process.
            for job_name, starter in _background_jobs:
                try:
                    starter(app)
                except Exception:
                    # Keep serving even if one background job fails.
                    app.logger.exception("Failed to start %s background job", job_name)

        starter_thread = threading.Timer(1.0, _launch_background_jobs)
        starter_thread.daemon = True
        starter_thread.name = "BackgroundJobsStarter"
        starter_thread.start()

    @app.before_request
    def _start_jobs_once():
        # Only start on real endpoints (avoid static assets if desired)
        try:
            from flask import request
            if request.endpoint is None:
                return
        except Exception:
            pass
        start_background_jobs_once()
except Exception as _e:
    # Don't fail the whole app if background job wiring fails
    app.logger.exception("Failed to wire background jobs: %s", _e)
app.register_blueprint(masterdata_bp)
app.register_blueprint(messages_bp)
app.register_blueprint(chats_bp)
app.register_blueprint(delegation_bp)


# ======================
# Login Manager
# ======================
@login_manager.user_loader
def load_user(user_id):
    """
    Final, safe, and optimized user_loader
    - Uses db.session.get (SQLAlchemy 2.0 safe)
    - Caches user per request (via flask.g)
    - Logs only meaningful events
    """

    # Validate user_id early
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        logger.warning(f"user_loader invalid user_id: {user_id}")
        return None

    # Return cached user if already loaded in this request
    if hasattr(g, "_current_user"):
        logger.debug("user_loader: using cached user")
        return g._current_user

    # Load user safely
    try:
        # User.permissions and User.employee_file use select-in loading at the
        # model level.  That is useful for screens that need the full user
        # graph, but it makes every authenticated request load both related
        # tables before the requested view can start.  Keep those relationships
        # available through normal lazy loading and let permission checks or
        # the specific view load them only when needed.
        user = db.session.get(
            User,
            uid,
            options=(
                lazyload(User.permissions),
                lazyload(User.employee_file),
                # ``FilePermission.user`` creates this reverse collection
                # with select-in loading.  It is not needed by authentication
                # or the Portal shell, and loading it on every request adds a
                # full extra query before the requested view starts.
                lazyload(User.shared_files),
            ),
        )

        if user is None:
            logger.warning(f"user_loader: user not found (id={uid})")
        else:
            logger.debug(
                "user_loader: loaded user id=%s, username=%s",
                user.id,
                user.username or user.email,
            )

    except SQLAlchemyError as e:
        logger.exception(f"user_loader DB error for user_id={uid}")
        return None

    # Cache result for this request
    g._current_user = user
    return user


# ======================
# Workflow Constants
# ======================
STATUS_ROLE_MAP = {
    "SUBMITTED": "dept_head",
    "DEPT_REVIEW": "finance",
    "FIN_REVIEW": "secretary_general"
}

NEXT_STATUS_MAP = {
    "SUBMITTED": "DEPT_REVIEW",
    "DEPT_REVIEW": "FIN_REVIEW",
    "FIN_REVIEW": "APPROVED"
}

REJECT_STATUS = "REJECTED"
FINAL_STATUSES = ["APPROVED", "REJECTED", "CLOSED"]


@app.route("/")
@login_required
def index():
    logger.info(
        f"Accessing index | is_authenticated={current_user.is_authenticated} | user={current_user.get_id()}"
    )

    # ✅ Default landing page for all users after login: "مهماتي" (Inbox)
    # Admins can still navigate to admin pages from the sidebar/navbar.
    return redirect(url_for("workflow.inbox"))

@app.teardown_appcontext
def shutdown_session(exception=None):
    db.session.remove()


@app.before_request
def log_session():
    # Notification polling and presence heartbeats run in every open browser
    # tab.  They only use the authenticated account itself, so loading every
    # possible delegation/acting context here would add several database reads
    # to each background request.
    if request.endpoint in HIGH_FREQUENCY_REQUEST_ENDPOINTS:
        return

    logger.debug(f"Session content: {dict(session)}")
    try:
        if getattr(current_user, 'is_authenticated', False):
            get_effective_user()  # loads g.delegation / g.effective_user
            load_execution_context()  # loads explicit acting/formal context
            prepare_identity_choice()  # asks the delegate to choose self/principal once per login
    except Exception:
        pass


register_request_audit(app)


@app.after_request
def redact_restricted_role_title(response):
    """Keep the super-admin title visible only to administrators themselves."""
    try:
        content_type = (response.mimetype or "").lower()
        if content_type not in {"text/html", "application/json"}:
            return response
        if response.direct_passthrough:
            return response
        original = response.get_data(as_text=True)
        redacted = redact_super_admin_references(original)
        if redacted != original:
            response.set_data(redacted)
    except Exception:
        # A presentation rule must never turn a successful operation into an
        # error response.
        pass
    return response

@login_manager.unauthorized_handler
def unauthorized():
    logger.warning(
        f"Unauthorized access | path={request.path} | user={current_user.get_id()}"
    )
    return redirect(url_for("login"))


# ======================
# Auth Routes
# ======================
@app.route("/login", methods=["GET", "POST"])
def login():

    logger.info("Login page accessed")

    if request.method == "POST":
        # ``email`` is accepted as a legacy form key, while ``identifier`` is
        # the current UI field.  Username is authoritative; email remains a
        # backwards-compatible alternate only when it exists on the account.
        identifier = (request.form.get("identifier") or request.form.get("email") or "").strip()
        password = request.form.get("password")

        logger.info("Login attempt for identifier=%s", identifier)

        user = None
        if identifier:
            identifier_key = identifier.casefold()
            user = User.query.filter(func.lower(User.username) == identifier_key).first()
            if user is None:
                user = User.query.filter(func.lower(User.email) == identifier_key).first()

        if not user:
            logger.warning("Login failed: user not found")
            flash("بيانات الدخول غير صحيحة", "danger")
            return redirect(url_for("login"))

        if not user.check_password(password):
            logger.warning("Login failed: wrong password")
            flash("بيانات الدخول غير صحيحة", "danger")
            return redirect(url_for("login"))

        # Track last successful login (for HR report)
        try:
            user.last_login_success_at = datetime.utcnow()
            ip = None
            try:
                if request.headers.get('X-Forwarded-For'):
                    ip = request.headers.get('X-Forwarded-For').split(',')[0].strip()
            except Exception:
                ip = None
            if not ip:
                try:
                    ip = request.remote_addr
                except Exception:
                    ip = None
            user.last_login_success_ip = (ip or '')[:64] or None

            ua = None
            try:
                ua = request.headers.get('User-Agent')
            except Exception:
                ua = None
            user.last_login_success_ua = (ua or '')[:255] or None

            db.session.commit()
        except Exception:
            try:
                db.session.rollback()
            except Exception:
                pass

        login_user(user)
        # Do not carry a previous browser session's delegated identity into a
        # fresh login.  A delegate is always asked whether to work personally
        # or under one of the currently valid grants.
        reset_identity_choice()
        logger.info(
            f"Login success | user_id={user.id} | authenticated={current_user.is_authenticated}"
        )

        return redirect(url_for("index"))

    return render_template("login.html", disable_sse=True, hide_sidebar=True)

@app.route("/logout")
@login_required
def logout():
    reset_identity_choice()
    logout_user()
    return redirect(url_for("login"))

# ======================
# Create Request
# ======================
@app.route("/request/new", methods=["GET", "POST"])
@login_required
def create_request():
    if request.method == "POST":
        title = request.form.get("title")
        description = request.form.get("description")
        action = request.form.get("action")

        status = "DRAFT" if action == "save" else "SUBMITTED"
        current_role = STATUS_ROLE_MAP.get(status)

        new_request = WorkflowRequest(
            title=title,
            description=description,
            status=status,
            requester_id=current_user.id,
            current_role=current_role
        )

        db.session.add(new_request)
        db.session.flush()

        #  Audit (موجود عندك)
        log_action(
            request_obj=new_request,
            user=current_user,
            action="CREATE_REQUEST",
            old_status=None,
            new_status=status,
            note="تم إنشاء الطلب"
        )

        #  Notification + Audit مركزي
        emit_event(
            actor_id=current_user.id,
            action="REQUEST_CREATED",
            message=f"تم إنشاء طلب جديد رقم #{new_request.title}",
            target_type="WorkflowRequest",
            target_id=new_request.id,
            notify_role="ADMIN"
        )

        db.session.commit()
        flash("تم حفظ الطلب بنجاح", "success")
        return redirect(url_for("create_request"))
    return render_template("create_request.html")

# ======================
# My Requests
# ======================
@app.route("/my-requests")
@login_required
def my_requests():
    status = request.args.get("status")

    base_query = WorkflowRequest.query.filter_by(
        requester_id=current_user.id
    )

    counters = {
        "total": base_query.count(),
        "approved": base_query.filter_by(status="APPROVED").count(),
        "rejected": base_query.filter_by(status="REJECTED").count(),
        "draft": base_query.filter_by(status="DRAFT").count(),
        "in_progress": base_query.filter(
            WorkflowRequest.status.notin_(
                FINAL_STATUSES + ["DRAFT"]
            )
        ).count()
    }

    if status and status.lower() != "all":
        if status == "in_progress":
            base_query = base_query.filter(
                WorkflowRequest.status.notin_(
                    FINAL_STATUSES + ["DRAFT"]
                )
            )
        else:
            base_query = base_query.filter(
                WorkflowRequest.status == status.upper()
            )

    requests = base_query.order_by(
        WorkflowRequest.id.desc()
    ).all()

    waiting_for = {}
    for workflow_request in requests:
        instance = WorkflowInstance.query.filter_by(request_id=workflow_request.id).first()
        step = (
            WorkflowInstanceStep.query.filter_by(
                instance_id=instance.id,
                step_order=instance.current_step_order,
                status="PENDING",
            ).first()
            if instance and not instance.is_completed else None
        )
        if not step:
            waiting_for[workflow_request.id] = "لا يوجد إجراء معلّق"
        elif step.approver_kind == "USER" and step.approver_user_id:
            user = User.query.get(step.approver_user_id)
            waiting_for[workflow_request.id] = f"بانتظار {user.full_name if user else 'مستخدم محدد'}"
        elif step.approver_kind == "DEPARTMENT" and step.approver_department_id:
            department = Department.query.get(step.approver_department_id)
            waiting_for[workflow_request.id] = f"بانتظار إدارة {department.name_ar if department else 'محددة'}"
        elif step.approver_kind == "DIRECTORATE" and step.approver_directorate_id:
            directorate = Directorate.query.get(step.approver_directorate_id)
            waiting_for[workflow_request.id] = f"بانتظار {directorate.name_ar if directorate else 'محددة'}"
        elif step.approver_kind == "COMMITTEE" and step.approver_committee_id:
            committee = Committee.query.get(step.approver_committee_id)
            waiting_for[workflow_request.id] = f"بانتظار لجنة {committee.name_ar if committee else 'محددة'}"
        else:
            waiting_for[workflow_request.id] = "بانتظار الجهة المسؤولة"


    return render_template(
        "my_requests.html",
        requests=requests,
        counters=counters,
        waiting_for=waiting_for,
        last_update=datetime.utcnow()
    )

# ======================
# Inbox
# ======================
@app.route("/inbox")
@login_required
def inbox():
    run_escalation_if_needed()
    effective_user = get_effective_user()


    # 1️⃣ Base query (delegation-aware)
    base_query = WorkflowRequest.query.filter(
        WorkflowRequest.current_role == effective_user.role
    )

    # 2️⃣ Apply advanced filters
    filtered_query = apply_request_filters(
        base_query,
        request.args
    )

    # 3️⃣ Counters (من نفس filtered_query)
    counters = {
        "total": filtered_query.count(),
        "approved": filtered_query.filter(
            WorkflowRequest.status == "APPROVED"
        ).count(),
        "rejected": filtered_query.filter(
            WorkflowRequest.status == "REJECTED"
        ).count(),
        "in_progress": filtered_query.filter(
            WorkflowRequest.status.notin_(["APPROVED", "REJECTED", "CLOSED"])
        ).count(),
    }

    sla_days = get_sla_days()
    esc_days = get_escalation_days()

    now = datetime.utcnow()
    sla_deadline = now - timedelta(days=sla_days)
    esc_deadline = now - timedelta(days=sla_days + esc_days)

    sla_counters = {
        "on_track": filtered_query.filter(
            WorkflowRequest.status.notin_(["APPROVED", "REJECTED", "CLOSED"]),
            WorkflowRequest.created_at >= sla_deadline
        ).count(),

        "breached": filtered_query.filter(
            WorkflowRequest.status.notin_(["APPROVED", "REJECTED", "CLOSED"]),
            WorkflowRequest.created_at < sla_deadline,
            WorkflowRequest.created_at >= esc_deadline
        ).count(),

        "escalated": filtered_query.filter(
            WorkflowRequest.status.notin_(["APPROVED", "REJECTED", "CLOSED"]),
            WorkflowRequest.created_at < esc_deadline
        ).count(),
    }

    now = datetime.utcnow()
    esc_deadline = now - timedelta(
        days=get_sla_days() + get_escalation_days()
    )


    if (
            ESCALATION_BADGE_CACHE["value"] is not None
            and ESCALATION_BADGE_CACHE["last_update"]
            and ESCALATION_BADGE_CACHE["user_id"] == effective_user.id
            and (now - ESCALATION_BADGE_CACHE["last_update"]).seconds < ESCALATION_BADGE_TTL
    ):
        escalation_alerts_count = ESCALATION_BADGE_CACHE["value"]
    else:
        escalation_alerts_count = WorkflowRequest.query.filter(
            WorkflowRequest.current_role == effective_user.id,
            WorkflowRequest.status.notin_(["APPROVED", "REJECTED", "CLOSED"]),
            WorkflowRequest.created_at < esc_deadline
        ).count()

        ESCALATION_BADGE_CACHE["value"] = escalation_alerts_count
        ESCALATION_BADGE_CACHE["last_update"] = now
        ESCALATION_BADGE_CACHE["user_id"] = effective_user.id

    # 4️⃣ Final list
    requests = filtered_query.order_by(
        WorkflowRequest.created_at.desc()
    ).all()

    return render_template(
        "inbox.html",
        requests=requests,
        counters=counters,
        sla_counters=sla_counters,
        escalation_alerts_count=escalation_alerts_count,
        is_admin=False,
        get_sla_state=get_sla_state
    )


# ======================
# Review / Actions
# ======================
@app.route("/request/<int:request_id>")
@login_required
def review_request(request_id):
    req = WorkflowRequest.query.get_or_404(request_id)

    # إذا كان الطلب يتبع Workflow Engine الجديد، حوّله لصفحة العرض الجديدة
    # (لتفادي تضارب المسارات القديمة current_role)
    if getattr(req, "workflow_instance", None):
        return redirect(url_for("workflow.view_request", request_id=req.id))

    if req.current_role != current_user.role:
        flash("غير مصرح لك بمراجعة هذا الطلب", "danger")
        return redirect(url_for("inbox"))

    return render_template("review_request.html", req=req)


@app.route("/request/<int:request_id>/action", methods=["POST"])
@login_required
def request_action(request_id):
    req = WorkflowRequest.query.get_or_404(request_id)

    # هذا المسار قديم ولا يجب أن ينفّذ إجراءات على طلبات Workflow Engine
    if getattr(req, "workflow_instance", None):
        flash("هذا الطلب يعمل عبر محرك المسارات الجديد. استخدم صفحة الطلب ضمن /workflow.", "info")
        return redirect(url_for("workflow.view_request", request_id=req.id))

    if req.current_role != current_user.role:
        flash("غير مصرح لك بتنفيذ هذا الإجراء", "danger")
        return redirect(url_for("inbox"))

    action = request.form.get("action")
    note = request.form.get("note")
    old_status = req.status
    old_role = req.current_role

    if action == "approve":
        req.status = NEXT_STATUS_MAP.get(req.status, req.status)
        req.current_role = STATUS_ROLE_MAP.get(req.status)
        action_name = "APPROVE"
        notif_type = "INFO"
    else:
        req.status = REJECT_STATUS
        req.current_role = None
        action_name = "REJECT"
        notif_type = "CRITICAL"

    log_action(
        request_obj=req,
        user=current_user,
        action=action_name,
        old_status=old_status,
        new_status=req.status,
        note=note
    )

    # 🔔 Notification + Audit
    emit_event(
        actor_id=current_user.id,
        action=f"REQUEST_{action_name}",
        message=(
            f"تم {'الموافقة على' if action == 'approve' else 'رفض'} "
            f"الطلب رقم #{req.id}"
        ),
        target_type="WorkflowRequest",
        target_id=req.id,
        notify_user_id=req.requester_id,  # صاحب الطلب
        notif_type=notif_type
    )

    db.session.add(Approval(
        request_id=req.id,
        user_id=current_user.id,
        action=action,
        note=note
    ))

    db.session.commit()

    flash("تم تسجيل الإجراء بنجاح", "success")
    return redirect(url_for("inbox"))

# ======================
# Audit / PDF
# ======================
def log_action(request_obj, user, action, old_status, new_status, note=None):
    db.session.add(AuditLog(
        request_id=request_obj.id,
        user_id=user.id if user else None,
        action=action,
        old_status=old_status,
        new_status=new_status,
        note=note
    ))


@app.route("/request/<int:request_id>/audit")
@login_required
def request_audit(request_id):
    logs = AuditLog.query.filter_by(
        request_id=request_id
    ).order_by(AuditLog.created_at.asc()).all()

    req = WorkflowRequest.query.get_or_404(request_id)
    return render_template("audit_log.html", logs=logs, req=req)



if __name__ == "__main__":
    server_host = os.getenv("APP_HOST", "127.0.0.1")
    server_port = int(os.getenv("APP_PORT", "5000"))

    # Start before the web server begins accepting requests so a missed 15:00
    # backup is recovered immediately after the application process starts.
    from jobs.backup_job import start_automatic_backup_job
    from jobs.workflow_task_email_job import start_workflow_task_email_job
    start_automatic_backup_job(app)
    start_workflow_task_email_job(app)

    if _app_environment == "development":
        app.run(
            host=server_host,
            port=server_port,
            debug=True,
            use_reloader=False,
        )
    else:
        from waitress import serve

        serve(
            app,
            host=server_host,
            port=server_port,
            threads=int(os.getenv("APP_SERVER_THREADS", "8")),
        )
