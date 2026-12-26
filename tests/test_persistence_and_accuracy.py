"""
Comprehensive regression tests for user settings persistence, PostgreSQL serverless
hardening, global activity tracking, callback UX, and admin dashboard accuracy.
"""

import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bot.config import (
    UserSettings,
    resolve_database_url,
    resolve_turso_config,
)
from bot.core.middleware import (
    _chat_upsert_cache,
    _touch_cache,
    invalidate_tracking_caches,
    track_activity_middleware,
)
from bot.database import (
    DB,
    get_admin_overview,
    get_user_settings,
    init_db,
    list_managed_chats,
    record_poll_answer,
    record_stats,
    register_published_poll,
    save_exam_result,
    touch_user,
    update_group_settings,
    update_user_settings,
)
from bot.handlers import admin as admin_mod
from bot.handlers import callbacks as callbacks_mod
from bot.handlers import commands as commands_mod
from bot.handlers import messages as messages_mod
from bot.keyboards.inline import (
    build_controls_keyboard,
    build_fun_keyboard,
)
from bot.storage.factory import create_storage_backend
from bot.storage.postgres_backend import PostgresBackend


class _DummyOperationalError(Exception):
    pass


_DummyOperationalError.__name__ = "OperationalError"


class TestEnvDiscoveryAndPostgresHardening(unittest.IsolatedAsyncioTestCase):
    def test_resolve_database_url_variants(self):
        env_clean = {
            k: v
            for k, v in os.environ.items()
            if "POSTGRES" not in k and "DATABASE_URL" not in k and "DB_URL" not in k
        }
        with patch.dict(os.environ, env_clean, clear=True):
            self.assertEqual(resolve_database_url(), "")

        with patch.dict(os.environ, {**env_clean, "POSTGRES_URL_NON_POOLING": "postgres://user:pw@host/db"}, clear=True):
            self.assertEqual(resolve_database_url(), "postgres://user:pw@host/db")

        with patch.dict(os.environ, {**env_clean, "MYAPP_POSTGRES_URL": "postgresql://u:p@neon.tech/app"}, clear=True):
            self.assertEqual(resolve_database_url(), "postgresql://u:p@neon.tech/app")
            with patch("bot.storage.factory.postgres_driver_available", return_value=True):
                be = create_storage_backend()
                self.assertEqual(be.backend_name, "postgres")

        with patch.dict(
            os.environ,
            {**env_clean, "MYAPP_DATABASE_URL": "https://not-postgres.example.com"},
            clear=True,
        ):
            self.assertEqual(resolve_database_url(), "")

    def test_resolve_turso_config_variants(self):
        env_clean = {k: v for k, v in os.environ.items() if "TURSO" not in k and "LIBSQL" not in k}
        with patch.dict(
            os.environ,
            {**env_clean, "LIBSQL_URL": "libsql://my-db.turso.io", "LIBSQL_AUTH_TOKEN": "tok123"},
            clear=True,
        ):
            self.assertEqual(resolve_turso_config(), ("libsql://my-db.turso.io", "tok123"))

    async def test_postgres_backend_pgbouncer_params_and_retry(self):
        connect_calls = []

        class _FakeCursor:
            async def fetchone(self):
                return {"cnt": 7}

            async def fetchall(self):
                return [{"cnt": 7}]

        class _FakeConn:
            def __init__(self, fail_first: bool):
                self.closed = False
                self.broken = False
                self._fail_first = fail_first

            async def execute(self, sql, params=()):
                if self._fail_first:
                    self._fail_first = False
                    raise _DummyOperationalError("server closed the connection unexpectedly")
                return _FakeCursor()

            async def close(self):
                self.closed = True

        async def _fake_connect(url, **kwargs):
            connect_calls.append((url, kwargs))
            return _FakeConn(fail_first=(len(connect_calls) == 1))

        fake_psycopg = MagicMock()
        fake_psycopg.OperationalError = _DummyOperationalError
        fake_psycopg.InterfaceError = _DummyOperationalError
        fake_psycopg.AsyncConnection.connect = AsyncMock(side_effect=_fake_connect)

        with patch("bot.storage.postgres_backend.psycopg", fake_psycopg), patch(
            "bot.storage.postgres_backend.dict_row", object()
        ):
            be = PostgresBackend("postgresql://u:p@pooler.neon.tech/db")
            row = await be.fetchone("SELECT COUNT(*) AS cnt FROM user_settings WHERE user_id=?", (1,))
            self.assertEqual(row, {"cnt": 7})
            self.assertEqual(len(connect_calls), 2)
            self.assertIsNone(connect_calls[0][1]["prepare_threshold"])
            self.assertEqual(connect_calls[0][1]["connect_timeout"], 10)
            self.assertTrue(connect_calls[0][1]["autocommit"])
            await be.close()


