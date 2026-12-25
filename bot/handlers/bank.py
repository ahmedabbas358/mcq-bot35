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
from bot.core.middleware import is_admin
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
    admin_flag = is_admin(user_id)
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
            deleted = await delete_quiz(qid, user_id=user_id, is_admin=is_admin(user_id))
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
    if is_admin(user_id):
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
    gcfg = await get_group_settings(chat.id, title=title)
    text = f"<b>{esc(get_text('group_settings_title', lang, title=title))}</b>"
    await safe_reply(msg, text, reply_markup=build_group_settings_keyboard(lang, gcfg), parse_mode="HTML")


async def handle_group_callback(query: Any, chat: Any, user_id: int, lang: str, data: str, context: Any) -> bool:
    """Handle grp:* callbacks for per-group settings."""
    if not chat:
        return False
    if not await _is_group_admin(context.bot, chat.id, user_id):
        with contextlib.suppress(Exception):
            await query.answer(get_text("group_admin_only", lang), show_alert=True)
        return True

    title = resolve_chat_title(chat)
    gcfg = await get_group_settings(chat.id, title=title)
    if data == "grp:toggle_autoparse":
        gcfg = await update_group_settings(chat.id, title=title, auto_parse=not gcfg["auto_parse"])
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
