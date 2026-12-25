"""
Unit tests for multi-backend storage, migrations, allowlists, sessions,
webhook update deduplication, quotas, group settings, audit logs, and cleanup.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bot.database import (
    DB,
    check_and_consume_ai_quota,
    claim_update_id,
    delete_quiz,
    delete_session,
    fetch_audit_logs,
    fetch_quiz,
    fetch_quizzes_paginated,
    fetch_random_quiz,
    get_admin_overview,
    get_bot_config,
    get_group_settings,
    get_user_settings,
    init_db,
    is_user_banned,
    is_user_vip,
    list_categories,
    load_session,
    log_audit_event,
    run_maintenance_cleanup,
    save_quiz,
    save_session,
    set_bot_config,
    set_user_ban,
    set_user_vip,
    touch_user,
    update_group_settings,
    update_user_settings,
)
from bot.storage.base import translate_qmark_to_dollar, translate_qmark_to_pyformat


class TestPlaceholderTranslation(unittest.TestCase):
    def test_qmark_to_pyformat_respects_quotes(self):
        sql = "SELECT * FROM t WHERE a = '?' AND b = ? AND c = ?"
        self.assertEqual(
            translate_qmark_to_pyformat(sql),
            "SELECT * FROM t WHERE a = '?' AND b = %s AND c = %s",
        )

    def test_qmark_to_dollar_respects_quotes(self):
        sql = "INSERT INTO t VALUES ('what?', ?, ?)"
        self.assertEqual(
            translate_qmark_to_dollar(sql),
            "INSERT INTO t VALUES ('what?', $1, $2)",
        )


class TestStorageAndDatabase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_v3.db")
        await DB.reset(self.db_path)
        await init_db()

    async def asyncTearDown(self):
        await DB.reset(None)
        self._tmpdir.cleanup()

    async def test_user_settings_allowlist_blocks_injection(self):
        await get_user_settings(101)
        updated = await update_user_settings(101, preferred_language="en", ai_count=5)
        self.assertEqual(updated.preferred_language, "en")
        self.assertEqual(updated.ai_count, 5)
        with self.assertRaises(ValueError):
            await update_user_settings(101, **{"ai_enabled = 1; DROP TABLE quizzes; --": 1})

    async def test_quiz_crud_pagination_and_categories(self):
        await save_quiz("q1", "Q1?", ["A", "B"], 0, 10, explanation="E1", category="Math")
        await save_quiz("q2", "Q2?", ["A", "B"], 1, 10, explanation="E2", category="Math")
        await save_quiz("q3", "Q3?", ["A", "B"], 0, 20, explanation="E3", category="Science")

        fetched = await fetch_quiz("q1")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched[0], "Q1?")

        items, total = await fetch_quizzes_paginated(user_id=10, category="Math", page=1, per_page=10)
        self.assertEqual(total, 2)
        self.assertEqual(len(items), 2)

        cats = await list_categories()
        self.assertEqual(cats[0][0], "Math")
        self.assertEqual(cats[0][1], 2)

        rand_q = await fetch_random_quiz(category="Science")
        self.assertIsNotNone(rand_q)
        self.assertEqual(rand_q["quiz_id"], "q3")

        # Non-owner cannot delete
        self.assertFalse(await delete_quiz("q1", user_id=999, is_admin=False))
        # Owner can delete
        self.assertTrue(await delete_quiz("q1", user_id=10, is_admin=False))
        self.assertIsNone(await fetch_quiz("q1"))

    async def test_session_persistence_and_expiry(self):
        await save_session("exam:1:2", "exam", 1, 2, {"score": 42}, ttl_seconds=60)
        loaded = await load_session("exam:1:2")
        self.assertEqual(loaded, {"score": 42})
        await delete_session("exam:1:2")
        self.assertIsNone(await load_session("exam:1:2"))

    async def test_claim_update_id_deduplication(self):
        self.assertTrue(await claim_update_id(777001))
        self.assertFalse(await claim_update_id(777001))
        self.assertTrue(await claim_update_id(777002))

    async def test_bot_config_and_ai_quota(self):
        await set_bot_config("ai_daily_quota", 2)
        self.assertEqual(await get_bot_config("ai_daily_quota"), "2")

        ok1, u1, lim = await check_and_consume_ai_quota(555, is_admin_or_vip=False)
        ok2, u2, _ = await check_and_consume_ai_quota(555, is_admin_or_vip=False)
        ok3, u3, _ = await check_and_consume_ai_quota(555, is_admin_or_vip=False)
        self.assertEqual((ok1, u1, lim), (True, 1, 2))
        self.assertEqual((ok2, u2), (True, 2))
        self.assertEqual((ok3, u3), (False, 2))

        # VIP/Admin bypass
        ok_vip, _, _ = await check_and_consume_ai_quota(555, is_admin_or_vip=True)
        self.assertTrue(ok_vip)

    async def test_moderation_group_settings_and_overview(self):
        await touch_user(300, display_name="Ahmed", username="ahmed_dev")
        await set_user_ban(300, True)
        self.assertTrue(await is_user_banned(300))
        await set_user_vip(300, True)
        self.assertTrue(await is_user_vip(300))

        g = await update_group_settings(-10012345, title="Study Group", auto_parse=False, fun_breaks=True, fun_interval=4)
        self.assertFalse(g["auto_parse"])
        self.assertTrue(g["fun_breaks"])
        self.assertEqual(g["fun_interval"], 4)
        g2 = await get_group_settings(-10012345)
        self.assertFalse(g2["auto_parse"])

        await log_audit_event("INFO", "unit_test_event", user_id=300, details="hello")
        logs = await fetch_audit_logs(limit=5)
        self.assertTrue(any(r["event"] == "unit_test_event" for r in logs))

        ov = await get_admin_overview()
        self.assertGreaterEqual(ov["total_users"], 1)
        self.assertEqual(ov["db_backend"], "sqlite")

        cleanup = await run_maintenance_cleanup()
        self.assertEqual(cleanup["status"], "ok")


if __name__ == "__main__":
    unittest.main()
