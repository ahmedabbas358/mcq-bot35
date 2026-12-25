"""
Interactive Question Creation Wizard Service.
Supports both sync in-memory usage (legacy/tests) and async DB-persisted sessions
for serverless Vercel reliability, plus Save-to-Bank-Only or Publish-Now flows.
"""

from dataclasses import dataclass, field
import hashlib
import time
from typing import Any, Dict, List, Optional


@dataclass
class QuestionWizard:
    user_id: int
    chat_id: int
    step: str  # "question", "options", "correct", "explanation", "confirm"
    question: str = ""
    options: List[str] = field(default_factory=list)
    correct_option: int = 0
    explanation: str = ""
    lang: str = "ar"
    category: str = ""
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "user_id": self.user_id,
            "chat_id": self.chat_id,
            "step": self.step,
            "question": self.question,
            "options": self.options,
            "correct_option": self.correct_option,
            "explanation": self.explanation,
            "lang": self.lang,
            "category": self.category,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "QuestionWizard":
        return cls(
            user_id=int(data.get("user_id", 0)),
            chat_id=int(data.get("chat_id", 0)),
            step=str(data.get("step", "question")),
            question=str(data.get("question", "")),
            options=[str(o) for o in (data.get("options") or [])],
            correct_option=int(data.get("correct_option", 0)),
            explanation=str(data.get("explanation", "")),
            lang=str(data.get("lang", "ar")),
            category=str(data.get("category", "")),
            created_at=float(data.get("created_at", time.time())),
        )


_active_wizards: Dict[int, QuestionWizard] = {}


def _wizard_key(user_id: int) -> str:
    return f"wiz:{user_id}"


def start_wizard(user_id: int, chat_id: int, lang: str = "ar") -> QuestionWizard:
    """Initialize a new in-memory wizard session for user."""
    wizard = QuestionWizard(
        user_id=user_id,
        chat_id=chat_id,
        step="question",
        lang=lang,
    )
    _active_wizards[user_id] = wizard
    return wizard


def get_wizard(user_id: int) -> Optional[QuestionWizard]:
    """Retrieve active in-memory wizard if not expired (15-min timeout)."""
    wizard = _active_wizards.get(user_id)
    if wizard and (time.time() - wizard.created_at) < 900:
        return wizard
    if wizard:
        cancel_wizard(user_id)
    return None


def cancel_wizard(user_id: int) -> None:
    """Discard active in-memory wizard."""
    _active_wizards.pop(user_id, None)


async def start_wizard_async(user_id: int, chat_id: int, lang: str = "ar", category: str = "", ttl_seconds: int = 1200) -> QuestionWizard:
    """Initialize and persist a serverless-safe wizard session."""
    wizard = QuestionWizard(
        user_id=user_id,
        chat_id=chat_id,
        step="question",
        lang=lang,
        category=category,
    )
    _active_wizards[user_id] = wizard
    from bot.database import save_session
    await save_session(_wizard_key(user_id), "wizard", user_id, chat_id, wizard.to_dict(), ttl_seconds=ttl_seconds)
    return wizard


async def get_wizard_async(user_id: int) -> Optional[QuestionWizard]:
    """Retrieve active wizard from persistent storage (falling back to in-memory cache)."""
    from bot.database import load_session
    data = await load_session(_wizard_key(user_id))
    if data:
        wizard = QuestionWizard.from_dict(data)
        _active_wizards[user_id] = wizard
        return wizard
    return get_wizard(user_id)


async def save_wizard_async(wizard: QuestionWizard, ttl_seconds: int = 1200) -> None:
    """Persist updated wizard state."""
    _active_wizards[wizard.user_id] = wizard
    from bot.database import save_session
    await save_session(_wizard_key(wizard.user_id), "wizard", wizard.user_id, wizard.chat_id, wizard.to_dict(), ttl_seconds=ttl_seconds)


async def cancel_wizard_async(user_id: int) -> None:
    """Discard active wizard from both memory and persistent storage."""
    _active_wizards.pop(user_id, None)
    from bot.database import delete_session
    await delete_session(_wizard_key(user_id))


async def finish_wizard_and_publish(wizard: QuestionWizard, message, context, *, save_only: bool = False) -> None:
    """Publish the wizard quiz (or save to bank only) and display HTML confirmation card."""
    from bot.core.formatting import esc, safe_reply
    from bot.database import get_user_settings, save_quiz
    from bot.keyboards.inline import build_wizard_completed_keyboard
    from bot.utils.helpers import format_target_label
    from bot.utils.queue_manager import enqueue_quiz_items

    settings = await get_user_settings(wizard.user_id)
    target = settings.default_target if settings and settings.default_target else wizard.chat_id
    quiz_id = hashlib.md5((wizard.question + ":::" + ":::".join(wizard.options)).encode()).hexdigest()

    if save_only:
        await save_quiz(
            quiz_id=quiz_id,
            question=wizard.question,
            options=wizard.options,
            correct_option=wizard.correct_option,
            user_id=wizard.user_id,
            explanation=wizard.explanation,
            category=wizard.category,
        )
    else:
        quizzes = [(wizard.question, wizard.options, wizard.correct_option, wizard.explanation)]
        await enqueue_quiz_items(
            target=target,
            quizzes=quizzes,
            context=context,
            owner_user_id=wizard.user_id,
            lang=wizard.lang,
            source_chat_id=None,
            source_message_id=None,
            delete_source=False,
            category=wizard.category,
        )

    await cancel_wizard_async(wizard.user_id)
    correct_text = wizard.options[wizard.correct_option] if 0 <= wizard.correct_option < len(wizard.options) else ""
    correct_letter = chr(65 + wizard.correct_option)
    expl_part = f"\n💡 <b>الشرح:</b> {esc(wizard.explanation)}" if (wizard.explanation and wizard.lang == "ar") else (
        f"\n💡 <b>Explanation:</b> {esc(wizard.explanation)}" if wizard.explanation else ""
    )
    target_str = format_target_label(target, settings.default_target_title if settings else "", wizard.lang)

    if wizard.lang == "ar":
        heading = "💾 <b>تم حفظ السؤال في بنك الأسئلة بنجاح!</b> ✨" if save_only else "🎉 <b>تم إنشاء ونشر السؤال بنجاح!</b> ✨"
        confirm_text = (
            f"{heading}\n"
            "───────────────────────\n"
            f"📌 <b>السؤال:</b> {esc(wizard.question)}\n"
            f"✅ <b>الإجابة الصحيحة:</b> {correct_letter}) {esc(correct_text)}{expl_part}"
            + ("" if save_only else f"\n🎯 <b>الوجهة:</b> {esc(target_str)}")
        )
    else:
        heading = "💾 <b>Question Saved to Quiz Bank!</b> ✨" if save_only else "🎉 <b>Question Created &amp; Published Successfully!</b> ✨"
        confirm_text = (
            f"{heading}\n"
            "───────────────────────\n"
            f"📌 <b>Question:</b> {esc(wizard.question)}\n"
            f"✅ <b>Correct Answer:</b> {correct_letter}) {esc(correct_text)}{expl_part}"
            + ("" if save_only else f"\n🎯 <b>Target:</b> {esc(target_str)}")
        )

    keyboard = build_wizard_completed_keyboard(wizard.lang)
    await safe_reply(message, confirm_text, reply_markup=keyboard, parse_mode="HTML")
