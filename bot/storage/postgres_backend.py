"""
Async PostgreSQL backend supporting Neon, Supabase, and Vercel Postgres
via psycopg v3 async (preferred) or asyncpg fallback.
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional, Sequence

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

try:
    import asyncpg
except ImportError:
    asyncpg = None

from bot.storage.base import (
    StorageBackend,
    translate_qmark_to_dollar,
    translate_qmark_to_pyformat,
)

logger = logging.getLogger(__name__)


def postgres_driver_available() -> bool:
    """Return True if either psycopg v3 or asyncpg is installed."""
    return psycopg is not None or asyncpg is not None


class PostgresBackend(StorageBackend):
    """Async PostgreSQL storage backend."""

    backend_name = "postgres"
    dialect = "postgres"
    is_persistent = True

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url.strip()
        self._psycopg_conn: Optional[Any] = None
        self._asyncpg_conn: Optional[Any] = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        async with self._lock:
            if self._psycopg_conn is not None or self._asyncpg_conn is not None:
                return
            if psycopg is not None:
                self._psycopg_conn = await psycopg.AsyncConnection.connect(
                    self.database_url,
                    autocommit=True,
                    row_factory=dict_row,
                )
                logger.info("Connected to PostgreSQL via psycopg v3 async")
            elif asyncpg is not None:
                self._asyncpg_conn = await asyncpg.connect(self.database_url)
                logger.info("Connected to PostgreSQL via asyncpg")
            else:
                raise RuntimeError("No async PostgreSQL driver installed. Install psycopg[binary] or asyncpg.")

    async def close(self) -> None:
        async with self._lock:
            if self._psycopg_conn is not None:
                try:
                    await self._psycopg_conn.close()
                except Exception as exc:
                    logger.warning("Error closing psycopg connection: %s", exc)
                finally:
                    self._psycopg_conn = None
            if self._asyncpg_conn is not None:
                try:
                    await self._asyncpg_conn.close()
                except Exception as exc:
                    logger.warning("Error closing asyncpg connection: %s", exc)
                finally:
                    self._asyncpg_conn = None

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        if self._psycopg_conn is None and self._asyncpg_conn is None:
            await self.connect()
        async with self._lock:
            if self._psycopg_conn is not None:
                pg_sql = translate_qmark_to_pyformat(sql)
                return await self._psycopg_conn.execute(pg_sql, tuple(params))
            assert self._asyncpg_conn is not None
            pg_sql = translate_qmark_to_dollar(sql)
            return await self._asyncpg_conn.execute(pg_sql, *params)

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        if self._psycopg_conn is None and self._asyncpg_conn is None:
            await self.connect()
        async with self._lock:
            if self._psycopg_conn is not None:
                pg_sql = translate_qmark_to_pyformat(sql)
                cur = await self._psycopg_conn.execute(pg_sql, tuple(params))
                row = await cur.fetchone()
                return dict(row) if row is not None else None
            assert self._asyncpg_conn is not None
            pg_sql = translate_qmark_to_dollar(sql)
            row = await self._asyncpg_conn.fetchrow(pg_sql, *params)
            return dict(row) if row is not None else None

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        if self._psycopg_conn is None and self._asyncpg_conn is None:
            await self.connect()
        async with self._lock:
            if self._psycopg_conn is not None:
                pg_sql = translate_qmark_to_pyformat(sql)
                cur = await self._psycopg_conn.execute(pg_sql, tuple(params))
                rows = await cur.fetchall()
                return [dict(r) for r in rows]
            assert self._asyncpg_conn is not None
            pg_sql = translate_qmark_to_dollar(sql)
            rows = await self._asyncpg_conn.fetch(pg_sql, *params)
            return [dict(r) for r in rows]

    async def commit(self) -> None:
        # psycopg runs with autocommit=True and asyncpg autocommits outside explicit transactions.
        return None
