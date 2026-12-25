"""
Web module: FastAPI ASGI app, Telegram webhook router, Web Admin Console, and keep_alive helper.
"""

from bot.web.app import app, keep_alive, run_web

__all__ = ["app", "keep_alive", "run_web"]