class TestPersistenceAndAdminAccuracy(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "persist_test.db")
        invalidate_tracking_caches()
        await DB.reset(self.db_path)
        await init_db()

    async def asyncTearDown(self):
        await DB.reset(None)
        invalidate_tracking_caches()
        self._tmpdir.cleanup()

    async def test_all_19_user_settings_round_trip_and_sql_null_safety(self):
        uid = 9001
        await update_user_settings(
            uid,
            default_target=-100999888,
            default_target_title="Target_Channel_1",
            delete_source=True,
            ai_enabled=False,
            ai_model="gpt_4o_custom",
            ai_provider="gemini",
            ai_count=7,
            preferred_language="en",
            ai_specialty="organic_chem",
            delivery_mode="fast",
            share_mode="web",
            show_explanation=False,
            confirmation_message=False,
            ai_tool_mode="summary",
            fun_breaks=True,
            fun_interval=10,
            fun_style="riddle",
            difficulty="hard",
            exam_instant_explain=False,
        )
        # Touch user and reopen DB file from scratch to verify durability
        await touch_user(uid, display_name="Ahmed_Test", username="ahmed_user")
        await DB.reset(self.db_path)
        await init_db()

        s = await get_user_settings(uid)
        self.assertEqual(s.default_target, -100999888)
        self.assertEqual(s.default_target_title, "Target_Channel_1")
        self.assertTrue(s.delete_source)
        self.assertFalse(s.ai_enabled)
        self.assertEqual(s.ai_model, "gpt_4o_custom")
        self.assertEqual(s.ai_provider, "gemini")
        self.assertEqual(s.ai_count, 7)
        self.assertEqual(s.preferred_language, "en")
        self.assertEqual(s.ai_specialty, "organic_chem")
        self.assertEqual(s.delivery_mode, "fast")
        self.assertEqual(s.share_mode, "web")
        self.assertFalse(s.show_explanation)
        self.assertFalse(s.confirmation_message)
        self.assertEqual(s.ai_tool_mode, "summary")
        self.assertTrue(s.fun_breaks)
        self.assertEqual(s.fun_interval, 10)
        self.assertEqual(s.fun_style, "riddle")
        self.assertEqual(s.difficulty, "hard")
        self.assertFalse(s.exam_instant_explain)

        # Explicit SQL NULLs must fall back to True defaults (not False)
        be = await DB.backend()
        await be.execute(
            "UPDATE user_settings SET ai_enabled=NULL, show_explanation=NULL, "
            "confirmation_message=NULL, exam_instant_explain=NULL, ai_count=NULL, fun_interval=NULL "
            "WHERE user_id=?",
            (uid,),
        )
        await be.commit()
        s_null = await get_user_settings(uid)
        self.assertTrue(s_null.ai_enabled)
        self.assertTrue(s_null.show_explanation)
        self.assertTrue(s_null.confirmation_message)
        self.assertTrue(s_null.exam_instant_explain)
        self.assertGreaterEqual(s_null.ai_count, 1)
        self.assertEqual(s_null.fun_interval, 6)

    async def test_settings_text_includes_difficulty_and_exam_explain(self):
        cfg = UserSettings(difficulty="hard", exam_instant_explain=False)
        txt_ar = commands_mod.build_settings_text(cfg, "ar")
        txt_en = commands_mod.build_settings_text(cfg, "en")
        self.assertIn("مستوى الصعوبة", txt_ar)
        self.assertIn("الشرح الفوري بالاختبار", txt_ar)
        self.assertIn("Difficulty level", txt_en)
        self.assertIn("Instant exam explanation", txt_en)

    async def test_handle_document_private_respects_user_settings(self):
        uid = 9002
        await update_user_settings(uid, default_target=-100555666, delete_source=True)
        doc_bytes = b"Q: 2+2?\nA) 3\nB) 4\nAnswer: B\n"
        status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        msg = SimpleNamespace(
            document=SimpleNamespace(file_name="quiz.txt", file_id="fid1"),
            caption="",
            message_id=42,
            reply_text=AsyncMock(return_value=status_msg),
        )
        chat = SimpleNamespace(id=uid, type="private")
        user = SimpleNamespace(id=uid, full_name="Doc User", username="doc_u", language_code="en")
        update = SimpleNamespace(effective_message=msg, effective_user=user, effective_chat=chat, channel_post=None)
        context = SimpleNamespace(bot=SimpleNamespace())

        with patch("bot.handlers.messages.read_telegram_file_bytes", new=AsyncMock(return_value=doc_bytes)), patch(
            "bot.handlers.messages.enqueue_quiz_items", new=AsyncMock(return_value=1)
        ) as mock_enqueue:
            await messages_mod.handle_document(update, context)
            mock_enqueue.assert_awaited_once()
            kwargs = mock_enqueue.await_args.kwargs
            self.assertEqual(kwargs["target"], -100555666)
            self.assertTrue(kwargs["delete_source"])

    async def test_callbacks_fun_exam_explain_language_and_html_escape(self):
        uid = 9003
        await update_user_settings(
            uid,
            preferred_language="ar",
            ai_specialty="neuro_surgery_<test>",
            default_target=-100123,
            default_target_title="My_Channel_Name",
            fun_breaks=False,
            fun_interval=10,
            exam_instant_explain=True,
        )

        # Build dummy callback query runner
        edits = []
        answers = []

        async def _send_cb(data: str, lang_code: str = "en"):
            edits.clear()
            answers.clear()

            async def _edit_text(text, reply_markup=None, parse_mode=None):
                edits.append((text, reply_markup, parse_mode))

            async def _answer(text="", show_alert=False):
                answers.append((text, show_alert))

            query = SimpleNamespace(
                data=data,
                message=SimpleNamespace(chat=SimpleNamespace(id=uid, type="private")),
                edit_message_text=_edit_text,
                answer=_answer,
            )
            user = SimpleNamespace(id=uid, full_name="User_Name", username="user_u", language_code=lang_code)
            update = SimpleNamespace(callback_query=query, effective_user=user, effective_chat=query.message.chat)
            ctx = SimpleNamespace(bot=SimpleNamespace(), bot_data={})
            await callbacks_mod.callback_query_handler(update, ctx)

        # toggle:fun stays on fun panel and gives save toast
        await _send_cb("toggle:fun")
        self.assertTrue((await get_user_settings(uid)).fun_breaks)
        self.assertTrue(any("حفظ" in a[0] or "saved" in a[0].lower() for a in answers))
        fun_cb_data = [btn.callback_data for row in edits[-1][1].inline_keyboard for btn in row]
        self.assertIn("set:funrate:10", fun_cb_data)
        self.assertEqual(edits[-1][2], "HTML")
        fun_labels = [btn.text for row in edits[-1][1].inline_keyboard for btn in row]
        self.assertTrue(any("•" in lbl and "10" in lbl for lbl in fun_labels))

        # toggle:exam_explain flips and persists
        await _send_cb("toggle:exam_explain")
        self.assertFalse((await get_user_settings(uid)).exam_instant_explain)
        self.assertIn("neuro_surgery_&lt;test&gt;", edits[-1][0])
        self.assertIn("My_Channel_Name", edits[-1][0])

        # set:language:auto re-resolves language using user's language_code ("en" instead of stale "ar")
        await _send_cb("set:language:auto", lang_code="en")
        self.assertEqual((await get_user_settings(uid)).preferred_language, "auto")
        self.assertIn("Language", edits[-1][0])

    def test_keyboards_callback_data_within_64_bytes(self):
        cfg = UserSettings(fun_interval=10, exam_instant_explain=True)
        for kb in (build_controls_keyboard("ar", cfg), build_controls_keyboard("en", cfg), build_fun_keyboard("ar", cfg)):
            cb_list = [btn.callback_data for row in kb.inline_keyboard for btn in row if getattr(btn, "callback_data", None)]
            for cb in cb_list:
                self.assertLessEqual(len(cb.encode("utf-8")), 64, f"callback_data too long: {cb}")
        ctrl_cbs = [btn.callback_data for row in build_controls_keyboard("ar", cfg).inline_keyboard for btn in row]
        self.assertIn("toggle:exam_explain", ctrl_cbs)

    async def test_admin_accuracy_sync_tracking_and_warnings(self):
        # 1. group_settings without known_channels row gets backfilled on init_db
        be = await DB.backend()
        await be.execute(
            "INSERT INTO group_settings(chat_id, title, chat_type, is_active, updated_at) "
            "VALUES (?, ?, ?, 1, 100)",
            (-100777111, "Legacy Group", "supergroup"),
        )
        await be.commit()
        await init_db(force=True)

        # 2. record_stats preserves channel type & title and creates user_settings row
        await record_stats(4001, -100888222, "channel", "Bio Channel")
        await record_stats(4001, -100888222, "channel", "")  # empty title must not wipe existing

        # 3. update_group_settings syncs known_channels
        await update_group_settings(-100999333, title="Chem Group", chat_type="group", is_active=True)
        await update_group_settings(-100999333, is_active=False)

        # 4. record_poll_answer and save_exam_result create user_settings entries
        await register_published_poll("poll_x", "qx", -100777111, 1, "Q?")
        await record_poll_answer("poll_x", 4002, "Voter User", 1)
        await save_exam_result(4003, 4003, "Exam User", 8, 10, 80, 30)

        ov = await get_admin_overview()
        all_chats, all_total = await list_managed_chats(limit=50)
        active_chats, active_total = await list_managed_chats(active_only=True, limit=50)
        ch_rows, ch_total = await list_managed_chats(chat_type_filter="channel", limit=50)
        gr_rows, gr_total = await list_managed_chats(chat_type_filter="group", limit=50)

        self.assertEqual(ov["total_channels"], all_total)
        self.assertEqual(ov["active_chats"], active_total)
        self.assertEqual(ov["total_channels_only"], ch_total)
        self.assertEqual(ov["total_groups"], gr_total)
        self.assertEqual(ov["total_users"], 3)
        self.assertEqual(ov["active_24h"], 3)
        bio_row = next(r for r in ch_rows if int(r["chat_id"]) == -100888222)
        self.assertEqual(bio_row["title"], "Bio Channel")
        self.assertEqual(bio_row["chat_type"], "channel")
        self.assertTrue(any(int(r["chat_id"]) == -100777111 for r in gr_rows))
        self.assertFalse(any(int(r["chat_id"]) == -100999333 for r in active_chats))

        # 5. _render_chats_panel clamps page > total_pages and returns rows
        txt_p, kb_p = await admin_mod._render_chats_panel("ar", "all", page=99)
        self.assertIn("صفحة 1/1", txt_p)
        self.assertTrue(len(kb_p.inline_keyboard) >= 2)

        # 6. track_activity_middleware tracks regular users & poll_answer.user, skips bots and left/kicked
        invalidate_tracking_caches()
        await track_activity_middleware(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=5001, is_bot=False, full_name="Real User", username="real_u"),
                effective_chat=SimpleNamespace(id=-100444555, type="supergroup", title="Active SG", username="act_sg"),
            )
        )
        await track_activity_middleware(
            SimpleNamespace(
                effective_user=None,
                poll_answer=SimpleNamespace(user=SimpleNamespace(id=5002, is_bot=False, full_name="Poll Voter", username="pv")),
                effective_chat=None,
            )
        )
        await track_activity_middleware(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=5003, is_bot=True, full_name="Bot", username="bot_x"),
                effective_chat=SimpleNamespace(id=-100444666, type="group", title="Left Group", username=""),
                my_chat_member=SimpleNamespace(new_chat_member=SimpleNamespace(status="kicked")),
            )
        )
        ov2 = await get_admin_overview()
        self.assertEqual(ov2["total_users"], 5)
        self.assertIn(5001, _touch_cache)
        self.assertIn(-100444555, _chat_upsert_cache)
        self.assertNotIn(-100444666, _chat_upsert_cache)

        # DB.reset clears caches so next update re-writes
        await DB.reset(self.db_path)
        self.assertEqual(len(_touch_cache), 0)
        self.assertEqual(len(_chat_upsert_cache), 0)
        await init_db()

        # 7. Ephemeral Vercel warning banner in Telegram /admin and health panel
        fake_ov = dict(ov2)
        fake_ov["db_persistent"] = False
        fake_ov["db_backend"] = "sqlite"
        with patch.object(admin_mod, "IS_VERCEL", True), patch.object(
            admin_mod, "get_admin_overview", new=AsyncMock(return_value=fake_ov)
        ), patch.object(admin_mod.runtime, "get_webhook_status", new=AsyncMock(return_value={})):
            ov_txt, _ = await admin_mod._render_admin_overview("ar", user_id=1339627053)
            hl_txt, _ = await admin_mod._render_health_panel("ar")
            self.assertIn("تحذير عاجل", ov_txt)
            self.assertIn("Neon", ov_txt)
            self.assertIn("Neon", hl_txt)


