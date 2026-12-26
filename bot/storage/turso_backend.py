"""
Turso / LibSQL HTTP v2 pipeline backend.
Zero native C dependencies — ideal for Vercel serverless cold starts.
"""

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional, Sequence
import urllib.request

try:
    import httpx
except ImportError:
    httpx = None

from bot.storage.base import StorageBackend

logger = logging.getLogger(__name__)


def _normalize_turso_url(raw_url: str) -> str:
    url = (raw_url or "").strip().rstrip("/")
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://"):]
    elif url.startswith("wss://"):
        url = "https://" + url[len("wss://"):]
    if not url.endswith("/v2/pipeline"):
        url = f"{url}/v2/pipeline"
    return url


def _encode_arg(value: Any) -> Dict[str, Any]:
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray)):
        import base64
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode("ascii")}
    return {"type": "text", "value": str(value)}


def _decode_cell(cell: Dict[str, Any]) -> Any:
    ctype = cell.get("type")
    if ctype == "null":
        return None
    if ctype == "integer":
        return int(cell.get("value", 0))
    if ctype == "float":
        return float(cell.get("value", 0.0))
    if ctype == "blob":
        import base64
        return base64.b64decode(cell.get("base64", ""))
    return cell.get("value")


class TursoBackend(StorageBackend):
    """Async Turso HTTP pipeline backend."""

    backend_name = "turso"
    dialect = "sqlite"
    is_persistent = True

    def __init__(self, database_url: str, auth_token: str) -> None:
        self.endpoint = _normalize_turso_url(database_url)
        self.auth_token = auth_token.strip()
        self._client: Optional[Any] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None

    async def connect(self) -> None:
        if httpx is not None:
            loop = asyncio.get_running_loop()
            if self._client is None or self._client_loop is not loop:
                self._client = httpx.AsyncClient(timeout=15.0)
                self._client_loop = loop
        logger.info("Turso HTTP backend configured for %s", self.endpoint)

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception as exc:
                logger.warning("Error closing Turso HTTP client: %s", exc)
            finally:
                self._client = None
                self._client_loop = None

    async def _pipeline(self, sql: str, params: Sequence[Any] = ()) -> Dict[str, Any]:
        payload = {
            "requests": [
                {
                    "type": "execute",
                    "stmt": {
                        "sql": sql,
                        "args": [_encode_arg(p) for p in params],
                    },
                },
                {"type": "close"},
            ]
        }
        headers = {
            "Authorization": f"Bearer {self.auth_token}",
            "Content-Type": "application/json",
        }
        data: Dict[str, Any] = {}
        for attempt in range(2):
            try:
                if httpx is not None:
                    loop = asyncio.get_running_loop()
                    if self._client is None or self._client_loop is not loop:
                        await self.connect()
                    assert self._client is not None
                    resp = await self._client.post(self.endpoint, json=payload, headers=headers)
                    resp.raise_for_status()
                    data = resp.json()
                else:
                    def _post_urllib() -> Dict[str, Any]:
                        req = urllib.request.Request(
                            self.endpoint,
                            data=json.dumps(payload).encode("utf-8"),
                            headers=headers,
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=15) as r:
                            return json.loads(r.read().decode("utf-8"))

                    data = await asyncio.to_thread(_post_urllib)
                break
            except Exception as exc:
                transient_types: tuple = (ConnectionError, OSError)
                if httpx is not None:
                    transient_types = transient_types + (httpx.TransportError,)
                if attempt == 0 and isinstance(exc, transient_types):
                    logger.warning("Turso transient transport error (%s); retrying once.", exc)
                    self._client = None
                    self._client_loop = None
                    continue
                raise

        results = data.get("results") or []
        if not results:
            raise RuntimeError("Empty Turso pipeline response")
        first = results[0]
        if first.get("type") == "error":
            err = first.get("error", {})
            raise RuntimeError(f"Turso SQL error: {err.get('message', err)}")
        return first.get("response", {}).get("result", {})

    def _rows_from_result(self, result: Dict[str, Any]) -> List[Dict[str, Any]]:
        cols = [c.get("name", f"col_{i}") for i, c in enumerate(result.get("cols") or [])]
        rows: List[Dict[str, Any]] = []
        for raw_row in result.get("rows") or []:
            rows.append({cols[i]: _decode_cell(cell) for i, cell in enumerate(raw_row)})
        return rows

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        result = await self._pipeline(sql, params)
        return result

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        rows = await self.fetchall(sql, params)
        return rows[0] if rows else None

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        result = await self._pipeline(sql, params)
        return self._rows_from_result(result)

    async def commit(self) -> None:
        # Turso HTTP pipeline executes statements in autocommit mode per request.
        return None
