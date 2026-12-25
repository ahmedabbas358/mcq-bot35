"""
Comprehensive v4.1 test suite covering:
- Granular per-admin RBAC (users, chats, broadcast, bank, system) & Owner privilege invariants
- RBAC defense-in-depth (admin:logs, handle_admin_input_message, target switcher authorization)
- Built-in (8) & custom notification templates CRUD, safe rendering, and URL-validated CTA builder
- Preview-to-Self (admin:b_prev) & Pro Broadcast execution (silent/protect/pin/active24h/history)
- Group drop cooldowns, leaderboard score reset, deep analytics, and global default_signature fallback
- Telegram callback_data UTF-8 byte length <= 64 across all v4.1 keyboards
"""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.config import BOT_VERSION, OWNER_USER_IDS
from bot.constants import ADMIN_PERMISSIONS
from bot.core.middleware import (
    get_admin_permissions_async,
    has_permission_async,
    invalidate_admin_cache,
    is_owner,
    refresh_dynamic_admins,
)
from bot.database import (
    DB,
    add_bot_admin,
    delete_notification_template,
    fetch_broadcast_history,
    fetch_group_poll_leaderboard,
    get_detailed_analytics,
    get_group_settings,
    get_notification_template,
    get_user_settings,
    init_db,
    list_active_users_24h,
    load_session,
    record_poll_answer,
    register_published_poll,
    reset_group_scores,
    save_exam_result,
    save_notification_template,
    save_quiz,
    save_session,
    set_bot_admin_permissions,
    set_bot_config,
    touch_user,
    update_group_settings,
    update_user_settings,
    upsert_known_chat,
)
from bot.handlers.admin import (
    _execute_broadcast,
    _send_single_draft_to_chat,
    handle_admin_callback,
    handle_admin_input_message,
)
from bot.handlers.callbacks import callback_query_handler
from bot.handlers.groups import _group_drop_last, check_group_drop_cooldown
from bot.keyboards.inline import (
    build_admin_bcast_audience_keyboard,
    build_admin_bcast_btn_keyboard,
    build_admin_bcast_draft_keyboard,
    build_admin_bcast_hub_keyboard,
    build_admin_chat_detail_keyboard,
    build_admin_keyboard,
    build_admin_perm_editor_keyboard,
    build_admin_templates_keyboard,
    build_admin_texts_keyboard,
    build_channel_self_keyboard,
    build_controls_keyboard,
    build_group_settings_keyboard,
    build_main_keyboard,
)
from bot.services.notifications import (
    BUILTIN_TEMPLATES,
    build_cta_markup,
    list_all_templates,
    render_template_body,
)
from bot.utils.queue_manager import SendItem, clear_chat_type_cache, deliver_quiz_item


def _iter_callback_data(markup):
    for row in getattr(markup, "inline_keyboard", []):
        for btn in row:
            cb = getattr(btn, "callback_data", None)
            if cb is not None:
                yield cb


class _FakeBot:
    def __init__(self, member_status="member"):
        self.member_status = member_status
        self.sent_messages = []
        self.pinned_messages = []
        self.sent_polls = []
        self._msg_seq = 100

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status=self.member_status)

    async def get_chat(self, chat_id):
        ctype = "channel" if str(chat_id).startswith("-1008") else ("supergroup" if int(chat_id) < 0 else "private")
        return SimpleNamespace(id=chat_id, type=ctype, title=f"Chat {chat_id}", username="mockchat")

    async def send_message(self, chat_id, text, **kwargs):
        self._msg_seq += 1
        self.sent_messages.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=self._msg_seq)

    async def copy_message(self, chat_id, from_chat_id, message_id, **kwargs):
        self._msg_seq += 1
        self.sent_messages.append({
            "chat_id": chat_id,
            "copy_from": (from_chat_id, message_id),
            **kwargs,
        })
        return SimpleNamespace(message_id=self._msg_seq)

    async def pin_chat_message(self, chat_id, message_id, **kwargs):
        self.pinned_messages.append({"chat_id": chat_id, "message_id": message_id, **kwargs})
        return True

    async def send_poll(self, chat_id, **kwargs):
        self._msg_seq += 1
        self.sent_polls.append({"chat_id": chat_id, **kwargs})
        return SimpleNamespace(
            message_id=self._msg_seq,
            poll=SimpleNamespace(id=f"poll_{self._msg_seq}"),
        )


