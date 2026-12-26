"""
Async SQLite backend using aiosqlite when available, falling back cleanly
to stdlib sqlite3 via asyncio.to_thread for minimal environments.
"""

import asyncio
import logging
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional, Sequence

try:
    import aiosqlite
except ImportError:
    aiosqlite = None

from bot.config import IS_VERCEL
from bot.storage.base import StorageBackend

logger = logging.getLogger(__name__)


class SQLiteBackend(StorageBackend):
    """SQLite storage backend with WAL mode and busy_timeout."""

    backend_name = "sqlite"
    dialect = "sqlite"

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.is_persistent = not (IS_VERCEL and db_path.startswith("/tmp"))
        self._aio_conn: Optional[Any] = None
        self._sync_conn: Optional[sqlite3.Connection] = None
        self._conn_loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _ensure_parent_dir(self) -> None:
        if self.db_path == ":memory:":
            return
        try:
            parent = Path(self.db_path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.warning("Could not create DB parent directory for %s: %s", self.db_path, exc)

    async def _connect_unlocked(self) -> None:
        loop = asyncio.get_running_loop()
        if self._aio_conn is not None:
            if self._conn_loop is loop:
                return
            self._aio_conn = None
            self._conn_loop = None
        if self._sync_conn is not None:
            return
        self._ensure_parent_dir()
        if aiosqlite is not None:
            conn = await aiosqlite.connect(self.db_path, timeout=15.0)
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode = WAL")
            await conn.execute("PRAGMA synchronous = NORMAL")
            await conn.execute("PRAGMA busy_timeout = 10000")
            await conn.execute("PRAGMA foreign_keys = ON")
            self._aio_conn = conn
            self._conn_loop = loop
            logger.info("Connected to SQLite via aiosqlite (%s)", self.db_path)
        else:
            def _open_sync() -> sqlite3.Connection:
                conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute("PRAGMA busy_timeout = 10000")
                conn.execute("PRAGMA foreign_keys = ON")
                return conn

            self._sync_conn = await asyncio.to_thread(_open_sync)
            self._conn_loop = loop
            logger.info("Connected to SQLite via stdlib sqlite3 fallback (%s)", self.db_path)

    async def connect(self) -> None:
        async with self._get_lock():
            await self._connect_unlocked()

    async def raw_connection(self) -> Any:
        """Return underlying connection object for legacy DB.conn() callers."""
        async with self._get_lock():
            await self._connect_unlocked()
            return self._aio_conn if self._aio_conn is not None else self._sync_conn

    async def close(self) -> None:
        async with self._get_lock():
            if self._aio_conn is not None:
                try:
                    await self._aio_conn.close()
                except Exception as exc:
                    logger.warning("Error closing aiosqlite connection: %s", exc)
                finally:
                    self._aio_conn = None
            if self._sync_conn is not None:
                conn = self._sync_conn
                self._sync_conn = None
                try:
                    await asyncio.to_thread(conn.close)
                except Exception as exc:
                    logger.warning("Error closing sqlite3 connection: %s", exc)
            self._conn_loop = None

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        async with self._get_lock():
            await self._connect_unlocked()
            if self._aio_conn is not None:
                return await self._aio_conn.execute(sql, tuple(params))
            assert self._sync_conn is not None
            return await asyncio.to_thread(self._sync_conn.execute, sql, tuple(params))

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        async with self._get_lock():
            await self._connect_unlocked()
            if self._aio_conn is not None:
                cur = await self._aio_conn.execute(sql, tuple(params))
                row = await cur.fetchone()
                return dict(row) if row is not None else None
            assert self._sync_conn is not None

            def _run() -> Optional[Dict[str, Any]]:
                cur = self._sync_conn.execute(sql, tuple(params))
                row = cur.fetchone()
                return dict(row) if row is not None else None

            return await asyncio.to_thread(_run)

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        async with self._get_lock():
            await self._connect_unlocked()
            if self._aio_conn is not None:
                cur = await self._aio_conn.execute(sql, tuple(params))
                rows = await cur.fetchall()
                return [dict(r) for r in rows]
            assert self._sync_conn is not None

            def _run() -> List[Dict[str, Any]]:
                cur = self._sync_conn.execute(sql, tuple(params))
                rows = cur.fetchall()
                return [dict(r) for r in rows]

            return await asyncio.to_thread(_run)

    async def commit(self) -> None:
        async with self._get_lock():
            if self._aio_conn is not None:
                await self._aio_conn.commit()
            elif self._sync_conn is not None:
                await asyncio.to_thread(self._sync_conn.commit)
