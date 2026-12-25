"""
Access control, owner/co-admin dynamic hierarchy, force-subscribe gate,
group pause guard, ban enforcement, maintenance mode, and sliding-window rate limiting.
"""

from collections import deque
import contextlib
import logging
import time
from typing import Deque, Dict, Optional, Set, Tuple

try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
except ImportError:
    class InlineKeyboardButton:
        def __init__(self, text, **kwargs):
            self.text = text
            self.__dict__.update(kwargs)

    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

from bot.config import (
    ADMIN_USER_IDS,
    OWNER_USER_IDS,
    RATE_LIMIT_REQUESTS,
    RATE_LIMIT_WINDOW,
)
from bot.constants import ADMIN_PERMISSIONS
from bot.database import (
    get_bot_config,
    get_group_settings,
    is_user_banned,
    is_user_vip,
    list_bot_admins,
    touch_user,
)
from bot.i18n.texts import get_text

logger = logging.getLogger(__name__)

# Dynamic co-admin cache
_ADMIN_CACHE_TTL = 30.0
_dynamic_admins_set: Set[int] = set()
_dynamic_admin_perms: Dict[int, Set[str]] = {}
_dynamic_admins_loaded_at: float = 0.0

# Throttled touch_user cache: user_id -> last_touch_monotonic
_TOUCH_TTL = 60.0
_touch_cache: Dict[int, float] = {}

