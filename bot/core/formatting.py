"""
Safe HTML formatting, message chunking, and resilient Telegram send/reply/edit helpers.
"""

import contextlib
import html
import logging
import re
from typing import Any, List, Optional

try:
    from telegram.error import BadRequest
except ImportError:
    class BadRequest(Exception):
        pass

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")


def esc(value: Any) -> str:
    """Escape text safely for Telegram HTML parse mode."""
    return html.escape(str(value if value is not None else ""), quote=False)


def bold(text: Any) -> str:
    return f"<b>{esc(text)}</b>"


def italic(text: Any) -> str:
    return f"<i>{esc(text)}</i>"


def code(text: Any) -> str:
    return f"<code>{esc(text)}</code>"


def pre(text: Any) -> str:
    return f"<pre>{esc(text)}</pre>"


def strip_html_tags(text: str) -> str:
    """Remove HTML tags and unescape HTML entities for plain-text fallback."""
    if not text:
        return ""
    stripped = _TAG_RE.sub("", text)
    return html.unescape(stripped)


def chunk_text(text: str, max_len: int = 3900) -> List[str]:
    """Split long text cleanly on paragraph/line boundaries under Telegram's 4096-char limit."""
    raw = str(text or "")
    if len(raw) <= max_len:
        return [raw]

    chunks: List[str] = []
    remaining = raw
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n\n", 0, max_len)
        if split_at == -1:
            split_at = remaining.rfind("\n", 0, max_len)
        if split_at == -1:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def safe_send_message(
    bot: Any,
    chat_id: Any,
    text: str,
    reply_markup: Any = None,
    parse_mode: Optional[str] = "HTML",
    **kwargs: Any,
) -> Optional[Any]:
    """Send message safely with automatic chunking and plain-text entity fallback."""
    chunks = chunk_text(text)
    last_msg = None
    for idx, chunk in enumerate(chunks):
        markup = reply_markup if idx == len(chunks) - 1 else None
        try:
            send_kwargs = dict(kwargs)
            if parse_mode:
                send_kwargs["parse_mode"] = parse_mode
            if markup is not None:
                send_kwargs["reply_markup"] = markup
            last_msg = await bot.send_message(chat_id=chat_id, text=chunk, **send_kwargs)
        except BadRequest as exc:
            logger.debug("send_message BadRequest (%s); retrying plain text", exc)
            plain = strip_html_tags(chunk) if parse_mode == "HTML" else chunk
            with contextlib.suppress(Exception):
                retry_kwargs = dict(kwargs)
                if markup is not None:
                    retry_kwargs["reply_markup"] = markup
                last_msg = await bot.send_message(chat_id=chat_id, text=plain, **retry_kwargs)
        except Exception as exc:
            logger.warning("safe_send_message failed for %s: %s", chat_id, exc)
    return last_msg


async def safe_reply(
    message: Any,
    text: str,
    reply_markup: Any = None,
    parse_mode: Optional[str] = "HTML",
    **kwargs: Any,
) -> Optional[Any]:
    """Reply safely with automatic chunking and plain-text entity fallback."""
    if not message:
        return None
    chunks = chunk_text(text)
    last_msg = None
    for idx, chunk in enumerate(chunks):
        markup = reply_markup if idx == len(chunks) - 1 else None
        try:
            send_kwargs = dict(kwargs)
            if parse_mode:
                send_kwargs["parse_mode"] = parse_mode
            if markup is not None:
                send_kwargs["reply_markup"] = markup
            last_msg = await message.reply_text(chunk, **send_kwargs)
        except BadRequest as exc:
            logger.debug("reply_text BadRequest (%s); retrying plain text", exc)
            plain = strip_html_tags(chunk) if parse_mode == "HTML" else chunk
            with contextlib.suppress(Exception):
                retry_kwargs = dict(kwargs)
                if markup is not None:
                    retry_kwargs["reply_markup"] = markup
                last_msg = await message.reply_text(plain, **retry_kwargs)
        except Exception as exc:
            logger.warning("safe_reply failed: %s", exc)
    return last_msg


async def safe_edit(
    target: Any,
    text: str,
    reply_markup: Any = None,
    parse_mode: Optional[str] = "HTML",
    **kwargs: Any,
) -> bool:
    """Edit a callback query message or message safely, ignoring 'not modified' errors."""
    if not target:
        return False
    edit_fn = getattr(target, "edit_message_text", None) or getattr(target, "edit_text", None)
    if edit_fn is None:
        return False
    short_text = chunk_text(text, max_len=4000)[0]
    try:
        edit_kwargs = dict(kwargs)
        if parse_mode:
            edit_kwargs["parse_mode"] = parse_mode
        if reply_markup is not None:
            edit_kwargs["reply_markup"] = reply_markup
        await edit_fn(short_text, **edit_kwargs)
        return True
    except BadRequest as exc:
        msg = str(exc).lower()
        if "message is not modified" in msg:
            return True
        logger.debug("safe_edit BadRequest (%s); retrying plain text", exc)
        plain = strip_html_tags(short_text) if parse_mode == "HTML" else short_text
        try:
            retry_kwargs = dict(kwargs)
            if reply_markup is not None:
                retry_kwargs["reply_markup"] = reply_markup
            await edit_fn(plain, **retry_kwargs)
            return True
        except Exception:
            return False
    except Exception as exc:
        logger.debug("safe_edit failed: %s", exc)
        return False
