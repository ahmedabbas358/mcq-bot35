"""
Access control, ban enforcement, maintenance mode, and sliding-window rate limiting middleware.
"""

from collections import deque
import contextlib
import logging
import time
from typing import Deque, Dict, Optional, Tuple

from bot.config import (
    ADMIN_USER_IDS,
    RATE_LIMIT_REQUESTS,
    RATE_LIMIT_WINDOW,
)
from bot.database import (
    get_bot_config,
    is_user_banned,
    is_user_vip,
    touch_user,
)
from bot.i18n.texts import get_text

logger = logging.getLogger(__name__)


class RateLimiter:
    """In-memory sliding-window per-user rate limiter with bounded storage."""

    def __init__(
        self,
        max_requests: int = RATE_LIMIT_REQUESTS,
        window_seconds: int = RATE_LIMIT_WINDOW,
        max_tracked_users: int = 5000,
    ) -> None:
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = max(1, int(window_seconds))
        self.max_tracked_users = max(100, int(max_tracked_users))
        self._buckets: Dict[int, Deque[float]] = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        if len(self._buckets) > self.max_tracked_users:
            for uid in list(self._buckets.keys())[: len(self._buckets) // 2]:
                q = self._buckets.get(uid)
                if not q or q[-1] < cutoff:
                    self._buckets.pop(uid, None)

    def check(self, user_id: int) -> Tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        if not user_id:
            return True, 0
        now = time.monotonic()
        self._prune(now)
        bucket = self._buckets.setdefault(user_id, deque())
        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
            return False, retry_after
        bucket.append(now)
        return True, 0

    def reset(self, user_id: Optional[int] = None) -> None:
        if user_id is None:
            self._buckets.clear()
        else:
            self._buckets.pop(user_id, None)


default_rate_limiter = RateLimiter()


def is_admin(user_id: Optional[int]) -> bool:
    """Return True if the Telegram user ID is configured as a bot admin."""
    if not user_id:
        return False
    return int(user_id) in ADMIN_USER_IDS


async def _notify_block(update: object, text: str, is_callback: bool) -> None:
    if is_callback:
        query = getattr(update, "callback_query", None)
        if query:
            with contextlib.suppress(Exception):
                await query.answer(text, show_alert=True)
            return
    msg = getattr(update, "effective_message", None)
    if msg:
        with contextlib.suppress(Exception):
            await msg.reply_text(text)


async def enforce_guards(
    update: object,
    context: object = None,
    *,
    lang: str = "ar",
    is_callback: bool = False,
) -> bool:
    """
    Run common request guards (user tracking, ban check, maintenance mode, rate limit).
    Returns True if request may proceed, False if blocked and user was notified.
    """
    user = getattr(update, "effective_user", None)
    if not user or not getattr(user, "id", 0):
        return True

    user_id = int(user.id)
    display_name = getattr(user, "full_name", "") or ""
    username = getattr(user, "username", "") or ""
    with contextlib.suppress(Exception):
        await touch_user(user_id, display_name=display_name, username=username)

    if is_admin(user_id):
        return True

    with contextlib.suppress(Exception):
        if await is_user_banned(user_id):
            await _notify_block(update, get_text("user_banned", lang), is_callback)
            return False

    with contextlib.suppress(Exception):
        maint = (await get_bot_config("maintenance_mode", "false") or "false").strip().lower()
        if maint in {"1", "true", "yes", "on"}:
            reason = (await get_bot_config("maintenance_reason", "") or "").strip()
            msg = get_text("maintenance_active", lang)
            if reason:
                msg = f"{msg}\n{reason}"
            await _notify_block(update, msg, is_callback)
            return False

    vip = False
    with contextlib.suppress(Exception):
        vip = await is_user_vip(user_id)
    if not vip:
        allowed, retry_after = default_rate_limiter.check(user_id)
        if not allowed:
            await _notify_block(update, get_text("rate_limited", lang, seconds=retry_after), is_callback)
            return False

    return True
