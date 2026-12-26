"""
Storage backend factory selecting PostgreSQL, Turso (LibSQL), or SQLite automatically.
"""

import logging
from typing import Optional

from bot.config import (
    DATABASE_URL,
    TURSO_AUTH_TOKEN,
    TURSO_DATABASE_URL,
    resolve_database_url,
    resolve_db_path,
    resolve_turso_config,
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

    db_url = resolve_database_url() or DATABASE_URL
    if db_url:
        if postgres_driver_available():
            return PostgresBackend(db_url)
        logger.warning("DATABASE_URL is set, but neither psycopg nor asyncpg is installed; falling back.")

    turso_url, turso_token = resolve_turso_config()
    turso_url = turso_url or TURSO_DATABASE_URL
    turso_token = turso_token or TURSO_AUTH_TOKEN
    if turso_url and turso_token:
        return TursoBackend(turso_url, turso_token)

    return SQLiteBackend(resolve_db_path())
