"""
Quiz Bank management (/bank, /myquizzes), per-group settings (/groupsettings),
and Telegram Inline Query search handler (@botusername <query>).
"""

import contextlib
import hashlib
import logging
import math
from typing import Any

try:
    from telegram import InlineQueryResultArticle, InputTextMessageContent, Update
    from telegram.constants import ChatType
    from telegram.ext import ContextTypes
except ImportError:
    class _Mock:
        PRIVATE = "private"
        GROUP = "group"
        SUPERGROUP = "supergroup"
        DEFAULT_TYPE = object
    InlineQueryResultArticle = None
    InputTextMessageContent = None
    Update = _Mock
    ChatType = _Mock
    ContextTypes = _Mock

from bot.config import TELEGRAM_BOT_USERNAME, resolve_public_base_url
from bot.core.formatting import esc, safe_edit, safe_reply
from bot.core.middleware import enforce_guards, is_admin_async
from bot.database import (
    delete_quiz,
    fetch_quizzes_paginated,
    get_group_settings,
    list_categories,
    resolve_user_lang,
    search_quizzes,
    update_group_settings,
)
from bot.i18n.texts import get_text
from bot.keyboards.inline import (
    build_bank_keyboard,
    build_group_settings_keyboard,
    build_main_keyboard,
)
from bot.utils.helpers import normalize_fun_style, resolve_chat_title

logger = logging.getLogger(__name__)


async def _render_bank_page(user_id: int, lang: str, page: int = 1, category: str = "") -> tuple[str, Any]:
    per_page = 5
    admin_flag = await is_admin_async(user_id)
    owner_filter = None if admin_flag else user_id
    items, total = await fetch_quizzes_paginated(user_id=owner_filter, category=category, page=page, per_page=per_page)
    if not items and total == 0:
        return get_text("bank_empty", lang), build_main_keyboard(lang)

    total_pages = max(1, math.ceil(total / per_page))
    page = max(1, min(total_pages, page))
    if not items and page > 1:
        items, total = await fetch_quizzes_paginated(user_id=owner_filter, category=category, page=total_pages, per_page=per_page)
        page = total_pages

    categories = await list_categories(user_id=owner_filter, limit=6)
    lines = [f"<b>{esc(get_text('bank_header', lang, page=page, total_pages=total_pages, total=total))}</b>"]
    if category:
        lines.append(f"🏷 <b>{'التصنيف' if lang == 'ar' else 'Category'}:</b> {esc(category)}")
    lines.append("───────────────────────")

    for idx, q in enumerate(items, start=(page - 1) * per_page + 1):
        opts = q.get("options") or []
        ans_idx = int(q.get("correct_option", 0) or 0)
        ans_lbl = chr(65 + ans_idx) if 0 <= ans_idx < len(opts) else "?"
        cat_badge = f" [{esc(q['category'])}]" if q.get("category") else ""
        q_short = q["question"][:90] + ("…" if len(q["question"]) > 90 else "")
        lines.append(f"\n<b>{idx}.</b> {esc(q_short)}{cat_badge}\n   ✅ <code>{ans_lbl}</code> | 🆔 <code>{esc(q['quiz_id'][:8])}</code>")

    kb = build_bank_keyboard(items, page, total_pages, category, categories, lang)
    return "\n".join(lines), kb


async def bank_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display paginated Quiz Bank (/bank [category])."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await enforce_guards(update, context, lang=lang):
        return
    category = " ".join(context.args).strip() if context.args else ""
    text, kb = await _render_bank_page(user.id, lang, page=1, category=category)
    await safe_reply(msg, text, reply_markup=kb, parse_mode="HTML")


async def handle_bank_callback(query: Any, user_id: int, lang: str, data: str) -> bool:
    """Handle bank:* / bank_del:* / bank_cat:* callbacks. Returns True if answered."""
    if data.startswith("bank:"):
        parts = data.split(":", 2)
        page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
        cat = parts[2] if len(parts) > 2 else ""
        text, kb = await _render_bank_page(user_id, lang, page=page, category=cat)
        await safe_edit(query, text, reply_markup=kb, parse_mode="HTML")
        return False

    if data.startswith("bank_cat:"):
        cat = data.split(":", 1)[1]
        if cat == "all":
            cat = ""
        text, kb = await _render_bank_page(user_id, lang, page=1, category=cat)
        await safe_edit(query, text, reply_markup=kb, parse_mode="HTML")
        return False

    if data.startswith("bank_del:"):
        parts = data.split(":", 3)
        if len(parts) >= 2:
            qid = parts[1]
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
            cat = parts[3] if len(parts) > 3 else ""
            deleted = await delete_quiz(qid, user_id=user_id, is_admin=await is_admin_async(user_id))
            with contextlib.suppress(Exception):
                await query.answer(
                    get_text("quiz_deleted", lang) if deleted else get_text("quiz_missing", lang),
                    show_alert=not deleted,
                )
            text, kb = await _render_bank_page(user_id, lang, page=page, category=cat)
            await safe_edit(query, text, reply_markup=kb, parse_mode="HTML")
            return True

    return False


