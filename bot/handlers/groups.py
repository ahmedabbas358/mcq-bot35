"""
Pro-grade Groups & Channels handlers:
- Bot join/promotion/removal lifecycle tracking (my_chat_member)
- Live native Quiz Poll scoring (poll_answer)
- On-demand group quiz drops (/quiz, /drop)
- Group analytics card (/groupstats)
"""

import contextlib
import logging
import time
from typing import Any, Dict, List

try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.constants import ChatType
    from telegram.ext import ContextTypes
except ImportError:
    class _Mock:
        PRIVATE = "private"
        GROUP = "group"
        SUPERGROUP = "supergroup"
        CHANNEL = "channel"
        DEFAULT_TYPE = object

    class InlineKeyboardButton:
        def __init__(self, text, **kwargs):
            self.text = text
            self.__dict__.update(kwargs)

    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

    Update = _Mock
    ChatType = _Mock
    ContextTypes = _Mock

from bot.config import OWNER_USER_IDS
from bot.core.formatting import esc, safe_reply, safe_send_message
from bot.core.middleware import enforce_guards, is_admin_async
from bot.database import (
    fetch_group_poll_leaderboard,
    fetch_random_quizzes,
    get_bot_config,
    get_group_analytics,
    get_group_settings,
    log_audit_event,
    mark_chat_inactive,
    record_poll_answer,
    resolve_user_lang,
    upsert_known_chat,
)
from bot.i18n.texts import get_text
from bot.utils.helpers import resolve_chat_title
from bot.utils.queue_manager import enqueue_quiz_items

logger = logging.getLogger(__name__)


async def _is_chat_admin(bot: Any, chat_id: int, user_id: int) -> bool:
    if await is_admin_async(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return getattr(member, "status", "") in {"administrator", "creator"}
    except Exception:
        return False


def _build_welcome_keyboard(lang: str) -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎯 إسقاط سؤال (/quiz)" if is_ar else "🎯 Drop Quiz (/quiz)", callback_data="grp_act:drop1"),
            InlineKeyboardButton("🏆 المتصدرون" if is_ar else "🏆 Leaderboard", callback_data="cmd:leaderboard"),
        ],
        [
            InlineKeyboardButton("⚙️ إعدادات المجموعة" if is_ar else "⚙️ Group Settings", callback_data="grp:refresh"),
            InlineKeyboardButton("❓ المساعدة" if is_ar else "❓ Help", callback_data="help"),
        ],
    ])


