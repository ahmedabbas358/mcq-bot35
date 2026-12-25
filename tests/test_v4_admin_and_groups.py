"""
Unit and async integration tests for MCQ Bot v4.0.0:
- Owner / Dynamic Co-Admins & cache invalidation
- Smart Group vs Channel defaults, chat directory, and inactive tracking
- Live native PollAnswer scoring, streaks, leaderboard, and analytics
- deliver_quiz_item open_period, protect_content, signature truncation, clean channel mode, poll registration
- handle_my_chat_member & handle_poll_answer lifecycle handlers
- Full non-secret JSON backup export
- Telegram inline keyboard callback_data length <= 64 bytes audit
"""

import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bot.config import ADMIN_USER_IDS, BOT_VERSION, OWNER_USER_IDS, SendItem, UserSettings
from bot.core.middleware import (
    invalidate_admin_cache,
    is_admin_async,
    is_owner,
    refresh_dynamic_admins,
)
from bot.database import (
    DB,
    add_bot_admin,
    delete_quizzes_by_category,
    delete_user_quizzes,
    export_full_backup_dict,
    fetch_group_poll_leaderboard,
    get_admin_overview,
    get_group_analytics,
    get_group_settings,
    get_user_detail,
    init_db,
    list_bot_admins,
    list_managed_chats,
    mark_chat_inactive,
    record_poll_answer,
    register_published_poll,
    remove_bot_admin,
    save_quiz,
    search_users,
    set_bot_config,
    touch_user,
    update_group_settings,
    upsert_known_chat,
)
from bot.handlers.groups import handle_my_chat_member, handle_poll_answer
from bot.keyboards.inline import (
    build_admin_admins_keyboard,
    build_admin_bank_keyboard,
    build_admin_broadcast_keyboard,
    build_admin_cancel_input_keyboard,
    build_admin_chat_detail_keyboard,
    build_admin_chats_keyboard,
    build_admin_health_keyboard,
    build_admin_keyboard,
    build_admin_quota_keyboard,
    build_admin_system_keyboard,
    build_admin_user_detail_keyboard,
    build_admin_users_keyboard,
    build_group_settings_keyboard,
    build_main_keyboard,
)
from bot.utils.queue_manager import deliver_quiz_item


def _iter_callback_data(markup):
    for row in markup.inline_keyboard:
        for btn in row:
            cb = getattr(btn, "callback_data", None)
            if cb is not None:
                yield cb


