"""
Message handlers for incoming text, group chats, channel posts, native Quiz Polls,
and uploaded files (.txt, .md, .csv, .json, .gift, .docx).
"""

import contextlib
import hashlib
import logging
import re
import time
from typing import Dict, Optional

try:
    from telegram import Message, Poll, Update
    from telegram.constants import ChatType
    from telegram.ext import ContextTypes
except ImportError:
    class _Mock:
        PRIVATE = "private"
        GROUP = "group"
        SUPERGROUP = "supergroup"
        CHANNEL = "channel"
        QUIZ = "quiz"
        DEFAULT_TYPE = object
    Message = _Mock
    Poll = _Mock
    Update = _Mock
    ChatType = _Mock
    ContextTypes = _Mock

from bot.config import GROUP_AUTO_PARSE_MCQS
from bot.core.formatting import esc, safe_reply
from bot.core.middleware import enforce_guards, is_admin_async, throttled_upsert_chat
from bot.database import (
    fetch_random_quizzes,
    get_bot_config,
    get_group_settings,
    get_user_settings,
    load_session,
    resolve_user_lang,
    save_quiz,
)
from bot.handlers.commands import run_ai_flow, send_text_reply
from bot.i18n.texts import get_text
from bot.keyboards.inline import (
    build_wizard_cancel_keyboard,
    build_wizard_choices_keyboard,
)
from bot.parsers.document_parser import (
    parse_uploaded_document,
    read_telegram_file_bytes,
)
from bot.parsers.mcq_parser import looks_like_mcq_batch
from bot.services.wizard_service import (
    QuestionWizard,
    finish_wizard_and_publish,
    get_wizard_async,
    save_wizard_async,
)
from bot.utils.helpers import (
    detect_inline_ai_request,
    extract_message_text,
    infer_lang,
    remove_bot_mentions,
    resolve_chat_title,
    should_delete_source_message,
)
from bot.utils.queue_manager import enqueue_mcq, enqueue_quiz_items

logger = logging.getLogger(__name__)

_throttled_upsert_chat = throttled_upsert_chat