def _make_query(data, user_id, chat_id=None):
    cid = chat_id if chat_id is not None else user_id
    q = SimpleNamespace(
        data=data,
        message=SimpleNamespace(chat=SimpleNamespace(id=cid, type="private"), message_id=1),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return q


class TestV41RbacAndNotifications(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "v41_test.db")
        await DB.reset(self.db_path)
        await init_db()
        invalidate_admin_cache()
        clear_chat_type_cache()
        _group_drop_last.clear()

    async def asyncTearDown(self):
        invalidate_admin_cache()
        clear_chat_type_cache()
        _group_drop_last.clear()
        await DB.reset(None)
        self._tmpdir.cleanup()

    async def test_granular_rbac_permissions_and_owner_invariants(self):
        self.assertEqual(BOT_VERSION, "4.1.0")
        self.assertTrue(is_owner(1339627053))
        for perm in ADMIN_PERMISSIONS:
            self.assertTrue(await has_permission_async(1339627053, perm))
        owner_perms = await get_admin_permissions_async(1339627053)
        self.assertEqual(owner_perms, set(ADMIN_PERMISSIONS))

        co_id = 777111
        await add_bot_admin(co_id, added_by=1339627053, note="Pub", permissions=["broadcast", "chats"])
        invalidate_admin_cache()
        await refresh_dynamic_admins(force=True)

        self.assertTrue(await has_permission_async(co_id, "broadcast"))
        self.assertTrue(await has_permission_async(co_id, "chats"))
        self.assertFalse(await has_permission_async(co_id, "system"))
        self.assertFalse(await has_permission_async(co_id, "users"))
        self.assertFalse(await has_permission_async(co_id, "bank"))

        # Update permissions via set_bot_admin_permissions
        updated = await set_bot_admin_permissions(co_id, ["users", "bank"])
        self.assertEqual(updated, {"users", "bank"})
        invalidate_admin_cache()
        self.assertTrue(await has_permission_async(co_id, "users"))
        self.assertTrue(await has_permission_async(co_id, "bank"))
        self.assertFalse(await has_permission_async(co_id, "broadcast"))
        self.assertFalse(await has_permission_async(co_id, "system"))

        # Co-admin without 'system' MUST be denied admin:logs and admin:sys
        bot = _FakeBot()
        ctx = SimpleNamespace(bot=bot, bot_data={})
        q_logs = _make_query("admin:logs", co_id)
        answered_logs = await handle_admin_callback(q_logs, co_id, "ar", "admin:logs", ctx)
        self.assertTrue(answered_logs)
        q_logs.answer.assert_awaited()
        self.assertIn("system", q_logs.answer.call_args.args[0])
        q_logs.edit_message_text.assert_not_awaited()

        q_sys = _make_query("admin:sys", co_id)
        answered_sys = await handle_admin_callback(q_sys, co_id, "ar", "admin:sys", ctx)
        self.assertTrue(answered_sys)
        q_sys.answer.assert_awaited()
        self.assertIn("system", q_sys.answer.call_args.args[0])
        q_sys.edit_message_text.assert_not_awaited()

        # Defense-in-depth inside handle_admin_input_message: revoked permission clears session & denies
        await save_session(f"admin_input:{co_id}", "admin_input", co_id, co_id, {"action": "set_forcesub"}, ttl_seconds=300)
        fake_msg = SimpleNamespace(
            text="@somechannel",
            caption=None,
            chat=SimpleNamespace(id=co_id, type="private"),
            reply_text=AsyncMock(),
        )
        upd = SimpleNamespace(
            effective_message=fake_msg,
            effective_user=SimpleNamespace(id=co_id, language_code="ar"),
        )
        await handle_admin_input_message(upd, ctx, {"action": "set_forcesub"}, "ar")
        fake_msg.reply_text.assert_awaited()
        self.assertIsNone(await load_session(f"admin_input:{co_id}"))

        # Non-admin inside handle_admin_input_message clears session & denies
        non_admin = 888222
        await save_session(f"admin_input:{non_admin}", "admin_input", non_admin, non_admin, {"action": "broadcast_compose"}, ttl_seconds=300)
        na_msg = SimpleNamespace(
            text="unauthorized",
            caption=None,
            chat=SimpleNamespace(id=non_admin, type="private"),
            reply_text=AsyncMock(),
        )
        na_upd = SimpleNamespace(
            effective_message=na_msg,
            effective_user=SimpleNamespace(id=non_admin, language_code="en"),
        )
        await handle_admin_input_message(na_upd, ctx, {"action": "broadcast_compose"}, "en")
        na_msg.reply_text.assert_awaited()
        self.assertIsNone(await load_session(f"admin_input:{non_admin}"))

    async def test_target_switcher_authorization(self):
        chat_id = -100999
        await upsert_known_chat(chat_id, title="Secret Group", chat_type="supergroup", is_active=True)
        await update_group_settings(chat_id, title="Secret Group", chat_type="supergroup")

        regular_uid = 444555
        await update_user_settings(regular_uid, preferred_language="ar")

        # Non-admin member cannot switch default_target to chat_id
        member_bot = _FakeBot(member_status="member")
        q_deny = _make_query(f"set_target:{chat_id}", regular_uid)
        upd_deny = SimpleNamespace(
            callback_query=q_deny,
            effective_user=SimpleNamespace(id=regular_uid, language_code="ar", full_name="User"),
            effective_chat=SimpleNamespace(id=regular_uid, type="private"),
        )
        await callback_query_handler(upd_deny, SimpleNamespace(bot=member_bot, bot_data={}))
        q_deny.answer.assert_awaited()
        self.assertIsNone((await get_user_settings(regular_uid)).default_target)

        # Group administrator CAN switch default_target to chat_id
        adm_bot = _FakeBot(member_status="administrator")
        q_ok = _make_query(f"set_target:{chat_id}", regular_uid)
        upd_ok = SimpleNamespace(
            callback_query=q_ok,
            effective_user=SimpleNamespace(id=regular_uid, language_code="ar", full_name="Admin"),
            effective_chat=SimpleNamespace(id=regular_uid, type="private"),
        )
        await callback_query_handler(upd_ok, SimpleNamespace(bot=adm_bot, bot_data={}))
        self.assertEqual((await get_user_settings(regular_uid)).default_target, chat_id)

        # Bot owner CAN switch default_target even if mocked get_chat_member says member
        owner_id = 1339627053
        await update_user_settings(owner_id, preferred_language="ar")
        q_owner = _make_query(f"set_target:{chat_id}", owner_id)
        upd_owner = SimpleNamespace(
            callback_query=q_owner,
            effective_user=SimpleNamespace(id=owner_id, language_code="ar", full_name="Owner"),
            effective_chat=SimpleNamespace(id=owner_id, type="private"),
        )
        await callback_query_handler(upd_owner, SimpleNamespace(bot=member_bot, bot_data={}))
        self.assertEqual((await get_user_settings(owner_id)).default_target, chat_id)

    async def test_notification_templates_safe_rendering_and_cta(self):
        self.assertEqual(len(BUILTIN_TEMPLATES), 8)
        ar_list = await list_all_templates("ar")
        en_list = await list_all_templates("en")
        self.assertGreaterEqual(len(ar_list), 8)
        self.assertGreaterEqual(len(en_list), 8)
        self.assertTrue(all(t["builtin"] for t in ar_list[:8]))

        # Custom template CRUD
        await save_notification_template(
            tpl_id="c_custom_01",
            title="Custom Promo",
            body="Hello @{bot_username} v{version} q={total_quizzes} {unknown_token}",
            button_text="Open",
            button_url="https://mcq-bot35.vercel.app",
            created_by=1339627053,
        )
        fetched = await get_notification_template("c_custom_01")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["title"], "Custom Promo")

        all_after = await list_all_templates("ar")
        custom_entries = [t for t in all_after if t["tpl_id"] == "c_custom_01"]
        self.assertEqual(len(custom_entries), 1)
        self.assertFalse(custom_entries[0]["builtin"])

        rendered = render_template_body(
            fetched["body"],
            portal_url="https://mcq-bot35.vercel.app/",
            bot_username="@MCQ_Question_Creator_bot",
            total_quizzes=42,
            version="4.1.0",
        )
        self.assertIn("@MCQ_Question_Creator_bot", rendered)
        self.assertIn("v4.1.0", rendered)
        self.assertIn("q=42", rendered)
        self.assertIn("{unknown_token}", rendered)

        self.assertTrue(await delete_notification_template("c_custom_01"))
        self.assertIsNone(await get_notification_template("c_custom_01"))

        # CTA URL validation
        mk_https = build_cta_markup("Visit", "https://example.com/quiz")
        self.assertIsNotNone(mk_https)
        self.assertEqual(mk_https.inline_keyboard[0][0].url, "https://example.com/quiz")
        mk_http = build_cta_markup("HTTP Link", "http://example.com")
        self.assertIsNotNone(mk_http)
        self.assertIsNone(build_cta_markup("Bad JS", "javascript:alert(1)"))
        self.assertIsNone(build_cta_markup("Bad FTP", "ftp://example.com/file"))
        self.assertIsNone(build_cta_markup("", "https://example.com"))
        self.assertIsNone(build_cta_markup("No URL", ""))

    async def test_preview_to_self_and_broadcast_execution(self):
        bot = _FakeBot()
        owner_id = 1339627053
        active_uid = 200001
        await update_user_settings(active_uid, display_name="Active User", preferred_language="ar")
        await touch_user(active_uid, "Active User")
        grp_id = -100777
        await upsert_known_chat(grp_id, title="Quiz Group", chat_type="supergroup", is_active=True)

        draft = {
            "audience": "active24h",
            "title": "Test Announcement",
            "text": "<b>Hello Broadcast!</b>",
            "from_chat_id": None,
            "message_id": None,
            "button_text": "Open Portal",
            "button_url": "https://mcq-bot35.vercel.app",
            "silent": True,
            "pin": True,
            "protect": True,
        }

        # Direct draft send carries silent/protect/reply_markup flags
        ok, mid = await _send_single_draft_to_chat(bot, active_uid, draft)
        self.assertTrue(ok)
        self.assertGreater(mid, 0)
        last_sent = bot.sent_messages[-1]
        self.assertTrue(last_sent.get("disable_notification"))
        self.assertTrue(last_sent.get("protect_content"))
        self.assertIsNotNone(last_sent.get("reply_markup"))

        # Preview-to-Self via admin:b_prev sends preview + confirm card to admin user_id
        bot.sent_messages.clear()
        await save_session(f"admin_bcast_draft:{owner_id}", "admin_bcast", owner_id, owner_id, draft, ttl_seconds=600)
        q_prev = _make_query("admin:b_prev", owner_id)
        answered = await handle_admin_callback(q_prev, owner_id, "ar", "admin:b_prev", SimpleNamespace(bot=bot, bot_data={}))
        self.assertTrue(answered)
        self.assertEqual(len(bot.sent_messages), 2)
        self.assertEqual(bot.sent_messages[0]["chat_id"], owner_id)
        self.assertEqual(bot.sent_messages[0]["text"], "<b>Hello Broadcast!</b>")
        self.assertEqual(bot.sent_messages[1]["chat_id"], owner_id)
        confirm_cbs = list(_iter_callback_data(bot.sent_messages[1]["reply_markup"]))
        self.assertIn("admin:b_go", confirm_cbs)

        # Broadcast to active24h records broadcast_history
        active_users = await list_active_users_24h()
        self.assertGreaterEqual(len(active_users), 1)
        bot.sent_messages.clear()
        sent, failed, pinned = await _execute_broadcast(
            bot,
            "active24h",
            draft=draft,
            sender_id=owner_id,
            lang="ar",
        )
        self.assertEqual(sent, len(active_users))
        self.assertEqual(failed, 0)
        self.assertEqual(pinned, 0)  # private chats are not pinned

        # Broadcast to groups with pin=True pins in negative chat IDs
        grp_draft = dict(draft, audience="groups")
        bot.sent_messages.clear()
        bot.pinned_messages.clear()
        g_sent, g_failed, g_pinned = await _execute_broadcast(
            bot,
            "groups",
            draft=grp_draft,
            sender_id=owner_id,
            lang="ar",
        )
        self.assertEqual(g_sent, 1)
        self.assertEqual(g_failed, 0)
        self.assertEqual(g_pinned, 1)
        self.assertEqual(bot.pinned_messages[0]["chat_id"], grp_id)

        hist = await fetch_broadcast_history(limit=5)
        self.assertEqual(len(hist), 2)
        self.assertEqual(hist[0]["audience"], "groups")
        self.assertEqual(hist[0]["pinned_count"], 1)
        self.assertEqual(hist[1]["audience"], "active24h")

    async def test_cooldown_reset_scores_analytics_and_default_signature(self):
        # Cooldown logic
        ok1, wait1 = check_group_drop_cooldown(-100555, 60)
        self.assertTrue(ok1)
        self.assertEqual(wait1, 0)
        ok2, wait2 = check_group_drop_cooldown(-100555, 60)
        self.assertFalse(ok2)
        self.assertGreater(wait2, 0)
        ok_off, wait_off = check_group_drop_cooldown(-100555, 0)
        self.assertTrue(ok_off)
        self.assertEqual(wait_off, 0)

        # Group scores & reset
        chat_id = -100666
        await register_published_poll("p_1", "q_1", chat_id, 1, "Q?")
        await record_poll_answer("p_1", 10, "Sara", 1)
        await record_poll_answer("p_1", 11, "Omar", 0)
        self.assertEqual(len(await fetch_group_poll_leaderboard(chat_id)), 2)
        removed = await reset_group_scores(chat_id)
        self.assertEqual(removed, 2)
        self.assertEqual(await fetch_group_poll_leaderboard(chat_id), [])

        # Detailed analytics
        await update_user_settings(10, display_name="Sara")
        await touch_user(10, "Sara")
        await save_quiz("q_an_1", "Q1?", ["A", "B", "C", "D"], 0, user_id=10, explanation="Exp", category="Physics")
        await save_exam_result(10, 10, "Sara", 8, 10, 80, 45)
        await upsert_known_chat(chat_id, title="Physics Club", chat_type="supergroup", is_active=True)
        analytics = await get_detailed_analytics()
        for key in ("active_7d", "avg_exam_score", "total_broadcasts", "top_categories", "top_users", "top_chats"):
            self.assertIn(key, analytics)
        self.assertGreaterEqual(analytics["active_7d"], 1)
        self.assertEqual(analytics["avg_exam_score"], 80)

        # Global default_signature fallback vs per-chat signature override
        await set_bot_config("default_signature", "@GlobalMCQ")
        neg_chat = -100801
        await update_group_settings(neg_chat, title="Sig Channel", chat_type="channel", signature="")
        bot = _FakeBot()
        item1 = SendItem(
            quiz_id="qz1",
            target=neg_chat,
            question="Capital of Sudan?",
            options=["Khartoum", "Cairo", "Riyadh", "Doha"],
            correct_option=0,
            explanation="Historic city",
            owner_user_id=10,
            lang="ar",
            source_chat_id=neg_chat,
            source_chat_type="channel",
            source_message_id=None,
            delete_source=False,
        )
        ok_d1 = await deliver_quiz_item(item1, SimpleNamespace(bot=bot), max_retries=1)
        self.assertTrue(ok_d1)
        self.assertIn("@GlobalMCQ", bot.sent_polls[-1]["explanation"])

        await update_group_settings(neg_chat, signature="@CustomSig")
        item2 = SendItem(
            quiz_id="qz2",
            target=neg_chat,
            question="2+2?",
            options=["3", "4", "5", "6"],
            correct_option=1,
            explanation="Math",
            owner_user_id=10,
            lang="ar",
            source_chat_id=neg_chat,
            source_chat_type="channel",
            source_message_id=None,
            delete_source=False,
        )
        ok_d2 = await deliver_quiz_item(item2, SimpleNamespace(bot=bot), max_retries=1)
        self.assertTrue(ok_d2)
        self.assertIn("@CustomSig", bot.sent_polls[-1]["explanation"])
        self.assertNotIn("@GlobalMCQ", bot.sent_polls[-1]["explanation"])

    async def test_all_v41_callback_data_under_64_utf8_bytes(self):
        us = await get_user_settings(1339627053)
        gcfg = await get_group_settings(-100999888777, title="Big Group", chat_type="supergroup")
        draft = {
            "audience": "active24h",
            "text": "Sample",
            "button_text": "Btn",
            "button_url": "https://example.com",
            "silent": True,
            "pin": True,
            "protect": False,
        }
        tpls = [
            {"tpl_id": "welcome_update", "title": "تحديث جديد", "builtin": True},
            {"tpl_id": "c_0123456789abcdef01234567", "title": "قالب مخصص طويل جداً للتجربة", "builtin": False},
        ]
        keyboards = [
            build_main_keyboard("ar", is_admin_user=True),
            build_main_keyboard("en", is_admin_user=True),
            build_controls_keyboard("ar", us),
            build_controls_keyboard("en", us),
            build_admin_keyboard("ar", {}, is_owner_user=True),
            build_admin_perm_editor_keyboard(999999999999, {"users", "chats"}, "ar"),
            build_admin_bcast_hub_keyboard("ar"),
            build_admin_templates_keyboard(tpls, 1, 3, "ar"),
            build_admin_bcast_draft_keyboard(draft, 123, "ar"),
            build_admin_bcast_audience_keyboard("active24h", "ar"),
            build_admin_bcast_btn_keyboard("ar"),
            build_admin_texts_keyboard("ar"),
            build_admin_chat_detail_keyboard(-100999888777, gcfg, "ar"),
            build_group_settings_keyboard("ar", gcfg),
            build_channel_self_keyboard(-100999888777, gcfg, "ar"),
        ]
        for kb in keyboards:
            for cb in _iter_callback_data(kb):
                byte_len = len(cb.encode("utf-8"))
                self.assertLessEqual(byte_len, 64, f"callback_data too long ({byte_len} bytes): {cb!r}")


if __name__ == "__main__":
    unittest.main()