class TestV4AdminAndGroups(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "v4_test.db")
        await DB.reset(self.db_path)
        await init_db()
        invalidate_admin_cache()

    async def asyncTearDown(self):
        invalidate_admin_cache()
        await DB.reset(None)
        self._tmpdir.cleanup()

    async def test_owner_and_dynamic_admins(self):
        self.assertEqual(BOT_VERSION, "4.1.0")
        self.assertTrue(is_owner(1339627053))
        self.assertIn(1339627053, OWNER_USER_IDS)
        self.assertIn(1339627053, ADMIN_USER_IDS)
        self.assertFalse(is_owner(555000))
        self.assertFalse(await is_admin_async(555000))

        await add_bot_admin(555000, added_by=1339627053, note="Helper")
        invalidate_admin_cache()
        await refresh_dynamic_admins(force=True)
        self.assertTrue(await is_admin_async(555000))
        admins = await list_bot_admins()
        self.assertEqual(len(admins), 1)
        self.assertEqual(admins[0]["note"], "Helper")

        removed = await remove_bot_admin(555000)
        self.assertTrue(removed)
        invalidate_admin_cache()
        self.assertFalse(await is_admin_async(555000))

    async def test_smart_group_vs_channel_defaults_and_directory(self):
        grp = await get_group_settings(-100111, title="Math Group", chat_type="supergroup", username="mathgrp")
        self.assertTrue(grp["show_buttons"])
        self.assertFalse(grp["anonymous_polls"])
        self.assertFalse(grp["auto_delete_source"])
        self.assertTrue(grp["welcome_enabled"])

        ch = await get_group_settings(-100222, title="News Channel", chat_type="channel", username="newsch")
        self.assertFalse(ch["show_buttons"])
        self.assertTrue(ch["anonymous_polls"])
        self.assertTrue(ch["auto_delete_source"])
        self.assertFalse(ch["welcome_enabled"])

        updated = await update_group_settings(-100222, poll_timer=45, protect_content=True, signature="@newsch")
        self.assertEqual(updated["poll_timer"], 45)
        self.assertTrue(updated["protect_content"])
        self.assertEqual(updated["signature"], "@newsch")

        await upsert_known_chat(-100111, "Math Group", "supergroup", "mathgrp", is_active=True)
        await upsert_known_chat(-100222, "News Channel", "channel", "newsch", is_active=True)
        all_chats, total = await list_managed_chats()
        self.assertEqual(total, 2)
        self.assertEqual(len(all_chats), 2)

        ch_only, ch_total = await list_managed_chats(chat_type_filter="channel")
        self.assertEqual(ch_total, 1)
        self.assertEqual(ch_only[0]["chat_id"], -100222)

        await mark_chat_inactive(-100111)
        active_chats, active_total = await list_managed_chats(active_only=True)
        self.assertEqual(active_total, 1)
        self.assertEqual(active_chats[0]["chat_id"], -100222)

    async def test_live_poll_scoring_streaks_and_analytics(self):
        await register_published_poll("poll_1", "q1", -100333, correct_option=2, question="2+2=?")
        await register_published_poll("poll_2", "q2", -100333, correct_option=0, question="Capital?")
        await register_published_poll("poll_3", "q3", -100333, correct_option=1, question="Color?")

        r1 = await record_poll_answer("poll_1", 101, "Ahmed", 2)
        r2 = await record_poll_answer("poll_2", 101, "Ahmed", 0)
        r3 = await record_poll_answer("poll_3", 101, "Ahmed", 3)  # wrong resets streak
        self.assertTrue(r1["is_correct"])
        self.assertEqual(r2["streak"], 2)
        self.assertEqual(r3["streak"], 0)
        self.assertEqual(r3["best_streak"], 2)

        await record_poll_answer("poll_1", 202, "Sara", 0)
        lb = await fetch_group_poll_leaderboard(-100333, limit=5)
        self.assertEqual(lb[0]["user_id"], 101)
        self.assertEqual(lb[0]["correct"], 2)
        self.assertEqual(lb[0]["accuracy"], 67)
        self.assertEqual(lb[0]["best_streak"], 2)

        analytics = await get_group_analytics(-100333)
        self.assertEqual(analytics["tracked_polls"], 3)
        self.assertEqual(analytics["total_answers"], 4)
        self.assertEqual(analytics["unique_players"], 2)

    async def test_user_detail_search_and_bank_admin_ops(self):
        await touch_user(777, display_name="Tariq Ali", username="tariq_a")
        await save_quiz("qz1", "Q1?", ["A", "B"], 0, 777, category="Physics")
        await save_quiz("qz2", "Q2?", ["A", "B"], 1, 777, category="Physics")
        await save_quiz("qz3", "Q3?", ["A", "B"], 0, 888, category="Math")

        detail = await get_user_detail(777)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["quizzes_created"], 2)

        found = await search_users("tariq")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["user_id"], 777)

        self.assertEqual(await delete_user_quizzes(777), 2)
        self.assertEqual(await delete_quizzes_by_category("math"), 1)

    async def test_deliver_quiz_item_channel_clean_mode_and_group_poll_tracking(self):
        # Channel: silent (no confirmation message), anonymous, signature truncated <= 200, timer, protect_content
        await update_group_settings(
            -100900,
            chat_type="channel",
            show_buttons=False,
            poll_timer=30,
            protect_content=True,
            signature="@MyQuizChannel",
        )
        fake_bot = AsyncMock()
        fake_bot.get_chat.return_value = SimpleNamespace(id=-100900, type="channel", title="Ch")
        fake_bot.send_poll.return_value = SimpleNamespace(
            poll=SimpleNamespace(id="ch_poll_1"),
            chat=SimpleNamespace(id=-100900, type="channel", title="Ch"),
        )
        ctx = SimpleNamespace(bot=fake_bot)
        item = SendItem(
            target=-100900,
            question="What is H2O?",
            options=["Water", "Oxygen"],
            correct_option=0,
            quiz_id="h2o",
            owner_user_id=1339627053,
            lang="en",
            source_chat_id=-100900,
            source_message_id=1,
            source_chat_type="channel",
            delete_source=False,
            explanation="A" * 250,
            category="Chem",
        )
        ok = await deliver_quiz_item(item, ctx, max_retries=1, serverless_cap=True, owner_settings=UserSettings())
        self.assertTrue(ok)
        call_kw = fake_bot.send_poll.call_args.kwargs
        self.assertTrue(call_kw["is_anonymous"])
        self.assertEqual(call_kw["open_period"], 30)
        self.assertTrue(call_kw["protect_content"])
        self.assertLessEqual(len(call_kw["explanation"]), 200)
        self.assertTrue(call_kw["explanation"].endswith("@MyQuizChannel"))
        fake_bot.send_message.assert_not_awaited()

        # Group: non-anonymous poll registers into published_polls
        await update_group_settings(-100901, chat_type="supergroup", anonymous_polls=False, show_buttons=False)
        fake_bot.reset_mock()
        fake_bot.get_chat.return_value = SimpleNamespace(id=-100901, type="supergroup", title="Grp")
        fake_bot.send_poll.return_value = SimpleNamespace(
            poll=SimpleNamespace(id="grp_poll_99"),
            chat=SimpleNamespace(id=-100901, type="supergroup", title="Grp"),
        )
        item.target = -100901
        ok2 = await deliver_quiz_item(item, ctx, max_retries=1, serverless_cap=True, owner_settings=UserSettings())
        self.assertTrue(ok2)
        ans = await record_poll_answer("grp_poll_99", 44, "Nour", fake_bot.send_poll.call_args.kwargs["correct_option_id"])
        self.assertTrue(ans["tracked"])
        self.assertTrue(ans["is_correct"])

    async def test_lifecycle_and_poll_answer_handlers(self):
        fake_bot = AsyncMock()
        ctx = SimpleNamespace(bot=fake_bot)
        join_update = SimpleNamespace(
            my_chat_member=SimpleNamespace(
                chat=SimpleNamespace(id=-100555, type="supergroup", title="Study Club", username="studyclub"),
                old_chat_member=SimpleNamespace(status="left"),
                new_chat_member=SimpleNamespace(status="administrator"),
                from_user=SimpleNamespace(id=1234, full_name="Moderator"),
            )
        )
        await handle_my_chat_member(join_update, ctx)
        chats, total = await list_managed_chats(active_only=True)
        self.assertEqual(total, 1)
        self.assertEqual(chats[0]["chat_id"], -100555)
        self.assertGreaterEqual(fake_bot.send_message.await_count, 2)  # welcome + owner notification

        await register_published_poll("live_poll_7", "q7", -100555, correct_option=1, question="Q?")
        poll_ans_update = SimpleNamespace(
            poll_answer=SimpleNamespace(
                poll_id="live_poll_7",
                option_ids=[1],
                user=SimpleNamespace(id=999, full_name="Zaid", username="zaid"),
            )
        )
        await handle_poll_answer(poll_ans_update, ctx)
        lb = await fetch_group_poll_leaderboard(-100555)
        self.assertEqual(lb[0]["user_id"], 999)
        self.assertEqual(lb[0]["correct"], 1)

        leave_update = SimpleNamespace(
            my_chat_member=SimpleNamespace(
                chat=SimpleNamespace(id=-100555, type="supergroup", title="Study Club", username="studyclub"),
                old_chat_member=SimpleNamespace(status="administrator"),
                new_chat_member=SimpleNamespace(status="kicked"),
                from_user=SimpleNamespace(id=1234, full_name="Moderator"),
            )
        )
        await handle_my_chat_member(leave_update, ctx)
        _, active_total = await list_managed_chats(active_only=True)
        self.assertEqual(active_total, 0)

    async def test_backup_zero_secrets_and_overview_fields(self):
        await set_bot_config("force_sub_channel", "@myofficial")
        await save_quiz("bk1", "Backup Q?", ["A", "B"], 0, 1339627053, category="General")
        await add_bot_admin(4242, added_by=1339627053, note="Backup Admin")
        backup = await export_full_backup_dict()
        self.assertEqual(backup["version"], "4.1.0")
        self.assertEqual(backup["summary"]["total_quizzes"], 1)
        self.assertEqual(backup["summary"]["dynamic_admins"], 1)
        serialized = str(backup).lower()
        self.assertNotIn("bot_token", serialized)
        self.assertNotIn("admin_secret", serialized)

        ov = await get_admin_overview()
        for key in ("total_groups", "total_channels_only", "active_chats", "total_poll_answers", "dynamic_admins", "force_sub_channel"):
            self.assertIn(key, ov)

    async def test_all_callback_data_under_64_bytes(self):
        sample_cfg = {"maintenance_mode": "false", "global_ai_enabled": "true"}
        sample_user = {"user_id": -1001234567890, "display_name": "مستخدم عربي طويل جداً", "is_banned": False, "is_vip": True}
        sample_chat = {"chat_id": -1001234567890, "title": "مجموعة دراسية كبيرة جداً", "chat_type": "supergroup", "is_active": 1, "enabled": 1, "sent": 99}
        sample_gcfg = {"enabled": True, "auto_parse": True, "auto_delete_source": False, "show_buttons": True, "anonymous_polls": False, "poll_timer": 30, "protect_content": False, "admin_only": False, "welcome_enabled": True, "fun_breaks": False, "fun_interval": 6, "fun_style": "mixed", "language": "auto"}
        markups = [
            build_main_keyboard("ar", is_admin_user=True),
            build_admin_keyboard("ar", sample_cfg, is_owner_user=True),
            build_admin_system_keyboard("ar", sample_cfg),
            build_admin_quota_keyboard("ar", 30),
            build_admin_users_keyboard([sample_user], 1, 3, "ar"),
            build_admin_user_detail_keyboard(sample_user, "ar", True, False, False),
            build_admin_chats_keyboard([sample_chat], "group", 1, 2, "ar"),
            build_admin_chat_detail_keyboard(-1001234567890, sample_gcfg, "ar"),
            build_admin_broadcast_keyboard("ar"),
            build_admin_admins_keyboard([{"user_id": 9999999999, "note": "مشرف إضافي"}], {1339627053}, "ar", True),
            build_admin_health_keyboard("ar"),
            build_admin_bank_keyboard([("تصنيف_طويل_جداً_للاختبار_العملي", 12)], "ar"),
            build_admin_cancel_input_keyboard("ar"),
            build_group_settings_keyboard("ar", sample_gcfg),
        ]
        for mk in markups:
            for cb in _iter_callback_data(mk):
                self.assertLessEqual(len(cb.encode("utf-8")), 64, f"callback_data too long: {cb!r}")


if __name__ == "__main__":
    unittest.main()