# Force-subscribe cache: (user_id, channel) -> (allowed, expires_at_monotonic)
_FORCESUB_TTL = 300.0
_forcesub_cache: Dict[Tuple[int, str], Tuple[bool, float]] = {}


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
        if len(_buckets := self._buckets) > self.max_tracked_users:
            for uid in list(_buckets.keys())[: len(_buckets) // 2]:
                q = _buckets.get(uid)
                if not q or q[-1] < cutoff:
                    _buckets.pop(uid, None)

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


def invalidate_admin_cache() -> None:
    """Clear dynamic co-admin cache so changes take effect immediately."""
    global _dynamic_admins_loaded_at
    _dynamic_admins_loaded_at = 0.0
    _dynamic_admins_set.clear()
    _dynamic_admin_perms.clear()


def invalidate_forcesub_cache(user_id: Optional[int] = None) -> None:
    """Clear force-subscribe cache for a user (or everyone)."""
    if user_id is None:
        _forcesub_cache.clear()
    else:
        for key in [k for k in _forcesub_cache if k[0] == int(user_id)]:
            _forcesub_cache.pop(key, None)


def is_owner(user_id: Optional[int]) -> bool:
    """Return True if the Telegram user ID is a configured bot owner."""
    if not user_id:
        return False
    return int(user_id) in OWNER_USER_IDS


def is_admin(user_id: Optional[int]) -> bool:
    """Return True if the Telegram user ID is an owner, env admin, or cached dynamic co-admin."""
    if not user_id:
        return False
    uid = int(user_id)
    return uid in OWNER_USER_IDS or uid in ADMIN_USER_IDS or uid in _dynamic_admins_set


async def refresh_dynamic_admins(force: bool = False) -> Set[int]:
    """Refresh cached dynamic co-admin IDs and permission sets from database."""
    global _dynamic_admins_set, _dynamic_admin_perms, _dynamic_admins_loaded_at
    now = time.monotonic()
    if not force and _dynamic_admins_loaded_at > 0 and (now - _dynamic_admins_loaded_at) < _ADMIN_CACHE_TTL:
        return set(_dynamic_admins_set)
    try:
        rows = await list_bot_admins()
        new_ids: Set[int] = set()
        new_perms: Dict[int, Set[str]] = {}
        for r in rows:
            if r.get("user_id"):
                uid = int(r["user_id"])
                new_ids.add(uid)
                raw_p = r.get("permissions")
                if isinstance(raw_p, (list, tuple, set)):
                    new_perms[uid] = {str(p) for p in raw_p if str(p) in ADMIN_PERMISSIONS}
                else:
                    new_perms[uid] = set(ADMIN_PERMISSIONS)
        _dynamic_admins_set = new_ids
        _dynamic_admin_perms = new_perms
        _dynamic_admins_loaded_at = now
    except Exception as exc:
        logger.debug("Failed to refresh dynamic admins cache: %s", exc)
    return set(_dynamic_admins_set)


async def is_admin_async(user_id: Optional[int]) -> bool:
    """Check owner/env/dynamic co-admin status with fresh DB cache."""
    if not user_id:
        return False
    uid = int(user_id)
    if uid in OWNER_USER_IDS or uid in ADMIN_USER_IDS:
        return True
    await refresh_dynamic_admins()
    return uid in _dynamic_admins_set


async def has_permission_async(user_id: Optional[int], perm: str) -> bool:
    """Check whether user has a specific delegated admin permission (owners/env admins always pass)."""
    if not user_id:
        return False
    uid = int(user_id)
    if uid in OWNER_USER_IDS or uid in ADMIN_USER_IDS:
        return True
    await refresh_dynamic_admins()
    return perm in _dynamic_admin_perms.get(uid, set())


async def get_admin_permissions_async(user_id: Optional[int]) -> Set[str]:
    """Return effective admin permission set for a user."""
    if not user_id:
        return set()
    uid = int(user_id)
    if uid in OWNER_USER_IDS or uid in ADMIN_USER_IDS:
        return set(ADMIN_PERMISSIONS)
    await refresh_dynamic_admins()
    return set(_dynamic_admin_perms.get(uid, set()))


async def _throttled_touch_user(user_id: int, display_name: str, username: str) -> None:
    now = time.monotonic()
    if len(_touch_cache) > 5000:
        cutoff = now - _TOUCH_TTL
        for k in [uid for uid, ts in _touch_cache.items() if ts < cutoff]:
            _touch_cache.pop(k, None)
        if len(_touch_cache) > 5000:
            _touch_cache.clear()
    last = _touch_cache.get(user_id, 0.0)
    if (now - last) < _TOUCH_TTL:
        return
    _touch_cache[user_id] = now
    with contextlib.suppress(Exception):
        await touch_user(user_id, display_name=display_name, username=username)


async def check_force_subscribe(bot: object, user_id: int) -> Tuple[bool, str]:
    """
    Verify user membership in the configured force_sub_channel.
    Returns (allowed, channel_ref). Fails open if channel is unreachable to avoid locking out users.
    """
    channel = (await get_bot_config("force_sub_channel", "") or "").strip()
    if not channel:
        return True, ""
    if bot is None or not user_id:
        return True, channel

    cache_key = (int(user_id), channel.lower())
    now = time.monotonic()
    cached = _forcesub_cache.get(cache_key)
    if cached and cached[1] > now:
        return cached[0], channel

    try:
        member = await bot.get_chat_member(channel, int(user_id))
        status = str(getattr(member, "status", "") or "").lower()
        allowed = status in {"member", "administrator", "creator"}
        if len(_forcesub_cache) > 5000:
            _forcesub_cache.clear()
        _forcesub_cache[cache_key] = (allowed, now + (_FORCESUB_TTL if allowed else 20.0))
        return allowed, channel
    except Exception as exc:
        logger.warning("Force-sub check failed for channel=%s user=%s: %s", channel, user_id, exc)
        return True, channel


def _build_forcesub_markup(channel: str, lang: str) -> InlineKeyboardMarkup:
    rows = []
    if channel.startswith("@"):
        url = f"https://t.me/{channel.lstrip('@')}"
        rows.append([InlineKeyboardButton("📢 اشترك في القناة" if lang == "ar" else "📢 Join Channel", url=url)])
    elif channel.startswith("https://t.me/") or channel.startswith("http://t.me/"):
        rows.append([InlineKeyboardButton("📢 اشترك في القناة" if lang == "ar" else "📢 Join Channel", url=channel)])
    rows.append([InlineKeyboardButton("✅ تحقق من الاشتراك" if lang == "ar" else "✅ Verify Subscription", callback_data="fsub:check")])
    return InlineKeyboardMarkup(rows)


async def _notify_block(update: object, text: str, is_callback: bool, reply_markup: object = None) -> None:
    if is_callback:
        query = getattr(update, "callback_query", None)
        if query:
            with contextlib.suppress(Exception):
                await query.answer(text[:190], show_alert=True)
            if reply_markup is not None:
                msg = getattr(query, "message", None)
                if msg:
                    with contextlib.suppress(Exception):
                        await msg.reply_text(text, reply_markup=reply_markup)
            return
    msg = getattr(update, "effective_message", None)
    if msg:
        with contextlib.suppress(Exception):
            if reply_markup is not None:
                await msg.reply_text(text, reply_markup=reply_markup)
            else:
                await msg.reply_text(text)


async def enforce_guards(
    update: object,
    context: object = None,
    *,
    lang: str = "ar",
    is_callback: bool = False,
) -> bool:
    """
    Run common request guards (throttled user tracking, admin bypass, ban check,
    maintenance mode, group pause, force-sub in private chats, rate limit).
    Returns True if request may proceed, False if blocked and user was notified.
    """
    user = getattr(update, "effective_user", None)
    if not user or not getattr(user, "id", 0):
        return True

    user_id = int(user.id)
    display_name = getattr(user, "full_name", "") or ""
    username = getattr(user, "username", "") or ""
    await _throttled_touch_user(user_id, display_name=display_name, username=username)

    if await is_admin_async(user_id):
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

    chat = getattr(update, "effective_chat", None)
    chat_type = str(getattr(chat, "type", "") or "").lower()
    if chat and chat_type in {"group", "supergroup"}:
        with contextlib.suppress(Exception):
            gcfg = await get_group_settings(int(chat.id))
            if not gcfg.get("enabled", True):
                return False

    vip = False
    with contextlib.suppress(Exception):
        vip = await is_user_vip(user_id)

    # Allow fsub verification callback to pass through
    if is_callback:
        query = getattr(update, "callback_query", None)
        if getattr(query, "data", "") == "fsub:check":
            return True

    if chat_type == "private" and not vip and context is not None:
        bot = getattr(context, "bot", None)
        with contextlib.suppress(Exception):
            ok, channel = await check_force_subscribe(bot, user_id)
            if not ok and channel:
                await _notify_block(
                    update,
                    get_text("forcesub_required", lang),
                    is_callback,
                    reply_markup=_build_forcesub_markup(channel, lang),
                )
                return False

    if not vip:
        allowed, retry_after = default_rate_limiter.check(user_id)
        if not allowed:
            await _notify_block(update, get_text("rate_limited", lang, seconds=retry_after), is_callback)
            return False

    return True
