"""
Serverless-safe Telegram BotRuntime managing lazy Application initialization,
update deduplication, webhook registration, and self-healing health checks.
"""

import asyncio
import contextlib
import logging
import os
import time
from typing import Any, Dict, Optional

try:
    from telegram import Update
except ImportError:
    Update = None

from bot.config import (
    TELEGRAM_BOT_USERNAME,
    get_bot_token,
    resolve_public_base_url,
    resolve_webhook_secret,
)
from bot.database import (
    claim_update_id,
    init_db,
    log_audit_event,
)

logger = logging.getLogger(__name__)


class BotRuntime:
    """Singleton lifecycle controller for webhook / serverless execution (Vercel)."""

    def __init__(self) -> None:
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._app: Optional[Any] = None
        self._initialized: bool = False
        self._started_at: float = time.time()
        self._bot_username: str = ""

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    @property
    def uptime_seconds(self) -> int:
        return max(0, int(time.time() - self._started_at))

    async def get_application(self) -> Any:
        """Lazily build and initialize the PTB Application and database schema."""
        if self._initialized and self._app is not None:
            return self._app

        async with self._get_lock():
            if self._initialized and self._app is not None:
                return self._app

            await init_db()
            from bot.app import build_application

            app = build_application(for_webhook=True)
            await app.initialize()
            with contextlib.suppress(Exception):
                username = (getattr(app.bot, "username", None) or "").strip().lstrip("@")
                bot_id = getattr(app.bot, "id", None)
                if not username or not bot_id:
                    me = await app.bot.get_me()
                    username = (getattr(me, "username", "") or "").strip().lstrip("@")
                    bot_id = getattr(me, "id", None)
                if username:
                    self._bot_username = username
                    app.bot_data["bot_username"] = username
                if bot_id:
                    app.bot_data["bot_id"] = bot_id
            self._app = app
            self._initialized = True
            logger.info("BotRuntime initialized for serverless webhook processing")
            return self._app

    async def get_bot_username(self) -> str:
        """Return configured or auto-discovered Telegram bot username without blocking offline tests."""
        env_user = (os.getenv("TELEGRAM_BOT_USERNAME", "") or TELEGRAM_BOT_USERNAME).strip().lstrip("@")
        if env_user:
            return env_user
        if self._bot_username:
            return self._bot_username
        if not get_bot_token():
            return ""
        try:
            app = await asyncio.wait_for(self.get_application(), timeout=4.0)
            return self._bot_username or (app.bot_data.get("bot_username") or "")
        except Exception:
            return self._bot_username

    async def process_webhook_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Deduplicate and process a single Telegram webhook update payload."""
        if Update is None:
            raise RuntimeError("python-telegram-bot is not installed")

        await init_db()
        update_id = payload.get("update_id")
        if isinstance(update_id, int):
            claimed = await claim_update_id(update_id)
            if not claimed:
                logger.debug("Skipping duplicate Telegram update_id=%s", update_id)
                return {"ok": True, "duplicate": True, "update_id": update_id}

        app = await self.get_application()
        try:
            update = Update.de_json(payload, app.bot)
            if update is None:
                return {"ok": False, "error": "invalid_update"}
            await app.process_update(update)
            return {"ok": True, "update_id": update_id}
        except Exception as exc:
            logger.exception("Error processing webhook update %s: %s", update_id, exc)
            await log_audit_event("ERROR", "webhook_update_error", details=f"update_id={update_id}: {exc}")
            # Return ok=False in dict so callers can log while webhook endpoint still responds 200 to prevent storm retries
            return {"ok": False, "update_id": update_id, "error": str(exc)}

    async def register_webhook(self, base_url: str = "", drop_pending: bool = False) -> Dict[str, Any]:
        """Register Telegram webhook pointing to <base_url>/api/webhook with deterministic secret token."""
        resolved_base = resolve_public_base_url(base_url)
        if not resolved_base:
            raise ValueError("Public base URL is not configured (set PUBLIC_BASE_URL or deploy on Vercel).")

        token = get_bot_token()
        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN is missing.")

        app = await self.get_application()
        webhook_url = f"{resolved_base.rstrip('/')}/api/webhook"
        secret = resolve_webhook_secret(token)

        allowed = Update.ALL_TYPES if Update is not None else None
        result = await app.bot.set_webhook(
            url=webhook_url,
            secret_token=secret or None,
            allowed_updates=allowed,
            max_connections=40,
            drop_pending_updates=drop_pending,
        )

        from bot.app import register_bot_commands
        with contextlib.suppress(Exception):
            await register_bot_commands(app.bot)

        await log_audit_event("INFO", "webhook_registered", details=f"url={webhook_url} ok={result}")
        return {
            "ok": bool(result),
            "webhook_url": webhook_url,
            "secret_enabled": bool(secret),
            "drop_pending_updates": drop_pending,
        }

    async def get_webhook_status(self, base_url_hint: str = "") -> Dict[str, Any]:
        """Inspect Telegram webhook status and compare against expected production URL."""
        expected_base = resolve_public_base_url(base_url_hint)
        expected_url = f"{expected_base.rstrip('/')}/api/webhook" if expected_base else ""
        try:
            app = await self.get_application()
            info = await app.bot.get_webhook_info()
            current_url = getattr(info, "url", "") or ""
            return {
                "ok": True,
                "url": current_url,
                "expected_url": expected_url,
                "url_matches": bool(expected_url and current_url == expected_url),
                "pending_update_count": int(getattr(info, "pending_update_count", 0) or 0),
                "last_error_message": getattr(info, "last_error_message", "") or "",
                "last_error_date": str(getattr(info, "last_error_date", "") or ""),
                "max_connections": int(getattr(info, "max_connections", 0) or 0),
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": str(exc),
                "url": "",
                "expected_url": expected_url,
                "url_matches": False,
            }

    async def ensure_webhook_healthy(self, base_url_hint: str = "") -> Dict[str, Any]:
        """Re-register webhook automatically if missing or pointed at a wrong/old URL."""
        status = await self.get_webhook_status(base_url_hint)
        expected_base = resolve_public_base_url(base_url_hint)
        if expected_base and (not status.get("url") or not status.get("url_matches")):
            try:
                sync_res = await self.register_webhook(expected_base, drop_pending=False)
                return {"action": "re_registered", "sync": sync_res, "previous_status": status}
            except Exception as exc:
                await log_audit_event("ERROR", "webhook_auto_sync_failed", details=str(exc))
                return {"action": "sync_failed", "error": str(exc), "status": status}
        return {"action": "healthy", "status": status}

    async def shutdown(self) -> None:
        async with self._get_lock():
            if self._app is not None:
                with contextlib.suppress(Exception):
                    await self._app.shutdown()
                self._app = None
                self._initialized = False


runtime = BotRuntime()
