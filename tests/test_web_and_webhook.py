"""
Pure-ASGI integration tests for FastAPI web portal, Telegram webhook security,
self-healing cron endpoint, public exam/leaderboard pages, and secured Web Admin Console.
Runs with zero external HTTP test client dependencies (no httpx required).
"""

import json
import os
import sys
import tempfile
from typing import Dict, List, Optional, Tuple
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

try:
    import fastapi
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False

from bot.config import resolve_webhook_secret
from bot.database import DB, init_db, save_exam_result, save_quiz


async def call_asgi(
    asgi_app,
    method: str,
    path: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    body: bytes = b"",
    query_string: str = "",
) -> Tuple[int, Dict[str, str], bytes]:
    raw_headers: List[Tuple[bytes, bytes]] = [
        (b"host", b"testserver"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string.encode("ascii"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 443),
    }

    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 0
    resp_headers: Dict[str, str] = {}
    chunks: List[bytes] = []

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            for hk, hv in message.get("headers") or []:
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await asgi_app(scope, receive, send)
    return status_code, resp_headers, b"".join(chunks)


@unittest.skipUnless(HAS_FASTAPI, "FastAPI not installed in this environment")
class TestWebAndWebhook(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "web_test.db")
        await DB.reset(self.db_path)
        await init_db()
        await save_quiz("abc123", "ما هي عاصمة الأردن؟", ["عمان", "القدس", "دمشق"], 0, 10, explanation="عمان هي العاصمة.", category="Geography")
        await save_exam_result(10, 10, "Sara", 9, 10, 90, 22)

        os.environ["ADMIN_SECRET"] = "super-secret-admin-pass"
        os.environ["CRON_SECRET"] = "super-secret-cron-pass"
        os.environ["WEBHOOK_SECRET"] = "my_webhook_secret_token_123"
        from bot.web.app import app
        self.app = app

    async def asyncTearDown(self):
        for k in ("ADMIN_SECRET", "CRON_SECRET", "WEBHOOK_SECRET"):
            os.environ.pop(k, None)
        await DB.reset(None)
        self._tmpdir.cleanup()

    async def test_healthz_and_public_pages(self):
        code, _, body = await call_asgi(self.app, "GET", "/healthz")
        self.assertEqual(code, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["status"], "healthy")
        self.assertEqual(data["db_backend"], "sqlite")

        code, _, body = await call_asgi(self.app, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("منصة الاختبارات التفاعلية", body.decode("utf-8"))

        code, _, body = await call_asgi(self.app, "GET", "/quiz/abc123")
        self.assertEqual(code, 200)
        quiz_html = body.decode("utf-8")
        self.assertIn("عاصمة الأردن", quiz_html)
        self.assertNotIn("{{", quiz_html)
        self.assertNotIn("${{", quiz_html)

        code, _, body = await call_asgi(self.app, "GET", "/quiz/does-not-exist")
        self.assertEqual(code, 404)

        code, _, body = await call_asgi(self.app, "GET", "/exam")
        self.assertEqual(code, 200)
        exam_html = body.decode("utf-8")
        self.assertNotIn("{{", exam_html)
        self.assertNotIn("}}", exam_html)

        code, _, body = await call_asgi(self.app, "GET", "/api/public/exam", query_string="count=5")
        self.assertEqual(code, 200)
        exam_json = json.loads(body.decode("utf-8"))
        self.assertEqual(exam_json["count"], 1)

        code, _, body = await call_asgi(self.app, "GET", "/leaderboard")
        self.assertEqual(code, 200)
        self.assertIn("Sara", body.decode("utf-8"))

    async def test_webhook_secret_validation_and_dispatch(self):
        payload = json.dumps({"update_id": 9991, "message": {"text": "hi"}}).encode("utf-8")

        # Missing/wrong secret rejected with 403
        code, _, _ = await call_asgi(self.app, "POST", "/api/webhook", body=payload, headers={"content-type": "application/json"})
        self.assertEqual(code, 403)

        # Correct secret invokes runtime.process_webhook_payload
        with patch("bot.web.app.runtime.process_webhook_payload", new=AsyncMock(return_value={"ok": True, "update_id": 9991})) as mock_proc:
            code, _, body = await call_asgi(
                self.app,
                "POST",
                "/api/webhook",
                body=payload,
                headers={
                    "content-type": "application/json",
                    "x-telegram-bot-api-secret-token": "my_webhook_secret_token_123",
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body.decode("utf-8"))["ok"], True)
            mock_proc.assert_awaited_once()

    async def test_cron_maintenance_auth(self):
        code, _, _ = await call_asgi(self.app, "GET", "/api/cron/maintenance")
        self.assertEqual(code, 401)

        code, _, body = await call_asgi(
            self.app,
            "GET",
            "/api/cron/maintenance",
            headers={"authorization": "Bearer super-secret-cron-pass"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])

    async def test_admin_console_auth_and_mutations(self):
        # Unauthenticated API rejected
        code, _, _ = await call_asgi(self.app, "GET", "/api/admin/overview")
        self.assertEqual(code, 401)

        # Unauthenticated page renders login screen
        code, _, body = await call_asgi(self.app, "GET", "/admin")
        self.assertEqual(code, 200)
        admin_html = body.decode("utf-8")
        self.assertIn("تسجيل دخول الإدارة", admin_html)
        self.assertNotIn("{{", admin_html)
        self.assertNotIn("}}", admin_html)

        # Login with Bearer token works directly
        headers = {"authorization": "Bearer super-secret-admin-pass", "content-type": "application/json"}
        code, _, body = await call_asgi(self.app, "GET", "/api/admin/overview", headers=headers)
        self.assertEqual(code, 200)
        ov = json.loads(body.decode("utf-8"))
        self.assertEqual(ov["total_quizzes"], 1)

        # Update config via admin API
        code, _, body = await call_asgi(
            self.app,
            "POST",
            "/api/admin/config",
            headers=headers,
            body=json.dumps({"key": "ai_daily_quota", "value": 55}).encode("utf-8"),
        )
        self.assertEqual(code, 200)

        # Disallowed key rejected
        code, _, _ = await call_asgi(
            self.app,
            "POST",
            "/api/admin/config",
            headers=headers,
            body=json.dumps({"key": "evil_key", "value": 1}).encode("utf-8"),
        )
        self.assertEqual(code, 400)

        # Delete quiz via admin API
        code, _, body = await call_asgi(self.app, "DELETE", "/api/admin/quizzes/abc123", headers=headers)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])


if __name__ == "__main__":
    unittest.main()
