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


class DB:
    """Async database singleton managing the active StorageBackend."""

    _backend: Optional[StorageBackend] = None
    _db_path_override: Optional[str] = None
    _initialized: bool = False
    _init_lock: Optional[asyncio.Lock] = None

    @classmethod
    def get_init_lock(cls) -> asyncio.Lock:
        if cls._init_lock is None:
            cls._init_lock = asyncio.Lock()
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
        else:
            cls._initialized = False
            cls._init_lock = None

    @classmethod
    async def reset(cls, db_path: Optional[str] = None) -> None:
        """Reset singleton backend (primarily for isolated tests and path switching)."""
        await cls.close()
        cls._db_path_override = db_path
        cls._initialized = False
        cls._init_lock = None


async def ensure_column(be: StorageBackend, table: str, column: str, definition: str) -> None:
    """Ensure a column exists on a table, adding it idempotently if missing."""
    if be.dialect == "postgres":
        row = await be.fetchone(
            "SELECT 1 AS found FROM information_schema.columns WHERE table_name = ? AND column_name = ?",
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
        await _run_init_db()


async def _run_init_db() -> None:
    be = await DB.backend()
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
    ]
    for table, col, defn in migrations:
        await ensure_column(be, table, col, defn)

    # Performance indexes
    index_sqls = [
        "CREATE INDEX IF NOT EXISTS idx_quizzes_user_created ON quizzes(user_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_quizzes_category ON quizzes(category)",
        "CREATE INDEX IF NOT EXISTS idx_exam_results_chat_pct ON exam_results(chat_id, percentage)",
        "CREATE INDEX IF NOT EXISTS idx_exam_results_user ON exam_results(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_expires ON active_sessions(expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_processed_updates_at ON processed_updates(processed_at)",
        "CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at)",
    ]
    for stmt in index_sqls:
        await be.execute(stmt)

    await be.commit()
    DB._initialized = True
    logger.info("Database initialized (backend=%s, persistent=%s)", be.backend_name, be.is_persistent)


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
        delete_source=bool(row.get("delete_source")),
        ai_enabled=bool(row.get("ai_enabled", 1)),
        ai_model=(row.get("ai_model") or OPENAI_MODEL).strip() or OPENAI_MODEL,
        ai_provider=(row.get("ai_provider") or "auto").strip().lower() or "auto",
        ai_count=max(1, min(10, int(row.get("ai_count") or AI_DEFAULT_COUNT))),
        preferred_language=(row.get("preferred_language") or "auto").strip().lower() or "auto",
        ai_specialty=(row.get("ai_specialty") or "").strip(),
        delivery_mode=(row.get("delivery_mode") or "rich").strip().lower() or "rich",
        share_mode=(row.get("share_mode") or "both").strip().lower() or "both",
        show_explanation=bool(row.get("show_explanation", 1)),
        confirmation_message=bool(row.get("confirmation_message", 1)),
        ai_tool_mode=(row.get("ai_tool_mode") or "quiz").strip().lower() or "quiz",
        fun_breaks=bool(row.get("fun_breaks", 0)),
        fun_interval=max(1, min(30, int(row.get("fun_interval") or 6))),
        fun_style=(row.get("fun_style") or "mixed").strip().lower() or "mixed",
        difficulty=(row.get("difficulty") or "medium").strip().lower() or "medium",
        exam_instant_explain=bool(row.get("exam_instant_explain", 1)),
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
    if user_id:
        await be.execute(
            "INSERT INTO user_stats(user_id, sent) VALUES(?, 1) "
            "ON CONFLICT(user_id) DO UPDATE SET sent=user_stats.sent+1",
            (user_id,),
        )
    target_key = serialize_target(target)
    if target_key:
        await be.execute(
            "INSERT INTO target_stats(target_id, chat_type, title, sent) VALUES(?, ?, ?, 1) "
            "ON CONFLICT(target_id) DO UPDATE SET sent=target_stats.sent+1, chat_type=excluded.chat_type, title=excluded.title",
            (target_key, chat_type, title),
        )
    if isinstance(target, int) and target < 0:
        await be.execute(
            "INSERT INTO channel_stats(chat_id, sent) VALUES(?, 1) "
            "ON CONFLICT(chat_id) DO UPDATE SET sent=channel_stats.sent+1",
            (target,),
        )
        await be.execute(
            "INSERT INTO known_channels(chat_id, title) VALUES(?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
            (target, title),
        )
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

async def get_bot_config(key: str, default: Optional[str] = None) -> Optional[str]:
    """Read a global configuration value from bot_config."""
    be = await DB.backend()
    row = await be.fetchone("SELECT value FROM bot_config WHERE key=?", (key,))
    if not row:
        return default
    return row.get("value")


async def set_bot_config(key: str, value: Any) -> None:
    """Persist a global configuration value into bot_config."""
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


async def get_all_bot_config() -> Dict[str, str]:
    """Return all global bot config key/value pairs with sensible defaults."""
    be = await DB.backend()
    rows = await be.fetchall("SELECT key, value FROM bot_config")
    cfg = {
        "maintenance_mode": "false",
        "maintenance_reason": "",
        "global_ai_enabled": "true",
        "global_group_auto_parse": "true",
        "ai_daily_quota": str(DEFAULT_AI_DAILY_QUOTA),
    }
    for row in rows:
        cfg[str(row["key"])] = str(row["value"] or "")
    return cfg


# ---------------- User Tracking, Moderation & Quotas ---------------- #