async def handle_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Track when the bot is added, promoted, or removed from a group or channel."""
    cmu = getattr(update, "my_chat_member", None)
    if not cmu:
        return
    chat = getattr(cmu, "chat", None)
    if not chat:
        return

    chat_type = str(getattr(chat, "type", "") or "").lower()
    if chat_type not in {"group", "supergroup", "channel"}:
        return

    old_status = str(getattr(getattr(cmu, "old_chat_member", None), "status", "") or "").lower()
    new_status = str(getattr(getattr(cmu, "new_chat_member", None), "status", "") or "").lower()
    actor = getattr(cmu, "from_user", None)
    actor_id = int(getattr(actor, "id", 0) or 0)
    actor_name = getattr(actor, "full_name", "") or str(actor_id)
    title = resolve_chat_title(chat)
    username = (getattr(chat, "username", "") or "").strip().lstrip("@")

    if new_status in {"left", "kicked"}:
        await mark_chat_inactive(int(chat.id))
        await log_audit_event("INFO", "bot_removed_from_chat", user_id=actor_id, details=f"chat={chat.id} type={chat_type} title={title}")
        return

    if new_status in {"member", "administrator"}:
        await upsert_known_chat(int(chat.id), title=title, chat_type=chat_type, username=username, is_active=True)
        gcfg = await get_group_settings(int(chat.id), title=title, chat_type=chat_type, username=username)
        is_new_join = old_status in {"left", "kicked", "restricted", ""}

        if is_new_join:
            await log_audit_event(
                "INFO",
                "bot_joined_chat",
                user_id=actor_id,
                details=f"chat={chat.id} type={chat_type} status={new_status} title={title}",
            )
            if chat_type in {"group", "supergroup"} and gcfg.get("welcome_enabled", True):
                lang = "ar" if gcfg.get("language") != "en" else "en"
                if lang == "ar":
                    welcome = (
                        f"👋 <b>أهلاً بكم في {esc(title)}!</b>\n"
                        "───────────────────────\n"
                        "أنا <b>MCQ Bot</b> — مساعدكم الذكي لصناعة ونشر الاختبارات التفاعلية:\n"
                        "• أرسل أسئلة منسّقة وسأحولها لاستفتاءات Quiz فوراً.\n"
                        "• استخدم <code>/quiz 5</code> لإسقاط أسئلة عشوائية.\n"
                        "• استخدم <code>/groupsettings</code> لضبط المؤقت والحماية والوضع الصامت.\n"
                        "• استخدم <code>/leaderboard</code> لعرض أبطال المجموعة المباشرين."
                    )
                else:
                    welcome = (
                        f"👋 <b>Welcome to {esc(title)}!</b>\n"
                        "───────────────────────\n"
                        "I'm <b>MCQ Bot</b> — your interactive Quiz & MCQ assistant:\n"
                        "• Send formatted MCQs and I'll convert them into native Quiz polls.\n"
                        "• Use <code>/quiz 5</code> to drop random quizzes.\n"
                        "• Use <code>/groupsettings</code> to configure timer, privacy & auto-delete.\n"
                        "• Use <code>/leaderboard</code> to see live group champions."
                    )
                with contextlib.suppress(Exception):
                    await context.bot.send_message(
                        chat_id=int(chat.id),
                        text=welcome,
                        parse_mode="HTML",
                        reply_markup=_build_welcome_keyboard(lang),
                    )

            notify_flag = (await get_bot_config("notify_owner_new_chat", "true") or "true").strip().lower()
            if notify_flag in {"1", "true", "yes", "on"}:
                type_badge = "📢 قناة" if chat_type == "channel" else "👥 مجموعة"
                uname_line = f"\n🔗 <b>المعرّف:</b> @{esc(username)}" if username else ""
                note = (
                    f"🔔 <b>إضافة البوت إلى {type_badge} جديدة!</b>\n"
                    f"• <b>الاسم:</b> {esc(title)}\n"
                    f"• <b>المعرّف الرقمي:</b> <code>{chat.id}</code>{uname_line}\n"
                    f"• <b>الصلاحية:</b> <code>{esc(new_status)}</code>\n"
                    f"• <b>بواسطة:</b> {esc(actor_name)} (<code>{actor_id}</code>)"
                )
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("⚙️ إدارة هذه المحادثة", callback_data=f"admin:chat:{chat.id}")]
                ])
                for oid in OWNER_USER_IDS:
                    await safe_send_message(context.bot, oid, note, reply_markup=kb)


async def handle_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Record live member scores and streaks from native Telegram Quiz Poll answers."""
    poll_answer = getattr(update, "poll_answer", None)
    if not poll_answer:
        return
    option_ids = getattr(poll_answer, "option_ids", None) or []
    user = getattr(poll_answer, "user", None)
    poll_id = getattr(poll_answer, "poll_id", "")
    if not option_ids or not user or not poll_id:
        return

    user_name = getattr(user, "full_name", "") or getattr(user, "username", "") or f"User_{user.id}"
    with contextlib.suppress(Exception):
        await record_poll_answer(
            poll_id=str(poll_id),
            user_id=int(user.id),
            user_name=str(user_name),
            chosen_option=int(option_ids[0]),
        )


_group_drop_last: Dict[int, float] = {}


def check_group_drop_cooldown(chat_id: int, cooldown_seconds: int) -> tuple[bool, int]:
    """Check and update per-group quiz drop cooldown using monotonic time."""
    if cooldown_seconds <= 0:
        return True, 0
    now = time.monotonic()
    last = _group_drop_last.get(int(chat_id))
    if last is not None:
        elapsed = now - last
        if elapsed < cooldown_seconds:
            remaining = max(1, int(cooldown_seconds - elapsed + 0.999))
            return False, remaining
    _group_drop_last[int(chat_id)] = now
    return True, 0


