"""
Vercel Serverless ASGI entrypoint exposing the FastAPI app.
Includes Telegram webhook (/api/webhook), self-healing cron (/api/cron/maintenance),
public interactive quiz portal, and secured Web Admin Console (/admin).
"""

from bot.web.app import app

__all__ = ["app"]
