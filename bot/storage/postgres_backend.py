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
        self._conn_loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _is_connection_alive(self) -> bool:
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if self._conn_loop is not None and current_loop is not None and self._conn_loop is not current_loop:
            return False
        if self._psycopg_conn is not None:
            if getattr(self._psycopg_conn, "closed", False) or getattr(self._psycopg_conn, "broken", False):
                return False
            return True
        if self._asyncpg_conn is not None:
            is_closed = getattr(self._asyncpg_conn, "is_closed", None)
            if callable(is_closed):
                try:
                    if is_closed():
                        return False
                except Exception:
                    return False
            return True
        return False

    @staticmethod
    def _is_transient_error(exc: BaseException) -> bool:
        if isinstance(exc, (ConnectionError, OSError)):
            return True
        if psycopg is not None:
            op_err = getattr(psycopg, "OperationalError", None)
            if_err = getattr(psycopg, "InterfaceError", None)
            errs = tuple(e for e in (op_err, if_err) if isinstance(e, type))
            if errs and isinstance(exc, errs):
                return True
        cls_name = type(exc).__name__.lower()
        if cls_name in {
            "operationalerror",
            "interfaceerror",
            "connectiondoesnotexisterror",
            "connectionfailureerror",
            "cannotconnectnowerror",
        }:
            return True
        msg = str(exc).lower()
        return any(tok in msg for tok in ("closed", "terminated", "reset", "eof", "broken pipe", "connection lost"))

    async def _close_unlocked(self) -> None:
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
        self._conn_loop = None

    async def _connect_unlocked(self) -> None:
        if self._is_connection_alive():
            return
        if self._psycopg_conn is not None or self._asyncpg_conn is not None:
            # Drop stale/dead connection bound to a closed state or previous event loop.
            self._psycopg_conn = None
            self._asyncpg_conn = None
            self._conn_loop = None
        loop = asyncio.get_running_loop()
        if psycopg is not None:
            self._psycopg_conn = await psycopg.AsyncConnection.connect(
                self.database_url,
                autocommit=True,
                row_factory=dict_row,
                prepare_threshold=None,
                connect_timeout=10,
            )
            self._conn_loop = loop
            logger.info("Connected to PostgreSQL via psycopg v3 async")
        elif asyncpg is not None:
            self._asyncpg_conn = await asyncpg.connect(
                self.database_url,
                statement_cache_size=0,
                timeout=10,
            )
            self._conn_loop = loop
            logger.info("Connected to PostgreSQL via asyncpg")
        else:
            raise RuntimeError("No async PostgreSQL driver installed. Install psycopg[binary] or asyncpg.")

    async def connect(self) -> None:
        async with self._get_lock():
            await self._connect_unlocked()

    async def close(self) -> None:
        async with self._get_lock():
            await self._close_unlocked()

    async def _run_with_retry(self, runner: Any) -> Any:
        async with self._get_lock():
            last_exc: Optional[BaseException] = None
            for attempt in range(2):
                if not self._is_connection_alive():
                    await self._connect_unlocked()
                try:
                    return await runner()
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0 and self._is_transient_error(exc):
                        logger.warning("PostgreSQL transient error (%s); reconnecting and retrying once.", exc)
                        await self._close_unlocked()
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("PostgreSQL operation failed unexpectedly")

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        async def _run() -> Any:
            if self._psycopg_conn is not None:
                pg_sql = translate_qmark_to_pyformat(sql)
                return await self._psycopg_conn.execute(pg_sql, tuple(params))
            assert self._asyncpg_conn is not None
            pg_sql = translate_qmark_to_dollar(sql)
            return await self._asyncpg_conn.execute(pg_sql, *params)

        return await self._run_with_retry(_run)

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        async def _run() -> Optional[Dict[str, Any]]:
            if self._psycopg_conn is not None:
                pg_sql = translate_qmark_to_pyformat(sql)
                cur = await self._psycopg_conn.execute(pg_sql, tuple(params))
                row = await cur.fetchone()
                return dict(row) if row is not None else None
            assert self._asyncpg_conn is not None
            pg_sql = translate_qmark_to_dollar(sql)
            row = await self._asyncpg_conn.fetchrow(pg_sql, *params)
            return dict(row) if row is not None else None

        return await self._run_with_retry(_run)

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        async def _run() -> List[Dict[str, Any]]:
            if self._psycopg_conn is not None:
                pg_sql = translate_qmark_to_pyformat(sql)
                cur = await self._psycopg_conn.execute(pg_sql, tuple(params))
                rows = await cur.fetchall()
                return [dict(r) for r in rows]
            assert self._asyncpg_conn is not None
            pg_sql = translate_qmark_to_dollar(sql)
            rows = await self._asyncpg_conn.fetch(pg_sql, *params)
            return [dict(r) for r in rows]

        return await self._run_with_retry(_run)

    async def commit(self) -> None:
        # psycopg runs with autocommit=True and asyncpg autocommits outside explicit transactions.
        return None