async def _is_group_admin(bot: Any, chat_id: int, user_id: int) -> bool:
    if await is_admin_async(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return getattr(member, "status", "") in {"administrator", "creator"}
    except Exception:
        return False


async def group_settings_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open interactive per-group settings panel (/groupsettings)."""
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message
    if not chat or not user or not msg:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await enforce_guards(update, context, lang=lang):
        return
    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await safe_reply(
            msg,
            "استخدم هذا الأمر داخل مجموعة أو سوبر جروب." if lang == "ar" else "Use this command inside a group or supergroup.",
        )
        return
    if not await _is_group_admin(context.bot, chat.id, user.id):
        await safe_reply(msg, get_text("group_admin_only", lang))
        return
    title = resolve_chat_title(chat)
    gcfg = await get_group_settings(chat.id, title=title, chat_type=str(chat.type or "group"), username=getattr(chat, "username", "") or "")
    text = f"<b>{esc(get_text('group_settings_title', lang, title=title))}</b>"
    await safe_reply(msg, text, reply_markup=build_group_settings_keyboard(lang, gcfg), parse_mode="HTML")


async def handle_group_callback(query: Any, chat: Any, user_id: int, lang: str, data: str, context: Any) -> bool:
    """Handle grp:* and grp_act:* callbacks for per-group settings and quick quiz drops."""
    if not chat:
        return False
    if data in {"grp_act:drop1", "grp_act:drop5"}:
        from bot.database import fetch_random_quizzes
        from bot.handlers.groups import check_group_drop_cooldown
        from bot.utils.queue_manager import enqueue_quiz_items
        gcfg = await get_group_settings(chat.id, title=resolve_chat_title(chat), chat_type=str(getattr(chat, "type", "group")))
        is_grp_adm = await _is_group_admin(context.bot, chat.id, user_id)
        if gcfg.get("admin_only") and not is_grp_adm:
            with contextlib.suppress(Exception):
                await query.answer(get_text("group_admin_only", lang), show_alert=True)
            return True
        if not is_grp_adm:
            allowed, wait_s = check_group_drop_cooldown(int(chat.id), int(gcfg.get("quiz_cooldown") or 0))
            if not allowed:
                with contextlib.suppress(Exception):
                    await query.answer(f"⏳ انتظر {wait_s}ث قبل السؤال التالي" if lang == "ar" else f"⏳ Wait {wait_s}s before dropping again", show_alert=True)
                return True
        limit = 5 if data == "grp_act:drop5" else 1
        qs = await fetch_random_quizzes(limit=limit)
        if not qs:
            with contextlib.suppress(Exception):
                await query.answer(get_text("quiz_drop_empty", lang), show_alert=True)
            return True
        items = [(q["question"], q["options"], q["correct_option"], q.get("explanation", "")) for q in qs]
        await enqueue_quiz_items(
            target=chat.id,
            quizzes=items,
            context=context,
            owner_user_id=user_id,
            lang=lang,
            source_chat_id=chat.id,
            source_chat_type=str(getattr(chat, "type", "group")),
        )
        with contextlib.suppress(Exception):
            await query.answer(f"🎯 تم نشر {len(items)} سؤال!" if lang == "ar" else f"🎯 Dropped {len(items)} quiz(zes)!", show_alert=False)
        return True

    if data == "grp_act:stats":
        from bot.database import get_group_analytics
        an = await get_group_analytics(int(chat.id))
        msg_txt = (
            f"📊 إحصائيات المجموعة: {an['total_sent']} منشور | {an['total_answers']} إجابة ({an['accuracy']}% دقة) | {an['unique_players']} مشارك"
            if lang == "ar"
            else f"📊 Group Stats: {an['total_sent']} sent | {an['total_answers']} answers ({an['accuracy']}%) | {an['unique_players']} players"
        )
        with contextlib.suppress(Exception):
            await query.answer(msg_txt[:190], show_alert=True)
        return True

    if not await _is_group_admin(context.bot, chat.id, user_id):
        with contextlib.suppress(Exception):
            await query.answer(get_text("group_admin_only", lang), show_alert=True)
        return True

    title = resolve_chat_title(chat)
    gcfg = await get_group_settings(chat.id, title=title, chat_type=str(getattr(chat, "type", "group")))
    if data == "grp:toggle_enabled":
        gcfg = await update_group_settings(chat.id, title=title, enabled=not gcfg.get("enabled", True))
    elif data == "grp:toggle_autoparse":
        gcfg = await update_group_settings(chat.id, title=title, auto_parse=not gcfg["auto_parse"])
    elif data == "grp:toggle_delsrc":
        gcfg = await update_group_settings(chat.id, title=title, auto_delete_source=not gcfg.get("auto_delete_source", False))
    elif data == "grp:toggle_buttons":
        gcfg = await update_group_settings(chat.id, title=title, show_buttons=not gcfg.get("show_buttons", True))
    elif data == "grp:toggle_anon":
        gcfg = await update_group_settings(chat.id, title=title, anonymous_polls=not gcfg.get("anonymous_polls", False))
    elif data == "grp:cycle_timer":
        timers = [0, 15, 30, 45, 60, 120]
        cur_t = int(gcfg.get("poll_timer") or 0)
        nxt_t = timers[(timers.index(cur_t) + 1) % len(timers)] if cur_t in timers else 30
        gcfg = await update_group_settings(chat.id, title=title, poll_timer=nxt_t)
    elif data == "grp:cycle_cooldown":
        cds = [0, 30, 60, 300]
        cur_c = int(gcfg.get("quiz_cooldown") or 0)
        nxt_c = cds[(cds.index(cur_c) + 1) % len(cds)] if cur_c in cds else 30
        gcfg = await update_group_settings(chat.id, title=title, quiz_cooldown=nxt_c)
    elif data == "grp:reset_lb":
        from bot.database import reset_group_scores
        removed = await reset_group_scores(int(chat.id))
        with contextlib.suppress(Exception):
            await query.answer(f"🔄 تم تصفير {removed} سجل!" if lang == "ar" else f"🔄 Reset {removed} score(s)!", show_alert=True)
        return True
    elif data == "grp:toggle_protect":
        gcfg = await update_group_settings(chat.id, title=title, protect_content=not gcfg.get("protect_content", False))
    elif data == "grp:toggle_adminonly":
        gcfg = await update_group_settings(chat.id, title=title, admin_only=not gcfg.get("admin_only", False))
    elif data == "grp:toggle_welcome":
        gcfg = await update_group_settings(chat.id, title=title, welcome_enabled=not gcfg.get("welcome_enabled", True))
    elif data == "grp:toggle_fun":
        gcfg = await update_group_settings(chat.id, title=title, fun_breaks=not gcfg["fun_breaks"])
    elif data == "grp:cycle_interval":
        options = [4, 6, 10, 15]
        cur = int(gcfg.get("fun_interval") or 6)
        nxt = options[(options.index(cur) + 1) % len(options)] if cur in options else 6
        gcfg = await update_group_settings(chat.id, title=title, fun_interval=nxt)
    elif data == "grp:cycle_style":
        styles = ["mixed", "trivia", "riddle", "joke", "icebreaker", "study"]
        cur = gcfg.get("fun_style") or "mixed"
        nxt = styles[(styles.index(cur) + 1) % len(styles)] if cur in styles else "mixed"
        gcfg = await update_group_settings(chat.id, title=title, fun_style=normalize_fun_style(nxt))
    elif data == "grp:cycle_lang":
        langs = ["auto", "ar", "en"]
        cur = gcfg.get("language") or "auto"
        nxt = langs[(langs.index(cur) + 1) % len(langs)] if cur in langs else "auto"
        gcfg = await update_group_settings(chat.id, title=title, language=nxt)

    text = f"<b>{esc(get_text('group_settings_title', lang, title=title))}</b>"
    await safe_edit(query, text, reply_markup=build_group_settings_keyboard(lang, gcfg), parse_mode="HTML")
    return False


async def inline_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Allow searching and sharing quiz cards inline via @botusername <query>."""
    inline_query = getattr(update, "inline_query", None)
    if not inline_query or InlineQueryResultArticle is None or InputTextMessageContent is None:
        return

    term = (inline_query.query or "").strip()
    if term:
        items = await search_quizzes(term, limit=15)
    else:
        items, _ = await fetch_quizzes_paginated(page=1, per_page=10)

    base_url = resolve_public_base_url()
    bot_user = context.bot_data.get("bot_username") or TELEGRAM_BOT_USERNAME
    results = []
    for q in items:
        opts = q.get("options") or []
        opts_lines = "\n".join(f"{chr(65 + i)}) {opt}" for i, opt in enumerate(opts))
        msg_text = f"🎯 <b>{esc(q['question'])}</b>\n\n{esc(opts_lines)}"
        if base_url:
            msg_text += f"\n\n🌐 {base_url}/quiz/{q['quiz_id']}"
        elif bot_user:
            msg_text += f"\n\n✈️ https://t.me/{bot_user}?start=quiz_{q['quiz_id']}"

        result_id = hashlib.md5(q["quiz_id"].encode("utf-8")).hexdigest()[:24]
        results.append(
            InlineQueryResultArticle(
                id=result_id,
                title=q["question"][:64],
                description=" | ".join(str(o) for o in opts[:4])[:90],
                input_message_content=InputTextMessageContent(msg_text, parse_mode="HTML"),
            )
        )

    with contextlib.suppress(Exception):
        await inline_query.answer(results, cache_time=30, is_personal=False)