async def touch_user(user_id: int, display_name: str = "", username: str = "") -> None:
    """Ensure user row exists and update last_seen/display info."""
    if not user_id:
        return
    await get_user_settings(user_id)
    be = await DB.backend()
    now = int(time.time())
    await be.execute(
        "UPDATE user_settings SET last_seen=?, display_name=COALESCE(NULLIF(?, ''), display_name), "
        "username=COALESCE(NULLIF(?, ''), username) WHERE user_id=?",
        (now, display_name.strip()[:120], username.strip()[:64], user_id),
    )
    await be.commit()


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
        (max(1, min(100, int(limit))), max(0, int(offset))),
    )


async def list_known_channels(limit: int = 30) -> List[Dict[str, Any]]:
    """List known channels and groups with publish counts."""
    be = await DB.backend()
    return await be.fetchall(
        "SELECT kc.chat_id, kc.title, COALESCE(cs.sent, 0) AS sent "
        "FROM known_channels kc "
        "LEFT JOIN channel_stats cs ON kc.chat_id = cs.chat_id "
        "ORDER BY sent DESC LIMIT ?",
        (max(1, min(100, int(limit))),),
    )


# ---------------- Per-Group Settings ---------------- #

async def get_group_settings(chat_id: int, title: str = "") -> Dict[str, Any]:
    """Fetch per-group settings, creating defaults if missing."""
    be = await DB.backend()
    row = await be.fetchone("SELECT * FROM group_settings WHERE chat_id=?", (chat_id,))
    if row is None:
        now = int(time.time())
        if be.dialect == "postgres":
            await be.execute(
                "INSERT INTO group_settings(chat_id, title, auto_parse, fun_breaks, fun_interval, fun_style, language, updated_at) "
                "VALUES (?, ?, 1, 0, 6, 'mixed', 'auto', ?) ON CONFLICT (chat_id) DO NOTHING",
                (chat_id, title[:120], now),
            )
        else:
            await be.execute(
                "INSERT OR IGNORE INTO group_settings(chat_id, title, auto_parse, fun_breaks, fun_interval, fun_style, language, updated_at) "
                "VALUES (?, ?, 1, 0, 6, 'mixed', 'auto', ?)",
                (chat_id, title[:120], now),
            )
        await be.commit()
        row = await be.fetchone("SELECT * FROM group_settings WHERE chat_id=?", (chat_id,))
    if not row:
        return {
            "chat_id": chat_id,
            "title": title,
            "auto_parse": True,
            "fun_breaks": False,
            "fun_interval": 6,
            "fun_style": "mixed",
            "language": "auto",
        }
    return {
        "chat_id": int(row["chat_id"]),
        "title": row.get("title") or title,
        "auto_parse": bool(row.get("auto_parse", 1)),
        "fun_breaks": bool(row.get("fun_breaks", 0)),
        "fun_interval": max(1, min(30, int(row.get("fun_interval") or 6))),
        "fun_style": row.get("fun_style") or "mixed",
        "language": row.get("language") or "auto",
    }


async def update_group_settings(chat_id: int, **kwargs: Any) -> Dict[str, Any]:
    """Update allowlisted per-group settings safely."""
    for key in kwargs:
        if key not in GROUP_SETTINGS_ALLOWED_COLUMNS:
            raise ValueError(f"Disallowed group_settings column: {key}")

    await get_group_settings(chat_id)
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
    return await get_group_settings(chat_id)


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
    """Aggregate live metrics for Telegram /admin and Web Admin Dashboard."""
    be = await DB.backend()
    now = int(time.time())
    day_ago = now - 86400

    async def _count(sql: str, params: Tuple[Any, ...] = ()) -> int:
        row = await be.fetchone(sql, params)
        return int(list(row.values())[0]) if row else 0

    return {
        "total_users": await _count("SELECT COUNT(*) FROM user_settings"),
        "active_24h": await _count("SELECT COUNT(*) FROM user_settings WHERE last_seen >= ?", (day_ago,)),
        "banned_users": await _count("SELECT COUNT(*) FROM user_settings WHERE is_banned = 1"),
        "vip_users": await _count("SELECT COUNT(*) FROM user_settings WHERE is_vip = 1"),
        "total_quizzes": await _count("SELECT COUNT(*) FROM quizzes"),
        "total_exams": await _count("SELECT COUNT(*) FROM exam_results"),
        "total_channels": await _count("SELECT COUNT(*) FROM known_channels"),
        "total_published": await _count("SELECT COALESCE(SUM(sent), 0) FROM target_stats"),
        "active_sessions": await _count("SELECT COUNT(*) FROM active_sessions WHERE expires_at > ?", (now,)),
        "db_backend": be.backend_name,
        "db_persistent": be.is_persistent,
        "config": await get_all_bot_config(),
    }


async def run_maintenance_cleanup(quiz_retention_days: int = 90) -> Dict[str, Any]:
    """Prune expired sessions, old processed update IDs, stale audit logs, and old quizzes."""
    be = await DB.backend()
    now = int(time.time())
    quiz_cutoff = now - (max(1, int(quiz_retention_days)) * 86400)
    updates_cutoff = now - (7 * 86400)
    audit_cutoff = now - (30 * 86400)

    await be.execute("DELETE FROM active_sessions WHERE expires_at <= ?", (now,))
    await be.execute("DELETE FROM processed_updates WHERE processed_at > 0 AND processed_at < ?", (updates_cutoff,))
    await be.execute("DELETE FROM audit_logs WHERE created_at > 0 AND created_at < ?", (audit_cutoff,))
    if quiz_retention_days > 0:
        await be.execute("DELETE FROM quizzes WHERE created_at > 0 AND created_at < ?", (quiz_cutoff,))
    await be.commit()

    await log_audit_event("INFO", "maintenance_cleanup", details=f"retention_days={quiz_retention_days}")
    return {"status": "ok", "cleaned_at": now, "quiz_retention_days": quiz_retention_days}
