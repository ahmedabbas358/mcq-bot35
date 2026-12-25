"""
Core infrastructure package: formatting, middleware guards, and serverless runtime.
"""

from bot.core.formatting import (
    bold,
    chunk_text,
    code,
    esc,
    italic,
    pre,
    safe_edit,
    safe_reply,
    safe_send_message,
    strip_html_tags,
)
from bot.core.middleware import (
    RateLimiter,
    default_rate_limiter,
    enforce_guards,
    is_admin,
)
from bot.core.runtime import BotRuntime, runtime

__all__ = [
    "esc",
    "bold",
    "italic",
    "code",
    "pre",
    "strip_html_tags",
    "chunk_text",
    "safe_send_message",
    "safe_reply",
    "safe_edit",
    "RateLimiter",
    "default_rate_limiter",
    "is_admin",
    "enforce_guards",
    "BotRuntime",
    "runtime",
]
