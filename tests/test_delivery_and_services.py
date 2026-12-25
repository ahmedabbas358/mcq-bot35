"""
Tests for dual-mode delivery (direct serverless vs polling queue), chat_type TTL caching,
persistent async exam & wizard services, AI JSON extraction, and Co_mcq compatibility.
"""

import os
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import Co_mcq
from bot.database import DB, init_db
from bot.services.ai_service import extract_json_object
from bot.services.exam_service import (
    finish_exam_async,
    get_exam_async,
    save_exam_async,
    shuffle_quiz_options,
    start_exam_async,
)
from bot.services.wizard_service import (
    cancel_wizard_async,
    get_wizard_async,
    save_wizard_async,
    start_wizard_async,
)
from bot.utils.queue_manager import (
    clear_chat_type_cache,
    enqueue_quiz_items,
    resolve_target_chat_type,
)


class _FakeBot:
    def __init__(self):
        self.get_chat_calls = 0
        self.sent_polls = []
        self.sent_messages = []

    async def get_chat(self, target):
        self.get_chat_calls += 1
        return SimpleNamespace(id=target, type="private", title="Test User")

    async def send_poll(self, **kwargs):
        self.sent_polls.append(kwargs)
        return SimpleNamespace(chat=SimpleNamespace(id=kwargs["chat_id"], type="private", title="Test User"))

    async def send_message(self, **kwargs):
        self.sent_messages.append(kwargs)
        return SimpleNamespace(message_id=1)


class TestDeliveryAndServices(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        await DB.reset(os.path.join(self._tmpdir.name, "svc.db"))
        await init_db()
        clear_chat_type_cache()

    async def asyncTearDown(self):
        await DB.reset(None)
        self._tmpdir.cleanup()

    async def test_chat_type_ttl_cache(self):
        bot = _FakeBot()
        t1 = await resolve_target_chat_type(bot, 12345)
        t2 = await resolve_target_chat_type(bot, 12345)
        self.assertEqual(t1, "private")
        self.assertEqual(t2, "private")
        self.assertEqual(bot.get_chat_calls, 1)

    async def test_direct_serverless_delivery(self):
        bot = _FakeBot()
        ctx = SimpleNamespace(bot=bot, bot_data={})
        delivered = await enqueue_quiz_items(
            target=555,
            quizzes=[("Capital of France?", ["Berlin", "Paris"], 1, "Paris is capital")],
            context=ctx,
            owner_user_id=555,
            lang="en",
            direct=True,
        )
        self.assertEqual(delivered, 1)
        self.assertEqual(len(bot.sent_polls), 1)
        self.assertEqual(bot.sent_polls[0]["question"], "Capital of France?")

    async def test_persistent_exam_async_lifecycle(self):
        quizzes = [
            {"quiz_id": "a", "question": "Q1?", "options": ["Opt1", "Opt2", "Opt3"], "correct_option": 0, "explanation": "Exp1"},
            {"quiz_id": "b", "question": "Q2?", "options": ["OptX", "OptY"], "correct_option": 1, "explanation": "Exp2"},
        ]
        shuffled = shuffle_quiz_options(quizzes[0], seed="test-seed")
        self.assertEqual(shuffled["options"][shuffled["correct_option"]], "Opt1")

        sess = await start_exam_async(77, 88, quizzes, lang="en", shuffle=False)
        self.assertIsNotNone(sess)
        sess.correct_count = 1
        sess.streak = 1
        sess.best_streak = 1
        sess.answers_history = [True, False]
        sess.wrong_items = [{"question": "Q2?", "correct": "B) OptY", "explanation": "Exp2"}]
        await save_exam_async(sess)

        reloaded = await get_exam_async(77, 88)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.correct_count, 1)

        summary = await finish_exam_async(77, 88)
        self.assertEqual(summary["score"], 50)
        self.assertEqual(len(summary["wrong_items"]), 1)
        self.assertIsNone(await get_exam_async(77, 88))

    async def test_persistent_wizard_async_lifecycle(self):
        wiz = await start_wizard_async(99, 99, lang="ar")
        wiz.question = "سؤال تجريبي؟"
        wiz.step = "options"
        await save_wizard_async(wiz)

        loaded = await get_wizard_async(99)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.question, "سؤال تجريبي؟")

        await cancel_wizard_async(99)
        self.assertIsNone(await get_wizard_async(99))

    def test_extract_json_object_variants(self):
        raw = 'Here is the output:\n```json\n{"quizzes": [{"question": "Hi?"}]}\n```\nEnjoy!'
        parsed = extract_json_object(raw)
        self.assertIn("quizzes", parsed)
        self.assertEqual(len(parsed["quizzes"]), 1)

    def test_co_mcq_backward_compatibility(self):
        self.assertTrue(callable(Co_mcq.build_application))
        self.assertTrue(callable(Co_mcq.parse_mcq))
        self.assertTrue(callable(Co_mcq.enqueue_quiz_items))
        self.assertTrue(callable(Co_mcq.resolve_public_base_url))


if __name__ == "__main__":
    unittest.main()
