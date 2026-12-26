"""
Configuration settings, environment variables loader, security helpers, and core data models.
"""

import base64
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
from typing import List, Optional, Set, Tuple, Union

Target = Union[int, str]

BOT_VERSION = "4.1.0"


def env_bool(name: str, default: str = "false") -> bool:
    """Read a boolean from environment variables."""
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: str = "0") -> int:
    """Read an integer from environment variables safely."""
    try:
        return int(os.getenv(name, default).strip())
    except Exception:
        return int(default)


def env_float(name: str, default: str = "0.0") -> float:
    """Read a float from environment variables safely."""
    try:
        return float(os.getenv(name, default).strip())
    except Exception:
        return float(default)


def parse_admin_ids(raw: str) -> Set[int]:
    """Parse comma/space-separated Telegram user IDs into a set of integers."""
    ids: Set[int] = set()
    if not raw:
        return ids
    for token in raw.replace(";", ",").replace(" ", ",").split(","):
        cleaned = token.strip()
        if not cleaned:
            continue
        if cleaned.lstrip("-").isdigit():
            try:
                ids.add(int(cleaned))
            except ValueError:
                continue
    return ids


def resolve_public_base_url(base_hint: str = "") -> str:
    """Resolve the public production domain URL from environment or hints."""
    candidates = [
        os.getenv("PUBLIC_BASE_URL", ""),
        os.getenv("VERCEL_PROJECT_PRODUCTION_URL", ""),
        os.getenv("RAILWAY_STATIC_URL", ""),
        os.getenv("RAILWAY_PUBLIC_DOMAIN", ""),
        os.getenv("RENDER_EXTERNAL_URL", ""),
        os.getenv("RENDER_EXTERNAL_HOSTNAME", ""),
        os.getenv("APP_PUBLIC_URL", ""),
        os.getenv("APP_URL", ""),
        os.getenv("VERCEL_URL", ""),
        base_hint,
    ]
    for raw in candidates:
        value = (raw or "").strip().rstrip("/")
        if not value:
            continue
        if "your-app-domain.com" in value.lower():
            continue
        if value.startswith("http://") or value.startswith("https://"):
            return value
        if "." in value or value.startswith("localhost") or value.startswith("127.0.0.1"):
            if value.startswith("localhost") or value.startswith("127.0.0.1"):
                return f"http://{value}"
            return f"https://{value}"
    return ""


