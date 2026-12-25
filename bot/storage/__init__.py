"""
Storage package providing multi-backend async persistence.
"""

from bot.storage.base import (
    StorageBackend,
    translate_qmark_to_dollar,
    translate_qmark_to_pyformat,
)
from bot.storage.factory import create_storage_backend
from bot.storage.postgres_backend import PostgresBackend
from bot.storage.sqlite_backend import SQLiteBackend
from bot.storage.turso_backend import TursoBackend

__all__ = [
    "StorageBackend",
    "SQLiteBackend",
    "TursoBackend",
    "PostgresBackend",
    "create_storage_backend",
    "translate_qmark_to_pyformat",
    "translate_qmark_to_dollar",
]
