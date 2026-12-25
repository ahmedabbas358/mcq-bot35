"""
MCQ Bot 35 - Unified CLI & Management Tool (v3.0)
Provides command-line actions for polling, ASGI web server, webhook setup,
DB migrations, diagnostics, stats, tests, and local quiz export.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from bot.config import (
    ADMIN_SECRET,
    ADMIN_USER_IDS,
    BOT_MODE,
    BOT_VERSION,
    CRON_SECRET,
    DB_PATH,
    OPENAI_MODEL,
    PORT,
    resolve_public_base_url,
    resolve_webhook_secret,
)
from bot.database import DB, init_db
from bot.services.exporter import create_export_file


def cmd_run(args: argparse.Namespace) -> None:
    """Run the Telegram Bot application in polling mode."""
    print(f"🚀 Starting MCQ Bot 35 v{BOT_VERSION} (polling mode)...")
    from bot.app import main
    main()


def cmd_serve(args: argparse.Namespace) -> None:
    """Run the FastAPI ASGI web portal & webhook server."""
    print(f"🌐 Starting MCQ Bot 35 v{BOT_VERSION} FastAPI server on {args.host}:{args.port}...")
    from bot.web.app import run_web
    run_web(host=args.host, port=args.port)


def cmd_migrate(args: argparse.Namespace) -> None:
    """Run database schema initialization and idempotent migrations."""
    async def _run() -> None:
        await init_db()
        print(f"✅ Database migrations applied (backend={DB.backend_name()}, persistent={DB.is_persistent()}).")
        await DB.close()

    asyncio.run(_run())


def cmd_webhook(args: argparse.Namespace) -> None:
    """Manage Telegram webhook (set, info, delete)."""
    from bot.core.runtime import runtime

    async def _run() -> None:
        if args.action == "info":
            res = await runtime.get_webhook_status(args.url or "")
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif args.action == "set":
            base = resolve_public_base_url(args.url or "")
            if not base:
                print("❌ Error: Provide --url https://your-app.vercel.app or set PUBLIC_BASE_URL.")
                sys.exit(1)
            res = await runtime.register_webhook(base, drop_pending=args.drop_pending)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif args.action == "delete":
            app = await runtime.get_application()
            ok = await app.bot.delete_webhook(drop_pending_updates=args.drop_pending)
            print(f"✅ Webhook deleted: {ok}")
        await runtime.shutdown()
        await DB.close()

    asyncio.run(_run())


def cmd_test(args: argparse.Namespace) -> None:
    """Run the full unit test suite."""
    print("🧪 Running unit tests...")
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(ROOT_DIR / "tests"), pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)


def cmd_check(args: argparse.Namespace) -> None:
    """Run system, environment, database, security, and dependency diagnostics."""
    print(f"🔍 MCQ Bot 35 v{BOT_VERSION} System Health Diagnostics")
    print("=" * 50)

    token = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN")
    if token:
        masked = token[:6] + "..." + token[-4:] if len(token) > 10 else "***"
        print(f"  [✓] TELEGRAM_BOT_TOKEN: configured ({masked})")
    else:
        print("  [✗] TELEGRAM_BOT_TOKEN: NOT SET! Please add to .env file.")

    print(f"  [i] BOT_MODE: {BOT_MODE}")
    print(f"  [i] PUBLIC_BASE_URL: {resolve_public_base_url() or 'not set'}")
    print(f"  [✓] DB Backend Selected: {DB.backend_name()} (persistent={DB.is_persistent()})")
    print(f"  [{'✓' if ADMIN_USER_IDS else 'i'}] ADMIN_USER_IDS: {sorted(ADMIN_USER_IDS) if ADMIN_USER_IDS else 'not set'}")
    print(f"  [{'✓' if ADMIN_SECRET else 'i'}] ADMIN_SECRET: {'configured' if ADMIN_SECRET else 'not set (web /admin disabled)'}")
    print(f"  [{'✓' if CRON_SECRET else 'i'}] CRON_SECRET: {'configured' if CRON_SECRET else 'not set'}")
    print(f"  [{'✓' if resolve_webhook_secret() else 'i'}] WEBHOOK_SECRET: {'configured/derived' if resolve_webhook_secret() else 'pending bot token'}")

    db_file = Path(DB_PATH)
    if DB.backend_name() == "sqlite":
        if db_file.exists():
            size_kb = round(db_file.stat().st_size / 1024, 2)
            print(f"  [✓] SQLite File: found '{DB_PATH}' ({size_kb} KB)")
            try:
                conn = sqlite3.connect(DB_PATH)
                cur = conn.cursor()
                cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
                tables = [row[0] for row in cur.fetchall()]
                print(f"      Tables ({len(tables)}): {', '.join(tables)}")
                conn.close()
            except Exception as e:
                print(f"  [!] Database Connection Warning: {e}")
        else:
            print(f"  [i] SQLite File: '{DB_PATH}' will be created on first run.")

    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    print(f"  [{'✓' if openai_key else 'i'}] OpenAI Key: {'Present' if openai_key else 'None'}")
    print(f"  [{'✓' if gemini_key else 'i'}] Gemini Key: {'Present' if gemini_key else 'None'}")
    print(f"  [{'✓' if groq_key else 'i'}] Groq Key: {'Present' if groq_key else 'None'}")
    print(f"  [✓] Default Model: {OPENAI_MODEL}")

    deps = [
        ("telegram", "python-telegram-bot"),
        ("fastapi", "FastAPI"),
        ("uvicorn", "uvicorn"),
        ("httpx", "httpx"),
        ("aiosqlite", "aiosqlite"),
        ("psycopg", "psycopg (PostgreSQL optional)"),
        ("openai", "openai (optional)"),
        ("psutil", "psutil (optional)"),
        ("langdetect", "langdetect (optional)"),
    ]
    print("\n📦 Python Package Status:")
    for mod_name, pkg_name in deps:
        try:
            __import__(mod_name)
            print(f"  [✓] {pkg_name}: installed")
        except ImportError:
            print(f"  [-] {pkg_name}: not installed")

    print("\n✅ Diagnostics completed.")


def cmd_stats(args: argparse.Namespace) -> None:
    """Print database statistics."""
    if not Path(DB_PATH).exists() and DB.backend_name() == "sqlite":
        print(f"Database file '{DB_PATH}' not found.")
        return

    async def _run() -> None:
        from bot.database import get_admin_overview
        await init_db()
        ov = await get_admin_overview()
        print("\n📊 Database Summary:")
        print(f"  • Backend: {ov['db_backend']} (persistent={ov['db_persistent']})")
        print(f"  • Stored Quizzes: {ov['total_quizzes']}")
        print(f"  • Registered Users: {ov['total_users']} (24h active: {ov['active_24h']})")
        print(f"  • Exams Completed: {ov['total_exams']}")
        print(f"  • Known Channels/Groups: {ov['total_channels']}")
        await DB.close()

    asyncio.run(_run())


def cmd_export(args: argparse.Namespace) -> None:
    """Export quizzes directly from database to a local file."""
    if not Path(DB_PATH).exists() and DB.backend_name() == "sqlite":
        print(f"Error: Database file '{DB_PATH}' not found.")
        return

    async def _run() -> None:
        from bot.database import fetch_user_quizzes
        await init_db()
        quizzes = await fetch_user_quizzes(None, limit=5000)
        if not quizzes:
            print("No quizzes found in database to export.")
            await DB.close()
            return
        default_filename, data_bytes = create_export_file(quizzes, args.format.lower())
        output_path = Path(args.output) if args.output else ROOT_DIR / default_filename
        output_path.write_bytes(data_bytes)
        print(f"✅ Exported {len(quizzes)} quizzes to: {output_path.resolve()}")
        await DB.close()

    asyncio.run(_run())


def main() -> None:
    parser = argparse.ArgumentParser(description=f"MCQ Bot 35 v{BOT_VERSION} Management CLI")
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    subparsers.add_parser("run", help="Run the Telegram Bot (polling mode)")

    serve_p = subparsers.add_parser("serve", help="Run FastAPI ASGI web & webhook server")
    serve_p.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    serve_p.add_argument("--port", type=int, default=PORT, help=f"Bind port (default: {PORT})")

    subparsers.add_parser("migrate", help="Initialize database schema and apply migrations")

    wh_p = subparsers.add_parser("webhook", help="Manage Telegram webhook")
    wh_p.add_argument("action", choices=["set", "info", "delete"], help="Webhook action")
    wh_p.add_argument("--url", help="Public base URL (e.g. https://your-app.vercel.app)")
    wh_p.add_argument("--drop-pending", action="store_true", help="Drop pending Telegram updates")

    test_p = subparsers.add_parser("test", help="Run all unit tests")
    test_p.add_argument("-v", "--verbose", action="store_true", help="Verbose test output")

    subparsers.add_parser("check", help="Run diagnostics check on environment and dependencies")
    subparsers.add_parser("stats", help="Display summary database statistics")

    export_p = subparsers.add_parser("export", help="Export quizzes to CSV, JSON, GIFT, Anki TSV, HTML, or TXT")
    export_p.add_argument(
        "-f", "--format",
        choices=["csv", "json", "gift", "text", "txt", "anki_tsv", "tsv", "html"],
        default="csv",
        help="Export format (default: csv)",
    )
    export_p.add_argument("-o", "--output", help="Output file path (optional)")

    args = parser.parse_args()
    handlers = {
        "run": cmd_run,
        "serve": cmd_serve,
        "migrate": cmd_migrate,
        "webhook": cmd_webhook,
        "test": cmd_test,
        "check": cmd_check,
        "stats": cmd_stats,
        "export": cmd_export,
    }
    fn = handlers.get(args.command)
    if fn:
        fn(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
