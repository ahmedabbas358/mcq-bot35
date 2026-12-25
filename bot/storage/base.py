"""
Abstract storage backend interface and SQL placeholder translation helpers.
"""

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Sequence, Tuple


def translate_qmark_to_pyformat(sql: str) -> str:
    """Convert '?' placeholders outside single-quoted string literals to '%s'."""
    out: List[str] = []
    in_quote = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_quote and i + 1 < length and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_quote = not in_quote
        elif ch == "?" and not in_quote:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def translate_qmark_to_dollar(sql: str) -> str:
    """Convert '?' placeholders outside single-quoted string literals to '$1', '$2', ..."""
    out: List[str] = []
    in_quote = False
    idx = 0
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_quote and i + 1 < length and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_quote = not in_quote
        elif ch == "?" and not in_quote:
            idx += 1
            out.append(f"${idx}")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class StorageBackend(ABC):
    """Unified async database abstraction for SQLite, Turso (LibSQL), and PostgreSQL."""

    backend_name: str = "unknown"
    dialect: str = "sqlite"
    is_persistent: bool = True

    @abstractmethod
    async def connect(self) -> None:
        """Open connection/session resources."""

    @abstractmethod
    async def close(self) -> None:
        """Close connection/session resources cleanly."""

    @abstractmethod
    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        """Execute a statement (DDL/DML) with positional '?' parameters."""

    @abstractmethod
    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        """Execute a query and return a single row dict or None."""

    @abstractmethod
    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        """Execute a query and return all rows as dicts."""

    @abstractmethod
    async def commit(self) -> None:
        """Commit the current transaction if applicable."""