async def quiz_drop_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Drop random quiz polls on demand into the current chat (/quiz [count] [category])."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat:
        return

    lang = await resolve_user_lang(user.id if user else 0, getattr(user, "language_code", None), "")
    if not await enforce_guards(update, context, lang=lang):
        return

    chat_type = str(getattr(chat, "type", "") or "").lower()
    if chat_type in {"group", "supergroup"}:
        gcfg = await get_group_settings(int(chat.id), title=resolve_chat_title(chat), chat_type=chat_type)
        is_grp_adm = bool(user and await _is_chat_admin(context.bot, int(chat.id), int(user.id)))
        if gcfg.get("admin_only") and user and not is_grp_adm:
            await safe_reply(message, get_text("group_admin_only", lang))
            return
        if not is_grp_adm:
            allowed, wait_s = check_group_drop_cooldown(int(chat.id), int(gcfg.get("quiz_cooldown") or 0))
            if not allowed:
                wait_msg = (
                    f"⏳ يرجى الانتظار <b>{wait_s}ث</b> قبل طلب سؤال جديد في هذه المجموعة."
                    if lang == "ar"
                    else f"⏳ Please wait <b>{wait_s}s</b> before dropping another quiz in this group."
                )
                await safe_reply(message, wait_msg, parse_mode="HTML")
                return

    args: List[str] = list(getattr(context, "args", None) or [])
    default_count = 3 if chat_type in {"group", "supergroup"} else 1
    count = default_count
    category = ""
    if args:
        if args[0].isdigit():
            count = max(1, min(10, int(args[0])))
            category = " ".join(args[1:]).strip()
        else:
            category = " ".join(args).strip()

    quizzes = await fetch_random_quizzes(limit=count, category=category)
    if not quizzes:
        await safe_reply(message, get_text("quiz_drop_empty", lang))
        return

    items = [
        (q["question"], q["options"], q["correct_option"], q.get("explanation", ""))
        for q in quizzes
    ]
    await enqueue_quiz_items(
        target=int(chat.id),
        quizzes=items,
        context=context,
        owner_user_id=int(user.id) if user else 0,
        lang=lang,
        source_chat_id=int(chat.id),
        source_chat_type=chat_type,
        source_message_id=None,
        delete_source=False,
        category=category,
    )


async def group_stats_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display live group analytics and top poll champions (/groupstats)."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat:
        return

    lang = await resolve_user_lang(user.id if user else 0, getattr(user, "language_code", None), "")
    if not await enforce_guards(update, context, lang=lang):
        return

    chat_type = str(getattr(chat, "type", "") or "").lower()
    if chat_type not in {"group", "supergroup", "channel"}:
        await safe_reply(
            message,
            "استخدم هذا الأمر داخل مجموعة أو قناة." if lang == "ar" else "Use this command inside a group or channel.",
        )
        return

    analytics = await get_group_analytics(int(chat.id))
    cfg: Dict[str, Any] = analytics["settings"]
    top = await fetch_group_poll_leaderboard(int(chat.id), limit=5)
    title = resolve_chat_title(chat) or cfg.get("title") or str(chat.id)
    timer_lbl = f"{cfg['poll_timer']}s" if cfg.get("poll_timer") else ("مفتوح" if lang == "ar" else "Unlimited")

    if lang == "ar":
        lines = [
            f"📊 <b>إحصائيات المجموعة/القناة: {esc(title)}</b>",
            "───────────────────────",
            f"📤 إجمالي الأسئلة المنشورة: <b>{analytics['total_sent']}</b>",
            f"🎯 الاستفتاءات المتعقّبة: <b>{analytics['tracked_polls']}</b>",
            f"🗳 إجمالي إجابات الأعضاء: <b>{analytics['total_answers']}</b>",
            f"✅ نسبة الدقة الجماعية: <b>{analytics['accuracy']}%</b>",
            f"👥 عدد المشاركين: <b>{analytics['unique_players']}</b>",
            "───────────────────────",
            f"⚙️ التحليل التلقائي: {'✅' if cfg['auto_parse'] else '❌'} | مسح الأصل: {'✅' if cfg['auto_delete_source'] else '❌'}",
            f"⏱ المؤقت: <b>{timer_lbl}</b> | 🔒 الحماية: {'✅' if cfg['protect_content'] else '❌'} | 🕵️ مجهول: {'✅' if cfg['anonymous_polls'] else '❌'}",
        ]
        if top:
            lines.append("\n🏆 <b>أفضل 5 أبطال في الاستفتاءات:</b>")
            medals = ["🥇", "🥈", "🥉", "🎖", "🎖"]
            for idx, r in enumerate(top):
                streak_str = f" 🔥{r['best_streak']}" if r.get("best_streak", 0) >= 2 else ""
                lines.append(
                    f"{medals[idx]} <b>{esc(r['user_name'])}</b> — {r['correct']}/{r['total']} ({r['accuracy']}%){streak_str}"
                )
    else:
        lines = [
            f"📊 <b>Chat Analytics: {esc(title)}</b>",
            "───────────────────────",
            f"📤 Total Quizzes Sent: <b>{analytics['total_sent']}</b>",
            f"🎯 Tracked Polls: <b>{analytics['tracked_polls']}</b>",
            f"🗳 Member Answers: <b>{analytics['total_answers']}</b>",
            f"✅ Group Accuracy: <b>{analytics['accuracy']}%</b>",
            f"👥 Unique Players: <b>{analytics['unique_players']}</b>",
            "───────────────────────",
            f"⚙️ Auto-Parse: {'✅' if cfg['auto_parse'] else '❌'} | Auto-Delete: {'✅' if cfg['auto_delete_source'] else '❌'}",
            f"⏱ Timer: <b>{timer_lbl}</b> | 🔒 Protect: {'✅' if cfg['protect_content'] else '❌'} | 🕵️ Anon: {'✅' if cfg['anonymous_polls'] else '❌'}",
        ]
        if top:
            lines.append("\n🏆 <b>Top 5 Poll Champions:</b>")
            medals = ["🥇", "🥈", "🥉", "🎖", "🎖"]
            for idx, r in enumerate(top):
                streak_str = f" 🔥{r['best_streak']}" if r.get("best_streak", 0) >= 2 else ""
                lines.append(
                    f"{medals[idx]} <b>{esc(r['user_name'])}</b> — {r['correct']}/{r['total']} ({r['accuracy']}%){streak_str}"
                )

    await safe_reply(message, "\n".join(lines), parse_mode="HTML")


