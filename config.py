import os
import secrets


class BaseConfig:
    # Security
    # An explicitly empty value (common in a freshly copied .env) must not
    # disable Flask sessions. Generate a process-local fallback; production
    # should still provide a persistent value so sessions survive restarts.
    SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_urlsafe(48)

    # All operational timestamps are stored in UTC and rendered in this zone.
    APP_TIMEZONE = os.getenv("APP_TIMEZONE", "Asia/Jerusalem")

    # 🗄Database
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Synchronous WSGI workers should poll instead of holding one thread per
    # signed-in browser. Deployments with an async-capable SSE proxy can opt in.
    NOTIFICATION_TRANSPORT = os.getenv("NOTIFICATION_TRANSPORT", "poll").strip().lower()
    NOTIFICATION_POLL_INTERVAL_MS = int(
        os.getenv("NOTIFICATION_POLL_INTERVAL_MS", "10000")
    )
    # Private-chat presence is checked separately from the shared notification
    # poll.  Keep it responsive without turning every open tab into several
    # SQLite reads (and, historically, audit writes) per minute.
    CHAT_POLL_INTERVAL_MS = max(
        5000,
        int(os.getenv("CHAT_POLL_INTERVAL_MS", "10000")),
    )

    WORKFLOW_DASHBOARD_SCAN_LIMIT = int(
        os.getenv("WORKFLOW_DASHBOARD_SCAN_LIMIT", "1500")
    )
    WORKFLOW_DASHBOARD_PAGE_SIZE = int(
        os.getenv("WORKFLOW_DASHBOARD_PAGE_SIZE", "50")
    )
    WORKFLOW_DASHBOARD_ASSIGNEE_PREVIEW_LIMIT = int(
        os.getenv("WORKFLOW_DASHBOARD_ASSIGNEE_PREVIEW_LIMIT", "8")
    )
    WORKFLOW_FOLLOWING_PAGE_SIZE = int(
        os.getenv("WORKFLOW_FOLLOWING_PAGE_SIZE", "50")
    )
    # Keep Secretary-General follow-up lists bounded; detail data is loaded on
    # demand from the report page.
    FOLLOWUPS_PAGE_SIZE = int(os.getenv("FOLLOWUPS_PAGE_SIZE", "50"))
    # Word links use short-lived signed URLs so a document can open its
    # supporting files directly without redirecting through the report page.
    FOLLOWUP_ATTACHMENT_LINK_MAX_AGE = int(
        os.getenv("FOLLOWUP_ATTACHMENT_LINK_MAX_AGE", str(365 * 24 * 60 * 60))
    )

    # Public links embedded in generated Word/PDF reports must point to the
    # address reachable by the user, not the private WSGI listener address.
    # When the application is opened through the internal address, that
    # request host takes precedence so links remain reachable inside the
    # committee headquarters.  PUBLIC_BASE_URL is still available for
    # requests that arrive through a public/reverse-proxy host.
    INTERNAL_BASE_URL = os.getenv(
        "INTERNAL_BASE_URL", "http://10.10.10.204"
    ).strip().rstrip("/")
    PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    PUBLIC_FALLBACK_BASE_URL = os.getenv(
        "PUBLIC_FALLBACK_BASE_URL", "http://masar.plo.ps"
    ).strip().rstrip("/")

    # Archive
    ARCHIVE_PURGE_DAYS = int(
        os.getenv("ARCHIVE_PURGE_DAYS", 30)
    )

    # Full-system automatic backup. The default destination is the Desktop
    # detected for the operating-system account running this application.
    AUTO_BACKUP_ENABLED = os.getenv("AUTO_BACKUP_ENABLED", "1")
    AUTO_BACKUP_HOUR = os.getenv("AUTO_BACKUP_HOUR", "15")
    AUTO_BACKUP_MINUTE = os.getenv("AUTO_BACKUP_MINUTE", "0")
    AUTO_BACKUP_DIR = os.getenv("AUTO_BACKUP_DIR", "")

    # Local smart intake for manually uploaded inbound correspondence.
    # The attachment is analyzed in memory and is never sent to an external AI.
    CORR_INTAKE_MAX_BYTES = int(os.getenv("CORR_INTAKE_MAX_BYTES", 50 * 1024 * 1024))
    CORR_INTAKE_MAX_TEXT_CHARS = int(os.getenv("CORR_INTAKE_MAX_TEXT_CHARS", 20_000))
    CORR_INTAKE_MAX_PDF_PAGES = int(os.getenv("CORR_INTAKE_MAX_PDF_PAGES", 40))
    CORR_INTAKE_OCR_ENABLED = os.getenv("CORR_INTAKE_OCR_ENABLED", "1").strip().lower() in {
        "1", "true", "yes", "on"
    }
    CORR_INTAKE_TESSERACT_CMD = os.getenv("CORR_INTAKE_TESSERACT_CMD", "tesseract")
    CORR_INTAKE_OCR_LANGUAGES = os.getenv("CORR_INTAKE_OCR_LANGUAGES", "ara+eng")
    CORR_INTAKE_OCR_MAX_PAGES = int(os.getenv("CORR_INTAKE_OCR_MAX_PAGES", 10))
    CORR_INTAKE_OCR_DPI = int(os.getenv("CORR_INTAKE_OCR_DPI", 200))
    CORR_INTAKE_OCR_TIMEOUT_SECONDS = float(
        os.getenv("CORR_INTAKE_OCR_TIMEOUT_SECONDS", 45)
    )
    CORR_INTAKE_OCR_MAX_IMAGE_PIXELS = int(
        os.getenv("CORR_INTAKE_OCR_MAX_IMAGE_PIXELS", 40_000_000)
    )
    CORR_EMAIL_MAX_ATTACHMENTS = int(os.getenv("CORR_EMAIL_MAX_ATTACHMENTS", 50))
    CORR_EMAIL_MAX_TOTAL_BYTES = int(
        os.getenv("CORR_EMAIL_MAX_TOTAL_BYTES", 50 * 1024 * 1024)
    )
    CORR_EMAIL_MAX_ATTACHMENT_BYTES = int(
        os.getenv("CORR_EMAIL_MAX_ATTACHMENT_BYTES", 50 * 1024 * 1024)
    )

    # The assistant is always available.  Safe public questions may use the
    # external model when configured and reachable; every other case falls
    # back to the local, permission-aware assistant.
    ASSISTANT_AI_ENABLED = os.getenv("ASSISTANT_AI_ENABLED", "1")
    ASSISTANT_OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
    ASSISTANT_OPENAI_MODEL = os.getenv("OPENAI_CHAT_MODEL")
    ASSISTANT_AI_TIMEOUT = float(os.getenv("ASSISTANT_AI_TIMEOUT", "20"))
    # Fail-closed privacy boundary for external AI:
    # - PUBLIC_ONLY (default): external AI receives only short, non-sensitive
    #   general chat; protected/internal requests always remain local.
    # - LOCAL_ONLY: never call an external model.
    # Any unknown value is treated as LOCAL_ONLY by the service.
    ASSISTANT_AI_PRIVACY_MODE = os.getenv("ASSISTANT_AI_PRIVACY_MODE", "PUBLIC_ONLY")
    ASSISTANT_AI_PUBLIC_MAX_CHARS = int(os.getenv("ASSISTANT_AI_PUBLIC_MAX_CHARS", "600"))
    # Public current-events questions can use the hosted web-search tool.  The
    # privacy gate still prevents system, government, or personal data from
    # leaving this server.
    ASSISTANT_AI_WEB_SEARCH_ENABLED = os.getenv("ASSISTANT_AI_WEB_SEARCH_ENABLED", "1")
    ASSISTANT_AI_CONTEXT_CHARS = int(os.getenv("ASSISTANT_AI_CONTEXT_CHARS", "16000"))
    ASSISTANT_AI_MAX_OUTPUT_TOKENS = int(os.getenv("ASSISTANT_AI_MAX_OUTPUT_TOKENS", "1100"))
    ASSISTANT_LOCAL_AI_ENABLED = os.getenv("ASSISTANT_LOCAL_AI_ENABLED", "1")
    ASSISTANT_LOCAL_AI_URL = os.getenv("ASSISTANT_LOCAL_AI_URL", "http://127.0.0.1:11434/api/chat")
    ASSISTANT_LOCAL_AI_MODEL = os.getenv("ASSISTANT_LOCAL_AI_MODEL", "")
    ASSISTANT_LOCAL_AI_TIMEOUT = float(os.getenv("ASSISTANT_LOCAL_AI_TIMEOUT", "60"))
    ASSISTANT_LOCAL_AI_CONTEXT_CHARS = int(os.getenv("ASSISTANT_LOCAL_AI_CONTEXT_CHARS", "12000"))
    ASSISTANT_MAX_MESSAGE_CHARS = int(os.getenv("ASSISTANT_MAX_MESSAGE_CHARS", "2000"))
    ASSISTANT_RATE_LIMIT = int(os.getenv("ASSISTANT_RATE_LIMIT", "20"))
    ASSISTANT_RATE_WINDOW_SECONDS = int(os.getenv("ASSISTANT_RATE_WINDOW_SECONDS", "60"))
    # Follow-up rewriting is review-first. The hosted model is opt-in because
    # the employee-entered accomplishment text may be internal.
    FOLLOWUPS_AI_ENABLED = os.getenv("FOLLOWUPS_AI_ENABLED", "1")
    FOLLOWUPS_AI_EXTERNAL_ENABLED = os.getenv("FOLLOWUPS_AI_EXTERNAL_ENABLED", "0")
    FOLLOWUPS_AI_MODEL = os.getenv("FOLLOWUPS_AI_MODEL") or os.getenv("OPENAI_CHAT_MODEL")
    FOLLOWUPS_AI_TIMEOUT = float(os.getenv("FOLLOWUPS_AI_TIMEOUT", os.getenv("ASSISTANT_AI_TIMEOUT", "20")))
    FOLLOWUPS_AI_MAX_OUTPUT_TOKENS = int(os.getenv("FOLLOWUPS_AI_MAX_OUTPUT_TOKENS", "1800"))
    FOLLOWUPS_AI_MAX_ITEMS = int(os.getenv("FOLLOWUPS_AI_MAX_ITEMS", "40"))
    FOLLOWUPS_AI_MAX_ITEM_CHARS = int(os.getenv("FOLLOWUPS_AI_MAX_ITEM_CHARS", "2400"))
    FOLLOWUPS_AI_MAX_SUGGESTION_CHARS = int(os.getenv("FOLLOWUPS_AI_MAX_SUGGESTION_CHARS", "240"))
    # Aref document analysis is entirely local. Uploaded files are read in
    # memory, bounded before extraction, and never stored or sent externally.
    ASSISTANT_ANALYSIS_MAX_FILE_BYTES = int(
        os.getenv("ASSISTANT_ANALYSIS_MAX_FILE_BYTES", 20 * 1024 * 1024)
    )
    ASSISTANT_ANALYSIS_MAX_TEXT_CHARS = int(
        os.getenv("ASSISTANT_ANALYSIS_MAX_TEXT_CHARS", "60000")
    )
    ASSISTANT_ANALYSIS_MAX_PDF_PAGES = int(
        os.getenv("ASSISTANT_ANALYSIS_MAX_PDF_PAGES", "40")
    )
    ASSISTANT_ANALYSIS_MODEL_CONTEXT_CHARS = int(
        os.getenv("ASSISTANT_ANALYSIS_MODEL_CONTEXT_CHARS", "30000")
    )
    ASSISTANT_ANALYSIS_OCR_ENABLED = os.getenv(
        "ASSISTANT_ANALYSIS_OCR_ENABLED", "1"
    ).strip().lower() in {"1", "true", "yes", "on"}
    ASSISTANT_ANALYSIS_TESSERACT_CMD = os.getenv(
        "ASSISTANT_ANALYSIS_TESSERACT_CMD", "tesseract"
    )
    ASSISTANT_ANALYSIS_OCR_LANGUAGES = os.getenv(
        "ASSISTANT_ANALYSIS_OCR_LANGUAGES", "ara+eng"
    )
    ASSISTANT_ANALYSIS_OCR_MAX_PAGES = int(
        os.getenv("ASSISTANT_ANALYSIS_OCR_MAX_PAGES", "10")
    )
    ASSISTANT_ANALYSIS_OCR_DPI = int(os.getenv("ASSISTANT_ANALYSIS_OCR_DPI", "200"))
    ASSISTANT_ANALYSIS_OCR_TIMEOUT_SECONDS = float(
        os.getenv("ASSISTANT_ANALYSIS_OCR_TIMEOUT_SECONDS", "45")
    )
    ASSISTANT_ANALYSIS_OCR_MAX_IMAGE_PIXELS = int(
        os.getenv("ASSISTANT_ANALYSIS_OCR_MAX_IMAGE_PIXELS", "40000000")
    )
    # Local retrieval over repository source/docs/templates plus admin-only DB
    # schema knowledge. Runtime data continues to use the normal permission gates.
    ASSISTANT_PROJECT_KNOWLEDGE_ENABLED = os.getenv("ASSISTANT_PROJECT_KNOWLEDGE_ENABLED", "1")
    ASSISTANT_INDEX_REFRESH_SECONDS = int(os.getenv("ASSISTANT_INDEX_REFRESH_SECONDS", "300"))
    ASSISTANT_INDEX_MAX_FILE_BYTES = int(os.getenv("ASSISTANT_INDEX_MAX_FILE_BYTES", "1500000"))
    ASSISTANT_INDEX_CHUNK_LINES = int(os.getenv("ASSISTANT_INDEX_CHUNK_LINES", "48"))
    ASSISTANT_INDEX_MAX_RESULTS = int(os.getenv("ASSISTANT_INDEX_MAX_RESULTS", "7"))


class DevConfig(BaseConfig):
    DEBUG = True


class ProdConfig(BaseConfig):
    DEBUG = False
    # A persistent SECRET_KEY should be supplied by the server environment.
    # The generated fallback keeps production mode safe for an initial run,
    # but existing browser sessions will be invalidated after a restart.
    SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_urlsafe(48)