class TestPerformanceAndReliabilityFixes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "perf_test.db")
        invalidate_tracking_caches()
        await DB.reset(self.db_path)
        await init_db()

    async def asyncTearDown(self):
        await DB.reset(None)
        invalidate_tracking_caches()
        self._tmpdir.cleanup()

    async def test_init_db_postgres_batched_introspection_and_fast_path(self):
        from bot.database import SCHEMA_VERSION, get_all_bot_config

        executed = []
        fetched_one = []
        fetched_all = []
        schema_ver_holder = {"value": None}

        class _FakePgBackend:
            backend_name = "postgres"
            dialect = "postgres"
            is_persistent = True

            async def connect(self):
                return None

            async def close(self):
                return None

            async def commit(self):
                return None

            async def execute(self, sql, params=()):
                executed.append((sql, params))
                if "INSERT INTO bot_config" in sql and params and params[0] == "_schema_version":
                    schema_ver_holder["value"] = params[1]

            async def fetchone(self, sql, params=()):
                fetched_one.append((sql, params))
                if "FROM bot_config" in sql and params and params[0] == "_schema_version":
                    if schema_ver_holder["value"] is not None:
                        return {"value": schema_ver_holder["value"]}
                    return None
                return None

            async def fetchall(self, sql, params=()):
                fetched_all.append((sql, params))
                if "information_schema.columns" in sql:
                    return []
                if "FROM bot_config" in sql:
                    return [{"key": "_schema_version", "value": SCHEMA_VERSION}, {"key": "default_signature", "value": "@TestSig"}]
                return []

        fake_be = _FakePgBackend()
        orig_backend = DB._backend
        orig_init = DB._initialized
        try:
            DB._backend = fake_be
            DB._initialized = False
            await init_db(force=False)
            info_queries = [q for q, _ in fetched_all if "information_schema.columns" in q]
            self.assertEqual(len(info_queries), 1)
            self.assertEqual(schema_ver_holder["value"], SCHEMA_VERSION)

            # Reset _initialized to simulate cold serverless container with already-migrated schema
            executed.clear()
            fetched_one.clear()
            fetched_all.clear()
            DB._initialized = False
            await init_db(force=False)
            self.assertEqual(len(fetched_one), 1)
            self.assertEqual(len(executed), 0)
            self.assertEqual(len(fetched_all), 0)
            self.assertTrue(DB._initialized)

            # Internal _schema_version key must not leak into public bot config
            cfg = await get_all_bot_config()
            self.assertNotIn("_schema_version", cfg)
            self.assertEqual(cfg["default_signature"], "@TestSig")
        finally:
            DB._backend = orig_backend
            DB._initialized = orig_init

    async def test_bot_config_ttl_cache_and_invalidation(self):
        from bot.database import get_all_bot_config, get_bot_config, set_bot_config

        await set_bot_config("default_signature", "@First")
        be = await DB.backend()
        orig_fetchall = be.fetchall
        call_count = 0

        async def _counting_fetchall(sql, params=()):
            nonlocal call_count
            if "FROM bot_config" in sql:
                call_count += 1
            return await orig_fetchall(sql, params)

        with patch.object(be, "fetchall", side_effect=_counting_fetchall):
            self.assertEqual(await get_bot_config("default_signature"), "@First")
            self.assertEqual(await get_bot_config("maintenance_mode", "false"), "false")
            cfg = await get_all_bot_config()
            self.assertEqual(cfg["default_signature"], "@First")
            self.assertEqual(call_count, 1)

            # set_bot_config invalidates cache immediately
            await set_bot_config("default_signature", "@Second")
            self.assertEqual(await get_bot_config("default_signature"), "@Second")
            self.assertEqual(call_count, 2)

        # DB.reset clears cache immediately
        await DB.reset(self.db_path)
        await init_db()
        self.assertEqual(await get_bot_config("default_signature"), "@Second")

    async def test_combined_aggregates_parity(self):
        from bot.database import (
            add_bot_admin,
            check_and_consume_ai_quota,
            get_detailed_analytics,
            get_group_analytics,
            get_user_detail,
            record_broadcast_history,
            save_quiz,
            save_session,
            set_user_ban,
            set_user_vip,
        )

        await touch_user(10, display_name="Normal", username="norm")
        await touch_user(11, display_name="Banned", username="ban_u")
        await set_user_ban(11, True)
        await touch_user(12, display_name="VIP User", username="vip_u")
        await set_user_vip(12, True)
        await save_quiz("q_agg_1", "Q1?", ["A", "B", "C", "D"], 0, user_id=10, category="Science")
        await save_quiz("q_agg_2", "Q2?", ["A", "B", "C", "D"], 1, user_id=12, category="Science")
        await save_exam_result(10, 10, "Normal", 4, 5, 80, 42)
        await record_stats(10, -100111, "supergroup", "Study Group")
        await record_stats(10, -100222, "channel", "Quiz Channel")
        await update_group_settings(-100111, title="Study Group", chat_type="supergroup", is_active=True)
        await update_group_settings(-100222, title="Quiz Channel", chat_type="channel", is_active=True)
        await register_published_poll("poll_agg_1", "q_agg_1", -100111, 0, "Q1?")
        await record_poll_answer("poll_agg_1", 10, "Normal", 0)
        await add_bot_admin(20, added_by=10, note="mod")
        await save_session("sess_live", "exam", 10, 10, {"ok": True}, ttl_seconds=600)
        await record_broadcast_history(10, "all", "hello", 2, 2, 0, 0)
        await check_and_consume_ai_quota(10, is_admin_or_vip=False)

        ov = await get_admin_overview()
        self.assertEqual(ov["total_users"], 3)
        self.assertEqual(ov["active_24h"], 3)
        self.assertEqual(ov["banned_users"], 1)
        self.assertEqual(ov["vip_users"], 1)
        self.assertEqual(ov["total_quizzes"], 2)
        self.assertEqual(ov["total_exams"], 1)
        self.assertEqual(ov["total_groups"], 1)
        self.assertEqual(ov["total_channels_only"], 1)
        self.assertEqual(ov["total_channels"], 2)
        self.assertEqual(ov["active_chats"], 2)
        self.assertEqual(ov["total_poll_answers"], 1)
        self.assertEqual(ov["dynamic_admins"], 1)
        self.assertEqual(ov["total_published"], 2)
        self.assertEqual(ov["active_sessions"], 1)

        det = await get_detailed_analytics()
        self.assertEqual(det["active_7d"], 3)
        self.assertEqual(det["avg_exam_score"], 80)
        self.assertEqual(det["total_broadcasts"], 1)

        gan = await get_group_analytics(-100111)
        self.assertEqual(gan["total_sent"], 1)
        self.assertEqual(gan["tracked_polls"], 1)
        self.assertEqual(gan["total_answers"], 1)
        self.assertEqual(gan["total_correct"], 1)
        self.assertEqual(gan["accuracy"], 100)
        self.assertEqual(gan["unique_players"], 1)

        ud = await get_user_detail(10)
        self.assertEqual(ud["quizzes_created"], 1)
        self.assertEqual(ud["exams_taken"], 1)
        self.assertEqual(ud["avg_exam_score"], 80)
        self.assertEqual(ud["ai_used_today"], 1)

    async def test_cold_start_coadmin_and_vip_ai_quota_bypass(self):
        from bot.core.middleware import invalidate_admin_cache
        from bot.database import add_bot_admin, save_quiz, set_bot_config, set_user_vip
        from bot.handlers import bank as bank_mod

        coadmin_id = 4401
        owner_quiz_owner = 4402
        vip_id = 4403
        regular_id = 4404

        await save_quiz("qz_other", "Capital of Sudan?", ["Khartoum", "Cairo", "Riyadh", "Doha"], 0, user_id=owner_quiz_owner)
        await add_bot_admin(coadmin_id, added_by=1339627053, note="co")
        await set_user_vip(vip_id, True)
        await set_bot_config("global_ai_enabled", "false")
        await set_bot_config("ai_daily_quota", "1")
        # Simulate fresh serverless cold start with empty dynamic admin cache
        invalidate_admin_cache()

        # Co-admin sees all quizzes in bank even with empty cache
        bank_txt, _ = await bank_mod._render_bank_page(coadmin_id, "en")
        self.assertIn("Capital of Sudan?", bank_txt)

        # Co-admin exports all quizzes via /export
        exp_msg = SimpleNamespace(reply_document=AsyncMock(), reply_text=AsyncMock(), chat=SimpleNamespace(id=coadmin_id, type="private"), text="/export json")
        exp_upd = SimpleNamespace(effective_message=exp_msg, effective_user=SimpleNamespace(id=coadmin_id, language_code="en", full_name="Co", username="co"), effective_chat=exp_msg.chat)
        exp_ctx = SimpleNamespace(args=["json"], bot=SimpleNamespace())
        await commands_mod.export_handler(exp_upd, exp_ctx)
        exp_msg.reply_document.assert_awaited_once()

        # Co-admin bypasses global_ai_enabled=false
        invalidate_admin_cache()
        ai_msg_co = SimpleNamespace(reply_text=AsyncMock(), chat=SimpleNamespace(id=coadmin_id, type="private"), message_id=1)
        with patch.object(commands_mod, "enqueue_quiz_items", new=AsyncMock(return_value=1)):
            await commands_mod.run_ai_flow(
                message=ai_msg_co,
                context=SimpleNamespace(bot=SimpleNamespace()),
                owner_user_id=coadmin_id,
                lang="en",
                mode="topic",
                payload="1 math",
            )
        joined_co = " ".join(str(c.args[0]) for c in ai_msg_co.reply_text.await_args_list)
        self.assertNotIn("disabled", joined_co.lower())

        # Co-admin can delete another user's quiz via bank_del callback with cold cache
        invalidate_admin_cache()
        fake_q = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock(), message=SimpleNamespace(chat=SimpleNamespace(id=coadmin_id, type="private")))
        await bank_mod.handle_bank_callback(fake_q, coadmin_id, "en", "bank_del:qz_other:1:")
        fake_q.answer.assert_awaited()

        # Re-enable global AI and verify VIP bypasses ai_daily_quota=1 while regular user is blocked on 2nd call
        await set_bot_config("global_ai_enabled", "true")
        with patch.object(commands_mod, "enqueue_quiz_items", new=AsyncMock(return_value=1)):
            for _ in range(2):
                vip_msg = SimpleNamespace(reply_text=AsyncMock(), chat=SimpleNamespace(id=vip_id, type="private"), message_id=2)
                await commands_mod.run_ai_flow(
                    message=vip_msg,
                    context=SimpleNamespace(bot=SimpleNamespace()),
                    owner_user_id=vip_id,
                    lang="en",
                    mode="topic",
                    payload="1 physics",
                )
                self.assertNotIn("quota", " ".join(str(c.args[0]) for c in vip_msg.reply_text.await_args_list).lower())

                vip_tool_msg = SimpleNamespace(reply_text=AsyncMock(), chat=SimpleNamespace(id=vip_id, type="private"), message_id=3)
                await commands_mod.run_ai_tool_flow(
                    message=vip_tool_msg,
                    user_id=vip_id,
                    lang="en",
                    tool="summary",
                    payload="Photosynthesis is the process by which plants convert light into energy.",
                    context=SimpleNamespace(bot=SimpleNamespace()),
                )
                self.assertNotIn("quota", " ".join(str(c.args[0]) for c in vip_tool_msg.reply_text.await_args_list).lower())

            reg_msg1 = SimpleNamespace(reply_text=AsyncMock(), chat=SimpleNamespace(id=regular_id, type="private"), message_id=4)
            await commands_mod.run_ai_flow(
                message=reg_msg1,
                context=SimpleNamespace(bot=SimpleNamespace()),
                owner_user_id=regular_id,
                lang="en",
                mode="topic",
                payload="1 chemistry",
            )
            reg_msg2 = SimpleNamespace(reply_text=AsyncMock(), chat=SimpleNamespace(id=regular_id, type="private"), message_id=5)
            await commands_mod.run_ai_flow(
                message=reg_msg2,
                context=SimpleNamespace(bot=SimpleNamespace()),
                owner_user_id=regular_id,
                lang="en",
                mode="topic",
                payload="1 chemistry",
            )
            joined_reg2 = " ".join(str(c.args[0]) for c in reg_msg2.reply_text.await_args_list).lower()
            self.assertIn("quota reached", joined_reg2)

    async def test_group_text_fast_path_skips_db_for_chatter(self):
        fake_bot = SimpleNamespace(username="MCQ_Question_Creator_bot", id=777, get_me=AsyncMock(), get_chat_member=AsyncMock())
        ctx = SimpleNamespace(bot=fake_bot, bot_data={})
        chatter_msg = SimpleNamespace(
            text="مرحبا شباب كيف الحال",
            caption=None,
            chat=SimpleNamespace(id=-100555111, type="supergroup", title="Chatter Group", username=""),
            entities=[],
            caption_entities=[],
            reply_to_message=None,
            message_id=10,
        )
        chatter_upd = SimpleNamespace(
            channel_post=None,
            effective_message=chatter_msg,
            effective_chat=chatter_msg.chat,
            effective_user=SimpleNamespace(id=8001, language_code="ar", full_name="Member", username="mem"),
        )
        with patch.object(messages_mod, "resolve_user_lang", new=AsyncMock()) as m_lang, patch.object(
            messages_mod, "enforce_guards", new=AsyncMock()
        ) as m_guard, patch.object(messages_mod, "get_group_settings", new=AsyncMock()) as m_gcfg:
            await messages_mod.handle_text(chatter_upd, ctx)
            m_lang.assert_not_awaited()
            m_guard.assert_not_awaited()
            m_gcfg.assert_not_awaited()
            fake_bot.get_chat_member.assert_not_awaited()
            fake_bot.get_me.assert_not_awaited()

        # Actual MCQ batch in group still proceeds normally
        mcq_msg = SimpleNamespace(
            text="1. What is 2+2?\nA) 3\nB) 4\nC) 5\nAnswer: B",
            caption=None,
            chat=chatter_msg.chat,
            entities=[],
            caption_entities=[],
            reply_to_message=None,
            message_id=11,
            from_user=chatter_upd.effective_user,
        )
        mcq_upd = SimpleNamespace(
            channel_post=None,
            effective_message=mcq_msg,
            effective_chat=chatter_msg.chat,
            effective_user=chatter_upd.effective_user,
        )
        with patch.object(messages_mod, "enqueue_mcq", new=AsyncMock(return_value=True)) as m_enq:
            await messages_mod.handle_text(mcq_upd, ctx)
            m_enq.assert_awaited_once()

    def test_event_loop_aware_runtime_and_queue_locks(self):
        import asyncio
        from bot.core.runtime import BotRuntime
        from bot.utils import queue_manager as qm

        rt = BotRuntime()
        results = []

        async def _probe():
            async with rt._get_lock():
                async with qm._get_send_semaphore():
                    async with qm._get_interlude_lock():
                        results.append(True)

        asyncio.run(_probe())
        asyncio.run(_probe())
        self.assertEqual(results, [True, True])

    async def test_maybe_send_group_interlude_reuses_chat_settings(self):
        from bot.utils import queue_manager as qm

        owner = UserSettings(fun_breaks=False, fun_interval=6, fun_style="mixed")
        ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        with patch.object(qm, "get_group_settings", new=AsyncMock()) as m_get:
            await qm.maybe_send_group_interlude(
                ctx,
                -100333444,
                "supergroup",
                owner,
                "en",
                chat_settings={"fun_breaks": False, "fun_interval": 6, "fun_style": "mixed"},
            )
            m_get.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