def get_bot_token() -> str:
    """Return configured Telegram bot token."""
    return (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()


# Runtime & Serverless detection
IS_VERCEL = env_bool("VERCEL", "false") or bool(os.getenv("VERCEL_ENV"))
BOT_MODE = os.getenv("BOT_MODE", "webhook" if IS_VERCEL else "polling").strip().lower()
DIRECT_DELIVERY = env_bool("DIRECT_DELIVERY", "true" if (IS_VERCEL or BOT_MODE == "webhook") else "false")


def resolve_db_path() -> str:
    """Resolve writable SQLite database path, falling back to /tmp on read-only serverless filesystems."""
    configured = os.getenv("DB_PATH", "stats.db").strip() or "stats.db"
    if not IS_VERCEL:
        return configured
    try:
        parent = Path(configured).expanduser().resolve().parent
        if parent.exists() and os.access(str(parent), os.W_OK):
            return configured
    except Exception:
        pass
    return "/tmp/mcq_bot_stats.db"


def resolve_webhook_secret(bot_token: str = "") -> str:
    """Return explicit WEBHOOK_SECRET or derive a deterministic URL-safe 48-char secret from bot token."""
    explicit = os.getenv("WEBHOOK_SECRET", "").strip()
    if explicit:
        return explicit
    token = (bot_token or get_bot_token()).strip()
    if not token:
        return ""
    digest = hmac.new(token.encode("utf-8"), b"mcq-bot35-webhook-v3", hashlib.sha256).digest()
    encoded = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return encoded[:48]


def resolve_database_url() -> str:
    """Resolve PostgreSQL connection URL across standard and Vercel Marketplace env var names."""
    ordered_keys = (
        "DATABASE_URL",
        "POSTGRES_URL",
        "POSTGRES_URL_NON_POOLING",
        "POSTGRES_PRISMA_URL",
        "NEON_DATABASE_URL",
        "SUPABASE_DB_URL",
        "STORAGE_POSTGRES_URL",
        "STORAGE_DATABASE_URL",
    )
    for key in ordered_keys:
        val = os.getenv(key, "").strip()
        if val:
            return val
    for key in sorted(os.environ.keys()):
        if key.endswith("_POSTGRES_URL") or key.endswith("_DATABASE_URL"):
            val = (os.environ.get(key) or "").strip()
            low = val.lower()
            if low.startswith("postgres://") or low.startswith("postgresql://"):
                return val
    return ""


def resolve_turso_config() -> Tuple[str, str]:
    """Resolve Turso / LibSQL HTTP URL and auth token from environment variables."""
    url = (
        os.getenv("TURSO_DATABASE_URL")
        or os.getenv("LIBSQL_URL")
        or os.getenv("LIBSQL_DATABASE_URL")
        or ""
    ).strip()
    token = (
        os.getenv("TURSO_AUTH_TOKEN")
        or os.getenv("LIBSQL_AUTH_TOKEN")
        or ""
    ).strip()
    return url, token


# Database & Cloud Persistence
DB_PATH = resolve_db_path()
DATABASE_URL = resolve_database_url()
TURSO_DATABASE_URL, TURSO_AUTH_TOKEN = resolve_turso_config()

# Admin, Security, Quotas & Rate Limits
DEFAULT_OWNER_USER_ID = "1339627053"
OWNER_USER_IDS: Set[int] = parse_admin_ids(os.getenv("OWNER_USER_ID", "") or DEFAULT_OWNER_USER_ID)
ADMIN_USER_IDS: Set[int] = OWNER_USER_IDS | parse_admin_ids(os.getenv("ADMIN_USER_IDS", ""))
ADMIN_SECRET = os.getenv("ADMIN_SECRET", "").strip()
CRON_SECRET = os.getenv("CRON_SECRET", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
DEFAULT_AI_DAILY_QUOTA = max(0, env_int("DEFAULT_AI_DAILY_QUOTA", "30"))
RATE_LIMIT_REQUESTS = max(1, env_int("RATE_LIMIT_REQUESTS", "25"))
RATE_LIMIT_WINDOW = max(5, env_int("RATE_LIMIT_WINDOW", "60"))
AI_REQUEST_TIMEOUT = max(5.0, env_float("AI_REQUEST_TIMEOUT", "25.0"))

# Limits & Queue settings
MAX_QUEUE_SIZE = env_int("MAX_QUEUE_SIZE", "2500")
SEND_INTERVAL = env_float("SEND_INTERVAL", "0.15")
FAST_SEND_INTERVAL = env_float("FAST_SEND_INTERVAL", "0.03")
MAX_CONCURRENT_SEND = env_int("MAX_CONCURRENT_SEND", "8")
MAX_MCQ_BLOCK_LINES = env_int("MAX_MCQ_BLOCK_LINES", "240")
MAX_QUESTION_LENGTH = env_int("MAX_QUESTION_LENGTH", "300")
MAX_OPTION_LENGTH = env_int("MAX_OPTION_LENGTH", "100")
DEFAULT_DELETE_SOURCE = env_bool("DELETE_SOURCE_MESSAGES", "false")

# AI Settings
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "low").strip()
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "").strip()
AI_API_KEY = os.getenv("AI_API_KEY", "").strip() or os.getenv("OPENAI_API_KEY", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash").strip() or "gemini-2.0-flash"
AI_DEFAULT_COUNT = max(1, min(10, env_int("AI_DEFAULT_COUNT", "3")))
AI_MAX_SOURCE_CHARS = env_int("AI_MAX_SOURCE_CHARS", "4000")
QUIZ_CONFIRMATION_MESSAGE = env_bool("QUIZ_CONFIRMATION_MESSAGE", "true")
ENABLE_WEB_PREVIEW = env_bool("ENABLE_WEB_PREVIEW", "true")
AI_OFFLINE_FALLBACK = env_bool("AI_OFFLINE_FALLBACK", "true")
PRESERVE_TARGET_ORDER = env_bool("PRESERVE_TARGET_ORDER", "true")
GROUP_AUTO_PARSE_MCQS = env_bool("GROUP_AUTO_PARSE_MCQS", "true")
AI_BACKEND_FAILURE_COOLDOWN = max(0, env_int("AI_BACKEND_FAILURE_COOLDOWN", "300"))

# Telegram connection settings
CONCURRENT_UPDATES = env_int("CONCURRENT_UPDATES", "64")
GLOBAL_SEND_LIMIT = env_int("GLOBAL_SEND_LIMIT", "100")
LONG_POLL_TIMEOUT = env_int("LONG_POLL_TIMEOUT", "30")

# Public domain for previews & webhooks
PUBLIC_BASE_URL = resolve_public_base_url()
TELEGRAM_BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
PORT = env_int("PORT", "8080")


@dataclass
class UserSettings:
    default_target: Optional[Target] = None
    default_target_title: str = ""
    delete_source: bool = DEFAULT_DELETE_SOURCE
    ai_enabled: bool = True
    ai_model: str = OPENAI_MODEL
    ai_provider: str = "auto"
    ai_count: int = AI_DEFAULT_COUNT
    preferred_language: str = "auto"
    ai_specialty: str = ""
    delivery_mode: str = "rich"
    share_mode: str = "both"
    show_explanation: bool = True
    confirmation_message: bool = QUIZ_CONFIRMATION_MESSAGE
    ai_tool_mode: str = "quiz"
    fun_breaks: bool = False
    fun_interval: int = 6
    fun_style: str = "mixed"
    difficulty: str = "medium"
    exam_instant_explain: bool = True


@dataclass
class SendItem:
    target: Target
    question: str
    options: List[str]
    correct_option: int
    quiz_id: str
    owner_user_id: int
    lang: str
    source_chat_id: Optional[int]
    source_message_id: Optional[int]
    source_chat_type: Optional[str]
    delete_source: bool
    explanation: str
    category: str = ""