async def _is_group_admin(bot, chat_id: int, user_id: int) -> bool:
    if await is_admin_async(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return getattr(member, "status", "") in {"administrator", "creator"}
    except Exception:
        return False


def message_targets_bot(message: Message, bot_id: int, bot_username: Optional[str]) -> bool:
    """Check if the message explicitly mentions or replies to the bot."""
    if message.reply_to_message and message.reply_to_message.from_user and message.reply_to_message.from_user.id == bot_id:
        return True
    text = extract_message_text(message)
    if bot_username and f"@{bot_username.lower()}" in text.lower():
        return True
    return False


async def handle_wizard_step(
    wizard: QuestionWizard,
    message: Message,
    raw_text: str,
    lang: str,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Handle text input during an active persisted question creation wizard."""
    if wizard.step == "question":
        wizard.question = raw_text.strip()
        wizard.step = "options"
        await save_wizard_async(wizard)
        prompt = (
            "📝 <b>الخيارات المقترحة (الخطوة 2 من 3)</b>\n"
            "───────────────────────\n"
            f"السؤال: <b>{esc(wizard.question)}</b>\n\n"
            "أرسل الآن الخيارات المقترحة (كل خيار في سطر مستقل):\n\n"
            "💡 <i>مثال:</i>\n"
            "الخيار الأول\nالخيار الثاني\nالخيار الثالث\nالخيار الرابع"
            if lang == "ar"
            else
            "📝 <b>Options (Step 2 of 3)</b>\n"
            "───────────────────────\n"
            f"Question: <b>{esc(wizard.question)}</b>\n\n"
            "Send the choices now (one choice per line):\n\n"
            "💡 <i>Example:</i>\n"
            "Option 1\nOption 2\nOption 3\nOption 4"
        )
        await safe_reply(message, prompt, reply_markup=build_wizard_cancel_keyboard(lang), parse_mode="HTML")
        return

    if wizard.step == "options":
        raw_lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        opts = []
        for line in raw_lines:
            cleaned = re.sub(r"^[A-Za-z0-9أ-ي\-\•\*\)\.\s]+[\)\.\:\-]\s*", "", line).strip()
            opts.append(cleaned if cleaned else line)
        if len(opts) < 2:
            warn = (
                "⚠️ يرجى إرسال خيارين على الأقل (كل خيار في سطر مستقل)."
                if lang == "ar"
                else "⚠️ Please provide at least 2 choices (one per line)."
            )
            await safe_reply(message, warn, reply_markup=build_wizard_cancel_keyboard(lang))
            return
        if len(opts) > 10:
            opts = opts[:10]
        wizard.options = opts
        wizard.step = "correct"
        await save_wizard_async(wizard)
        prompt = (
            "🎯 <b>تحديد الإجابة الصحيحة (الخطوة 3 من 3)</b>\n"
            "───────────────────────\n"
            f"السؤال: <b>{esc(wizard.question)}</b>\n\n"
            "اضغط على الخيار الصحيح من الأزرار أدناه:"
            if lang == "ar"
            else
            "🎯 <b>Select Correct Answer (Step 3 of 3)</b>\n"
            "───────────────────────\n"
            f"Question: <b>{esc(wizard.question)}</b>\n\n"
            "Tap the correct choice below:"
        )
        await safe_reply(message, prompt, reply_markup=build_wizard_choices_keyboard(wizard.options, lang), parse_mode="HTML")
        return

    if wizard.step == "explanation":
        wizard.explanation = raw_text.strip()
        await finish_wizard_and_publish(wizard, message, context)
        return


async def handle_admin_media_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Capture private media messages (photo, video, audio, voice) for active Admin Broadcast Composer."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat or chat.type != ChatType.PRIVATE:
        return
    if not await is_admin_async(user.id):
        return
    session = await load_session(f"admin_input:{user.id}")
    if not session:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    from bot.handlers.admin import handle_admin_input_message
    await handle_admin_input_message(update, context, session, lang)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle normal incoming text messages and captions."""
    if update.channel_post:
        return
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat:
        return
    raw_text = extract_message_text(message)
    if not raw_text:
        return

    # Group / Supergroup zero-DB fast-path: skip irrelevant chatter before touching DB/guards
    if chat.type != ChatType.PRIVATE:
        bot_username = context.bot_data.get("bot_username") or getattr(context.bot, "username", None)
        bot_id = context.bot_data.get("bot_id") or getattr(context.bot, "id", None)
        if not bot_username or not bot_id:
            me = await context.bot.get_me()
            bot_username = getattr(me, "username", "") or ""
            bot_id = getattr(me, "id", None)
        if bot_username:
            context.bot_data["bot_username"] = bot_username
        if bot_id:
            context.bot_data["bot_id"] = bot_id

        targeted = message_targets_bot(message, bot_id, bot_username)
        cleaned_text = remove_bot_mentions(raw_text, bot_username) if targeted else raw_text
        group_inline_request = detect_inline_ai_request(cleaned_text)
        is_mcq_candidate = False if (targeted or group_inline_request) else looks_like_mcq_batch(raw_text)
        if not targeted and not group_inline_request and not is_mcq_candidate:
            return

        lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), raw_text) if user else infer_lang(None, raw_text)
        if not await enforce_guards(update, context, lang=lang):
            return

        await _throttled_upsert_chat(chat)
        group_cfg = await get_group_settings(
            chat.id,
            title=resolve_chat_title(chat),
            chat_type=str(getattr(chat, "type", "group")),
            username=(getattr(chat, "username", "") or "").strip().lstrip("@"),
        )
        if not group_cfg.get("enabled", True) and not (user and await is_admin_async(user.id)):
            return
        if group_cfg.get("admin_only") and user and not await _is_group_admin(context.bot, chat.id, user.id):
            return

        del_override = bool(group_cfg.get("auto_delete_source", False))
        if not targeted:
            global_auto_parse = (await get_bot_config("global_group_auto_parse", "true") or "true").strip().lower() in {"1", "true", "yes", "on"}
            auto_parse_enabled = GROUP_AUTO_PARSE_MCQS and global_auto_parse and group_cfg.get("auto_parse", True)
            if auto_parse_enabled and group_inline_request and user:
                await run_ai_flow(
                    message=message,
                    context=context,
                    owner_user_id=user.id,
                    lang=lang,
                    mode=group_inline_request[0],
                    payload=group_inline_request[1],
                    explicit_target=chat.id,
                )
                return
            if auto_parse_enabled and is_mcq_candidate:
                await enqueue_mcq(
                    message,
                    context,
                    explicit_target=chat.id,
                    owner_user_id=user.id if user else 0,
                    is_private=False,
                    notify_fail=True,
                    text_override=raw_text,
                    delete_source_override=del_override,
                )
                return
            return

        if group_inline_request and user:
            await run_ai_flow(
                message=message,
                context=context,
                owner_user_id=user.id,
                lang=lang,
                mode=group_inline_request[0],
                payload=group_inline_request[1],
                explicit_target=chat.id,
            )
            return

        await enqueue_mcq(
            message,
            context,
            explicit_target=chat.id,
            owner_user_id=user.id if user else 0,
            is_private=False,
            notify_fail=True,
            text_override=cleaned_text,
            delete_source_override=del_override,
        )
        return

    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), raw_text) if user else infer_lang(None, raw_text)
    if not await enforce_guards(update, context, lang=lang):
        return

    inline_request = detect_inline_ai_request(raw_text)

    # Private chat flow
    if chat.type == ChatType.PRIVATE:
        if user and await is_admin_async(user.id):
            admin_session = await load_session(f"admin_input:{user.id}")
            if admin_session:
                from bot.handlers.admin import handle_admin_input_message
                await handle_admin_input_message(update, context, admin_session, lang)
                return

        if user:
            wizard = await get_wizard_async(user.id)
            if wizard and wizard.chat_id == chat.id:
                await handle_wizard_step(wizard, message, raw_text, lang, context)
                return

        btn_clean = raw_text.strip()
        if btn_clean in {"🛡 لوحة الأدمن", "🛡 Admin Panel"}:
            from bot.handlers.admin import admin_handler
            await admin_handler(update, context)
            return
        if btn_clean in {"✍️ إنشاء سؤال جديد", "✍️ Create Question"}:
            from bot.handlers.commands import create_handler
            await create_handler(update, context)
            return
        if btn_clean in {"🎯 بدء اختبار تفاعلي", "🎯 Start Exam"}:
            from bot.handlers.commands import exam_handler
            await exam_handler(update, context)
            return
        if btn_clean in {"📚 بنك الأسئلة", "📚 Quiz Bank"}:
            from bot.handlers.bank import bank_handler
            await bank_handler(update, context)
            return
        if btn_clean in {"🎓 بطاقة إنجازاتي", "🎓 My Report Card"}:
            from bot.handlers.commands import mystats_handler
            await mystats_handler(update, context)
            return
        if btn_clean in {"⚙️ الإعدادات", "⚙️ Settings"}:
            from bot.handlers.commands import settings_handler
            await settings_handler(update, context)
            return
        if btn_clean in {"📋 نموذج التنسيق", "📋 Copyable Template"}:
            from bot.handlers.commands import format_handler
            await format_handler(update, context)
            return
        if btn_clean in {"🤖 الذكاء الاصطناعي", "🤖 AI Generator"}:
            from bot.handlers.commands import ai_handler
            await ai_handler(update, context)
            return

        # Arabic command aliases (with or without slash)
        first_token = raw_text.strip().lstrip("/").split()[0].lower() if raw_text.strip() else ""
        if raw_text.strip().startswith("/") or len(raw_text.strip().split()) == 1:
            from bot.handlers.admin import admin_handler
            from bot.handlers.bank import bank_handler, group_settings_handler
            from bot.handlers.commands import (
                ai_handler,
                create_handler,
                difficulty_handler,
                exam_handler,
                examples_handler,
                export_handler,
                format_handler,
                help_handler,
                language_handler,
                leaderboard_handler,
                menu_handler,
                mystats_handler,
                search_handler,
                settings_handler,
                start_handler,
                stats_handler,
                study_handler,
                tools_handler,
            )
            arabic_cmd_map = {
                "ابدأ": start_handler,
                "ابدا": start_handler,
                "مساعدة": help_handler,
                "تعليمات": help_handler,
                "قائمة": menu_handler,
                "اوامر": menu_handler,
                "أوامر": menu_handler,
                "احصائيات": stats_handler,
                "إحصائيات": stats_handler,
                "اعدادات": settings_handler,
                "إعدادات": settings_handler,
                "اختبار": exam_handler,
                "امتحان": exam_handler,
                "المتصدرين": leaderboard_handler,
                "شرف": leaderboard_handler,
                "تصدير": export_handler,
                "نموذج": format_handler,
                "تنسيق": format_handler,
                "إنشاء": create_handler,
                "انشاء": create_handler,
                "بناء": create_handler,
                "صعوبة": difficulty_handler,
                "المستوى": difficulty_handler,
                "مستوى": difficulty_handler,
                "بحث": search_handler,
                "انجازاتي": mystats_handler,
                "إنجازاتي": mystats_handler,
                "تقريري": mystats_handler,
                "مذاكرة": study_handler,
                "دراسة": study_handler,
                "ذكاء": ai_handler,
                "ادوات": tools_handler,
                "أدوات": tools_handler,
                "لغة": language_handler,
                "اللغة": language_handler,
                "امثلة": examples_handler,
                "أمثلة": examples_handler,
                "بنك": bank_handler,
                "اسئلتي": bank_handler,
                "أسئلتي": bank_handler,
                "ادمن": admin_handler,
                "أدمن": admin_handler,
                "إدارة": admin_handler,
                "ادارة": admin_handler,
                "اعدادات_المجموعة": group_settings_handler,
            }
            if first_token in arabic_cmd_map:
                await arabic_cmd_map[first_token](update, context)
                return

        if inline_request and user:
            await run_ai_flow(
                message=message,
                context=context,
                owner_user_id=user.id,
                lang=lang,
                mode=inline_request[0],
                payload=inline_request[1],
            )
            return
        await enqueue_mcq(message, context, owner_user_id=user.id if user else 0, is_private=True, notify_fail=True)
        return


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle uploaded quiz/study files (.txt, .md, .csv, .json, .gift, .docx) in private, groups, and channels."""
    message = update.effective_message or update.channel_post
    user = update.effective_user
    chat = update.effective_chat or (message.chat if message else None)
    if not message or not getattr(message, "document", None) or not chat:
        return

    is_channel = str(getattr(chat, "type", "") or "").lower() == "channel"

    # Admin broadcast wizard captures arbitrary documents cleanly in private chat
    if chat.type == ChatType.PRIVATE and user and await is_admin_async(user.id):
        admin_session = await load_session(f"admin_input:{user.id}")
        if admin_session and admin_session.get("action") == "broadcast_compose":
            lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
            from bot.handlers.admin import handle_admin_input_message
            await handle_admin_input_message(update, context, admin_session, lang)
            return

    doc = message.document
    filename = (doc.file_name or "").lower()
    allowed_exts = (".txt", ".text", ".md", ".csv", ".json", ".gift", ".docx")
    if not filename.endswith(allowed_exts):
        return

    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "") if user else "ar"
    del_source = False
    doc_target = chat.id
    if is_channel:
        await _throttled_upsert_chat(chat)
        global_ch = (await get_bot_config("global_channel_auto_parse", "true") or "true").strip().lower() in {"1", "true", "yes", "on"}
        ch_cfg = await get_group_settings(chat.id, title=resolve_chat_title(chat), chat_type="channel")
        if not global_ch or not ch_cfg.get("enabled", True) or not ch_cfg.get("auto_parse", True):
            return
        del_source = bool(ch_cfg.get("auto_delete_source", True))
    else:
        if not await enforce_guards(update, context, lang=lang):
            return
        if chat.type == ChatType.PRIVATE and user:
            user_cfg = await get_user_settings(user.id)
            doc_target = user_cfg.default_target or chat.id
            del_source = should_delete_source_message(user_cfg.delete_source, chat.type, chat.id)
        elif chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
            await _throttled_upsert_chat(chat)
            gcfg = await get_group_settings(chat.id, title=resolve_chat_title(chat), chat_type=str(chat.type))
            if gcfg.get("admin_only") and user and not await _is_group_admin(context.bot, chat.id, user.id):
                return
            del_source = bool(gcfg.get("auto_delete_source", False))

    status_msg = None
    if not is_channel:
        with contextlib.suppress(Exception):
            status_msg = await message.reply_text(get_text("document_parsing", lang, filename=doc.file_name or "file"))

    raw_bytes = await read_telegram_file_bytes(context.bot, doc.file_id)
    if not raw_bytes:
        if status_msg:
            with contextlib.suppress(Exception):
                await status_msg.edit_text(get_text("document_empty", lang))
        return

    parsed_quizzes, text_content = parse_uploaded_document(raw_bytes, doc.file_name or "")
    caption = (message.caption or "").strip()
    inline_request = detect_inline_ai_request(caption) if caption else None

    if inline_request and text_content:
        if status_msg:
            with contextlib.suppress(Exception):
                await status_msg.delete()
        await run_ai_flow(
            message=message,
            context=context,
            owner_user_id=user.id if user else 0,
            lang=lang,
            mode=inline_request[0],
            payload=text_content,
            explicit_target=chat.id if chat.type != ChatType.PRIVATE else None,
        )
        return

    if parsed_quizzes:
        queued = await enqueue_quiz_items(
            target=doc_target,
            quizzes=parsed_quizzes,
            context=context,
            owner_user_id=user.id if user else 0,
            lang=lang,
            source_chat_id=chat.id,
            source_chat_type=str(chat.type),
            source_message_id=message.message_id,
            delete_source=del_source,
        )
        if status_msg:
            with contextlib.suppress(Exception):
                if queued > 0:
                    await status_msg.edit_text(get_text("document_success", lang, count=queued))
                else:
                    await status_msg.edit_text(get_text("document_empty", lang))
        return

    if status_msg:
        with contextlib.suppress(Exception):
            await status_msg.edit_text(get_text("document_empty", lang))


async def handle_poll_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Capture forwarded/sent native Telegram Quiz Polls in private chat into the user's Quiz Bank."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user or chat.type != ChatType.PRIVATE:
        return
    poll = getattr(message, "poll", None)
    if not poll or getattr(poll, "type", "") != Poll.QUIZ:
        return
    correct_id = getattr(poll, "correct_option_id", None)
    if correct_id is None:
        return
    options = [getattr(o, "text", str(o)) for o in (getattr(poll, "options", None) or [])]
    if len(options) < 2:
        return
    question = getattr(poll, "question", "") or ""
    explanation = getattr(poll, "explanation", "") or ""
    quiz_id = hashlib.md5((question + ":::" + ":::".join(options)).encode()).hexdigest()
    await save_quiz(
        quiz_id=quiz_id,
        question=question,
        options=options,
        correct_option=int(correct_id),
        user_id=user.id,
        explanation=explanation,
    )
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), question)
    await send_text_reply(message, get_text("poll_saved", lang, quiz_id=quiz_id[:8]))


async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle posts in broadcast channels where the bot is administrator."""
    post = update.channel_post or update.edited_channel_post
    if not post:
        return
    text = extract_message_text(post)
    if not text:
        return

    lang = infer_lang(None, text)
    await _throttled_upsert_chat(post.chat)
    ch_cfg = await get_group_settings(
        post.chat.id,
        title=resolve_chat_title(post.chat),
        chat_type="channel",
        username=(getattr(post.chat, "username", "") or "").strip().lstrip("@"),
    )
    if not ch_cfg.get("enabled", True):
        return

    # Support channel trigger command: /quiz [count] [category]
    stripped = text.strip()
    m = re.match(r"^/(?:quiz|drop)(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", stripped, re.I)
    if m:
        rest = (m.group(1) or "").strip()
        parts = rest.split() if rest else []
        count = 1
        category = ""
        if parts:
            if parts[0].isdigit():
                count = max(1, min(10, int(parts[0])))
                category = " ".join(parts[1:]).strip()
            else:
                category = " ".join(parts).strip()
        quizzes = await fetch_random_quizzes(limit=count, category=category)
        if quizzes:
            items = [(q["question"], q["options"], q["correct_option"], q.get("explanation", "")) for q in quizzes]
            await enqueue_quiz_items(
                target=post.chat.id,
                quizzes=items,
                context=context,
                owner_user_id=0,
                lang=ch_cfg.get("language") if ch_cfg.get("language") in {"ar", "en"} else lang,
                source_chat_id=post.chat.id,
                source_chat_type="channel",
                source_message_id=post.message_id,
                delete_source=True,
                category=category,
            )
        return

    global_ch = (await get_bot_config("global_channel_auto_parse", "true") or "true").strip().lower() in {"1", "true", "yes", "on"}
    if not global_ch or not ch_cfg.get("auto_parse", True):
        return

    inline_request = detect_inline_ai_request(text)
    if inline_request:
        await run_ai_flow(
            message=post,
            context=context,
            owner_user_id=0,
            lang=lang,
            mode=inline_request[0],
            payload=inline_request[1],
            explicit_target=post.chat.id,
        )
        return

    await enqueue_mcq(
        post,
        context,
        explicit_target=post.chat.id,
        owner_user_id=0,
        is_private=False,
        notify_fail=False,
        delete_source_override=bool(ch_cfg.get("auto_delete_source", True)),
    )
