"""
Storage backend factory selecting PostgreSQL, Turso (LibSQL), or SQLite automatically.
"""

import logging
from typing import Optional

from bot.config import (
    DATABASE_URL,
    TURSO_AUTH_TOKEN,
    TURSO_DATABASE_URL,
    resolve_db_path,
)
from bot.storage.base import StorageBackend
from bot.storage.postgres_backend import PostgresBackend, postgres_driver_available
from bot.storage.sqlite_backend import SQLiteBackend
from bot.storage.turso_backend import TursoBackend

logger = logging.getLogger(__name__)


def create_storage_backend(db_path_override: Optional[str] = None) -> StorageBackend:
    """Create the best configured storage backend for this runtime environment."""
    if db_path_override:
        return SQLiteBackend(db_path_override)

    if DATABASE_URL:
        if postgres_driver_available():
            return PostgresBackend(DATABASE_URL)
        logger.warning("DATABASE_URL is set, but neither psycopg nor asyncpg is installed; falling back.")

    if TURSO_DATABASE_URL and TURSO_AUTH_TOKEN:
        return TursoBackend(TURSO_DATABASE_URL, TURSO_AUTH_TOKEN)

    return SQLiteBackend(resolve_db_path())
