"""
Tests for middleware (RateLimiter, admin check), webhook secret derivation,
formatting utilities, and new exporters (Anki TSV, printable HTML).
"""

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bot.config import ADMIN_USER_IDS, parse_admin_ids, resolve_public_base_url, resolve_webhook_secret
from bot.core.formatting import chunk_text, esc, strip_html_tags
from bot.core.middleware import RateLimiter
from bot.services.exporter import create_export_file, export_to_anki_tsv, export_to_html


class TestMiddlewareAndUtilities(unittest.TestCase):
    def test_rate_limiter_sliding_window(self):
        rl = RateLimiter(max_requests=2, window_seconds=60)
        self.assertEqual(rl.check(42)[0], True)
        self.assertEqual(rl.check(42)[0], True)
        allowed, retry = rl.check(42)
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry, 1)
        rl.reset(42)
        self.assertTrue(rl.check(42)[0])

    def test_parse_admin_ids(self):
        ids = parse_admin_ids("123, 456;789 bad -10")
        self.assertEqual(ids, {123, 456, 789, -10})

    def test_default_owner_admin_id(self):
        if not os.getenv("ADMIN_USER_IDS") and not os.getenv("OWNER_USER_ID"):
            self.assertIn(1339627053, ADMIN_USER_IDS)

    def test_resolve_webhook_secret_deterministic_and_url_safe(self):
        os.environ.pop("WEBHOOK_SECRET", None)
        s1 = resolve_webhook_secret("123456:ABCDEF_TEST_TOKEN")
        s2 = resolve_webhook_secret("123456:ABCDEF_TEST_TOKEN")
        self.assertEqual(s1, s2)
        self.assertGreaterEqual(len(s1), 32)
        self.assertRegex(s1, r"^[A-Za-z0-9_-]+$")

    def test_resolve_public_base_url_prefers_production_url(self):
        old_pub = os.environ.pop("PUBLIC_BASE_URL", None)
        old_prod = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL")
        old_prev = os.environ.get("VERCEL_URL")
        try:
            os.environ["VERCEL_PROJECT_PRODUCTION_URL"] = "prod-mcq.vercel.app"
            os.environ["VERCEL_URL"] = "preview-123.vercel.app"
            self.assertEqual(resolve_public_base_url(), "https://prod-mcq.vercel.app")
        finally:
            if old_pub is not None:
                os.environ["PUBLIC_BASE_URL"] = old_pub
            if old_prod is None:
                os.environ.pop("VERCEL_PROJECT_PRODUCTION_URL", None)
            else:
                os.environ["VERCEL_PROJECT_PRODUCTION_URL"] = old_prod
            if old_prev is None:
                os.environ.pop("VERCEL_URL", None)
            else:
                os.environ["VERCEL_URL"] = old_prev

    def test_formatting_helpers(self):
        self.assertEqual(esc("<b>A & B</b>"), "&lt;b&gt;A &amp; B&lt;/b&gt;")
        self.assertEqual(strip_html_tags("<b>Hello</b> <i>World</i>"), "Hello World")
        long_text = "\n\n".join(["Paragraph " + ("x" * 100) for _ in range(10)])
        chunks = chunk_text(long_text, max_len=300)
        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(len(c) <= 300 for c in chunks))

    def test_anki_tsv_and_html_exporters(self):
        sample = [
            {
                "quiz_id": "1",
                "question": "ما عاصمة مصر؟",
                "options": ["القاهرة", "الرياض", "تونس"],
                "correct_option": 0,
                "explanation": "القاهرة هي العاصمة.",
            }
        ]
        tsv_bytes = export_to_anki_tsv(sample)
        tsv_text = tsv_bytes.decode("utf-8")
        self.assertIn("\t", tsv_text)
        self.assertIn("القاهرة", tsv_text)

        fn_tsv, _ = create_export_file(sample, "anki_tsv")
        self.assertTrue(fn_tsv.endswith(".tsv"))

        html_bytes = export_to_html(sample, title="Test Sheet")
        html_text = html_bytes.decode("utf-8")
        self.assertIn('dir="rtl"', html_text)
        self.assertIn("مفتاح الإجابات", html_text)

        fn_html, _ = create_export_file(sample, "html")
        self.assertTrue(fn_html.endswith(".html"))


if __name__ == "__main__":
    unittest.main()
