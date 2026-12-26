"""
Database layer built on top of the pluggable multi-backend async storage layer
(PostgreSQL / Turso / SQLite with WAL & stdlib fallback), including safe migrations,
session persistence, webhook deduplication, quotas, group settings, and audit logs.
"""

import asyncio
from datetime import datetime, timezone
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from bot.config import (
    AI_DEFAULT_COUNT,
    DEFAULT_AI_DAILY_QUOTA,
    DEFAULT_DELETE_SOURCE,
    IS_VERCEL,
    OPENAI_MODEL,
    QUIZ_CONFIRMATION_MESSAGE,
    Target,
    UserSettings,
)
from bot.constants import (
    GROUP_SETTINGS_ALLOWED_COLUMNS,
    USER_SETTINGS_ALLOWED_COLUMNS,
)
from bot.storage.base import StorageBackend
from bot.storage.factory import create_storage_backend
from bot.storage.sqlite_backend import SQLiteBackend
from bot.utils.helpers import (
    deserialize_target,
    infer_lang,
    serialize_target,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "4.1.0-v2"
_BOT_CONFIG_CACHE_TTL = 15.0
_bot_config_raw_cache: Optional[Dict[str, str]] = None
_bot_config_loaded_at: float = 0.0


def invalidate_bot_config_cache() -> None:
    """Invalidate the in-memory bot_config TTL cache."""
    global _bot_config_raw_cache, _bot_config_loaded_at
    _bot_config_raw_cache = None
    _bot_config_loaded_at = 0.0


def _default_bot_config() -> Dict[str, str]:
    return {
        "maintenance_mode": "false",
        "maintenance_reason": "",
        "global_ai_enabled": "true",
        "global_group_auto_parse": "true",
        "global_channel_auto_parse": "true",
        "global_protect_content": "false",
        "force_sub_channel": "",
        "notify_owner_new_chat": "true",
        "custom_start_banner": "",
        "custom_help_footer": "",
        "default_signature": "",
        "ai_daily_quota": str(DEFAULT_AI_DAILY_QUOTA),
    }


class DB:
    """Async database singleton managing the active StorageBackend."""

    _backend: Optional[StorageBackend] = None
    _db_path_override: Optional[str] = None
    _initialized: bool = False
    _init_lock: Optional[asyncio.Lock] = None
    _init_lock_loop: Optional[asyncio.AbstractEventLoop] = None
    _last_error: str = ""

    @classmethod
    def get_init_lock(cls) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if cls._init_lock is None or (loop is not None and cls._init_lock_loop is not loop):
            cls._init_lock = asyncio.Lock()
            cls._init_lock_loop = loop
        return cls._init_lock

    @classmethod
    async def backend(cls) -> StorageBackend:
        if cls._backend is None:
            cls._backend = create_storage_backend(cls._db_path_override)
            await cls._backend.connect()
        return cls._backend

    @classmethod
    async def conn(cls) -> Any:
        """Backward-compatible accessor returning underlying SQLite connection or backend wrapper."""
        be = await cls.backend()
        if isinstance(be, SQLiteBackend):
            return await be.raw_connection()
        return be

    @classmethod
    def backend_name(cls) -> str:
        if cls._backend is not None:
            return cls._backend.backend_name
        return create_storage_backend(cls._db_path_override).backend_name

    @classmethod
    def is_persistent(cls) -> bool:
        if cls._backend is not None:
            return cls._backend.is_persistent
        return create_storage_backend(cls._db_path_override).is_persistent

    @classmethod
    def storage_warning(cls) -> str:
        if IS_VERCEL and not cls.is_persistent():
            return "ephemeral_vercel_sqlite"
        return ""

    @classmethod
    async def close(cls) -> None:
        if cls._backend is not None:
            try:
                await cls._backend.close()
            except Exception as exc:
                logger.warning("Error closing DB backend: %s", exc)
            finally:
                cls._backend = None
                cls._initialized = False
                cls._init_lock = None
                cls._init_lock_loop = None
                invalidate_bot_config_cache()
        else:
            cls._initialized = False
            cls._init_lock = None
            cls._init_lock_loop = None
            invalidate_bot_config_cache()

    @classmethod
    async def reset(cls, db_path: Optional[str] = None) -> None:
        """Reset singleton backend (primarily for isolated tests and path switching)."""
        await cls.close()
        cls._db_path_override = db_path
        cls._initialized = False
        cls._init_lock = None
        cls._init_lock_loop = None
        cls._last_error = ""
        invalidate_bot_config_cache()
        try:
            from bot.core.middleware import (
                invalidate_admin_cache,
                invalidate_forcesub_cache,
                invalidate_tracking_caches,
            )
            invalidate_tracking_caches()
            invalidate_admin_cache()
            invalidate_forcesub_cache()
        except Exception:
            pass


def _row_bool(row: Dict[str, Any], key: str, default: bool) -> bool:
    """Convert a DB column value to bool while treating SQL NULL as default."""
    val = row.get(key)
    if val is None:
        return default
    return bool(val)


def _row_int(row: Dict[str, Any], key: str, default: int) -> int:
    """Convert a DB column value to int while treating SQL NULL/empty as default."""
    val = row.get(key)
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


async def ensure_column(be: StorageBackend, table: str, column: str, definition: str) -> None:
    """Ensure a column exists on a table, adding it idempotently if missing."""
    if be.dialect == "postgres":
        row = await be.fetchone(
            "SELECT 1 AS found FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ? AND column_name = ?",
            (table, column),
        )
        if not row:
            await be.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    else:
        rows = await be.fetchall(f"PRAGMA table_info({table})")
        existing = {row["name"] for row in rows}
        if column not in existing:
            await be.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _decode_options(raw_options: Any) -> List[str]:
    if isinstance(raw_options, list):
        return [str(item) for item in raw_options]
    text = str(raw_options or "")
    try:
        parsed = json.loads(text or "[]")
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    except Exception:
        pass
    return [part for part in text.split(":::") if part]


def _quiz_row_to_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "quiz_id": row.get("quiz_id", ""),
        "question": row.get("question") or "",
        "options": _decode_options(row.get("options")),
        "correct_option": int(row.get("correct_option") or 0),
        "explanation": row.get("explanation") or "",
        "category": row.get("category") or "",
        "difficulty": row.get("difficulty") or "medium",
        "times_used": int(row.get("times_used") or 0),
        "user_id": int(row.get("user_id") or 0),
        "created_at": int(row.get("created_at") or 0),
    }


async def init_db(force: bool = False) -> None:
    """Initialize database schema, indexes, and idempotent column migrations once per instance."""
    if DB._initialized and not force:
        return
    async with DB.get_init_lock():
        if DB._initialized and not force:
            return
        await _run_init_db(force=force)