async def group_menu_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display an interactive quick-action Group Hub card (/groupmenu)."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat:
        return

    lang = await resolve_user_lang(user.id if user else 0, getattr(user, "language_code", None), "")
    if not await enforce_guards(update, context, lang=lang):
        return

    chat_type = str(getattr(chat, "type", "") or "").lower()
    if chat_type not in {"group", "supergroup"}:
        await safe_reply(
            message,
            "استخدم <code>/groupmenu</code> داخل مجموعة، أو <code>/start</code> في الخاص."
            if lang == "ar"
            else "Use <code>/groupmenu</code> inside a group, or <code>/start</code> in private chat.",
            parse_mode="HTML",
        )
        return

    title = resolve_chat_title(chat) or str(chat.id)
    gcfg = await get_group_settings(int(chat.id), title=title, chat_type=chat_type)
    timer_lbl = f"{gcfg['poll_timer']}s" if gcfg.get("poll_timer") else ("مفتوح" if lang == "ar" else "Unlimited")
    cd_lbl = f"{gcfg['quiz_cooldown']}s" if gcfg.get("quiz_cooldown") else ("إيقاف" if lang == "ar" else "Off")
    if lang == "ar":
        text = (
            f"🎛 <b>لوحة المجموعة السريعة: {esc(title)}</b>\n"
            "───────────────────────\n"
            f"⏱ المؤقت: <b>{timer_lbl}</b> | 🧊 التهدئة: <b>{cd_lbl}</b>\n"
            f"🔒 الحماية: {'✅' if gcfg.get('protect_content') else '❌'} | 🕵️ مجهول: {'✅' if gcfg.get('anonymous_polls') else '❌'}\n"
            "اختر إجراءً سريعاً من الأزرار أدناه:"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🎯 سؤال (1)", callback_data="grp_act:drop1"),
                InlineKeyboardButton("🚀 5 أسئلة", callback_data="grp_act:drop5"),
            ],
            [
                InlineKeyboardButton("📝 اختبار", callback_data="cmd:exam"),
                InlineKeyboardButton("🏆 المتصدرون", callback_data="cmd:leaderboard"),
            ],
            [
                InlineKeyboardButton("📊 الإحصائيات", callback_data="grp_act:stats"),
                InlineKeyboardButton("⚙️ الإعدادات", callback_data="grp:refresh"),
            ],
        ])
    else:
        text = (
            f"🎛 <b>Group Quick Hub: {esc(title)}</b>\n"
            "───────────────────────\n"
            f"⏱ Timer: <b>{timer_lbl}</b> | 🧊 Cooldown: <b>{cd_lbl}</b>\n"
            f"🔒 Protect: {'✅' if gcfg.get('protect_content') else '❌'} | 🕵️ Anon: {'✅' if gcfg.get('anonymous_polls') else '❌'}\n"
            "Choose a quick action below:"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🎯 Drop (1)", callback_data="grp_act:drop1"),
                InlineKeyboardButton("🚀 Drop (5)", callback_data="grp_act:drop5"),
            ],
            [
                InlineKeyboardButton("📝 Exam", callback_data="cmd:exam"),
                InlineKeyboardButton("🏆 Leaderboard", callback_data="cmd:leaderboard"),
            ],
            [
                InlineKeyboardButton("📊 Stats", callback_data="grp_act:stats"),
                InlineKeyboardButton("⚙️ Settings", callback_data="grp:refresh"),
            ],
        ])
    await safe_reply(message, text, parse_mode="HTML", reply_markup=kb)