async def _run_init_db(force: bool = False) -> None:
    be = await DB.backend()
    if not force:
        try:
            ver_row = await be.fetchone("SELECT value FROM bot_config WHERE key=?", ("_schema_version",))
            if ver_row and str(ver_row.get("value") or "") == SCHEMA_VERSION:
                DB._initialized = True
                logger.info(
                    "Database schema up to date (version=%s, backend=%s, persistent=%s)",
                    SCHEMA_VERSION,
                    be.backend_name,
                    be.is_persistent,
                )
                return
        except Exception:
            pass
    id_col = "BIGINT" if be.dialect == "postgres" else "INTEGER"
    serial_pk = "BIGSERIAL PRIMARY KEY" if be.dialect == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"

    await be.execute(f"CREATE TABLE IF NOT EXISTS user_stats(user_id {id_col} PRIMARY KEY, sent INTEGER DEFAULT 0)")
    await be.execute(f"CREATE TABLE IF NOT EXISTS channel_stats(chat_id {id_col} PRIMARY KEY, sent INTEGER DEFAULT 0)")
    await be.execute(f"CREATE TABLE IF NOT EXISTS known_channels(chat_id {id_col} PRIMARY KEY, title TEXT)")
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS quizzes("
        f"quiz_id TEXT PRIMARY KEY, "
        f"question TEXT, "
        f"options TEXT, "
        f"correct_option INTEGER, "
        f"user_id {id_col}, "
        f"explanation TEXT DEFAULT '', "
        f"created_at {id_col} DEFAULT 0, "
        f"category TEXT DEFAULT '', "
        f"difficulty TEXT DEFAULT 'medium', "
        f"times_used INTEGER DEFAULT 0)"
    )
    await be.execute(f"CREATE TABLE IF NOT EXISTS default_channels(user_id {id_col} PRIMARY KEY, chat_id {id_col}, title TEXT)")
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS user_settings("
        f"user_id {id_col} PRIMARY KEY, "
        f"default_target TEXT, "
        f"default_target_title TEXT DEFAULT '', "
        f"delete_source INTEGER DEFAULT 0, "
        f"ai_enabled INTEGER DEFAULT 1, "
        f"ai_model TEXT DEFAULT '', "
        f"ai_provider TEXT DEFAULT 'auto', "
        f"ai_count INTEGER DEFAULT 3, "
        f"preferred_language TEXT DEFAULT 'auto', "
        f"ai_specialty TEXT DEFAULT '', "
        f"delivery_mode TEXT DEFAULT 'rich', "
        f"share_mode TEXT DEFAULT 'both', "
        f"show_explanation INTEGER DEFAULT 1, "
        f"confirmation_message INTEGER DEFAULT 1, "
        f"ai_tool_mode TEXT DEFAULT 'quiz', "
        f"fun_breaks INTEGER DEFAULT 0, "
        f"fun_interval INTEGER DEFAULT 6, "
        f"fun_style TEXT DEFAULT 'mixed', "
        f"difficulty TEXT DEFAULT 'medium', "
        f"exam_instant_explain INTEGER DEFAULT 1, "
        f"is_banned INTEGER DEFAULT 0, "
        f"is_vip INTEGER DEFAULT 0, "
        f"display_name TEXT DEFAULT '', "
        f"username TEXT DEFAULT '', "
        f"last_seen {id_col} DEFAULT 0)"
    )
    await be.execute(
        "CREATE TABLE IF NOT EXISTS target_stats("
        "target_id TEXT PRIMARY KEY, "
        "chat_type TEXT DEFAULT '', "
        "title TEXT DEFAULT '', "
        "sent INTEGER DEFAULT 0)"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS exam_results("
        f"id {serial_pk}, "
        f"user_id {id_col}, "
        f"chat_id {id_col}, "
        f"user_name TEXT, "
        f"score INTEGER, "
        f"total INTEGER, "
        f"percentage INTEGER, "
        f"duration INTEGER, "
        f"created_at {id_col})"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS active_sessions("
        f"session_key TEXT PRIMARY KEY, "
        f"kind TEXT, "
        f"user_id {id_col}, "
        f"chat_id {id_col}, "
        f"payload TEXT, "
        f"expires_at {id_col})"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS processed_updates("
        f"update_id {id_col} PRIMARY KEY, "
        f"processed_at {id_col})"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS bot_config("
        f"key TEXT PRIMARY KEY, "
        f"value TEXT, "
        f"updated_at {id_col})"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS ai_usage_daily("
        f"user_id {id_col}, "
        f"day TEXT, "
        f"count INTEGER DEFAULT 0, "
        f"PRIMARY KEY (user_id, day))"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS group_settings("
        f"chat_id {id_col} PRIMARY KEY, "
        f"title TEXT DEFAULT '', "
        f"auto_parse INTEGER DEFAULT 1, "
        f"fun_breaks INTEGER DEFAULT 0, "
        f"fun_interval INTEGER DEFAULT 6, "
        f"fun_style TEXT DEFAULT 'mixed', "
        f"language TEXT DEFAULT 'auto', "
        f"updated_at {id_col} DEFAULT 0)"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS audit_logs("
        f"id {serial_pk}, "
        f"level TEXT, "
        f"event TEXT, "
        f"user_id {id_col} DEFAULT 0, "
        f"details TEXT DEFAULT '', "
        f"created_at {id_col})"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS bot_admins("
        f"user_id {id_col} PRIMARY KEY, "
        f"added_by {id_col} DEFAULT 0, "
        f"note TEXT DEFAULT '', "
        f"created_at {id_col} DEFAULT 0)"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS published_polls("
        f"poll_id TEXT PRIMARY KEY, "
        f"quiz_id TEXT DEFAULT '', "
        f"chat_id {id_col} DEFAULT 0, "
        f"correct_option INTEGER DEFAULT 0, "
        f"question TEXT DEFAULT '', "
        f"created_at {id_col} DEFAULT 0)"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS group_scores("
        f"chat_id {id_col}, "
        f"user_id {id_col}, "
        f"user_name TEXT DEFAULT '', "
        f"correct INTEGER DEFAULT 0, "
        f"total INTEGER DEFAULT 0, "
        f"streak INTEGER DEFAULT 0, "
        f"best_streak INTEGER DEFAULT 0, "
        f"updated_at {id_col} DEFAULT 0, "
        f"PRIMARY KEY (chat_id, user_id))"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS notification_templates("
        f"tpl_id TEXT PRIMARY KEY, "
        f"title TEXT, "
        f"body TEXT, "
        f"button_text TEXT DEFAULT '', "
        f"button_url TEXT DEFAULT '', "
        f"created_by {id_col} DEFAULT 0, "
        f"updated_at {id_col} DEFAULT 0)"
    )
    await be.execute(
        f"CREATE TABLE IF NOT EXISTS broadcast_history("
        f"id {serial_pk}, "
        f"sender_id {id_col} DEFAULT 0, "
        f"audience TEXT DEFAULT '', "
        f"preview TEXT DEFAULT '', "
        f"total_targets INTEGER DEFAULT 0, "
        f"sent_count INTEGER DEFAULT 0, "
        f"failed_count INTEGER DEFAULT 0, "
        f"pinned_count INTEGER DEFAULT 0, "
        f"created_at {id_col} DEFAULT 0)"
    )

    # Idempotent migrations for legacy databases
    migrations = [
        ("quizzes", "explanation", "TEXT DEFAULT ''"),
        ("quizzes", "created_at", f"{id_col} DEFAULT 0"),
        ("quizzes", "category", "TEXT DEFAULT ''"),
        ("quizzes", "difficulty", "TEXT DEFAULT 'medium'"),
        ("quizzes", "times_used", "INTEGER DEFAULT 0"),
        ("user_settings", "ai_provider", "TEXT DEFAULT 'auto'"),
        ("user_settings", "preferred_language", "TEXT DEFAULT 'auto'"),
        ("user_settings", "ai_specialty", "TEXT DEFAULT ''"),
        ("user_settings", "delivery_mode", "TEXT DEFAULT 'rich'"),
        ("user_settings", "share_mode", "TEXT DEFAULT 'both'"),
        ("user_settings", "show_explanation", "INTEGER DEFAULT 1"),
        ("user_settings", "confirmation_message", "INTEGER DEFAULT 1"),
        ("user_settings", "ai_tool_mode", "TEXT DEFAULT 'quiz'"),
        ("user_settings", "fun_breaks", "INTEGER DEFAULT 0"),
        ("user_settings", "fun_interval", "INTEGER DEFAULT 6"),
        ("user_settings", "fun_style", "TEXT DEFAULT 'mixed'"),
        ("user_settings", "difficulty", "TEXT DEFAULT 'medium'"),
        ("user_settings", "exam_instant_explain", "INTEGER DEFAULT 1"),
        ("user_settings", "is_banned", "INTEGER DEFAULT 0"),
        ("user_settings", "is_vip", "INTEGER DEFAULT 0"),
        ("user_settings", "display_name", "TEXT DEFAULT ''"),
        ("user_settings", "username", "TEXT DEFAULT ''"),
        ("user_settings", "last_seen", f"{id_col} DEFAULT 0"),
        ("known_channels", "chat_type", "TEXT DEFAULT ''"),
        ("known_channels", "username", "TEXT DEFAULT ''"),
        ("known_channels", "is_active", "INTEGER DEFAULT 1"),
        ("known_channels", "updated_at", f"{id_col} DEFAULT 0"),
        ("group_settings", "chat_type", "TEXT DEFAULT 'group'"),
        ("group_settings", "username", "TEXT DEFAULT ''"),
        ("group_settings", "enabled", "INTEGER DEFAULT 1"),
        ("group_settings", "auto_delete_source", "INTEGER DEFAULT 0"),
        ("group_settings", "show_buttons", "INTEGER DEFAULT 1"),
        ("group_settings", "anonymous_polls", "INTEGER DEFAULT 0"),
        ("group_settings", "poll_timer", "INTEGER DEFAULT 0"),
        ("group_settings", "quiz_cooldown", "INTEGER DEFAULT 0"),
        ("group_settings", "protect_content", "INTEGER DEFAULT 0"),
        ("group_settings", "admin_only", "INTEGER DEFAULT 0"),
        ("group_settings", "welcome_enabled", "INTEGER DEFAULT 1"),
        ("group_settings", "signature", "TEXT DEFAULT ''"),
        ("group_settings", "is_active", "INTEGER DEFAULT 1"),
        ("bot_admins", "permissions", 'TEXT DEFAULT \'["users","chats","broadcast","bank","system"]\''),
    ]
    if be.dialect == "postgres":
        col_rows = await be.fetchall(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema()"
        )
        existing_cols = {(str(r["table_name"]), str(r["column_name"])) for r in col_rows}
    else:
        existing_cols = set()
        for tbl in dict.fromkeys(t for t, _, _ in migrations):
            rows = await be.fetchall(f"PRAGMA table_info({tbl})")
            for r in rows:
                existing_cols.add((tbl, str(r["name"])))

    for table, col, defn in migrations:
        if (table, col) not in existing_cols:
            await be.execute(f"ALTER TABLE {table} ADD COLUMN {col} {defn}")
            existing_cols.add((table, col))

    # Performance indexes
    index_sqls = [
        "CREATE INDEX IF NOT EXISTS idx_quizzes_user_created ON quizzes(user_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_quizzes_category ON quizzes(category)",
        "CREATE INDEX IF NOT EXISTS idx_exam_results_chat_pct ON exam_results(chat_id, percentage)",
        "CREATE INDEX IF NOT EXISTS idx_exam_results_user ON exam_results(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_expires ON active_sessions(expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_processed_updates_at ON processed_updates(processed_at)",
        "CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_published_polls_created ON published_polls(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_group_scores_chat_correct ON group_scores(chat_id, correct)",
        "CREATE INDEX IF NOT EXISTS idx_group_settings_active ON group_settings(is_active, chat_type)",
        "CREATE INDEX IF NOT EXISTS idx_broadcast_history_created ON broadcast_history(created_at)",
    ]
    for stmt in index_sqls:
        await be.execute(stmt)

    # Backfill negative chat IDs present in group_settings but missing from known_channels
    if be.dialect == "postgres":
        await be.execute(
            "INSERT INTO known_channels(chat_id, title, chat_type, username, is_active, updated_at) "
            "SELECT chat_id, COALESCE(title, ''), COALESCE(NULLIF(chat_type, ''), 'group'), "
            "COALESCE(username, ''), COALESCE(is_active, 1), COALESCE(updated_at, 0) "
            "FROM group_settings WHERE chat_id < 0 "
            "ON CONFLICT (chat_id) DO NOTHING"
        )
    else:
        await be.execute(
            "INSERT OR IGNORE INTO known_channels(chat_id, title, chat_type, username, is_active, updated_at) "
            "SELECT chat_id, COALESCE(title, ''), COALESCE(NULLIF(chat_type, ''), 'group'), "
            "COALESCE(username, ''), COALESCE(is_active, 1), COALESCE(updated_at, 0) "
            "FROM group_settings WHERE chat_id < 0"
        )

    now = int(time.time())
    if be.dialect == "postgres":
        await be.execute(
            "INSERT INTO bot_config(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=EXCLUDED.updated_at",
            ("_schema_version", SCHEMA_VERSION, now),
        )
    else:
        await be.execute(
            "INSERT OR REPLACE INTO bot_config(key, value, updated_at) VALUES (?, ?, ?)",
            ("_schema_version", SCHEMA_VERSION, now),
        )
    invalidate_bot_config_cache()
    await be.commit()
    DB._initialized = True
    logger.info("Database initialized (backend=%s, persistent=%s, version=%s)", be.backend_name, be.is_persistent, SCHEMA_VERSION)


async def get_user_settings(user_id: int) -> UserSettings:
    """Fetch user settings, inserting defaults if not existing."""
    be = await DB.backend()
    row = await be.fetchone("SELECT * FROM user_settings WHERE user_id=?", (user_id,))
    if row is None:
        legacy = await be.fetchone("SELECT chat_id, title FROM default_channels WHERE user_id=?", (user_id,))
        default_target = legacy["chat_id"] if legacy else None
        default_title = legacy["title"] if legacy else ""
        if be.dialect == "postgres":
            await be.execute(
                "INSERT INTO user_settings("
                "user_id, default_target, default_target_title, delete_source, ai_enabled, ai_model, ai_provider, "
                "ai_count, preferred_language, ai_specialty, delivery_mode, share_mode, show_explanation, "
                "confirmation_message, ai_tool_mode, fun_breaks, fun_interval, fun_style, difficulty, exam_instant_explain"
                ") VALUES (?, ?, ?, ?, 1, ?, 'auto', ?, 'auto', '', 'rich', 'both', 1, ?, 'quiz', 0, 6, 'mixed', 'medium', 1) "
                "ON CONFLICT (user_id) DO NOTHING",
                (
                    user_id,
                    serialize_target(default_target),
                    default_title,
                    1 if DEFAULT_DELETE_SOURCE else 0,
                    OPENAI_MODEL,
                    AI_DEFAULT_COUNT,
                    1 if QUIZ_CONFIRMATION_MESSAGE else 0,
                ),
            )
        else:
            await be.execute(
                "INSERT OR IGNORE INTO user_settings("
                "user_id, default_target, default_target_title, delete_source, ai_enabled, ai_model, ai_provider, "
                "ai_count, preferred_language, ai_specialty, delivery_mode, share_mode, show_explanation, "
                "confirmation_message, ai_tool_mode, fun_breaks, fun_interval, fun_style, difficulty, exam_instant_explain"
                ") VALUES (?, ?, ?, ?, 1, ?, 'auto', ?, 'auto', '', 'rich', 'both', 1, ?, 'quiz', 0, 6, 'mixed', 'medium', 1)",
                (
                    user_id,
                    serialize_target(default_target),
                    default_title,
                    1 if DEFAULT_DELETE_SOURCE else 0,
                    OPENAI_MODEL,
                    AI_DEFAULT_COUNT,
                    1 if QUIZ_CONFIRMATION_MESSAGE else 0,
                ),
            )
        await be.commit()
        row = await be.fetchone("SELECT * FROM user_settings WHERE user_id=?", (user_id,))
        if row is None:
            return UserSettings()

    return UserSettings(
        default_target=deserialize_target(row.get("default_target")),
        default_target_title=row.get("default_target_title") or "",
        delete_source=_row_bool(row, "delete_source", DEFAULT_DELETE_SOURCE),
        ai_enabled=_row_bool(row, "ai_enabled", True),
        ai_model=(row.get("ai_model") or OPENAI_MODEL).strip() or OPENAI_MODEL,
        ai_provider=(row.get("ai_provider") or "auto").strip().lower() or "auto",
        ai_count=max(1, min(10, _row_int(row, "ai_count", AI_DEFAULT_COUNT))),
        preferred_language=(row.get("preferred_language") or "auto").strip().lower() or "auto",
        ai_specialty=(row.get("ai_specialty") or "").strip(),
        delivery_mode=(row.get("delivery_mode") or "rich").strip().lower() or "rich",
        share_mode=(row.get("share_mode") or "both").strip().lower() or "both",
        show_explanation=_row_bool(row, "show_explanation", True),
        confirmation_message=_row_bool(row, "confirmation_message", QUIZ_CONFIRMATION_MESSAGE),
        ai_tool_mode=(row.get("ai_tool_mode") or "quiz").strip().lower() or "quiz",
        fun_breaks=_row_bool(row, "fun_breaks", False),
        fun_interval=max(1, min(30, _row_int(row, "fun_interval", 6))),
        fun_style=(row.get("fun_style") or "mixed").strip().lower() or "mixed",
        difficulty=(row.get("difficulty") or "medium").strip().lower() or "medium",
        exam_instant_explain=_row_bool(row, "exam_instant_explain", True),
    )


async def update_user_settings(user_id: int, **kwargs: Any) -> UserSettings:
    """Update allowlisted user settings safely and return the updated object."""
    for key in kwargs:
        if key not in USER_SETTINGS_ALLOWED_COLUMNS:
            raise ValueError(f"Disallowed user_settings column: {key}")

    await get_user_settings(user_id)
    fields: List[str] = []
    values: List[Any] = []
    for key, value in kwargs.items():
        if key == "default_target":
            fields.append("default_target=?")
            values.append(serialize_target(value))
        elif isinstance(value, bool):
            fields.append(f"{key}=?")
            values.append(1 if value else 0)
        else:
            fields.append(f"{key}=?")
            values.append(value)

    if fields:
        values.append(user_id)
        be = await DB.backend()
        await be.execute(f"UPDATE user_settings SET {', '.join(fields)} WHERE user_id=?", tuple(values))
        await be.commit()
    return await get_user_settings(user_id)


async def save_quiz(
    quiz_id: str,
    question: str,
    options: List[str],
    correct_option: int,
    user_id: int,
    explanation: str = "",
    category: str = "",
    difficulty: str = "medium",
) -> None:
    """Store or update a quiz question and metadata in the database."""
    be = await DB.backend()
    opts_json = json.dumps(options, ensure_ascii=False)
    now = int(time.time())
    if be.dialect == "postgres":
        await be.execute(
            "INSERT INTO quizzes(quiz_id, question, options, correct_option, user_id, explanation, created_at, category, difficulty) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (quiz_id) DO UPDATE SET "
            "question=EXCLUDED.question, options=EXCLUDED.options, correct_option=EXCLUDED.correct_option, "
            "user_id=EXCLUDED.user_id, explanation=EXCLUDED.explanation, created_at=EXCLUDED.created_at, "
            "category=EXCLUDED.category, difficulty=EXCLUDED.difficulty",
            (quiz_id, question, opts_json, correct_option, user_id, explanation, now, category.strip(), difficulty.strip() or "medium"),
        )
    else:
        await be.execute(
            "INSERT OR REPLACE INTO quizzes(quiz_id, question, options, correct_option, user_id, explanation, created_at, category, difficulty, times_used) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE((SELECT times_used FROM quizzes WHERE quiz_id=?), 0))",
            (quiz_id, question, opts_json, correct_option, user_id, explanation, now, category.strip(), difficulty.strip() or "medium", quiz_id),
        )
    await be.commit()


async def fetch_quiz(quiz_id: str) -> Optional[Tuple[str, List[str], int, str, int]]:
    """Fetch single quiz tuple (question, options, correct_option, explanation, user_id)."""
    be = await DB.backend()
    row = await be.fetchone(
        "SELECT question, options, correct_option, explanation, user_id FROM quizzes WHERE quiz_id=?",
        (quiz_id,),
    )
    if row is None:
        return None
    return (
        row.get("question") or "",
        _decode_options(row.get("options")),
        int(row.get("correct_option") or 0),
        row.get("explanation") or "",
        int(row.get("user_id") or 0),
    )


async def delete_quiz(quiz_id: str, user_id: Optional[int] = None, is_admin: bool = False) -> bool:
    """Delete a quiz if owned by user_id or if is_admin=True."""
    be = await DB.backend()
    row = await be.fetchone("SELECT quiz_id, user_id FROM quizzes WHERE quiz_id=?", (quiz_id,))
    if row is None:
        return False
    owner = int(row.get("user_id") or 0)
    if not is_admin and user_id is not None and owner != user_id:
        return False
    await be.execute("DELETE FROM quizzes WHERE quiz_id=?", (quiz_id,))
    await be.commit()
    return True


async def fetch_user_quizzes(user_id: Optional[int] = None, limit: int = 100) -> List[Dict[str, Any]]:
    """Fetch recent quizzes created by user (or all if user_id is None)."""
    be = await DB.backend()
    if user_id:
        rows = await be.fetchall(
            "SELECT quiz_id, question, options, correct_option, explanation, category, difficulty, times_used, user_id, created_at "
            "FROM quizzes WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        )
    else:
        rows = await be.fetchall(
            "SELECT quiz_id, question, options, correct_option, explanation, category, difficulty, times_used, user_id, created_at "
            "FROM quizzes ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
    return [_quiz_row_to_dict(r) for r in rows]


async def fetch_quizzes_paginated(
    user_id: Optional[int] = None,
    category: str = "",
    query: str = "",
    page: int = 1,
    per_page: int = 6,
) -> Tuple[List[Dict[str, Any]], int]:
    """Fetch paginated quizzes with optional owner, category, and keyword filters."""
    be = await DB.backend()
    clauses: List[str] = []
    params: List[Any] = []
    if user_id:
        clauses.append("user_id=?")
        params.append(user_id)
    if category and category.strip():
        clauses.append("LOWER(category)=LOWER(?)")
        params.append(category.strip())
    if query and query.strip():
        pattern = f"%{query.strip()}%"
        clauses.append("(LOWER(question) LIKE LOWER(?) OR LOWER(explanation) LIKE LOWER(?) OR LOWER(category) LIKE LOWER(?))")
        params.extend([pattern, pattern, pattern])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    count_row = await be.fetchone(f"SELECT COUNT(*) AS cnt FROM quizzes {where_sql}", tuple(params))
    total = int(count_row["cnt"]) if count_row else 0

    page = max(1, int(page))
    per_page = max(1, min(50, int(per_page)))
    offset = (page - 1) * per_page

    rows = await be.fetchall(
        f"SELECT quiz_id, question, options, correct_option, explanation, category, difficulty, times_used, user_id, created_at "
        f"FROM quizzes {where_sql} ORDER BY created_at DESC LIMIT ? OFFSET ?",
        tuple(params + [per_page, offset]),
    )
    return [_quiz_row_to_dict(r) for r in rows], total


async def list_categories(user_id: Optional[int] = None, limit: int = 12) -> List[Tuple[str, int]]:
    """Return list of (category, count) ordered by frequency."""
    be = await DB.backend()
    if user_id:
        rows = await be.fetchall(
            "SELECT category, COUNT(*) AS cnt FROM quizzes "
            "WHERE user_id=? AND category IS NOT NULL AND category != '' "
            "GROUP BY category ORDER BY cnt DESC LIMIT ?",
            (user_id, limit),
        )
    else:
        rows = await be.fetchall(
            "SELECT category, COUNT(*) AS cnt FROM quizzes "
            "WHERE category IS NOT NULL AND category != '' "
            "GROUP BY category ORDER BY cnt DESC LIMIT ?",
            (limit,),
        )
    return [(str(r["category"]), int(r["cnt"])) for r in rows]


async def fetch_random_quiz(category: str = "") -> Optional[Dict[str, Any]]:
    """Fetch a single random quiz."""
    items = await fetch_random_quizzes(limit=1, category=category)
    return items[0] if items else None


async def fetch_random_quizzes(
    limit: int = 10,
    user_id: Optional[int] = None,
    category: str = "",
) -> List[Dict[str, Any]]:
    """Fetch random quizzes for exams and web testing."""
    be = await DB.backend()
    clauses: List[str] = []
    params: List[Any] = []
    if user_id:
        clauses.append("user_id=?")
        params.append(user_id)
    if category and category.strip():
        clauses.append("LOWER(category)=LOWER(?)")
        params.append(category.strip())
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await be.fetchall(
        f"SELECT quiz_id, question, options, correct_option, explanation, category, difficulty, times_used, user_id, created_at "
        f"FROM quizzes {where_sql} ORDER BY RANDOM() LIMIT ?",
        tuple(params + [max(1, min(50, int(limit)))]),
    )
    return [_quiz_row_to_dict(r) for r in rows]


async def increment_quiz_usage(quiz_id: str) -> None:
    """Increment times_used counter for a quiz."""
    be = await DB.backend()
    await be.execute("UPDATE quizzes SET times_used = COALESCE(times_used, 0) + 1 WHERE quiz_id=?", (quiz_id,))
    await be.commit()


async def record_stats(user_id: int, target: Target, chat_type: str, title: str) -> None:
    """Record usage counters for user, target, and channels."""
    be = await DB.backend()
    now = int(time.time())
    if user_id and int(user_id) > 0:
        uid = int(user_id)
        await be.execute(
            "INSERT INTO user_settings("
            "user_id, default_target, default_target_title, delete_source, ai_enabled, ai_model, ai_provider, "
            "ai_count, preferred_language, ai_specialty, delivery_mode, share_mode, show_explanation, "
            "confirmation_message, ai_tool_mode, fun_breaks, fun_interval, fun_style, difficulty, exam_instant_explain, last_seen"
            ") VALUES (?, NULL, '', ?, 1, ?, 'auto', ?, 'auto', '', 'rich', 'both', 1, ?, 'quiz', 0, 6, 'mixed', 'medium', 1, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "last_seen = CASE WHEN COALESCE(user_settings.last_seen, 0) = 0 THEN EXCLUDED.last_seen ELSE user_settings.last_seen END",
            (
                uid,
                1 if DEFAULT_DELETE_SOURCE else 0,
                OPENAI_MODEL,
                AI_DEFAULT_COUNT,
                1 if QUIZ_CONFIRMATION_MESSAGE else 0,
                now,
            ),
        )
        await be.execute(
            "INSERT INTO user_stats(user_id, sent) VALUES(?, 1) "
            "ON CONFLICT(user_id) DO UPDATE SET sent=user_stats.sent+1",
            (uid,),
        )
    target_key = serialize_target(target)
    if target_key:
        await be.execute(
            "INSERT INTO target_stats(target_id, chat_type, title, sent) VALUES(?, ?, ?, 1) "
            "ON CONFLICT(target_id) DO UPDATE SET sent=target_stats.sent+1, "
            "chat_type=COALESCE(NULLIF(excluded.chat_type, ''), target_stats.chat_type), "
            "title=COALESCE(NULLIF(excluded.title, ''), target_stats.title)",
            (target_key, chat_type, title),
        )
    if isinstance(target, int) and target < 0:
        await be.execute(
            "INSERT INTO channel_stats(chat_id, sent) VALUES(?, 1) "
            "ON CONFLICT(chat_id) DO UPDATE SET sent=channel_stats.sent+1",
            (target,),
        )
        await upsert_known_chat(target, title=title, chat_type=chat_type, is_active=True)
    await be.commit()


async def resolve_user_lang(user_id: int, user_language_code: Optional[str] = None, text: str = "") -> str:
    """Resolve preferred language for user with fallback to message text."""
    if not user_id:
        return infer_lang(user_language_code, text)
    settings = await get_user_settings(user_id)
    if settings.preferred_language in {"ar", "en"}:
        return settings.preferred_language
    return infer_lang(user_language_code, text)


async def save_exam_result(
    user_id: int,
    chat_id: int,
    user_name: str,
    score: int,
    total: int,
    percentage: int,
    duration: int,
) -> None:
    """Save an interactive exam result into database."""
    be = await DB.backend()
    await be.execute(
        "INSERT INTO exam_results(user_id, chat_id, user_name, score, total, percentage, duration, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, chat_id, user_name or f"User_{user_id}", score, total, percentage, duration, int(time.time())),
    )
    await be.commit()
    if user_id and int(user_id) > 0:
        await touch_user(int(user_id), display_name=(user_name or "").strip())


async def fetch_leaderboard(chat_id: Optional[int] = None, limit: int = 10) -> List[Dict[str, Any]]:
    """Fetch top exam scores overall or for a specific group chat."""
    be = await DB.backend()
    if chat_id:
        rows = await be.fetchall(
            "SELECT user_name, score, total, percentage, duration, created_at "
            "FROM exam_results WHERE chat_id=? "
            "ORDER BY percentage DESC, duration ASC, created_at DESC LIMIT ?",
            (chat_id, limit),
        )
    else:
        rows = await be.fetchall(
            "SELECT user_name, score, total, percentage, duration, created_at "
            "FROM exam_results "
            "ORDER BY percentage DESC, duration ASC, created_at DESC LIMIT ?",
            (limit,),
        )
    return rows


async def search_quizzes(query: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Search stored quizzes by keyword."""
    be = await DB.backend()
    pattern = f"%{query.strip()}%"
    rows = await be.fetchall(
        "SELECT quiz_id, question, options, correct_option, explanation, category, difficulty, times_used, user_id, created_at "
        "FROM quizzes WHERE LOWER(question) LIKE LOWER(?) OR LOWER(explanation) LIKE LOWER(?) OR LOWER(category) LIKE LOWER(?) "
        "ORDER BY created_at DESC LIMIT ?",
        (pattern, pattern, pattern, limit),
    )
    return [_quiz_row_to_dict(r) for r in rows]


async def fetch_user_exam_stats(user_id: int) -> Dict[str, Any]:
    """Fetch rich aggregated exam statistics for a specific user."""
    be = await DB.backend()
    row = await be.fetchone(
        "SELECT COUNT(*) AS total_exams, "
        "COALESCE(AVG(percentage), 0) AS avg_score, "
        "COALESCE(MAX(percentage), 0) AS best_score, "
        "COALESCE(MIN(duration), 0) AS best_time, "
        "COALESCE(SUM(score), 0) AS total_correct, "
        "COALESCE(SUM(total), 0) AS total_questions "
        "FROM exam_results WHERE user_id=?",
        (user_id,),
    )
    if not row or int(row.get("total_exams") or 0) == 0:
        return {
            "total_exams": 0,
            "avg_score": 0,
            "best_score": 0,
            "best_time": 0,
            "total_correct": 0,
            "total_questions": 0,
            "rank": "🌱 مبتدئ (Beginner)",
        }

    avg = round(float(row["avg_score"] or 0))
    best = round(float(row["best_score"] or 0))
    count = int(row["total_exams"] or 0)
    if avg >= 90 and count >= 5:
        rank = "👑 أسطوري (Grandmaster)"
    elif avg >= 80:
        rank = "🥇 متقدم (Master)"
    elif avg >= 65:
        rank = "🥈 كفء (Skilled)"
    elif avg >= 50:
        rank = "🥉 مجتاز (Pass)"
    else:
        rank = "🌱 متدرب (Apprentice)"

    return {
        "total_exams": count,
        "avg_score": avg,
        "best_score": best,
        "best_time": int(row["best_time"] or 0),
        "total_correct": int(row["total_correct"] or 0),
        "total_questions": int(row["total_questions"] or 0),
        "rank": rank,
    }


# ---------------- Serverless Session Persistence ---------------- #

async def save_session(
    session_key: str,
    kind: str,
    user_id: int,
    chat_id: int,
    payload: Dict[str, Any],
    ttl_seconds: int = 3600,
) -> None:
    """Persist an interactive session (exam/wizard) with TTL expiration."""
    be = await DB.backend()
    expires_at = int(time.time()) + max(30, int(ttl_seconds))
    encoded = json.dumps(payload, ensure_ascii=False)
    if be.dialect == "postgres":
        await be.execute(
            "INSERT INTO active_sessions(session_key, kind, user_id, chat_id, payload, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (session_key) DO UPDATE SET "
            "kind=EXCLUDED.kind, user_id=EXCLUDED.user_id, chat_id=EXCLUDED.chat_id, "
            "payload=EXCLUDED.payload, expires_at=EXCLUDED.expires_at",
            (session_key, kind, user_id, chat_id, encoded, expires_at),
        )
    else:
        await be.execute(
            "INSERT OR REPLACE INTO active_sessions(session_key, kind, user_id, chat_id, payload, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_key, kind, user_id, chat_id, encoded, expires_at),
        )
    await be.commit()


async def load_session(session_key: str) -> Optional[Dict[str, Any]]:
    """Load an active session if it exists and has not expired."""
    be = await DB.backend()
    row = await be.fetchone(
        "SELECT payload, expires_at FROM active_sessions WHERE session_key=?",
        (session_key,),
    )
    if not row:
        return None
    if int(row.get("expires_at") or 0) <= int(time.time()):
        await delete_session(session_key)
        return None
    try:
        data = json.loads(row.get("payload") or "{}")
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def delete_session(session_key: str) -> None:
    """Remove an active session from storage."""
    be = await DB.backend()
    await be.execute("DELETE FROM active_sessions WHERE session_key=?", (session_key,))
    await be.commit()


# ---------------- Webhook Update Deduplication ---------------- #

async def claim_update_id(update_id: int) -> bool:
    """Claim a Telegram update_id atomically. Returns True if newly claimed, False if duplicate."""
    be = await DB.backend()
    now = int(time.time())
    if be.dialect == "postgres":
        row = await be.fetchone(
            "INSERT INTO processed_updates(update_id, processed_at) VALUES (?, ?) "
            "ON CONFLICT (update_id) DO NOTHING RETURNING update_id",
            (int(update_id), now),
        )
        await be.commit()
        return row is not None
    cur = await be.execute(
        "INSERT OR IGNORE INTO processed_updates(update_id, processed_at) VALUES (?, ?)",
        (int(update_id), now),
    )
    await be.commit()
    rowcount = getattr(cur, "rowcount", None)
    if rowcount is not None and rowcount >= 0:
        return rowcount > 0
    # Turso pipeline fallback: check affected_row_count if returned as dict
    if isinstance(cur, dict) and "affected_row_count" in cur:
        return int(cur["affected_row_count"]) > 0
    return True


# ---------------- Global Bot Configuration ---------------- #

async def _load_bot_config_raw() -> Dict[str, str]:
    """Load non-internal bot_config keys with a short in-memory TTL cache."""
    global _bot_config_raw_cache, _bot_config_loaded_at
    now_mono = time.monotonic()
    if _bot_config_raw_cache is not None and (now_mono - _bot_config_loaded_at) < _BOT_CONFIG_CACHE_TTL:
        return _bot_config_raw_cache
    be = await DB.backend()
    rows = await be.fetchall("SELECT key, value FROM bot_config")
    data: Dict[str, str] = {}
    for row in rows:
        k = str(row["key"])
        if not k.startswith("_"):
            data[k] = str(row["value"] or "")
    _bot_config_raw_cache = data
    _bot_config_loaded_at = now_mono
    return data


async def get_bot_config(key: str, default: Optional[str] = None) -> Optional[str]:
    """Read a global configuration value from bot_config (cached for 15s for public keys)."""
    if key.startswith("_"):
        be = await DB.backend()
        row = await be.fetchone("SELECT value FROM bot_config WHERE key=?", (key,))
        if not row:
            return default
        return row.get("value")
    raw = await _load_bot_config_raw()
    return raw[key] if key in raw else default


async def set_bot_config(key: str, value: Any) -> None:
    """Persist a global configuration value into bot_config and invalidate cache."""
    be = await DB.backend()
    now = int(time.time())
    str_val = "true" if value is True else ("false" if value is False else str(value))
    if be.dialect == "postgres":
        await be.execute(
            "INSERT INTO bot_config(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=EXCLUDED.updated_at",
            (key, str_val, now),
        )
    else:
        await be.execute(
            "INSERT OR REPLACE INTO bot_config(key, value, updated_at) VALUES (?, ?, ?)",
            (key, str_val, now),
        )
    await be.commit()
    invalidate_bot_config_cache()


async def get_all_bot_config() -> Dict[str, str]:
    """Return all global bot config key/value pairs with sensible defaults."""
    raw = await _load_bot_config_raw()
    cfg = _default_bot_config()
    for k, v in raw.items():
        cfg[k] = str(v or "")
    return cfg


# ---------------- User Tracking, Moderation & Quotas ---------------- #

async def touch_user(user_id: int, display_name: str = "", username: str = "") -> None:
    """Ensure user row exists and update last_seen/display info in a single UPSERT."""
    if not user_id:
        return
    be = await DB.backend()
    now = int(time.time())
    safe_name = display_name.strip()[:120]
    safe_user = username.strip()[:64]
    await be.execute(
        "INSERT INTO user_settings("
        "user_id, default_target, default_target_title, delete_source, ai_enabled, ai_model, ai_provider, "
        "ai_count, preferred_language, ai_specialty, delivery_mode, share_mode, show_explanation, "
        "confirmation_message, ai_tool_mode, fun_breaks, fun_interval, fun_style, difficulty, exam_instant_explain, "
        "display_name, username, last_seen"
        ") VALUES (?, NULL, '', ?, 1, ?, 'auto', ?, 'auto', '', 'rich', 'both', 1, ?, 'quiz', 0, 6, 'mixed', 'medium', 1, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET "
        "last_seen=EXCLUDED.last_seen, "
        "display_name=COALESCE(NULLIF(EXCLUDED.display_name, ''), user_settings.display_name), "
        "username=COALESCE(NULLIF(EXCLUDED.username, ''), user_settings.username)",
        (
            int(user_id),
            1 if DEFAULT_DELETE_SOURCE else 0,
            OPENAI_MODEL,
            AI_DEFAULT_COUNT,
            1 if QUIZ_CONFIRMATION_MESSAGE else 0,
            safe_name,
            safe_user,
            now,
        ),
    )
    await be.commit()


async def get_user_guard_flags(user_id: int) -> Tuple[bool, bool]:
    """Return (is_banned, is_vip) for a user in a single query."""
    if not user_id:
        return False, False
    be = await DB.backend()
    row = await be.fetchone("SELECT is_banned, is_vip FROM user_settings WHERE user_id=?", (int(user_id),))
    if not row:
        return False, False
    return bool(row.get("is_banned")), bool(row.get("is_vip"))


async def set_user_ban(user_id: int, banned: bool) -> None:
    await update_user_settings(user_id, is_banned=bool(banned))


async def is_user_banned(user_id: int) -> bool:
    if not user_id:
        return False
    be = await DB.backend()
    row = await be.fetchone("SELECT is_banned FROM user_settings WHERE user_id=?", (user_id,))
    return bool(row and row.get("is_banned"))


async def set_user_vip(user_id: int, vip: bool) -> None:
    await update_user_settings(user_id, is_vip=bool(vip))


async def is_user_vip(user_id: int) -> bool:
    if not user_id:
        return False
    be = await DB.backend()
    row = await be.fetchone("SELECT is_vip FROM user_settings WHERE user_id=?", (user_id,))
    return bool(row and row.get("is_vip"))


async def check_and_consume_ai_quota(user_id: int, is_admin_or_vip: bool = False) -> Tuple[bool, int, int]:
    """Check and increment a user's daily AI quota. Returns (allowed, used, limit)."""
    quota_raw = await get_bot_config("ai_daily_quota", str(DEFAULT_AI_DAILY_QUOTA))
    try:
        limit = max(0, int(quota_raw or 0))
    except ValueError:
        limit = DEFAULT_AI_DAILY_QUOTA

    if is_admin_or_vip or limit == 0 or not user_id:
        return True, 0, limit

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    be = await DB.backend()
    row = await be.fetchone("SELECT count FROM ai_usage_daily WHERE user_id=? AND day=?", (user_id, day))
    used = int(row["count"]) if row else 0
    if used >= limit:
        return False, used, limit

    await be.execute(
        "INSERT INTO ai_usage_daily(user_id, day, count) VALUES (?, ?, 1) "
        "ON CONFLICT(user_id, day) DO UPDATE SET count=ai_usage_daily.count+1",
        (user_id, day),
    )
    await be.commit()
    return True, used + 1, limit


async def list_users(limit: int = 25, offset: int = 0) -> List[Dict[str, Any]]:
    """List users ordered by most recent activity."""
    be = await DB.backend()
    return await be.fetchall(
        "SELECT us.user_id, us.display_name, us.username, us.preferred_language, "
        "us.is_banned, us.is_vip, us.ai_enabled, us.last_seen, "
        "COALESCE(st.sent, 0) AS sent "
        "FROM user_settings us "
        "LEFT JOIN user_stats st ON us.user_id = st.user_id "
        "ORDER BY us.last_seen DESC, us.user_id DESC LIMIT ? OFFSET ?",
        (max(1, min(500, int(limit))), max(0, int(offset))),
    )


async def count_users() -> int:
    """Return total tracked user count."""
    be = await DB.backend()
    row = await be.fetchone("SELECT COUNT(*) AS cnt FROM user_settings")
    return int(row["cnt"]) if row else 0


async def get_user_detail(user_id: int) -> Optional[Dict[str, Any]]:
    """Fetch detailed profile and stats for a single user."""
    be = await DB.backend()
    row = await be.fetchone(
        "SELECT us.user_id, us.display_name, us.username, us.preferred_language, "
        "us.is_banned, us.is_vip, us.ai_enabled, us.difficulty, us.last_seen, "
        "us.default_target, us.default_target_title, "
        "COALESCE(st.sent, 0) AS sent "
        "FROM user_settings us "
        "LEFT JOIN user_stats st ON us.user_id = st.user_id "
        "WHERE us.user_id=?",
        (int(user_id),),
    )
    if not row:
        return None
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    uid = int(user_id)
    agg = await be.fetchone(
        "SELECT "
        "(SELECT COUNT(*) FROM quizzes WHERE user_id=?) AS quizzes_created, "
        "(SELECT COUNT(*) FROM exam_results WHERE user_id=?) AS exams_taken, "
        "(SELECT COALESCE(AVG(percentage), 0) FROM exam_results WHERE user_id=?) AS avg_pct, "
        "(SELECT COALESCE(count, 0) FROM ai_usage_daily WHERE user_id=? AND day=?) AS ai_used_today",
        (uid, uid, uid, uid, day),
    )
    detail = dict(row)
    detail["quizzes_created"] = int(agg["quizzes_created"] or 0) if agg else 0
    detail["exams_taken"] = int(agg["exams_taken"] or 0) if agg else 0
    detail["avg_exam_score"] = round(float(agg["avg_pct"] or 0)) if agg else 0
    detail["ai_used_today"] = int(agg["ai_used_today"] or 0) if agg else 0
    return detail


async def search_users(query: str, limit: int = 15) -> List[Dict[str, Any]]:
    """Search users by numeric ID, display name, or username."""
    be = await DB.backend()
    cleaned = (query or "").strip().lstrip("@")
    if not cleaned:
        return await list_users(limit=limit, offset=0)
    if cleaned.lstrip("-").isdigit():
        uid = int(cleaned)
        return await be.fetchall(
            "SELECT us.user_id, us.display_name, us.username, us.preferred_language, "
            "us.is_banned, us.is_vip, us.ai_enabled, us.last_seen, "
            "COALESCE(st.sent, 0) AS sent "
            "FROM user_settings us "
            "LEFT JOIN user_stats st ON us.user_id = st.user_id "
            "WHERE us.user_id=? LIMIT ?",
            (uid, max(1, min(50, int(limit)))),
        )
    pattern = f"%{cleaned}%"
    return await be.fetchall(
        "SELECT us.user_id, us.display_name, us.username, us.preferred_language, "
        "us.is_banned, us.is_vip, us.ai_enabled, us.last_seen, "
        "COALESCE(st.sent, 0) AS sent "
        "FROM user_settings us "
        "LEFT JOIN user_stats st ON us.user_id = st.user_id "
        "WHERE LOWER(us.display_name) LIKE LOWER(?) OR LOWER(us.username) LIKE LOWER(?) "
        "ORDER BY us.last_seen DESC LIMIT ?",
        (pattern, pattern, max(1, min(50, int(limit)))),
    )


async def delete_user_quizzes(user_id: int) -> int:
    """Delete all quizzes created by a specific user and return count removed."""
    be = await DB.backend()
    row = await be.fetchone("SELECT COUNT(*) AS cnt FROM quizzes WHERE user_id=?", (int(user_id),))
    cnt = int(row["cnt"]) if row else 0
    if cnt > 0:
        await be.execute("DELETE FROM quizzes WHERE user_id=?", (int(user_id),))
        await be.commit()
    return cnt


async def delete_quizzes_by_category(category: str) -> int:
    """Delete all quizzes matching a category (case-insensitive) and return count removed."""
    cleaned = (category or "").strip()
    if not cleaned:
        return 0
    be = await DB.backend()
    row = await be.fetchone("SELECT COUNT(*) AS cnt FROM quizzes WHERE LOWER(category)=LOWER(?)", (cleaned,))
    cnt = int(row["cnt"]) if row else 0
    if cnt > 0:
        await be.execute("DELETE FROM quizzes WHERE LOWER(category)=LOWER(?)", (cleaned,))
        await be.commit()
    return cnt


# ---------------- Dynamic Co-Admins & RBAC Management ---------------- #

def _decode_perms(raw: Any) -> List[str]:
    from bot.constants import ADMIN_PERMISSIONS
    if isinstance(raw, (list, tuple, set)):
        vals = [str(p) for p in raw if str(p) in ADMIN_PERMISSIONS]
        return vals or list(ADMIN_PERMISSIONS)
    text = str(raw or "").strip()
    if not text:
        return list(ADMIN_PERMISSIONS)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            vals = [str(p) for p in parsed if str(p) in ADMIN_PERMISSIONS]
            return vals
    except Exception:
        pass
    return list(ADMIN_PERMISSIONS)


async def list_bot_admins() -> List[Dict[str, Any]]:
    """Return all dynamically assigned co-admins with decoded permissions."""
    be = await DB.backend()
    rows = await be.fetchall(
        "SELECT user_id, added_by, note, permissions, created_at FROM bot_admins ORDER BY created_at DESC"
    )
    out: List[Dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["permissions"] = _decode_perms(r.get("permissions"))
        out.append(item)
    return out


async def add_bot_admin(
    user_id: int,
    added_by: int = 0,
    note: str = "",
    permissions: Optional[List[str]] = None,
) -> None:
    """Add or update a dynamic co-admin with optional granular permission list."""
    from bot.constants import ADMIN_PERMISSIONS
    be = await DB.backend()
    now = int(time.time())
    if permissions is None:
        valid_perms = list(ADMIN_PERMISSIONS)
    else:
        valid_perms = [str(p) for p in permissions if str(p) in ADMIN_PERMISSIONS]
    encoded_perms = json.dumps(valid_perms)
    if be.dialect == "postgres":
        await be.execute(
            "INSERT INTO bot_admins(user_id, added_by, note, permissions, created_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET added_by=EXCLUDED.added_by, note=EXCLUDED.note, permissions=EXCLUDED.permissions",
            (int(user_id), int(added_by or 0), str(note or "")[:120], encoded_perms, now),
        )
    else:
        await be.execute(
            "INSERT OR REPLACE INTO bot_admins(user_id, added_by, note, permissions, created_at) VALUES (?, ?, ?, ?, ?)",
            (int(user_id), int(added_by or 0), str(note or "")[:120], encoded_perms, now),
        )
    await be.commit()


async def get_bot_admin_permissions(user_id: int) -> Optional[set]:
    """Return permission set for a dynamic co-admin, or None if not in bot_admins."""
    be = await DB.backend()
    row = await be.fetchone("SELECT permissions FROM bot_admins WHERE user_id=?", (int(user_id),))
    if not row:
        return None
    return set(_decode_perms(row.get("permissions")))


async def set_bot_admin_permissions(user_id: int, permissions: List[str]) -> set:
    """Update delegated permissions for an existing co-admin."""
    from bot.constants import ADMIN_PERMISSIONS
    valid_perms = [str(p) for p in permissions if str(p) in ADMIN_PERMISSIONS]
    encoded = json.dumps(valid_perms)
    be = await DB.backend()
    await be.execute("UPDATE bot_admins SET permissions=? WHERE user_id=?", (encoded, int(user_id)))
    await be.commit()
    return set(valid_perms)


async def remove_bot_admin(user_id: int) -> bool:
    """Remove a dynamic co-admin and return True if removed."""
    be = await DB.backend()
    row = await be.fetchone("SELECT user_id FROM bot_admins WHERE user_id=?", (int(user_id),))
    if not row:
        return False
    await be.execute("DELETE FROM bot_admins WHERE user_id=?", (int(user_id),))
    await be.commit()
    return True


async def list_active_users_24h(limit: int = 500) -> List[Dict[str, Any]]:
    """Return users active within the last 24 hours."""
    be = await DB.backend()
    day_ago = int(time.time()) - 86400
    return await be.fetchall(
        "SELECT user_id, display_name, username, is_banned, is_vip, last_seen "
        "FROM user_settings WHERE last_seen >= ? ORDER BY last_seen DESC LIMIT ?",
        (day_ago, max(1, min(1000, int(limit)))),
    )


# ---------------- Chat Directory (Groups & Channels) ---------------- #

async def list_known_channels(limit: int = 30) -> List[Dict[str, Any]]:
    """List known channels and groups with publish counts."""
    be = await DB.backend()
    return await be.fetchall(
        "SELECT kc.chat_id, kc.title, kc.chat_type, kc.username, kc.is_active, "
        "COALESCE(cs.sent, 0) AS sent "
        "FROM known_channels kc "
        "LEFT JOIN channel_stats cs ON kc.chat_id = cs.chat_id "
        "ORDER BY sent DESC LIMIT ?",
        (max(1, min(200, int(limit))),),
    )


async def upsert_known_chat(
    chat_id: int,
    title: str = "",
    chat_type: str = "",
    username: str = "",
    is_active: bool = True,
) -> None:
    """Register or refresh metadata for a group, supergroup, or channel."""
    be = await DB.backend()
    now = int(time.time())
    safe_title = (title or "").strip()[:120]
    safe_type = (chat_type or "").strip().lower()[:32]
    safe_user = (username or "").strip().lstrip("@")[:64]
    active_val = 1 if is_active else 0

    if be.dialect == "postgres":
        await be.execute(
            "INSERT INTO known_channels(chat_id, title, chat_type, username, is_active, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (chat_id) DO UPDATE SET "
            "title=COALESCE(NULLIF(EXCLUDED.title, ''), known_channels.title), "
            "chat_type=COALESCE(NULLIF(EXCLUDED.chat_type, ''), known_channels.chat_type), "
            "username=COALESCE(NULLIF(EXCLUDED.username, ''), known_channels.username), "
            "is_active=EXCLUDED.is_active, "
            "updated_at=EXCLUDED.updated_at",
            (int(chat_id), safe_title, safe_type, safe_user, active_val, now),
        )
    else:
        await be.execute(
            "INSERT INTO known_channels(chat_id, title, chat_type, username, is_active, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET "
            "title=COALESCE(NULLIF(excluded.title, ''), known_channels.title), "
            "chat_type=COALESCE(NULLIF(excluded.chat_type, ''), known_channels.chat_type), "
            "username=COALESCE(NULLIF(excluded.username, ''), known_channels.username), "
            "is_active=excluded.is_active, "
            "updated_at=excluded.updated_at",
            (int(chat_id), safe_title, safe_type, safe_user, active_val, now),
        )
    await be.commit()


async def mark_chat_inactive(chat_id: int) -> None:
    """Mark a group or channel inactive after the bot is removed/kicked."""
    be = await DB.backend()
    now = int(time.time())
    await be.execute(
        "UPDATE known_channels SET is_active=0, updated_at=? WHERE chat_id=?",
        (now, int(chat_id)),
    )
    await be.execute(
        "UPDATE group_settings SET is_active=0, updated_at=? WHERE chat_id=?",
        (now, int(chat_id)),
    )
    await be.commit()


async def list_managed_chats(
    chat_type_filter: str = "",
    active_only: bool = False,
    limit: int = 25,
    offset: int = 0,
) -> Tuple[List[Dict[str, Any]], int]:
    """List groups and/or channels with joined stats and pagination."""
    be = await DB.backend()
    clauses: List[str] = []
    params: List[Any] = []
    flt = (chat_type_filter or "").strip().lower()
    if flt == "channel":
        clauses.append("LOWER(COALESCE(NULLIF(kc.chat_type, ''), gs.chat_type, '')) = 'channel'")
    elif flt == "group":
        clauses.append("LOWER(COALESCE(NULLIF(kc.chat_type, ''), gs.chat_type, 'group')) IN ('group', 'supergroup', '')")
    if active_only:
        clauses.append("COALESCE(kc.is_active, 1) = 1 AND COALESCE(gs.is_active, 1) = 1")

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    count_row = await be.fetchone(
        f"SELECT COUNT(*) AS cnt FROM known_channels kc "
        f"LEFT JOIN group_settings gs ON kc.chat_id = gs.chat_id {where_sql}",
        tuple(params),
    )
    total = int(count_row["cnt"]) if count_row else 0
    lim = max(1, min(200, int(limit)))
    off = max(0, int(offset))
    rows = await be.fetchall(
        f"SELECT kc.chat_id, "
        f"COALESCE(NULLIF(kc.title, ''), gs.title, '') AS title, "
        f"COALESCE(NULLIF(kc.chat_type, ''), gs.chat_type, 'group') AS chat_type, "
        f"COALESCE(NULLIF(kc.username, ''), gs.username, '') AS username, "
        f"COALESCE(kc.is_active, 1) AS is_active, "
        f"COALESCE(gs.enabled, 1) AS enabled, "
        f"COALESCE(cs.sent, 0) AS sent "
        f"FROM known_channels kc "
        f"LEFT JOIN group_settings gs ON kc.chat_id = gs.chat_id "
        f"LEFT JOIN channel_stats cs ON kc.chat_id = cs.chat_id "
        f"{where_sql} "
        f"ORDER BY is_active DESC, sent DESC, kc.chat_id DESC LIMIT ? OFFSET ?",
        tuple(params + [lim, off]),
    )
    return rows, total


# ---------------- Per-Group & Per-Channel Settings ---------------- #

async def get_group_settings(
    chat_id: int,
    title: str = "",
    chat_type: str = "",
    username: str = "",
) -> Dict[str, Any]:
    """Fetch per-group or per-channel settings, creating smart defaults if missing."""
    be = await DB.backend()
    norm_type = (chat_type or "").strip().lower()
    is_channel = norm_type == "channel"
    row = await be.fetchone("SELECT * FROM group_settings WHERE chat_id=?", (chat_id,))
    if row is None:
        now = int(time.time())
        def_type = norm_type or "group"
        def_show_buttons = 0 if is_channel else 1
        def_anon = 1 if is_channel else 0
        def_del_src = 1 if is_channel else 0
        def_welcome = 0 if is_channel else 1
        safe_user = (username or "").strip().lstrip("@")[:64]
        if be.dialect == "postgres":
            await be.execute(
                "INSERT INTO group_settings("
                "chat_id, title, chat_type, username, enabled, auto_parse, auto_delete_source, "
                "show_buttons, anonymous_polls, poll_timer, protect_content, admin_only, welcome_enabled, "
                "signature, fun_breaks, fun_interval, fun_style, language, is_active, updated_at"
                ") VALUES (?, ?, ?, ?, 1, 1, ?, ?, ?, 0, 0, 0, ?, '', 0, 6, 'mixed', 'auto', 1, ?) "
                "ON CONFLICT (chat_id) DO NOTHING",
                (chat_id, title[:120], def_type, safe_user, def_del_src, def_show_buttons, def_anon, def_welcome, now),
            )
        else:
            await be.execute(
                "INSERT OR IGNORE INTO group_settings("
                "chat_id, title, chat_type, username, enabled, auto_parse, auto_delete_source, "
                "show_buttons, anonymous_polls, poll_timer, protect_content, admin_only, welcome_enabled, "
                "signature, fun_breaks, fun_interval, fun_style, language, is_active, updated_at"
                ") VALUES (?, ?, ?, ?, 1, 1, ?, ?, ?, 0, 0, 0, ?, '', 0, 6, 'mixed', 'auto', 1, ?)",
                (chat_id, title[:120], def_type, safe_user, def_del_src, def_show_buttons, def_anon, def_welcome, now),
            )
        await be.commit()
        if int(chat_id) < 0:
            await upsert_known_chat(
                int(chat_id),
                title=title,
                chat_type=def_type,
                username=safe_user,
                is_active=True,
            )
        row = await be.fetchone("SELECT * FROM group_settings WHERE chat_id=?", (chat_id,))
    if not row:
        return {
            "chat_id": chat_id,
            "title": title,
            "chat_type": norm_type or "group",
            "username": (username or "").strip().lstrip("@"),
            "enabled": True,
            "auto_parse": True,
            "auto_delete_source": is_channel,
            "show_buttons": not is_channel,
            "anonymous_polls": is_channel,
            "poll_timer": 0,
            "quiz_cooldown": 0,
            "protect_content": False,
            "admin_only": False,
            "welcome_enabled": not is_channel,
            "signature": "",
            "fun_breaks": False,
            "fun_interval": 6,
            "fun_style": "mixed",
            "language": "auto",
            "is_active": True,
        }
    return {
        "chat_id": int(row["chat_id"]),
        "title": row.get("title") or title,
        "chat_type": (row.get("chat_type") or norm_type or "group").strip().lower(),
        "username": (row.get("username") or username or "").strip().lstrip("@"),
        "enabled": bool(row.get("enabled", 1) if row.get("enabled") is not None else 1),
        "auto_parse": bool(row.get("auto_parse", 1) if row.get("auto_parse") is not None else 1),
        "auto_delete_source": bool(row.get("auto_delete_source", 0) or 0),
        "show_buttons": bool(row.get("show_buttons", 1) if row.get("show_buttons") is not None else 1),
        "anonymous_polls": bool(row.get("anonymous_polls", 0) or 0),
        "poll_timer": max(0, min(600, int(row.get("poll_timer") or 0))),
        "quiz_cooldown": max(0, min(3600, int(row.get("quiz_cooldown") or 0))),
        "protect_content": bool(row.get("protect_content", 0) or 0),
        "admin_only": bool(row.get("admin_only", 0) or 0),
        "welcome_enabled": bool(row.get("welcome_enabled", 1) if row.get("welcome_enabled") is not None else 1),
        "signature": (row.get("signature") or "").strip(),
        "fun_breaks": bool(row.get("fun_breaks", 0) or 0),
        "fun_interval": max(1, min(30, int(row.get("fun_interval") or 6))),
        "fun_style": row.get("fun_style") or "mixed",
        "language": row.get("language") or "auto",
        "is_active": bool(row.get("is_active", 1) if row.get("is_active") is not None else 1),
    }


async def update_group_settings(chat_id: int, **kwargs: Any) -> Dict[str, Any]:
    """Update allowlisted per-group or per-channel settings safely."""
    for key in kwargs:
        if key not in GROUP_SETTINGS_ALLOWED_COLUMNS:
            raise ValueError(f"Disallowed group_settings column: {key}")

    await get_group_settings(
        chat_id,
        title=str(kwargs.get("title") or ""),
        chat_type=str(kwargs.get("chat_type") or ""),
        username=str(kwargs.get("username") or ""),
    )
    fields: List[str] = ["updated_at=?"]
    values: List[Any] = [int(time.time())]
    for key, value in kwargs.items():
        if key == "updated_at":
            continue
        fields.append(f"{key}=?")
        values.append(1 if isinstance(value, bool) and value else (0 if isinstance(value, bool) else value))
    values.append(chat_id)
    be = await DB.backend()
    await be.execute(f"UPDATE group_settings SET {', '.join(fields)} WHERE chat_id=?", tuple(values))
    await be.commit()
    updated = await get_group_settings(chat_id)
    if int(chat_id) < 0:
        await upsert_known_chat(
            int(chat_id),
            title=updated.get("title", ""),
            chat_type=updated.get("chat_type", ""),
            username=updated.get("username", ""),
            is_active=bool(updated.get("is_active", True)),
        )
    return updated


# ---------------- Live Group Poll Scoring & Analytics ---------------- #

async def register_published_poll(
    poll_id: str,
    quiz_id: str,
    chat_id: int,
    correct_option: int,
    question: str = "",
) -> None:
    """Track a non-anonymous native quiz poll so PollAnswer updates can score group members."""
    if not poll_id:
        return
    be = await DB.backend()
    now = int(time.time())
    if be.dialect == "postgres":
        await be.execute(
            "INSERT INTO published_polls(poll_id, quiz_id, chat_id, correct_option, question, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (poll_id) DO NOTHING",
            (str(poll_id), str(quiz_id or ""), int(chat_id), int(correct_option), str(question or "")[:300], now),
        )
    else:
        await be.execute(
            "INSERT OR IGNORE INTO published_polls(poll_id, quiz_id, chat_id, correct_option, question, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (str(poll_id), str(quiz_id or ""), int(chat_id), int(correct_option), str(question or "")[:300], now),
        )
    await be.commit()


async def record_poll_answer(
    poll_id: str,
    user_id: int,
    user_name: str,
    chosen_option: int,
) -> Dict[str, Any]:
    """Score a Telegram PollAnswer against published_polls and update group_scores + streaks."""
    if not poll_id or not user_id:
        return {"tracked": False}
    if int(user_id) > 0:
        await touch_user(int(user_id), display_name=(user_name or "").strip())
    be = await DB.backend()
    poll_row = await be.fetchone(
        "SELECT chat_id, correct_option, quiz_id FROM published_polls WHERE poll_id=?",
        (str(poll_id),),
    )
    if not poll_row:
        return {"tracked": False}
    chat_id = int(poll_row["chat_id"])
    correct_option = int(poll_row["correct_option"])
    is_correct = int(chosen_option) == correct_option
    safe_name = (user_name or f"User_{user_id}").strip()[:100]
    now = int(time.time())

    score_row = await be.fetchone(
        "SELECT correct, total, streak, best_streak FROM group_scores WHERE chat_id=? AND user_id=?",
        (chat_id, int(user_id)),
    )
    if score_row:
        new_correct = int(score_row["correct"] or 0) + (1 if is_correct else 0)
        new_total = int(score_row["total"] or 0) + 1
        new_streak = (int(score_row["streak"] or 0) + 1) if is_correct else 0
        new_best = max(int(score_row["best_streak"] or 0), new_streak)
        await be.execute(
            "UPDATE group_scores SET user_name=?, correct=?, total=?, streak=?, best_streak=?, updated_at=? "
            "WHERE chat_id=? AND user_id=?",
            (safe_name, new_correct, new_total, new_streak, new_best, now, chat_id, int(user_id)),
        )
    else:
        new_correct = 1 if is_correct else 0
        new_total = 1
        new_streak = 1 if is_correct else 0
        new_best = new_streak
        await be.execute(
            "INSERT INTO group_scores(chat_id, user_id, user_name, correct, total, streak, best_streak, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, int(user_id), safe_name, new_correct, new_total, new_streak, new_best, now),
        )
    await be.commit()
    return {
        "tracked": True,
        "chat_id": chat_id,
        "is_correct": is_correct,
        "correct": new_correct,
        "total": new_total,
        "streak": new_streak,
        "best_streak": new_best,
    }


async def fetch_group_poll_leaderboard(chat_id: int, limit: int = 15) -> List[Dict[str, Any]]:
    """Fetch live group poll leaderboard ordered by correct answers, accuracy, and best streak."""
    be = await DB.backend()
    rows = await be.fetchall(
        "SELECT user_id, user_name, correct, total, streak, best_streak, updated_at "
        "FROM group_scores WHERE chat_id=? "
        "ORDER BY correct DESC, best_streak DESC, total ASC, updated_at DESC LIMIT ?",
        (int(chat_id), max(1, min(50, int(limit)))),
    )
    results: List[Dict[str, Any]] = []
    for r in rows:
        tot = int(r.get("total") or 0)
        cor = int(r.get("correct") or 0)
        acc = round((cor / tot) * 100) if tot > 0 else 0
        item = dict(r)
        item["accuracy"] = acc
        results.append(item)
    return results


async def get_group_analytics(chat_id: int) -> Dict[str, Any]:
    """Return aggregate live analytics for a group or channel."""
    be = await DB.backend()
    cid = int(chat_id)
    row = await be.fetchone(
        "SELECT "
        "(SELECT COUNT(*) FROM published_polls WHERE chat_id=?) AS tracked_polls, "
        "(SELECT COALESCE(SUM(total), 0) FROM group_scores WHERE chat_id=?) AS answers, "
        "(SELECT COALESCE(SUM(correct), 0) FROM group_scores WHERE chat_id=?) AS correct, "
        "(SELECT COUNT(*) FROM group_scores WHERE chat_id=?) AS players, "
        "(SELECT COALESCE(sent, 0) FROM channel_stats WHERE chat_id=?) AS total_sent",
        (cid, cid, cid, cid, cid),
    )
    answers = int(row["answers"] or 0) if row else 0
    correct = int(row["correct"] or 0) if row else 0
    return {
        "chat_id": cid,
        "total_sent": int(row["total_sent"] or 0) if row else 0,
        "tracked_polls": int(row["tracked_polls"] or 0) if row else 0,
        "total_answers": answers,
        "total_correct": correct,
        "accuracy": round((correct / answers) * 100) if answers > 0 else 0,
        "unique_players": int(row["players"] or 0) if row else 0,
        "settings": await get_group_settings(chat_id),
    }


async def reset_group_scores(chat_id: int) -> int:
    """Reset live poll scores for a group and return removed row count."""
    be = await DB.backend()
    row = await be.fetchone("SELECT COUNT(*) AS cnt FROM group_scores WHERE chat_id=?", (int(chat_id),))
    cnt = int(row["cnt"]) if row else 0
    if cnt > 0:
        await be.execute("DELETE FROM group_scores WHERE chat_id=?", (int(chat_id),))
        await be.commit()
    return cnt


# ---------------- Notification Templates & Broadcast History ---------------- #

async def list_notification_templates() -> List[Dict[str, Any]]:
    """List custom notification templates stored in DB."""
    be = await DB.backend()
    return await be.fetchall(
        "SELECT tpl_id, title, body, button_text, button_url, created_by, updated_at "
        "FROM notification_templates ORDER BY updated_at DESC"
    )


async def get_notification_template(tpl_id: str) -> Optional[Dict[str, Any]]:
    """Fetch a single custom notification template by ID."""
    be = await DB.backend()
    return await be.fetchone(
        "SELECT tpl_id, title, body, button_text, button_url, created_by, updated_at "
        "FROM notification_templates WHERE tpl_id=?",
        (str(tpl_id).strip(),),
    )


async def save_notification_template(
    tpl_id: str,
    title: str,
    body: str,
    button_text: str = "",
    button_url: str = "",
    created_by: int = 0,
) -> None:
    """Create or update a custom notification template."""
    be = await DB.backend()
    now = int(time.time())
    safe_id = str(tpl_id).strip()[:32]
    if be.dialect == "postgres":
        await be.execute(
            "INSERT INTO notification_templates(tpl_id, title, body, button_text, button_url, created_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (tpl_id) DO UPDATE SET title=EXCLUDED.title, body=EXCLUDED.body, "
            "button_text=EXCLUDED.button_text, button_url=EXCLUDED.button_url, updated_at=EXCLUDED.updated_at",
            (safe_id, title.strip()[:80], body.strip()[:3500], button_text.strip()[:64], button_url.strip()[:300], int(created_by or 0), now),
        )
    else:
        await be.execute(
            "INSERT OR REPLACE INTO notification_templates(tpl_id, title, body, button_text, button_url, created_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (safe_id, title.strip()[:80], body.strip()[:3500], button_text.strip()[:64], button_url.strip()[:300], int(created_by or 0), now),
        )
    await be.commit()


async def delete_notification_template(tpl_id: str) -> bool:
    """Delete a custom notification template by ID."""
    be = await DB.backend()
    row = await be.fetchone("SELECT tpl_id FROM notification_templates WHERE tpl_id=?", (str(tpl_id).strip(),))
    if not row:
        return False
    await be.execute("DELETE FROM notification_templates WHERE tpl_id=?", (str(tpl_id).strip(),))
    await be.commit()
    return True


async def record_broadcast_history(
    sender_id: int,
    audience: str,
    preview: str,
    total_targets: int,
    sent_count: int,
    failed_count: int,
    pinned_count: int = 0,
) -> None:
    """Record a completed broadcast dispatch into broadcast_history."""
    be = await DB.backend()
    await be.execute(
        "INSERT INTO broadcast_history(sender_id, audience, preview, total_targets, sent_count, failed_count, pinned_count, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            int(sender_id or 0),
            str(audience or "")[:32],
            str(preview or "")[:160],
            int(total_targets or 0),
            int(sent_count or 0),
            int(failed_count or 0),
            int(pinned_count or 0),
            int(time.time()),
        ),
    )
    await be.commit()


async def fetch_broadcast_history(limit: int = 15) -> List[Dict[str, Any]]:
    """Return latest broadcast dispatch records."""
    be = await DB.backend()
    return await be.fetchall(
        "SELECT id, sender_id, audience, preview, total_targets, sent_count, failed_count, pinned_count, created_at "
        "FROM broadcast_history ORDER BY id DESC LIMIT ?",
        (max(1, min(50, int(limit))),),
    )


async def get_detailed_analytics() -> Dict[str, Any]:
    """Return deep admin analytics across users, exams, categories, chats, and broadcasts."""
    be = await DB.backend()
    ov = await get_admin_overview()
    week_ago = int(time.time()) - (7 * 86400)

    agg = await be.fetchone(
        "SELECT "
        "(SELECT COUNT(*) FROM user_settings WHERE last_seen >= ?) AS active_7d, "
        "(SELECT COALESCE(AVG(percentage), 0) FROM exam_results) AS avg_pct, "
        "(SELECT COUNT(*) FROM broadcast_history) AS total_broadcasts",
        (week_ago,),
    )
    top_cats = await list_categories(user_id=None, limit=5)
    top_users = await be.fetchall(
        "SELECT us.user_id, us.display_name, us.username, COALESCE(st.sent, 0) AS sent "
        "FROM user_settings us LEFT JOIN user_stats st ON us.user_id = st.user_id "
        "ORDER BY sent DESC LIMIT 5"
    )
    top_chats, _ = await list_managed_chats(active_only=True, limit=5, offset=0)

    data = dict(ov)
    data["active_7d"] = int(agg["active_7d"] or 0) if agg else 0
    data["avg_exam_score"] = round(float(agg["avg_pct"] or 0)) if agg else 0
    data["total_broadcasts"] = int(agg["total_broadcasts"] or 0) if agg else 0
    data["top_categories"] = top_cats
    data["top_users"] = top_users
    data["top_chats"] = top_chats
    return data


# ---------------- Full Non-Secret JSON Backup ---------------- #

async def export_full_backup_dict() -> Dict[str, Any]:
    """Build a complete JSON-serializable backup dictionary (zero secrets/tokens)."""
    from bot.config import BOT_VERSION

    be = await DB.backend()
    quizzes = await be.fetchall(
        "SELECT quiz_id, question, options, correct_option, explanation, category, difficulty, times_used, user_id, created_at "
        "FROM quizzes ORDER BY created_at DESC"
    )
    groups = await be.fetchall("SELECT * FROM group_settings ORDER BY chat_id")
    admins = await list_bot_admins()
    templates = await list_notification_templates()
    cfg = await get_all_bot_config()
    overview = await get_admin_overview()
    return {
        "version": BOT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "total_users": overview["total_users"],
            "total_quizzes": len(quizzes),
            "total_chats": len(groups),
            "dynamic_admins": len(admins),
            "custom_templates": len(templates),
        },
        "bot_config": cfg,
        "bot_admins": admins,
        "notification_templates": templates,
        "group_settings": groups,
        "quizzes": [_quiz_row_to_dict(q) for q in quizzes],
    }


# ---------------- Observability, Audit Logs & Cleanup ---------------- #

async def log_audit_event(level: str, event: str, user_id: int = 0, details: str = "") -> None:
    """Record a structured operational/admin event into audit_logs."""
    try:
        be = await DB.backend()
        await be.execute(
            "INSERT INTO audit_logs(level, event, user_id, details, created_at) VALUES (?, ?, ?, ?, ?)",
            (level.upper()[:16], event[:80], int(user_id or 0), str(details or "")[:1000], int(time.time())),
        )
        await be.commit()
    except Exception as exc:
        logger.debug("Failed to write audit log: %s", exc)


async def fetch_audit_logs(limit: int = 30) -> List[Dict[str, Any]]:
    """Return latest audit log records."""
    be = await DB.backend()
    return await be.fetchall(
        "SELECT id, level, event, user_id, details, created_at FROM audit_logs ORDER BY id DESC LIMIT ?",
        (max(1, min(200, int(limit))),),
    )


async def get_admin_overview() -> Dict[str, Any]:
    """Aggregate live metrics for Telegram /admin and Web Admin Dashboard in a single query."""
    be = await DB.backend()
    now = int(time.time())
    day_ago = now - 86400

    cfg = await get_all_bot_config()
    row = await be.fetchone(
        "SELECT "
        "(SELECT COUNT(*) FROM user_settings) AS total_users, "
        "(SELECT COUNT(*) FROM user_settings WHERE last_seen >= ?) AS active_24h, "
        "(SELECT COUNT(*) FROM user_settings WHERE is_banned = 1) AS banned_users, "
        "(SELECT COUNT(*) FROM user_settings WHERE is_vip = 1) AS vip_users, "
        "(SELECT COUNT(*) FROM quizzes) AS total_quizzes, "
        "(SELECT COUNT(*) FROM exam_results) AS total_exams, "
        "(SELECT COUNT(*) FROM known_channels kc LEFT JOIN group_settings gs ON kc.chat_id = gs.chat_id "
        " WHERE LOWER(COALESCE(NULLIF(kc.chat_type, ''), gs.chat_type, '')) = 'channel') AS total_channels_only, "
        "(SELECT COUNT(*) FROM known_channels kc LEFT JOIN group_settings gs ON kc.chat_id = gs.chat_id "
        " WHERE LOWER(COALESCE(NULLIF(kc.chat_type, ''), gs.chat_type, 'group')) IN ('group', 'supergroup', '')) AS total_groups_only, "
        "(SELECT COUNT(*) FROM known_channels kc LEFT JOIN group_settings gs ON kc.chat_id = gs.chat_id "
        " WHERE COALESCE(kc.is_active, 1) = 1 AND COALESCE(gs.is_active, 1) = 1) AS active_chats, "
        "(SELECT COALESCE(SUM(total), 0) FROM group_scores) AS total_poll_answers, "
        "(SELECT COUNT(*) FROM bot_admins) AS dynamic_admins, "
        "(SELECT COALESCE(SUM(sent), 0) FROM target_stats) AS total_published, "
        "(SELECT COUNT(*) FROM active_sessions WHERE expires_at > ?) AS active_sessions",
        (day_ago, now),
    )
    row = row or {}
    total_channels_only = int(row.get("total_channels_only") or 0)
    total_groups_only = int(row.get("total_groups_only") or 0)
    return {
        "total_users": int(row.get("total_users") or 0),
        "active_24h": int(row.get("active_24h") or 0),
        "banned_users": int(row.get("banned_users") or 0),
        "vip_users": int(row.get("vip_users") or 0),
        "total_quizzes": int(row.get("total_quizzes") or 0),
        "total_exams": int(row.get("total_exams") or 0),
        "total_channels": total_channels_only + total_groups_only,
        "total_channels_only": total_channels_only,
        "total_groups": total_groups_only,
        "active_chats": int(row.get("active_chats") or 0),
        "total_poll_answers": int(row.get("total_poll_answers") or 0),
        "dynamic_admins": int(row.get("dynamic_admins") or 0),
        "force_sub_channel": cfg.get("force_sub_channel", ""),
        "total_published": int(row.get("total_published") or 0),
        "active_sessions": int(row.get("active_sessions") or 0),
        "db_backend": be.backend_name,
        "db_persistent": be.is_persistent,
        "db_warning": DB.storage_warning(),
        "config": cfg,
    }


async def run_maintenance_cleanup(quiz_retention_days: int = 90) -> Dict[str, Any]:
    """Prune expired sessions, old processed update IDs, stale audit logs, published polls, and old quizzes."""
    be = await DB.backend()
    now = int(time.time())
    quiz_cutoff = now - (max(1, int(quiz_retention_days)) * 86400)
    updates_cutoff = now - (7 * 86400)
    audit_cutoff = now - (30 * 86400)
    polls_cutoff = now - (30 * 86400)

    await be.execute("DELETE FROM active_sessions WHERE expires_at <= ?", (now,))
    await be.execute("DELETE FROM processed_updates WHERE processed_at > 0 AND processed_at < ?", (updates_cutoff,))
    await be.execute("DELETE FROM audit_logs WHERE created_at > 0 AND created_at < ?", (audit_cutoff,))
    await be.execute("DELETE FROM published_polls WHERE created_at > 0 AND created_at < ?", (polls_cutoff,))
    if quiz_retention_days > 0:
        await be.execute("DELETE FROM quizzes WHERE created_at > 0 AND created_at < ?", (quiz_cutoff,))
    await be.commit()

    await log_audit_event("INFO", "maintenance_cleanup", details=f"retention_days={quiz_retention_days}")
    return {"status": "ok", "cleaned_at": now, "quiz_retention_days": quiz_retention_days}
