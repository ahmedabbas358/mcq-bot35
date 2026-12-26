"""
Super-Admin Command Center v4.1 for Telegram Owner (1339627053) and RBAC co-admins:
- Granular per-admin permissions (users, chats, broadcast, bank, system) + role presets
- Notification Studio with 8 built-in + custom templates, CTA buttons, silent/pin/protect flags,
  Preview-to-Self verification before sending, audience targeting (including active24h & single ID),
  and persistent broadcast history
- Deep Analytics & live Custom Texts editor (start banner, maintenance reason, default signature, help footer)
- Remote Group/Channel Controller (+ cooldown, reset leaderboard) & Channel Self-Service for channel admins
- Full non-secret JSON backup (including custom templates)
"""

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import math
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.ext import ContextTypes
except ImportError:
    class _Mock:
        DEFAULT_TYPE = object

    class InlineKeyboardButton:
        def __init__(self, text, **kwargs):
            self.text = text
            self.__dict__.update(kwargs)

    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

    Update = _Mock
    ContextTypes = _Mock

from bot.config import BOT_MODE, BOT_VERSION, IS_VERCEL, OWNER_USER_IDS, resolve_public_base_url
from bot.constants import ADMIN_PERMISSIONS
from bot.core.formatting import esc, safe_edit, safe_reply, safe_send_message
from bot.core.middleware import (
    get_admin_permissions_async,
    has_permission_async,
    invalidate_admin_cache,
    invalidate_forcesub_cache,
    is_admin_async,
    is_owner,
)
from bot.core.runtime import runtime
from bot.database import (
    add_bot_admin,
    count_users,
    delete_notification_template,
    delete_quizzes_by_category,
    delete_session,
    delete_user_quizzes,
    export_full_backup_dict,
    fetch_audit_logs,
    fetch_broadcast_history,
    fetch_group_poll_leaderboard,
    fetch_random_quizzes,
    get_admin_overview,
    get_all_bot_config,
    get_bot_admin_permissions,
    get_bot_config,
    get_detailed_analytics,
    get_group_analytics,
    get_group_settings,
    get_notification_template,
    get_user_detail,
    list_active_users_24h,
    list_bot_admins,
    list_categories,
    list_managed_chats,
    list_users,
    load_session,
    log_audit_event,
    mark_chat_inactive,
    record_broadcast_history,
    remove_bot_admin,
    reset_group_scores,
    resolve_user_lang,
    run_maintenance_cleanup,
    save_notification_template,
    save_session,
    search_users,
    set_bot_admin_permissions,
    set_bot_config,
    set_user_ban,
    set_user_vip,
    update_group_settings,
    upsert_known_chat,
)
from bot.i18n.texts import get_text
from bot.keyboards.inline import (
    build_admin_admins_keyboard,
    build_admin_bank_keyboard,
    build_admin_bcast_audience_keyboard,
    build_admin_bcast_btn_keyboard,
    build_admin_bcast_draft_keyboard,
    build_admin_bcast_hub_keyboard,
    build_admin_cancel_input_keyboard,
    build_admin_chat_detail_keyboard,
    build_admin_chats_keyboard,
    build_admin_health_keyboard,
    build_admin_keyboard,
    build_admin_perm_editor_keyboard,
    build_admin_quota_keyboard,
    build_admin_system_keyboard,
    build_admin_templates_keyboard,
    build_admin_texts_keyboard,
    build_admin_user_detail_keyboard,
    build_admin_users_keyboard,
    build_channel_self_keyboard,
)
from bot.services.notifications import (
    BUILTIN_TEMPLATES,
    build_cta_markup,
    list_all_templates,
    render_template_body,
)
from bot.utils.helpers import parse_target_reference, resolve_chat_title
from bot.utils.queue_manager import enqueue_quiz_items, resolve_target_chat

logger = logging.getLogger(__name__)

_ROLE_PRESETS: Dict[str, List[str]] = {
    "full": list(ADMIN_PERMISSIONS),
    "pub": ["chats", "broadcast", "bank"],
    "mod": ["users", "chats"],
}


def _is_truthy(val: Any) -> bool:
    return str(val or "").strip().lower() in {"1", "true", "yes", "on"}


async def _require_admin(update: Update, lang: str) -> bool:
    user = update.effective_user
    if not user or not await is_admin_async(user.id):
        msg = update.effective_message
        if msg:
            await safe_reply(msg, get_text("admin_only", lang))
        return False
    return True


async def _require_perm(update: Update, lang: str, perm: str) -> bool:
    user = update.effective_user
    if not user or not await has_permission_async(user.id, perm):
        msg = update.effective_message
        if msg:
            deny = (
                f"⛔ ليس لديك صلاحية <code>{esc(perm)}</code> لتنفيذ هذا الإجراء."
                if lang == "ar"
                else f"⛔ Missing required permission: <code>{esc(perm)}</code>."
            )
            await safe_reply(msg, deny)
        return False
    return True


async def _require_owner(update: Update, lang: str) -> bool:
    user = update.effective_user
    if not user or not is_owner(user.id):
        msg = update.effective_message
        if msg:
            await safe_reply(msg, get_text("owner_only", lang))
        return False
    return True


async def _deny_callback(query: Any, lang: str, perm: str = "") -> bool:
    if perm:
        text = (
            f"⛔ ليس لديك صلاحية ({perm})."
            if lang == "ar"
            else f"⛔ Missing permission ({perm})."
        )
    else:
        text = get_text("admin_only", lang)
    with contextlib.suppress(Exception):
        await query.answer(text, show_alert=True)
    return True


async def _is_chat_admin_member(bot: Any, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return getattr(member, "status", "") in {"administrator", "creator"}
    except Exception:
        return False


# ---------------- Panel Renderers ---------------- #

async def _render_admin_overview(lang: str, user_id: int = 0) -> Tuple[str, Any]:
    ov = await get_admin_overview()
    cfg = ov["config"]
    maint = _is_truthy(cfg.get("maintenance_mode", "false"))
    global_ai = _is_truthy(cfg.get("global_ai_enabled", "true"))
    fsub = (cfg.get("force_sub_channel") or "").strip() or ("غير مفعل" if lang == "ar" else "OFF")
    persist = ("دائمة ✅" if ov["db_persistent"] else "مؤقتة ⚠️") if lang == "ar" else ("Yes ✅" if ov["db_persistent"] else "Ephemeral ⚠️")
    perms = await get_admin_permissions_async(user_id)
    role_lbl = (
        ("المالك 👑" if is_owner(user_id) else f"مشرف 🛡 ({len(perms)}/5)")
        if lang == "ar"
        else ("Owner 👑" if is_owner(user_id) else f"Admin 🛡 ({len(perms)}/5)")
    )

    warn_block = ""
    if IS_VERCEL and not ov["db_persistent"]:
        if lang == "ar":
            warn_block = (
                "\n\n⚠️ <b>تحذير عاجل: قاعدة البيانات مؤقتة (/tmp)!</b>\n"
                "الإعدادات والإحصائيات قد تختفي عند إعادة تشغيل الحاوية.\n"
                "الحل (60 ثانية مجاناً):\n"
                "1) Vercel → Storage → Create Database → Neon\n"
                "2) Connect بالمشروع (يُضيف <code>DATABASE_URL</code> تلقائياً)\n"
                "3) Redeploy"
            )
        else:
            warn_block = (
                "\n\n⚠️ <b>URGENT: Ephemeral SQLite (/tmp) on Vercel!</b>\n"
                "User settings &amp; admin stats may vanish on container recycle.\n"
                "Fix (60s free):\n"
                "1) Vercel → Storage → Create Database → Neon\n"
                "2) Connect to this project (auto-adds <code>DATABASE_URL</code>)\n"
                "3) Redeploy"
            )

    if lang == "ar":
        text = (
            f"🛡 <b>مركز القيادة والتحكم الشامل — v{esc(BOT_VERSION)}</b>\n"
            f"👤 صلاحيتك: <b>{role_lbl}</b> | المعرّف: <code>{user_id}</code>\n"
            "───────────────────────\n"
            f"⚙️ <b>الوضع:</b> <code>{esc(BOT_MODE)}</code> | <b>القاعدة:</b> <code>{esc(ov['db_backend'])}</code> ({persist})\n"
            f"👥 <b>المستخدمون:</b> {ov['total_users']} (24س: {ov['active_24h']} | ⭐ {ov['vip_users']} | 🚫 {ov['banned_users']})\n"
            f"🏘 <b>المحادثات:</b> مجموعات {ov['total_groups']} | قنوات {ov['total_channels_only']} | نشط {ov['active_chats']}\n"
            f"📚 <b>بنك الأسئلة:</b> {ov['total_quizzes']} | 🎯 <b>الاختبارات:</b> {ov['total_exams']}\n"
            f"🗳 <b>إجابات الاستفتاءات:</b> {ov['total_poll_answers']} | 📤 <b>المنشور:</b> {ov['total_published']}\n"
            f"🛡 <b>المشرفون الإضافيون:</b> {ov['dynamic_admins']} | 📌 <b>الاشتراك الإجباري:</b> <code>{esc(fsub)}</code>\n"
            "───────────────────────\n"
            f"🚧 الصيانة: {'🔴 مفعل' if maint else '🟢 متوقف'} | 🤖 الذكاء: {'🟢 مفعل' if global_ai else '🔴 معطل'}"
            f"{warn_block}"
        )
    else:
        text = (
            f"🛡 <b>Admin Command Center — v{esc(BOT_VERSION)}</b>\n"
            f"👤 Role: <b>{role_lbl}</b> | ID: <code>{user_id}</code>\n"
            "───────────────────────\n"
            f"⚙️ <b>Mode:</b> <code>{esc(BOT_MODE)}</code> | <b>DB:</b> <code>{esc(ov['db_backend'])}</code> ({persist})\n"
            f"👥 <b>Users:</b> {ov['total_users']} (24h: {ov['active_24h']} | ⭐ {ov['vip_users']} | 🚫 {ov['banned_users']})\n"
            f"🏘 <b>Chats:</b> Groups {ov['total_groups']} | Channels {ov['total_channels_only']} | Active {ov['active_chats']}\n"
            f"📚 <b>Quiz Bank:</b> {ov['total_quizzes']} | 🎯 <b>Exams:</b> {ov['total_exams']}\n"
            f"🗳 <b>Poll Answers:</b> {ov['total_poll_answers']} | 📤 <b>Published:</b> {ov['total_published']}\n"
            f"🛡 <b>Co-Admins:</b> {ov['dynamic_admins']} | 📌 <b>Force-Sub:</b> <code>{esc(fsub)}</code>\n"
            "───────────────────────\n"
            f"🚧 Maint: {'🔴 ON' if maint else '🟢 OFF'} | 🤖 AI: {'🟢 ON' if global_ai else '🔴 OFF'}"
            f"{warn_block}"
        )
    return text, build_admin_keyboard(lang, cfg, is_owner_user=is_owner(user_id))


async def _render_system_panel(lang: str) -> Tuple[str, Any]:
    cfg = await get_all_bot_config()
    fsub = (cfg.get("force_sub_channel") or "").strip() or ("غير مفعل" if lang == "ar" else "Disabled")
    if lang == "ar":
        text = (
            "⚙️ <b>إعدادات النظام والمفاتيح العامة</b>\n"
            "───────────────────────\n"
            f"• 🚧 وضع الصيانة: <b>{'مفعل 🔴' if _is_truthy(cfg.get('maintenance_mode')) else 'متوقف 🟢'}</b>\n"
            f"• 🤖 الذكاء الاصطناعي العام: <b>{'مفعل 🟢' if _is_truthy(cfg.get('global_ai_enabled', 'true')) else 'معطل 🔴'}</b>\n"
            f"• 👥 تحليل المجموعات تلقائياً: <b>{'مفعل 🟢' if _is_truthy(cfg.get('global_group_auto_parse', 'true')) else 'معطل 🔴'}</b>\n"
            f"• 📢 تحليل القنوات تلقائياً: <b>{'مفعل 🟢' if _is_truthy(cfg.get('global_channel_auto_parse', 'true')) else 'معطل 🔴'}</b>\n"
            f"• 🔒 حماية المحتوى للجميع: <b>{'مفعل 🟢' if _is_truthy(cfg.get('global_protect_content')) else 'معطل'}</b>\n"
            f"• 🔔 تنبيه المالك عند إضافة جديدة: <b>{'مفعل 🟢' if _is_truthy(cfg.get('notify_owner_new_chat', 'true')) else 'معطل'}</b>\n"
            f"• 📊 الحصة اليومية للذكاء: <b>{esc(cfg.get('ai_daily_quota', '30'))}</b>\n"
            f"• 📌 قناة الاشتراك الإجباري: <code>{esc(fsub)}</code>"
        )
    else:
        text = (
            "⚙️ <b>System Settings &amp; Global Switches</b>\n"
            "───────────────────────\n"
            f"• 🚧 Maintenance: <b>{'ON 🔴' if _is_truthy(cfg.get('maintenance_mode')) else 'OFF 🟢'}</b>\n"
            f"• 🤖 Global AI: <b>{'ON 🟢' if _is_truthy(cfg.get('global_ai_enabled', 'true')) else 'OFF 🔴'}</b>\n"
            f"• 👥 Group Auto-Parse: <b>{'ON 🟢' if _is_truthy(cfg.get('global_group_auto_parse', 'true')) else 'OFF 🔴'}</b>\n"
            f"• 📢 Channel Auto-Parse: <b>{'ON 🟢' if _is_truthy(cfg.get('global_channel_auto_parse', 'true')) else 'OFF 🔴'}</b>\n"
            f"• 🔒 Protect All Content: <b>{'ON 🟢' if _is_truthy(cfg.get('global_protect_content')) else 'OFF'}</b>\n"
            f"• 🔔 New Chat Owner Alerts: <b>{'ON 🟢' if _is_truthy(cfg.get('notify_owner_new_chat', 'true')) else 'OFF'}</b>\n"
            f"• 📊 Daily AI Quota: <b>{esc(cfg.get('ai_daily_quota', '30'))}</b>\n"
            f"• 📌 Force-Sub Channel: <code>{esc(fsub)}</code>"
        )
    return text, build_admin_system_keyboard(lang, cfg)


async def _render_analytics_panel(lang: str) -> Tuple[str, Any]:
    d = await get_detailed_analytics()
    cats_txt = ", ".join(f"{esc(c)} ({n})" for c, n in d.get("top_categories", [])) or "—"
    top_u_lines = []
    for i, u in enumerate(d.get("top_users", []), start=1):
        nm = esc(u.get("display_name") or u.get("username") or u.get("user_id"))
        top_u_lines.append(f"  {i}. {nm} — <b>{u.get('sent', 0)}</b>")
    top_c_lines = []
    for i, ch in enumerate(d.get("top_chats", []), start=1):
        nm = esc(ch.get("title") or ch.get("chat_id"))
        top_c_lines.append(f"  {i}. {nm} — <b>{ch.get('sent', 0)}</b>")

    if lang == "ar":
        text = (
            "📊 <b>التحليلات المتقدمة للنظام</b>\n"
            "───────────────────────\n"
            f"👥 <b>إجمالي المستخدمين:</b> {d['total_users']} | 24س: <b>{d['active_24h']}</b> | 7 أيام: <b>{d['active_7d']}</b>\n"
            f"🎯 <b>متوسط درجات الاختبارات:</b> <b>{d['avg_exam_score']}%</b> ({d['total_exams']} اختبار)\n"
            f"🗳 <b>إجابات الاستفتاءات الحية:</b> <b>{d['total_poll_answers']}</b>\n"
            f"📢 <b>الإشعارات المرسلة (الحملات):</b> <b>{d['total_broadcasts']}</b>\n"
            f"🏷 <b>أكثر التصنيفات:</b> {cats_txt}\n\n"
            "<b>🏆 أكثر المستخدمين نشراً:</b>\n" + ("\n".join(top_u_lines) or "  —") + "\n\n"
            "<b>🔥 أنشط القنوات والمجموعات:</b>\n" + ("\n".join(top_c_lines) or "  —")
        )
    else:
        text = (
            "📊 <b>Deep System Analytics</b>\n"
            "───────────────────────\n"
            f"👥 <b>Total Users:</b> {d['total_users']} | 24h: <b>{d['active_24h']}</b> | 7d: <b>{d['active_7d']}</b>\n"
            f"🎯 <b>Avg Exam Score:</b> <b>{d['avg_exam_score']}%</b> ({d['total_exams']} exams)\n"
            f"🗳 <b>Live Poll Answers:</b> <b>{d['total_poll_answers']}</b>\n"
            f"📢 <b>Broadcast Campaigns:</b> <b>{d['total_broadcasts']}</b>\n"
            f"🏷 <b>Top Categories:</b> {cats_txt}\n\n"
            "<b>🏆 Top Publishers:</b>\n" + ("\n".join(top_u_lines) or "  —") + "\n\n"
            "<b>🔥 Most Active Chats:</b>\n" + ("\n".join(top_c_lines) or "  —")
        )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔁 تحديث" if lang == "ar" else "🔁 Refresh", callback_data="admin:stats"),
            InlineKeyboardButton("« لوحة الإدارة" if lang == "ar" else "« Admin Hub", callback_data="admin:panel"),
        ]
    ])
    return text, kb


async def _render_texts_panel(lang: str) -> Tuple[str, Any]:
    cfg = await get_all_bot_config()
    def _pv(k: str) -> str:
        v = (cfg.get(k) or "").strip()
        if not v:
            return "—"
        return esc(v[:45] + ("…" if len(v) > 45 else ""))

    if lang == "ar":
        text = (
            "📝 <b>تخصيص النصوص والرسائل العامة</b>\n"
            "───────────────────────\n"
            f"• 🏠 رسالة الترحيب الإضافية: <i>{_pv('custom_start_banner')}</i>\n"
            f"• 🚧 سبب وضع الصيانة: <i>{_pv('maintenance_reason')}</i>\n"
            f"• ✍️ توقيع القنوات الافتراضي: <i>{_pv('default_signature')}</i>\n"
            f"• ❓ تذييل المساعدة: <i>{_pv('custom_help_footer')}</i>\n\n"
            "اختر أي نص لتعديله فوراً (أرسل <code>off</code> لمسحه):"
        )
    else:
        text = (
            "📝 <b>Custom Global Texts</b>\n"
            "───────────────────────\n"
            f"• 🏠 Extra /start Banner: <i>{_pv('custom_start_banner')}</i>\n"
            f"• 🚧 Maintenance Reason: <i>{_pv('maintenance_reason')}</i>\n"
            f"• ✍️ Global Default Signature: <i>{_pv('default_signature')}</i>\n"
            f"• ❓ Help Footer: <i>{_pv('custom_help_footer')}</i>\n\n"
            "Select any item to update (send <code>off</code> to clear):"
        )
    return text, build_admin_texts_keyboard(lang)


async def _render_users_panel(lang: str, page: int = 1) -> Tuple[str, Any]:
    per_page = 8
    total = await count_users()
    total_pages = max(1, math.ceil(total / per_page))
    page = max(1, min(total_pages, page))
    users = await list_users(limit=per_page, offset=(page - 1) * per_page)
    header = (
        f"👥 <b>إدارة المستخدمين — صفحة {page}/{total_pages} (الإجمالي: {total})</b>\n"
        "اضغط على أي مستخدم للتحكم الكامل (حظر / VIP / رسالة / ترقية):"
        if lang == "ar"
        else f"👥 <b>Users Management — Page {page}/{total_pages} (Total: {total})</b>\nTap any user to inspect and manage:"
    )
    return header, build_admin_users_keyboard(users, page, total_pages, lang)


async def _render_user_detail(target_id: int, viewer_id: int, lang: str) -> Tuple[str, Any]:
    u = await get_user_detail(target_id)
    if not u:
        return (
            f"⚠️ المستخدم <code>{target_id}</code> غير مسجل بعد." if lang == "ar" else f"⚠️ User <code>{target_id}</code> not found.",
            build_admin_users_keyboard([], 1, 1, lang),
        )
    target_is_owner = is_owner(target_id)
    target_is_admin = await is_admin_async(target_id)
    name = esc(u.get("display_name") or "-")
    uname = f"@{esc(u['username'])}" if u.get("username") else "-"
    role = "مالك 👑" if target_is_owner else ("مشرف 🛡" if target_is_admin else ("VIP ⭐" if u.get("is_vip") else "عضو"))
    if lang == "en":
        role = "Owner 👑" if target_is_owner else ("Admin 🛡" if target_is_admin else ("VIP ⭐" if u.get("is_vip") else "Member"))
    status = ("محظور 🚫" if u.get("is_banned") else "نشط ✅") if lang == "ar" else ("Banned 🚫" if u.get("is_banned") else "Active ✅")

    if lang == "ar":
        text = (
            f"👤 <b>ملف المستخدم:</b> {name}\n"
            "───────────────────────\n"
            f"• 🆔 المعرّف: <code>{target_id}</code> | اليوزر: {uname}\n"
            f"• 🎭 الرتبة: <b>{role}</b> | الحالة: <b>{status}</b>\n"
            f"• 🌐 اللغة: <code>{esc(u.get('preferred_language') or 'auto')}</code> | الصعوبة: <code>{esc(u.get('difficulty') or 'medium')}</code>\n"
            f"• 📤 الأسئلة المنشورة: <b>{u.get('sent', 0)}</b> | 📚 المنشأة بالبنك: <b>{u.get('quizzes_created', 0)}</b>\n"
            f"• 🎯 الاختبارات: <b>{u.get('exams_taken', 0)}</b> (المتوسط: <b>{u.get('avg_exam_score', 0)}%</b>)\n"
            f"• 🤖 استهلاك الذكاء اليوم: <b>{u.get('ai_used_today', 0)}</b>"
        )
    else:
        text = (
            f"👤 <b>User Profile:</b> {name}\n"
            "───────────────────────\n"
            f"• 🆔 ID: <code>{target_id}</code> | Username: {uname}\n"
            f"• 🎭 Role: <b>{role}</b> | Status: <b>{status}</b>\n"
            f"• 🌐 Lang: <code>{esc(u.get('preferred_language') or 'auto')}</code> | Diff: <code>{esc(u.get('difficulty') or 'medium')}</code>\n"
            f"• 📤 Published: <b>{u.get('sent', 0)}</b> | 📚 Bank Quizzes: <b>{u.get('quizzes_created', 0)}</b>\n"
            f"• 🎯 Exams: <b>{u.get('exams_taken', 0)}</b> (Avg: <b>{u.get('avg_exam_score', 0)}%</b>)\n"
            f"• 🤖 AI Used Today: <b>{u.get('ai_used_today', 0)}</b>"
        )
    kb = build_admin_user_detail_keyboard(
        u,
        lang=lang,
        is_owner_user=is_owner(viewer_id),
        target_is_admin=target_is_admin,
        target_is_owner=target_is_owner,
    )
    return text, kb


async def _render_chats_panel(lang: str, chat_filter: str = "all", page: int = 1) -> Tuple[str, Any]:
    per_page = 8
    flt = "" if chat_filter == "all" else chat_filter
    req_page = max(1, int(page))
    chats, total = await list_managed_chats(chat_type_filter=flt, limit=per_page, offset=(req_page - 1) * per_page)
    total_pages = max(1, math.ceil(total / per_page))
    clamped_page = max(1, min(total_pages, req_page))
    if clamped_page != req_page:
        chats, total = await list_managed_chats(chat_type_filter=flt, limit=per_page, offset=(clamped_page - 1) * per_page)
    page = clamped_page
    if lang == "ar":
        lbl = {"all": "الكل", "group": "المجموعات", "channel": "القنوات"}.get(chat_filter, "الكل")
        text = f"🏘 <b>إدارة {lbl} — صفحة {page}/{total_pages} (الإجمالي: {total})</b>\nاضغط على أي مجموعة أو قناة للتحكم بها عن بُعد:"
    else:
        lbl = {"all": "All Chats", "group": "Groups", "channel": "Channels"}.get(chat_filter, "All Chats")
        text = f"🏘 <b>{lbl} Manager — Page {page}/{total_pages} (Total: {total})</b>\nTap any group/channel to control remotely:"
    return text, build_admin_chats_keyboard(chats, chat_filter, page, total_pages, lang)


async def _render_chat_detail(chat_id: int, lang: str) -> Tuple[str, Any]:
    analytics = await get_group_analytics(chat_id)
    gcfg = analytics["settings"]
    title = esc(gcfg.get("title") or str(chat_id))
    ctype = str(gcfg.get("chat_type") or "group").lower()
    icon = "📢 قناة" if ctype == "channel" else "👥 مجموعة"
    sig = esc(gcfg.get("signature") or ("بدون" if lang == "ar" else "None"))
    timer_lbl = f"{gcfg['poll_timer']}s" if gcfg.get("poll_timer") else ("مفتوح" if lang == "ar" else "Off")
    cd_lbl = f"{gcfg['quiz_cooldown']}s" if gcfg.get("quiz_cooldown") else ("بلا" if lang == "ar" else "Off")
    uname_str = f"@{esc(gcfg['username'])}" if gcfg.get("username") else "-"

    if lang == "ar":
        text = (
            f"{icon} <b>التحكم عن بُعد: {title}</b>\n"
            "───────────────────────\n"
            f"• 🆔 المعرّف: <code>{chat_id}</code> | اليوزر: {uname_str}\n"
            f"• الحالة: <b>{'مفعل 🟢' if gcfg.get('enabled', True) else 'متوقف مؤقتاً ⏸'}</b> | التواجد: {'✅' if gcfg.get('is_active', True) else '❌ غادر'}\n"
            f"• 📤 المنشور: <b>{analytics['total_sent']}</b> | 🗳 إجابات الأعضاء: <b>{analytics['total_answers']}</b> ({analytics['accuracy']}%)\n"
            f"• ⏱ المؤقت: <b>{timer_lbl}</b> | ⏳ التهدئة: <b>{cd_lbl}</b> | ✍️ التوقيع: <code>{sig}</code>"
        )
    else:
        text = (
            f"{icon} <b>Remote Controller: {title}</b>\n"
            "───────────────────────\n"
            f"• 🆔 ID: <code>{chat_id}</code> | Username: {uname_str}\n"
            f"• Bot: <b>{'Active 🟢' if gcfg.get('enabled', True) else 'Paused ⏸'}</b> | Present: {'✅' if gcfg.get('is_active', True) else '❌ Left'}\n"
            f"• 📤 Sent: <b>{analytics['total_sent']}</b> | 🗳 Poll Answers: <b>{analytics['total_answers']}</b> ({analytics['accuracy']}%)\n"
            f"• ⏱ Timer: <b>{timer_lbl}</b> | ⏳ Cooldown: <b>{cd_lbl}</b> | ✍️ Signature: <code>{sig}</code>"
        )
    return text, build_admin_chat_detail_keyboard(chat_id, gcfg, lang)


async def _render_admins_panel(viewer_id: int, lang: str) -> Tuple[str, Any]:
    admins = await list_bot_admins()
    owners_str = ", ".join(f"<code>{oid}</code>" for oid in sorted(OWNER_USER_IDS))
    if lang == "ar":
        lines = [
            "🛡 <b>إدارة المالك والمشرفين والصلاحيات (RBAC)</b>",
            "───────────────────────",
            f"👑 <b>المالك الأساسي (كل الصلاحيات):</b> {owners_str}",
            f"🛡 <b>المشرفون الإضافيون ({len(admins)}):</b>",
        ]
        if admins:
            lines.append("<i>اضغط على أي مشرف لتعديل صلاحياته بدقة:</i>")
        else:
            lines.append("• لا يوجد مشرفون إضافيون بعد.")
    else:
        lines = [
            "🛡 <b>Owner &amp; Co-Admins (RBAC)</b>",
            "───────────────────────",
            f"👑 <b>Primary Owner (Full Access):</b> {owners_str}",
            f"🛡 <b>Dynamic Co-Admins ({len(admins)}):</b>",
        ]
        if admins:
            lines.append("<i>Tap any co-admin to customize their permissions:</i>")
        else:
            lines.append("• No dynamic co-admins added yet.")
    return "\n".join(lines), build_admin_admins_keyboard(admins, OWNER_USER_IDS, lang, is_owner_user=is_owner(viewer_id))


async def _render_perm_editor(target_uid: int, lang: str) -> Tuple[str, Any]:
    perms = await get_bot_admin_permissions(target_uid)
    if perms is None:
        return (
            f"⚠️ المشرف <code>{target_uid}</code> غير موجود." if lang == "ar" else f"⚠️ Co-admin <code>{target_uid}</code> not found.",
            build_admin_admins_keyboard(await list_bot_admins(), OWNER_USER_IDS, lang, is_owner_user=True),
        )
    perms_list = ", ".join(sorted(perms)) if perms else ("لا شيء" if lang == "ar" else "None")
    text = (
        f"🔐 <b>تعديل صلاحيات المشرف:</b> <code>{target_uid}</code>\n"
        "───────────────────────\n"
        f"الصلاحيات النشطة ({len(perms)}/5): <code>{esc(perms_list)}</code>\n\n"
        "اضغط لتبديل أي صلاحية أو اختر دوراً جاهزاً:"
        if lang == "ar"
        else f"🔐 <b>Edit Permissions for:</b> <code>{target_uid}</code>\n"
             "───────────────────────\n"
             f"Active ({len(perms)}/5): <code>{esc(perms_list)}</code>\n\n"
             "Toggle any permission or pick a preset:"
    )
    return text, build_admin_perm_editor_keyboard(target_uid, perms, lang)


async def _render_health_panel(lang: str) -> Tuple[str, Any]:
    st = await runtime.get_webhook_status()
    ov = await get_admin_overview()
    warn_block = ""
    if IS_VERCEL and not ov["db_persistent"]:
        if lang == "ar":
            warn_block = (
                "\n\n⚠️ <b>تحذير: قاعدة البيانات مؤقتة (/tmp)!</b>\n"
                "اربط Neon Postgres من: Vercel → Storage → Create Database → Neon → Connect → Redeploy"
            )
        else:
            warn_block = (
                "\n\n⚠️ <b>Warning: Ephemeral SQLite (/tmp)!</b>\n"
                "Connect Neon Postgres via: Vercel → Storage → Create Database → Neon → Connect → Redeploy"
            )
    if lang == "ar":
        text = (
            "🌐 <b>الصحة والويبهوك</b>\n"
            "───────────────────────\n"
            f"• الإصدار: <code>v{esc(BOT_VERSION)}</code> | الوضع: <code>{esc(BOT_MODE)}</code>\n"
            f"• القاعدة: <code>{esc(ov['db_backend'])}</code> ({'دائمة ✅' if ov['db_persistent'] else 'مؤقتة ⚠️'})\n"
            f"• الويبهوك: <code>{esc(st.get('url') or 'غير مضبوط')}</code>\n"
            f"• المتوقع: <code>{esc(st.get('expected_url') or 'غير مضبوط')}</code>\n"
            f"• المطابقة: {'✅' if st.get('url_matches') else '⚠️'} | المنتظرة: <b>{st.get('pending_update_count', 0)}</b>\n"
            f"• آخر خطأ: <code>{esc(st.get('last_error_message') or 'لا يوجد')}</code>"
            f"{warn_block}"
        )
    else:
        text = (
            "🌐 <b>Health &amp; Webhook Status</b>\n"
            "───────────────────────\n"
            f"• Version: <code>v{esc(BOT_VERSION)}</code> | Mode: <code>{esc(BOT_MODE)}</code>\n"
            f"• DB: <code>{esc(ov['db_backend'])}</code> ({'Persistent ✅' if ov['db_persistent'] else 'Ephemeral ⚠️'})\n"
            f"• URL: <code>{esc(st.get('url') or 'none')}</code>\n"
            f"• Expected: <code>{esc(st.get('expected_url') or 'none')}</code>\n"
            f"• Match: {'✅' if st.get('url_matches') else '⚠️'} | Pending: <b>{st.get('pending_update_count', 0)}</b>\n"
            f"• Last Error: <code>{esc(st.get('last_error_message') or 'none')}</code>"
            f"{warn_block}"
        )
    return text, build_admin_health_keyboard(lang)


async def _render_bank_panel(lang: str) -> Tuple[str, Any]:
    ov = await get_admin_overview()
    cats = await list_categories(user_id=None, limit=8)
    if lang == "ar":
        text = (
            "📚 <b>إدارة بنك الأسئلة والنسخ الاحتياطي</b>\n"
            "───────────────────────\n"
            f"• إجمالي الأسئلة: <b>{ov['total_quizzes']}</b>\n"
            f"• عدد التصنيفات النشطة: <b>{len(cats)}</b>\n\n"
            "اضغط 💾 لتنزيل نسخة احتياطية كاملة بصيغة JSON، أو احذف تصنيفاً كاملاً بزر 🗑:"
        )
    else:
        text = (
            "📚 <b>Quiz Bank &amp; Backup Center</b>\n"
            "───────────────────────\n"
            f"• Total Quizzes: <b>{ov['total_quizzes']}</b>\n"
            f"• Active Categories: <b>{len(cats)}</b>\n\n"
            "Tap 💾 for a full non-secret JSON backup, or delete a category via 🗑:"
        )
    return text, build_admin_bank_keyboard(cats, lang)


# ---------------- Notification Studio & Broadcast Engine ---------------- #

async def _collect_broadcast_targets(audience: str, single_target: Any = None) -> List[int]:
    targets: List[int] = []
    seen: Set[int] = set()
    aud = (audience or "users").lower()

    if aud == "single" and single_target:
        try:
            targets.append(int(single_target))
        except Exception:
            pass
        return targets

    if aud == "active24h":
        rows = await list_active_users_24h(limit=500)
        for u in rows:
            if u.get("is_banned"):
                continue
            uid = int(u["user_id"])
            if uid not in seen:
                seen.add(uid)
                targets.append(uid)
        return targets

    if aud in {"users", "vip", "all"}:
        users = await list_users(limit=500, offset=0)
        for u in users:
            if u.get("is_banned"):
                continue
            if aud == "vip" and not u.get("is_vip"):
                continue
            uid = int(u["user_id"])
            if uid not in seen:
                seen.add(uid)
                targets.append(uid)

    if aud in {"groups", "channels", "all"}:
        flt = "group" if aud == "groups" else ("channel" if aud == "channels" else "")
        chats, _ = await list_managed_chats(chat_type_filter=flt, active_only=True, limit=200, offset=0)
        for ch in chats:
            cid = int(ch["chat_id"])
            if cid not in seen:
                seen.add(cid)
                targets.append(cid)

    return targets


async def _render_bcast_draft_card(draft: Dict[str, Any], lang: str) -> Tuple[str, Any]:
    targets = await _collect_broadcast_targets(str(draft.get("audience") or "users"), draft.get("single_target"))
    kind = "وسائط / رسالة منسوخة" if draft.get("from_chat_id") else "نص / قالب HTML"
    if lang == "en":
        kind = "Copied Media/Message" if draft.get("from_chat_id") else "HTML Text / Template"
    preview_raw = str(draft.get("text") or draft.get("title") or ("(رسالة جاهزة)" if lang == "ar" else "(Ready message)"))
    preview_short = esc(preview_raw[:220] + ("…" if len(preview_raw) > 220 else ""))
    btn_line = (
        f"<code>{esc(draft['button_text'])}</code>"
        if draft.get("button_text") and draft.get("button_url")
        else ("بدون" if lang == "ar" else "None")
    )
    single_note = f" (<code>{esc(draft.get('single_label') or draft.get('single_target'))}</code>)" if draft.get("audience") == "single" and draft.get("single_target") else ""
    if lang == "ar":
        text = (
            "🎛 <b>استوديو تجهيز الإشعار</b>\n"
            "───────────────────────\n"
            f"• النوع: <b>{kind}</b>\n"
            f"• الجمهور: <code>{esc(draft.get('audience') or 'users')}</code>{single_note} — <b>{len(targets)}</b> وجهة\n"
            f"• الزر المرفق: {btn_line}\n"
            f"• صامت: {'✅' if draft.get('silent') else '❌'} | تثبيت: {'✅' if draft.get('pin') else '❌'} | حماية: {'✅' if draft.get('protect') else '❌'}\n"
            "───────────────────────\n"
            f"<b>معاينة سريعة:</b>\n{preview_short}\n\n"
            "💡 <i>اضغط <b>👁 عرض على نفسي للتحقق</b> ليصلك الإشعار فعلياً كما سيصل للجميع قبل الإرسال!</i>"
        )
    else:
        text = (
            "🎛 <b>Notification Draft Studio</b>\n"
            "───────────────────────\n"
            f"• Type: <b>{kind}</b>\n"
            f"• Audience: <code>{esc(draft.get('audience') or 'users')}</code>{single_note} — <b>{len(targets)}</b> target(s)\n"
            f"• CTA Button: {btn_line}\n"
            f"• Silent: {'✅' if draft.get('silent') else '❌'} | Pin: {'✅' if draft.get('pin') else '❌'} | Protect: {'✅' if draft.get('protect') else '❌'}\n"
            "───────────────────────\n"
            f"<b>Snippet:</b>\n{preview_short}\n\n"
            "💡 <i>Tap <b>👁 Preview to Myself</b> to inspect the exact rendered message before sending!</i>"
        )
    return text, build_admin_bcast_draft_keyboard(draft, len(targets), lang)


async def _send_single_draft_to_chat(bot: Any, chat_id: int, draft: Dict[str, Any]) -> Tuple[bool, int]:
    """Deliver a broadcast draft to one chat. Returns (ok, message_id)."""
    markup = build_cta_markup(str(draft.get("button_text") or ""), str(draft.get("button_url") or ""))
    silent = bool(draft.get("silent", False))
    protect = bool(draft.get("protect", False))
    extra: Dict[str, Any] = {}
    if markup is not None:
        extra["reply_markup"] = markup
    if silent:
        extra["disable_notification"] = True
    if protect:
        extra["protect_content"] = True

    if draft.get("from_chat_id") is not None and draft.get("message_id") is not None:
        sent = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=int(draft["from_chat_id"]),
            message_id=int(draft["message_id"]),
            **extra,
        )
        return True, int(getattr(sent, "message_id", 0) or 0)

    body = str(draft.get("text") or "").strip()
    if not body:
        return False, 0
    try:
        sent = await bot.send_message(chat_id=chat_id, text=body, parse_mode="HTML", **extra)
        return True, int(getattr(sent, "message_id", 0) or 0)
    except Exception:
        sent = await bot.send_message(chat_id=chat_id, text=body, **extra)
        return True, int(getattr(sent, "message_id", 0) or 0)


async def _execute_broadcast(
    bot: Any,
    audience: str,
    *,
    text: str = "",
    copy_from_chat_id: Optional[int] = None,
    copy_message_id: Optional[int] = None,
    draft: Optional[Dict[str, Any]] = None,
    sender_id: int = 0,
    lang: str = "ar",
) -> Tuple[int, int, int]:
    """Execute broadcast to selected audience. Returns (sent, failed, pinned)."""
    effective_draft: Dict[str, Any] = dict(draft) if draft else {
        "audience": audience,
        "text": text,
        "from_chat_id": copy_from_chat_id,
        "message_id": copy_message_id,
        "silent": False,
        "pin": False,
        "protect": False,
    }
    targets = await _collect_broadcast_targets(audience, effective_draft.get("single_target"))
    pin_flag = bool(effective_draft.get("pin", False))
    sent = 0
    failed = 0
    pinned = 0

    for tid in targets:
        try:
            ok, mid = await _send_single_draft_to_chat(bot, tid, effective_draft)
            if ok:
                sent += 1
                if pin_flag and mid and tid < 0:
                    with contextlib.suppress(Exception):
                        await bot.pin_chat_message(chat_id=tid, message_id=mid, disable_notification=True)
                        pinned += 1
            else:
                failed += 1
        except Exception as exc:
            wait = getattr(exc, "retry_after", None)
            if wait:
                await asyncio.sleep(min(float(wait) + 0.5, 5.0))
                try:
                    ok, mid = await _send_single_draft_to_chat(bot, tid, effective_draft)
                    if ok:
                        sent += 1
                        continue
                except Exception:
                    pass
            failed += 1
        await asyncio.sleep(0.04)

    preview_txt = str(effective_draft.get("text") or effective_draft.get("title") or "Media Broadcast")[:160]
    with contextlib.suppress(Exception):
        await record_broadcast_history(
            sender_id=sender_id,
            audience=audience,
            preview=preview_txt,
            total_targets=len(targets),
            sent_count=sent,
            failed_count=failed,
            pinned_count=pinned,
        )
    return sent, failed, pinned


async def _send_backup_document(message: Any, lang: str) -> None:
    data = await export_full_backup_dict()
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    bio = io.BytesIO(raw)
    bio.name = f"mcq_bot35_backup_{data['exported_at'][:10]}.json"
    caption = get_text(
        "backup_caption",
        lang,
        quizzes=data["summary"]["total_quizzes"],
        chats=data["summary"]["total_chats"],
        admins=data["summary"]["dynamic_admins"],
    )
    await message.reply_document(document=bio, caption=caption)


async def _open_draft_from_template(tpl_id: str, user_id: int, chat_id: int, lang: str) -> Optional[Dict[str, Any]]:
    ov = await get_admin_overview()
    portal_url = resolve_public_base_url()
    bot_user = await runtime.get_bot_username() or "MCQ_Question_Creator_bot"
    title = ""
    raw_body = ""
    btn_text = ""
    btn_url = ""

    if tpl_id in BUILTIN_TEMPLATES:
        meta = BUILTIN_TEMPLATES[tpl_id]
        is_ar = lang == "ar"
        title = meta["title_ar"] if is_ar else meta["title_en"]
        raw_body = meta["body_ar"] if is_ar else meta["body_en"]
        btn_text = meta["default_btn_ar"] if is_ar else meta["default_btn_en"]
        btn_path = meta.get("default_btn_path", "")
        if btn_path and portal_url:
            btn_url = portal_url.rstrip("/") + btn_path
    else:
        row = await get_notification_template(tpl_id)
        if not row:
            return None
        title = str(row.get("title") or tpl_id)
        raw_body = str(row.get("body") or "")
        btn_text = str(row.get("button_text") or "")
        btn_url = str(row.get("button_url") or "")

    rendered = render_template_body(
        raw_body,
        portal_url=portal_url,
        bot_username=bot_user,
        total_quizzes=ov["total_quizzes"],
        version=BOT_VERSION,
    )
    draft: Dict[str, Any] = {
        "audience": "users",
        "title": title,
        "text": rendered,
        "from_chat_id": None,
        "message_id": None,
        "button_text": btn_text if btn_url else "",
        "button_url": btn_url,
        "silent": False,
        "pin": False,
        "protect": False,
    }
    await save_session(f"admin_bcast_draft:{user_id}", "admin_bcast", user_id, chat_id, draft, ttl_seconds=1800)
    return draft


# ---------------- Admin Input Wizard Handler ---------------- #

async def handle_admin_input_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: Dict[str, Any],
    lang: str,
) -> None:
    """Process next text/media message from an admin inside a DB-persisted admin wizard."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    action = str(session.get("action") or "")
    if not await is_admin_async(user.id):
        await delete_session(f"admin_input:{user.id}")
        await safe_reply(message, get_text("admin_only", lang))
        return

    _action_perms = {
        "broadcast_compose": "broadcast",
        "bcast_single_target": "broadcast",
        "bcast_custom_btn": "broadcast",
        "tpl_save_title": "broadcast",
        "tpl_create_new": "broadcast",
        "set_custom_text": "system",
        "set_forcesub": "system",
        "dm_user": "users",
        "search_user": "users",
        "set_signature": "chats",
    }
    req_perm = _action_perms.get(action)
    if req_perm and not await has_permission_async(user.id, req_perm):
        await delete_session(f"admin_input:{user.id}")
        deny = (
            f"⛔ ليس لديك صلاحية <code>{esc(req_perm)}</code> لتنفيذ هذا الإجراء."
            if lang == "ar"
            else f"⛔ Missing required permission: <code>{esc(req_perm)}</code>."
        )
        await safe_reply(message, deny)
        return

    text = (getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()

    if text.lower() in {"/cancel", "cancel", "إلغاء", "الغاء"}:
        await delete_session(f"admin_input:{user.id}")
        await safe_reply(message, "❌ تم إلغاء العملية." if lang == "ar" else "❌ Operation canceled.")
        return

    if action == "broadcast_compose":
        existing = await load_session(f"admin_bcast_draft:{user.id}") or {}
        audience = str(session.get("audience") or existing.get("audience") or "users")
        await delete_session(f"admin_input:{user.id}")
        has_media = any(getattr(message, attr, None) for attr in ("photo", "video", "document", "audio", "voice"))
        if has_media or not text:
            draft = {
                "audience": audience,
                "single_target": existing.get("single_target"),
                "single_label": existing.get("single_label"),
                "title": text[:40] or "Media Message",
                "text": "",
                "from_chat_id": int(message.chat.id),
                "message_id": int(message.message_id),
                "button_text": existing.get("button_text", ""),
                "button_url": existing.get("button_url", ""),
                "silent": bool(existing.get("silent", False)),
                "pin": bool(existing.get("pin", False)),
                "protect": bool(existing.get("protect", False)),
            }
        else:
            draft = {
                "audience": audience,
                "single_target": existing.get("single_target"),
                "single_label": existing.get("single_label"),
                "title": text[:40],
                "text": text,
                "from_chat_id": None,
                "message_id": None,
                "button_text": existing.get("button_text", ""),
                "button_url": existing.get("button_url", ""),
                "silent": bool(existing.get("silent", False)),
                "pin": bool(existing.get("pin", False)),
                "protect": bool(existing.get("protect", False)),
            }
        await save_session(f"admin_bcast_draft:{user.id}", "admin_bcast", user.id, message.chat.id, draft, ttl_seconds=1800)
        card, kb = await _render_bcast_draft_card(draft, lang)
        await safe_reply(message, card, reply_markup=kb)
        return

    if action == "bcast_single_target":
        await delete_session(f"admin_input:{user.id}")
        draft = await load_session(f"admin_bcast_draft:{user.id}")
        if not draft:
            await safe_reply(message, "انتهت المسودة." if lang == "ar" else "Draft expired.")
            return
        try:
            ref = parse_target_reference(text, message.chat.id)
        except ValueError:
            await safe_reply(message, "⚠️ أرسل معرّف رقمي أو <code>@username</code> صحيح." if lang == "ar" else "⚠️ Send a valid numeric ID or <code>@channel</code>.")
            return
        resolved = await resolve_target_chat(context.bot, ref)
        draft["audience"] = "single"
        draft["single_target"] = int(resolved.id) if resolved else (int(ref) if str(ref).lstrip("-").isdigit() else ref)
        draft["single_label"] = resolve_chat_title(resolved) if resolved else str(ref)
        await save_session(f"admin_bcast_draft:{user.id}", "admin_bcast", user.id, message.chat.id, draft, ttl_seconds=1800)
        card, kb = await _render_bcast_draft_card(draft, lang)
        await safe_reply(message, card, reply_markup=kb)
        return

    if action == "bcast_custom_btn":
        await delete_session(f"admin_input:{user.id}")
        draft = await load_session(f"admin_bcast_draft:{user.id}")
        if not draft:
            await safe_reply(message, "انتهت المسودة." if lang == "ar" else "Draft expired.")
            return
        if "|" not in text:
            await safe_reply(message, "⚠️ الصيغة: <code>نص الزر | https://example.com</code>" if lang == "ar" else "⚠️ Format: <code>Button Label | https://example.com</code>")
            return
        lbl, url = [part.strip() for part in text.split("|", 1)]
        if not (url.startswith("http://") or url.startswith("https://")):
            await safe_reply(message, "⚠️ الرابط يجب أن يبدأ بـ <code>https://</code>." if lang == "ar" else "⚠️ URL must start with <code>https://</code>.")
            return
        draft["button_text"] = lbl[:64]
        draft["button_url"] = url
        await save_session(f"admin_bcast_draft:{user.id}", "admin_bcast", user.id, message.chat.id, draft, ttl_seconds=1800)
        card, kb = await _render_bcast_draft_card(draft, lang)
        await safe_reply(message, card, reply_markup=kb)
        return

    if action == "tpl_save_title":
        await delete_session(f"admin_input:{user.id}")
        draft = await load_session(f"admin_bcast_draft:{user.id}")
        if not draft or not draft.get("text"):
            await safe_reply(message, "⚠️ لا يوجد نص في المسودة لحفظه كقالب." if lang == "ar" else "⚠️ No text body in draft to save.")
            return
        tid = "c_" + hashlib.md5(f"{user.id}:{text}:{draft['text'][:40]}".encode()).hexdigest()[:10]
        await save_notification_template(
            tpl_id=tid,
            title=text[:60] or "Custom Template",
            body=str(draft["text"]),
            button_text=str(draft.get("button_text") or ""),
            button_url=str(draft.get("button_url") or ""),
            created_by=user.id,
        )
        await log_audit_event("INFO", "admin_tpl_save", user_id=user.id, details=f"tpl={tid}")
        card, kb = await _render_bcast_draft_card(draft, lang)
        await safe_reply(message, f"💾 {'تم حفظ القالب بنجاح!' if lang == 'ar' else 'Template saved!'}\n\n{card}", reply_markup=kb)
        return

    if action == "tpl_create_new":
        await delete_session(f"admin_input:{user.id}")
        if "|" in text:
            title, body = [p.strip() for p in text.split("|", 1)]
        else:
            title, body = text[:32], text
        if not body:
            await safe_reply(message, "⚠️ نص القالب فارغ." if lang == "ar" else "⚠️ Template body is empty.")
            return
        tid = "c_" + hashlib.md5(f"{user.id}:{title}:{body[:40]}".encode()).hexdigest()[:10]
        await save_notification_template(tpl_id=tid, title=title[:60], body=body, created_by=user.id)
        await log_audit_event("INFO", "admin_tpl_create", user_id=user.id, details=f"tpl={tid}")
        tpls = await list_all_templates(lang)
        await safe_reply(
            message,
            f"✅ {'تم إنشاء القالب بنجاح!' if lang == 'ar' else 'Template created!'}",
            reply_markup=build_admin_templates_keyboard(tpls[:8], 1, max(1, math.ceil(len(tpls) / 8)), lang),
        )
        return

    if action == "set_custom_text":
        cfg_key = str(session.get("cfg_key") or "")
        await delete_session(f"admin_input:{user.id}")
        if cfg_key in {"custom_start_banner", "maintenance_reason", "default_signature", "custom_help_footer"}:
            val = "" if text.lower() in {"off", "none", "-", "مسح", "حذف"} else text[:600]
            await set_bot_config(cfg_key, val)
            await log_audit_event("INFO", "admin_custom_text", user_id=user.id, details=f"key={cfg_key}")
        body, kb = await _render_texts_panel(lang)
        await safe_reply(message, body, reply_markup=kb)
        return

    if action == "dm_user":
        target_uid = int(session.get("target_user_id") or 0)
        await delete_session(f"admin_input:{user.id}")
        if not target_uid or not text:
            await safe_reply(message, "⚠️ رسالة غير صالحة." if lang == "ar" else "⚠️ Invalid message.")
            return
        header = "✉️ <b>رسالة من إدارة البوت:</b>\n\n" if lang == "ar" else "✉️ <b>Message from Bot Admin:</b>\n\n"
        sent = await safe_send_message(context.bot, target_uid, header + esc(text))
        await log_audit_event("INFO", "admin_dm", user_id=user.id, details=f"to={target_uid} ok={sent is not None}")
        await safe_reply(
            message,
            (f"✅ تم إرسال الرسالة إلى <code>{target_uid}</code>." if sent else f"❌ فشل الإرسال إلى <code>{target_uid}</code>.")
            if lang == "ar"
            else (f"✅ Sent DM to <code>{target_uid}</code>." if sent else f"❌ Failed to send DM to <code>{target_uid}</code>."),
        )
        return

    if action == "set_signature":
        target_cid = int(session.get("target_chat_id") or 0)
        await delete_session(f"admin_input:{user.id}")
        sig_val = "" if text.lower() in {"off", "none", "-", "مسح", "حذف"} else text[:120]
        await update_group_settings(target_cid, signature=sig_val)
        await log_audit_event("INFO", "admin_set_signature", user_id=user.id, details=f"chat={target_cid} sig={sig_val}")
        body, kb = await _render_chat_detail(target_cid, lang)
        await safe_reply(message, body, reply_markup=kb)
        return

    if action == "set_forcesub":
        await delete_session(f"admin_input:{user.id}")
        val = "" if text.lower() in {"off", "none", "-", "ايقاف", "إيقاف", "مسح"} else text.strip()
        if val and not (val.startswith("@") or val.lstrip("-").isdigit()):
            await safe_reply(message, "⚠️ أرسل معرّف القناة مثل <code>@mychannel</code> أو الرقم <code>-100...</code> أو <code>off</code>." if lang == "ar" else "⚠️ Send <code>@channel</code>, numeric ID, or <code>off</code>.")
            return
        await set_bot_config("force_sub_channel", val)
        invalidate_forcesub_cache()
        await log_audit_event("INFO", "admin_forcesub", user_id=user.id, details=f"channel={val}")
        body, kb = await _render_system_panel(lang)
        await safe_reply(message, body, reply_markup=kb)
        return

    if action == "add_admin":
        await delete_session(f"admin_input:{user.id}")
        if not is_owner(user.id):
            await safe_reply(message, get_text("owner_only", lang))
            return
        parts = text.split(maxsplit=1)
        raw_id = parts[0].strip() if parts else ""
        note = parts[1].strip() if len(parts) > 1 else ""
        if not raw_id.lstrip("-").isdigit():
            await safe_reply(message, "⚠️ أرسل المعرّف الرقمي للمشرف (مثال: <code>123456789 أحمد</code>)." if lang == "ar" else "⚠️ Send numeric Telegram user ID (e.g. <code>123456789 John</code>).")
            return
        new_id = int(raw_id)
        await add_bot_admin(new_id, added_by=user.id, note=note, permissions=list(ADMIN_PERMISSIONS))
        invalidate_admin_cache()
        await log_audit_event("INFO", "owner_add_admin", user_id=user.id, details=f"added={new_id} note={note}")
        body, kb = await _render_perm_editor(new_id, lang)
        await safe_reply(message, body, reply_markup=kb)
        return

    if action == "search_user":
        await delete_session(f"admin_input:{user.id}")
        found = await search_users(text, limit=12)
        if not found:
            await safe_reply(message, "🔍 لا يوجد مستخدم مطابق." if lang == "ar" else "🔍 No matching users found.")
            return
        await safe_reply(
            message,
            f"🔍 <b>نتائج البحث ({len(found)}):</b>" if lang == "ar" else f"🔍 <b>Search Results ({len(found)}):</b>",
            reply_markup=build_admin_users_keyboard(found, 1, 1, lang),
        )
        return


# ---------------- Slash Command Handlers ---------------- #

async def admin_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open interactive Super-Admin Command Center (/admin)."""
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_admin(update, lang):
        return
    text, kb = await _render_admin_overview(lang, user_id=user.id)
    await safe_reply(msg, text, reply_markup=kb, parse_mode="HTML")


async def ban_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "users"):
        return
    raw = context.args[0].strip() if context.args else ""
    if not raw.lstrip("-").isdigit():
        await safe_reply(msg, "Usage: <code>/ban &lt;user_id&gt;</code>" if lang == "en" else "الاستخدام: <code>/ban &lt;user_id&gt;</code>")
        return
    target_id = int(raw)
    if await is_admin_async(target_id):
        await safe_reply(msg, "Cannot ban an administrator." if lang == "en" else "لا يمكن حظر مشرف.")
        return
    await set_user_ban(target_id, True)
    await log_audit_event("WARN", "admin_ban", user_id=user.id, details=f"banned={target_id}")
    await safe_reply(msg, f"🚫 User <code>{target_id}</code> banned." if lang == "en" else f"🚫 تم حظر المستخدم <code>{target_id}</code>.")


async def unban_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "users"):
        return
    raw = context.args[0].strip() if context.args else ""
    if not raw.lstrip("-").isdigit():
        await safe_reply(msg, "Usage: <code>/unban &lt;user_id&gt;</code>" if lang == "en" else "الاستخدام: <code>/unban &lt;user_id&gt;</code>")
        return
    target_id = int(raw)
    await set_user_ban(target_id, False)
    await log_audit_event("INFO", "admin_unban", user_id=user.id, details=f"unbanned={target_id}")
    await safe_reply(msg, f"✅ User <code>{target_id}</code> unbanned." if lang == "en" else f"✅ تم رفع الحظر عن <code>{target_id}</code>.")


async def vip_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "users"):
        return
    raw = context.args[0].strip() if context.args else ""
    mode = context.args[1].strip().lower() if len(context.args) > 1 else "on"
    if not raw.lstrip("-").isdigit():
        await safe_reply(msg, "Usage: <code>/vip &lt;user_id&gt; [on|off]</code>" if lang == "en" else "الاستخدام: <code>/vip &lt;user_id&gt; [on|off]</code>")
        return
    target_id = int(raw)
    vip_enabled = mode not in {"off", "0", "false", "no"}
    await set_user_vip(target_id, vip_enabled)
    await log_audit_event("INFO", "admin_vip", user_id=user.id, details=f"target={target_id} vip={vip_enabled}")
    await safe_reply(
        msg,
        f"⭐ VIP for <code>{target_id}</code>: {'ON' if vip_enabled else 'OFF'}"
        if lang == "en"
        else f"⭐ حالة VIP للمستخدم <code>{target_id}</code>: {'مفعل' if vip_enabled else 'معطل'}",
    )


async def maintenance_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "system"):
        return
    state = context.args[0].strip().lower() if context.args else ""
    if state not in {"on", "off"}:
        await safe_reply(msg, "Usage: <code>/maintenance on|off [reason]</code>" if lang == "en" else "الاستخدام: <code>/maintenance on|off [السبب]</code>")
        return
    enabled = state == "on"
    reason = " ".join(context.args[1:]).strip() if len(context.args) > 1 else ""
    await set_bot_config("maintenance_mode", enabled)
    await set_bot_config("maintenance_reason", reason)
    await log_audit_event("INFO", "admin_maintenance", user_id=user.id, details=f"enabled={enabled} reason={reason}")
    await safe_reply(
        msg,
        f"🚧 Maintenance mode: <b>{'ON' if enabled else 'OFF'}</b>" if lang == "en" else f"🚧 وضع الصيانة: <b>{'مفعل' if enabled else 'متوقف'}</b>",
    )


async def setquota_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "system"):
        return
    raw = context.args[0].strip() if context.args else ""
    if not raw.isdigit():
        await safe_reply(msg, "Usage: <code>/setquota &lt;number&gt;</code> (0 = unlimited)")
        return
    quota = max(0, min(10000, int(raw)))
    await set_bot_config("ai_daily_quota", quota)
    await log_audit_event("INFO", "admin_setquota", user_id=user.id, details=f"quota={quota}")
    await safe_reply(msg, f"📊 Daily AI quota updated to <b>{quota}</b>." if lang == "en" else f"📊 تم تحديث الحصة اليومية إلى <b>{quota}</b>.")


async def broadcast_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Broadcast text or reply-to-message to users, vip, active24h, groups, channels, or all."""
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "broadcast"):
        return

    args = list(context.args or [])
    valid_auds = {"all", "users", "vip", "active24h", "groups", "channels"}
    audience = "users"
    if args and args[0].lower() in valid_auds:
        audience = args.pop(0).lower()

    reply_msg = getattr(msg, "reply_to_message", None)
    if reply_msg is not None:
        sent, failed, pinned = await _execute_broadcast(
            context.bot,
            audience,
            copy_from_chat_id=int(reply_msg.chat.id),
            copy_message_id=int(reply_msg.message_id),
            sender_id=user.id,
            lang=lang,
        )
    else:
        text = " ".join(args).strip()
        if not text:
            await safe_reply(
                msg,
                "🎛 افتح استوديو الإشعارات والقوالب الجاهزة مع ميزة المعاينة على نفسك:"
                if lang == "ar"
                else "🎛 Open the Notification Studio for ready templates & self-preview:",
                reply_markup=build_admin_bcast_hub_keyboard(lang),
            )
            return
        notice_hdr = "إشعار الإدارة" if lang == "ar" else "Admin Notice"
        sent, failed, pinned = await _execute_broadcast(
            context.bot,
            audience,
            text=f"📢 <b>{notice_hdr}:</b>\n\n{esc(text)}",
            sender_id=user.id,
            lang=lang,
        )

    await log_audit_event("INFO", "admin_broadcast", user_id=user.id, details=f"aud={audience} sent={sent} failed={failed} pinned={pinned}")
    await safe_reply(
        msg,
        f"📢 Broadcast ({esc(audience)}): <b>{sent}</b> sent, <b>{failed}</b> failed, <b>{pinned}</b> pinned."
        if lang == "en"
        else f"📢 تم البث (<code>{esc(audience)}</code>): <b>{sent}</b> ناجح، <b>{failed}</b> فشل، <b>{pinned}</b> مثبت.",
    )


async def webhookinfo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "system"):
        return
    text, kb = await _render_health_panel(lang)
    await safe_reply(msg, text, reply_markup=kb)


async def addadmin_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only: add a dynamic co-admin (/addadmin <user_id> [note])."""
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_owner(update, lang):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await safe_reply(msg, "الاستخدام: <code>/addadmin &lt;user_id&gt; [ملاحظة]</code>" if lang == "ar" else "Usage: <code>/addadmin &lt;user_id&gt; [note]</code>")
        return
    target_id = int(context.args[0])
    note = " ".join(context.args[1:]).strip()
    await add_bot_admin(target_id, added_by=user.id, note=note, permissions=list(ADMIN_PERMISSIONS))
    invalidate_admin_cache()
    await log_audit_event("INFO", "owner_add_admin", user_id=user.id, details=f"added={target_id} note={note}")
    text, kb = await _render_perm_editor(target_id, lang)
    await safe_reply(msg, text, reply_markup=kb)


async def deladmin_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_owner(update, lang):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await safe_reply(msg, "الاستخدام: <code>/deladmin &lt;user_id&gt;</code>" if lang == "ar" else "Usage: <code>/deladmin &lt;user_id&gt;</code>")
        return
    target_id = int(context.args[0])
    if is_owner(target_id):
        await safe_reply(msg, "لا يمكن إزالة المالك الأساسي." if lang == "ar" else "Cannot remove primary owner.")
        return
    removed = await remove_bot_admin(target_id)
    invalidate_admin_cache()
    await log_audit_event("WARN", "owner_del_admin", user_id=user.id, details=f"removed={target_id} ok={removed}")
    await safe_reply(
        msg,
        (f"🔻 تم إزالة المشرف <code>{target_id}</code>." if removed else f"⚠️ لم يتم العثور على <code>{target_id}</code>.")
        if lang == "ar"
        else (f"🔻 Removed co-admin <code>{target_id}</code>." if removed else f"⚠️ Co-admin <code>{target_id}</code> not found."),
    )


async def admins_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_admin(update, lang):
        return
    text, kb = await _render_admins_panel(user.id, lang)
    await safe_reply(msg, text, reply_markup=kb)


async def userinfo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "users"):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await safe_reply(msg, "الاستخدام: <code>/userinfo &lt;user_id&gt;</code>" if lang == "ar" else "Usage: <code>/userinfo &lt;user_id&gt;</code>")
        return
    text, kb = await _render_user_detail(int(context.args[0]), user.id, lang)
    await safe_reply(msg, text, reply_markup=kb)


async def forcesub_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "system"):
        return
    raw = " ".join(context.args).strip() if context.args else ""
    if not raw:
        cur = await get_bot_config("force_sub_channel", "") or ("غير مفعل" if lang == "ar" else "OFF")
        await safe_reply(
            msg,
            f"📌 <b>الاشتراك الإجباري الحالي:</b> <code>{esc(cur)}</code>\nالاستخدام: <code>/forcesub @channel</code> أو <code>/forcesub off</code>"
            if lang == "ar"
            else f"📌 <b>Current Force-Sub:</b> <code>{esc(cur)}</code>\nUsage: <code>/forcesub @channel</code> or <code>/forcesub off</code>",
        )
        return
    val = "" if raw.lower() in {"off", "none", "disable", "ايقاف", "إيقاف"} else raw
    await set_bot_config("force_sub_channel", val)
    invalidate_forcesub_cache()
    await log_audit_event("INFO", "admin_forcesub", user_id=user.id, details=f"channel={val}")
    await safe_reply(
        msg,
        (f"📌 تم ضبط الاشتراك الإجباري: <code>{esc(val)}</code>" if val else "📌 تم تعطيل الاشتراك الإجباري.")
        if lang == "ar"
        else (f"📌 Force-Sub set to: <code>{esc(val)}</code>" if val else "📌 Force-Sub disabled."),
    )


async def publish_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Publish random quizzes straight to any channel or group (/publish <@ch|id> [count] [category])."""
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "chats"):
        return
    args = list(context.args or [])
    if not args:
        await safe_reply(
            msg,
            "الاستخدام: <code>/publish &lt;@channel|-100...&gt; [العدد] [التصنيف]</code>"
            if lang == "ar"
            else "Usage: <code>/publish &lt;@channel|-100...&gt; [count] [category]</code>",
        )
        return
    try:
        target = parse_target_reference(args[0], msg.chat.id)
    except ValueError:
        await safe_reply(msg, get_text("channel_not_found", lang))
        return
    resolved = await resolve_target_chat(context.bot, target)
    if not resolved:
        await safe_reply(msg, get_text("channel_not_found", lang))
        return
    cid = int(resolved.id)
    ctype = str(getattr(resolved, "type", "channel") or "channel")
    await upsert_known_chat(cid, resolve_chat_title(resolved), ctype, getattr(resolved, "username", "") or "", is_active=True)

    count = 3
    category = ""
    if len(args) > 1:
        if args[1].isdigit():
            count = max(1, min(10, int(args[1])))
            category = " ".join(args[2:]).strip()
        else:
            category = " ".join(args[1:]).strip()

    quizzes = await fetch_random_quizzes(limit=count, category=category)
    if not quizzes:
        await safe_reply(msg, get_text("quiz_drop_empty", lang))
        return
    items = [(q["question"], q["options"], q["correct_option"], q.get("explanation", "")) for q in quizzes]
    delivered = await enqueue_quiz_items(
        target=cid,
        quizzes=items,
        context=context,
        owner_user_id=user.id,
        lang=lang,
        source_chat_id=msg.chat.id,
        source_chat_type=ctype,
        category=category,
    )
    await log_audit_event("INFO", "admin_publish", user_id=user.id, details=f"chat={cid} delivered={delivered}")
    await safe_reply(
        msg,
        f"🚀 تم نشر <b>{delivered}</b> سؤال بنجاح إلى <b>{esc(resolve_chat_title(resolved))}</b>."
        if lang == "ar"
        else f"🚀 Published <b>{delivered}</b> quiz(zes) to <b>{esc(resolve_chat_title(resolved))}</b>.",
    )


async def channelsetup_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open controller for any channel/group (full for bot admins; self-service for channel admins)."""
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not context.args:
        await safe_reply(msg, "الاستخدام: <code>/channelsetup &lt;@channel|-100...&gt;</code>" if lang == "ar" else "Usage: <code>/channelsetup &lt;@channel|-100...&gt;</code>")
        return
    try:
        target = parse_target_reference(context.args[0], msg.chat.id)
    except ValueError:
        await safe_reply(msg, get_text("channel_not_found", lang))
        return
    resolved = await resolve_target_chat(context.bot, target)
    if not resolved:
        await safe_reply(msg, get_text("channel_not_found", lang))
        return
    cid = int(resolved.id)
    ctype = str(getattr(resolved, "type", "channel") or "channel")
    is_bot_chat_admin = await has_permission_async(user.id, "chats")
    if not is_bot_chat_admin and not await _is_chat_admin_member(context.bot, cid, user.id):
        await safe_reply(msg, get_text("group_admin_only", lang))
        return

    title = resolve_chat_title(resolved)
    await upsert_known_chat(cid, title, ctype, getattr(resolved, "username", "") or "", is_active=True)
    gcfg = await get_group_settings(cid, title=title, chat_type=ctype, username=getattr(resolved, "username", "") or "")
    if is_bot_chat_admin:
        text, kb = await _render_chat_detail(cid, lang)
    else:
        text = (
            f"📢 <b>إعدادات قناتك: {esc(title)}</b>\nتحكم في التحليل التلقائي، المسح، الأزرار، المؤقت، والحماية:"
            if lang == "ar"
            else f"📢 <b>Channel Settings: {esc(title)}</b>\nConfigure auto-parse, auto-delete, buttons, timer, and protection:"
        )
        kb = build_channel_self_keyboard(cid, gcfg, lang)
    await safe_reply(msg, text, reply_markup=kb)


async def backup_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_perm(update, lang, "bank"):
        return
    await _send_backup_document(msg, lang)
    await log_audit_event("INFO", "admin_backup", user_id=user.id, details="exported full JSON backup")


# ---------------- Channel Admin Self-Service Callback ---------------- #

async def handle_channel_self_callback(query: Any, user_id: int, lang: str, data: str, context: Any) -> bool:
    """Handle ch:<cid>:<act> callbacks for regular channel administrators."""
    parts = data.split(":", 2)
    if len(parts) != 3 or not parts[1].lstrip("-").isdigit():
        return False
    cid = int(parts[1])
    act = parts[2]
    if not await has_permission_async(user_id, "chats") and not await _is_chat_admin_member(context.bot, cid, user_id):
        with contextlib.suppress(Exception):
            await query.answer(get_text("group_admin_only", lang), show_alert=True)
        return True

    gcfg = await get_group_settings(cid, chat_type="channel")
    if act in {"d1", "d3"}:
        cnt = 1 if act == "d1" else 3
        qs = await fetch_random_quizzes(limit=cnt)
        if not qs:
            with contextlib.suppress(Exception):
                await query.answer(get_text("quiz_drop_empty", lang), show_alert=True)
            return True
        items = [(q["question"], q["options"], q["correct_option"], q.get("explanation", "")) for q in qs]
        delivered = await enqueue_quiz_items(target=cid, quizzes=items, context=context, owner_user_id=user_id, lang=lang, source_chat_type="channel")
        with contextlib.suppress(Exception):
            await query.answer(f"🚀 تم نشر {delivered} سؤال!" if lang == "ar" else f"🚀 Dropped {delivered} quiz(zes)!", show_alert=True)
        return True

    if act == "en":
        gcfg = await update_group_settings(cid, enabled=not gcfg.get("enabled", True))
    elif act == "ap":
        gcfg = await update_group_settings(cid, auto_parse=not gcfg.get("auto_parse", True))
    elif act == "ds":
        gcfg = await update_group_settings(cid, auto_delete_source=not gcfg.get("auto_delete_source", True))
    elif act == "sb":
        gcfg = await update_group_settings(cid, show_buttons=not gcfg.get("show_buttons", False))
    elif act == "pc":
        gcfg = await update_group_settings(cid, protect_content=not gcfg.get("protect_content", False))
    elif act == "tm":
        timers = [0, 15, 30, 45, 60, 120]
        cur_t = int(gcfg.get("poll_timer") or 0)
        nxt_t = timers[(timers.index(cur_t) + 1) % len(timers)] if cur_t in timers else 30
        gcfg = await update_group_settings(cid, poll_timer=nxt_t)

    title = esc(gcfg.get("title") or str(cid))
    await safe_edit(
        query,
        f"📢 <b>إعدادات قناتك: {title}</b>" if lang == "ar" else f"📢 <b>Channel Settings: {title}</b>",
        reply_markup=build_channel_self_keyboard(cid, gcfg, lang),
    )
    return False


# ---------------- Admin Hub Callback Router ---------------- #

async def handle_admin_callback(query: Any, user_id: int, lang: str, data: str, context: Any) -> bool:
    """Handle all admin:* callbacks with strict RBAC permission enforcement."""
    if not await is_admin_async(user_id):
        return await _deny_callback(query, lang)

    if data == "admin:cancel_input":
        await delete_session(f"admin_input:{user_id}")
        await delete_session(f"admin_bcast_draft:{user_id}")
        text, kb = await _render_admin_overview(lang, user_id=user_id)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:panel":
        text, kb = await _render_admin_overview(lang, user_id=user_id)
        await safe_edit(query, text, reply_markup=kb)
        return False

    # ---- Analytics ---- #
    if data == "admin:stats":
        text, kb = await _render_analytics_panel(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    # ---- System, Global Switches & Custom Texts ---- #
    if data in {"admin:sys", "admin:texts", "admin:quota", "admin:fsub_ask", "admin:health", "admin:webhook", "admin:webhook_sync", "admin:sync_cmds", "admin:cleanup", "admin:logs"} or data.startswith("admin:toggle_") or data.startswith("admin:setquota:") or data.startswith("admin:txt:"):
        if not await has_permission_async(user_id, "system"):
            return await _deny_callback(query, lang, "system")

    if data == "admin:sys":
        text, kb = await _render_system_panel(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:texts":
        text, kb = await _render_texts_panel(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:txt:"):
        short_k = data.split(":", 2)[2]
        key_map = {
            "start": "custom_start_banner",
            "maint": "maintenance_reason",
            "sig": "default_signature",
            "help": "custom_help_footer",
        }
        cfg_key = key_map.get(short_k)
        if cfg_key:
            await save_session(
                f"admin_input:{user_id}",
                "admin_input",
                user_id,
                query.message.chat.id,
                {"action": "set_custom_text", "cfg_key": cfg_key},
                ttl_seconds=300,
            )
            await safe_edit(
                query,
                f"📝 أرسل النص الجديد لـ <code>{cfg_key}</code> (أو أرسل <code>off</code> لمسحه):"
                if lang == "ar"
                else f"📝 Send new text for <code>{cfg_key}</code> (or <code>off</code> to clear):",
                reply_markup=build_admin_cancel_input_keyboard(lang),
            )
        return False

    toggle_map = {
        "admin:toggle_maint": ("maintenance_mode", "false"),
        "admin:toggle_ai": ("global_ai_enabled", "true"),
        "admin:toggle_autoparse": ("global_group_auto_parse", "true"),
        "admin:toggle_ch_parse": ("global_channel_auto_parse", "true"),
        "admin:toggle_protect": ("global_protect_content", "false"),
        "admin:toggle_notify": ("notify_owner_new_chat", "true"),
    }
    if data in toggle_map:
        cfg_key, default_val = toggle_map[data]
        cfg = await get_all_bot_config()
        new_val = not _is_truthy(cfg.get(cfg_key, default_val))
        await set_bot_config(cfg_key, new_val)
        await log_audit_event("INFO", "admin_toggle", user_id=user_id, details=f"{cfg_key}={new_val}")
        text, kb = await _render_system_panel(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:quota":
        cfg = await get_all_bot_config()
        cur_quota = int(cfg.get("ai_daily_quota", "30") or 30)
        prompt = (
            f"📊 <b>اختر الحصة اليومية للذكاء الاصطناعي (الحالية: {cur_quota}):</b>\n<i>0 = غير محدود</i>"
            if lang == "ar"
            else f"📊 <b>Select Daily AI Quota (Current: {cur_quota}):</b>\n<i>0 = Unlimited</i>"
        )
        await safe_edit(query, prompt, reply_markup=build_admin_quota_keyboard(lang, cur_quota))
        return False

    if data.startswith("admin:setquota:"):
        val_str = data.split(":", 2)[2]
        if val_str.isdigit():
            val = max(0, min(10000, int(val_str)))
            await set_bot_config("ai_daily_quota", val)
            await log_audit_event("INFO", "admin_setquota", user_id=user_id, details=f"quota={val}")
        text, kb = await _render_system_panel(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:fsub_ask":
        await save_session(f"admin_input:{user_id}", "admin_input", user_id, query.message.chat.id, {"action": "set_forcesub"}, ttl_seconds=300)
        await safe_edit(
            query,
            "📌 أرسل معرّف قناة الاشتراك الإجباري (مثال: <code>@mychannel</code> أو <code>-100...</code>) أو أرسل <code>off</code> لتعطيله:"
            if lang == "ar"
            else "📌 Send the Force-Sub channel (<code>@channel</code> or <code>-100...</code>), or <code>off</code> to disable:",
            reply_markup=build_admin_cancel_input_keyboard(lang),
        )
        return False

    # ---- Users Management ---- #
    if data in {"admin:users", "admin:usr_search"} or data.startswith("admin:users:") or data.startswith("admin:u"):
        if not await has_permission_async(user_id, "users"):
            return await _deny_callback(query, lang, "users")

    if data == "admin:users" or data.startswith("admin:users:"):
        page = int(data.split(":", 2)[2]) if data.startswith("admin:users:") and data.split(":", 2)[2].isdigit() else 1
        text, kb = await _render_users_panel(lang, page=page)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:usr_search":
        await save_session(f"admin_input:{user_id}", "admin_input", user_id, query.message.chat.id, {"action": "search_user"}, ttl_seconds=300)
        await safe_edit(
            query,
            "🔍 أرسل معرّف المستخدم الرقمي أو اسمه أو اليوزر:" if lang == "ar" else "🔍 Send numeric User ID, name, or username:",
            reply_markup=build_admin_cancel_input_keyboard(lang),
        )
        return False

    if data.startswith("admin:u:"):
        uid_s = data.split(":", 2)[2]
        if uid_s.lstrip("-").isdigit():
            text, kb = await _render_user_detail(int(uid_s), user_id, lang)
            await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:u_ban:"):
        uid = int(data.split(":", 2)[2])
        if await is_admin_async(uid):
            with contextlib.suppress(Exception):
                await query.answer("لا يمكن حظر مشرف." if lang == "ar" else "Cannot ban an admin.", show_alert=True)
            return True
        u = await get_user_detail(uid)
        new_ban = not bool(u and u.get("is_banned"))
        await set_user_ban(uid, new_ban)
        await log_audit_event("WARN", "admin_ban_toggle", user_id=user_id, details=f"target={uid} banned={new_ban}")
        text, kb = await _render_user_detail(uid, user_id, lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:u_vip:"):
        uid = int(data.split(":", 2)[2])
        u = await get_user_detail(uid)
        new_vip = not bool(u and u.get("is_vip"))
        await set_user_vip(uid, new_vip)
        await log_audit_event("INFO", "admin_vip_toggle", user_id=user_id, details=f"target={uid} vip={new_vip}")
        text, kb = await _render_user_detail(uid, user_id, lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:u_dm:"):
        uid = int(data.split(":", 2)[2])
        await save_session(
            f"admin_input:{user_id}",
            "admin_input",
            user_id,
            query.message.chat.id,
            {"action": "dm_user", "target_user_id": uid},
            ttl_seconds=300,
        )
        await safe_edit(
            query,
            f"✉️ أرسل نص الرسالة المباشرة لإرسالها إلى <code>{uid}</code>:" if lang == "ar" else f"✉️ Send the message to deliver to <code>{uid}</code>:",
            reply_markup=build_admin_cancel_input_keyboard(lang),
        )
        return False

    if data.startswith("admin:u_delq:"):
        uid = int(data.split(":", 2)[2])
        removed = await delete_user_quizzes(uid)
        await log_audit_event("WARN", "admin_clear_user_quizzes", user_id=user_id, details=f"target={uid} removed={removed}")
        with contextlib.suppress(Exception):
            await query.answer(f"🗑 تم حذف {removed} سؤال" if lang == "ar" else f"🗑 Deleted {removed} quiz(zes)", show_alert=True)
        text, kb = await _render_user_detail(uid, user_id, lang)
        await safe_edit(query, text, reply_markup=kb)
        return True

    if data.startswith("admin:u_adm:"):
        if not is_owner(user_id):
            with contextlib.suppress(Exception):
                await query.answer(get_text("owner_only", lang), show_alert=True)
            return True
        uid = int(data.split(":", 2)[2])
        if is_owner(uid):
            with contextlib.suppress(Exception):
                await query.answer("المالك الأساسي دائم." if lang == "ar" else "Primary owner cannot be demoted.", show_alert=True)
            return True
        if await is_admin_async(uid):
            await remove_bot_admin(uid)
            invalidate_admin_cache()
            await log_audit_event("INFO", "owner_toggle_admin", user_id=user_id, details=f"removed={uid}")
            with contextlib.suppress(Exception):
                await query.answer(f"🔻 تم إزالة {uid} من المشرفين" if lang == "ar" else f"🔻 Removed admin {uid}", show_alert=True)
            text, kb = await _render_user_detail(uid, user_id, lang)
            await safe_edit(query, text, reply_markup=kb)
            return True
        await add_bot_admin(uid, added_by=user_id, note="promoted", permissions=list(ADMIN_PERMISSIONS))
        invalidate_admin_cache()
        await log_audit_event("INFO", "owner_toggle_admin", user_id=user_id, details=f"promoted={uid}")
        text, kb = await _render_perm_editor(uid, lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    # ---- Groups & Channels Remote Controller ---- #
    if data in {"admin:channels"} or data.startswith(("admin:chats:", "admin:chat:", "admin:cs:", "admin:c_")):
        if not await has_permission_async(user_id, "chats"):
            return await _deny_callback(query, lang, "chats")

    if data == "admin:channels":
        text, kb = await _render_chats_panel(lang, "all", 1)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:chats:"):
        parts = data.split(":", 3)
        flt = parts[2] if len(parts) > 2 else "all"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
        text, kb = await _render_chats_panel(lang, flt, page)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:chat:"):
        cid_s = data.split(":", 2)[2]
        if cid_s.lstrip("-").isdigit():
            text, kb = await _render_chat_detail(int(cid_s), lang)
            await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:cs:"):
        parts = data.split(":", 3)
        if len(parts) == 4 and parts[2].lstrip("-").isdigit():
            cid = int(parts[2])
            flag = parts[3]
            gcfg = await get_group_settings(cid)
            if flag == "en":
                await update_group_settings(cid, enabled=not gcfg.get("enabled", True))
            elif flag == "ap":
                await update_group_settings(cid, auto_parse=not gcfg.get("auto_parse", True))
            elif flag == "ds":
                await update_group_settings(cid, auto_delete_source=not gcfg.get("auto_delete_source", False))
            elif flag == "sb":
                await update_group_settings(cid, show_buttons=not gcfg.get("show_buttons", True))
            elif flag == "an":
                await update_group_settings(cid, anonymous_polls=not gcfg.get("anonymous_polls", False))
            elif flag == "pc":
                await update_group_settings(cid, protect_content=not gcfg.get("protect_content", False))
            elif flag == "ao":
                await update_group_settings(cid, admin_only=not gcfg.get("admin_only", False))
            elif flag == "we":
                await update_group_settings(cid, welcome_enabled=not gcfg.get("welcome_enabled", True))
            elif flag == "fb":
                await update_group_settings(cid, fun_breaks=not gcfg.get("fun_breaks", False))
            elif flag == "tm":
                timers = [0, 15, 30, 45, 60, 120]
                cur_t = int(gcfg.get("poll_timer") or 0)
                nxt_t = timers[(timers.index(cur_t) + 1) % len(timers)] if cur_t in timers else 30
                await update_group_settings(cid, poll_timer=nxt_t)
            elif flag == "cd":
                cds = [0, 30, 60, 300]
                cur_c = int(gcfg.get("quiz_cooldown") or 0)
                nxt_c = cds[(cds.index(cur_c) + 1) % len(cds)] if cur_c in cds else 30
                await update_group_settings(cid, quiz_cooldown=nxt_c)
            text, kb = await _render_chat_detail(cid, lang)
            await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:c_rlb:"):
        cid = int(data.split(":", 2)[2])
        removed = await reset_group_scores(cid)
        await log_audit_event("WARN", "admin_reset_group_scores", user_id=user_id, details=f"chat={cid} removed={removed}")
        with contextlib.suppress(Exception):
            await query.answer(f"🔄 تم تصفير {removed} سجل!" if lang == "ar" else f"🔄 Reset {removed} score(s)!", show_alert=True)
        return True

    if data.startswith("admin:c_sig:"):
        cid = int(data.split(":", 2)[2])
        await save_session(
            f"admin_input:{user_id}",
            "admin_input",
            user_id,
            query.message.chat.id,
            {"action": "set_signature", "target_chat_id": cid},
            ttl_seconds=300,
        )
        await safe_edit(
            query,
            "✍️ أرسل نص التوقيع الذي سيُضاف أسفل شرح كل سؤال (أو أرسل <code>off</code> لمسحه):"
            if lang == "ar"
            else "✍️ Send signature text appended to poll explanations (or <code>off</code> to clear):",
            reply_markup=build_admin_cancel_input_keyboard(lang),
        )
        return False

    if data.startswith("admin:c_lb:"):
        cid = int(data.split(":", 2)[2])
        top = await fetch_group_poll_leaderboard(cid, limit=10)
        lines = [f"🏆 <b>متصدرو المحادثة <code>{cid}</code>:</b>" if lang == "ar" else f"🏆 <b>Leaderboard for <code>{cid}</code>:</b>", ""]
        if not top:
            lines.append("لا توجد إجابات بعد." if lang == "ar" else "No poll scores yet.")
        else:
            for idx, r in enumerate(top, start=1):
                lines.append(f"{idx}. <b>{esc(r['user_name'])}</b> — {r['correct']}/{r['total']} ({r['accuracy']}%) 🔥{r['best_streak']}")
        await safe_edit(query, "\n".join(lines), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« رجوع للمحادثة" if lang == "ar" else "« Back to Chat", callback_data=f"admin:chat:{cid}")]]))
        return False

    if data.startswith("admin:c_drop:"):
        parts = data.split(":", 3)
        cid = int(parts[2])
        cnt = max(1, min(10, int(parts[3]))) if len(parts) > 3 and parts[3].isdigit() else 1
        quizzes = await fetch_random_quizzes(limit=cnt)
        if not quizzes:
            with contextlib.suppress(Exception):
                await query.answer(get_text("quiz_drop_empty", lang), show_alert=True)
            return True
        items = [(q["question"], q["options"], q["correct_option"], q.get("explanation", "")) for q in quizzes]
        delivered = await enqueue_quiz_items(target=cid, quizzes=items, context=context, owner_user_id=user_id, lang=lang)
        with contextlib.suppress(Exception):
            await query.answer(f"🚀 تم نشر {delivered} سؤال!" if lang == "ar" else f"🚀 Dropped {delivered} quiz(zes)!", show_alert=True)
        return True

    if data.startswith("admin:c_leave:"):
        cid = int(data.split(":", 2)[2])
        with contextlib.suppress(Exception):
            await context.bot.leave_chat(cid)
        await mark_chat_inactive(cid)
        await log_audit_event("WARN", "admin_leave_chat", user_id=user_id, details=f"chat={cid}")
        with contextlib.suppress(Exception):
            await query.answer("🚪 تمت مغادرة المحادثة" if lang == "ar" else "🚪 Left chat", show_alert=True)
        text, kb = await _render_chats_panel(lang, "all", 1)
        await safe_edit(query, text, reply_markup=kb)
        return True

    # ---- Pro Notification Studio & Preview-to-Self ---- #
    if data in {"admin:bcast", "admin:b_free", "admin:b_draft", "admin:b_prev", "admin:b_aud_menu", "admin:b_btn_menu", "admin:b_edit", "admin:b_save", "admin:b_go", "admin:b_hist", "admin:tpl_new"} or data.startswith(("admin:tpl", "admin:b_opt:", "admin:b_aud:", "admin:b_btn:")):
        if not await has_permission_async(user_id, "broadcast"):
            return await _deny_callback(query, lang, "broadcast")

    if data == "admin:bcast":
        await safe_edit(
            query,
            "📢 <b>استوديو الإشعارات الذكي</b>\n"
            "───────────────────────\n"
            "اختر قوالب جاهزة، أو اكتب إشعاراً حراً (نص/صورة/ملف/فيديو)، واعرضه على نفسك للتحقق قبل إرساله للجميع!"
            if lang == "ar"
            else "📢 <b>Smart Notification Studio</b>\n"
                 "───────────────────────\n"
                 "Pick a ready template or compose a custom message/media, preview it to yourself, then send!",
            reply_markup=build_admin_bcast_hub_keyboard(lang),
        )
        return False

    if data == "admin:b_free" or data == "admin:b_edit":
        await save_session(
            f"admin_input:{user_id}",
            "admin_input",
            user_id,
            query.message.chat.id,
            {"action": "broadcast_compose"},
            ttl_seconds=300,
        )
        await safe_edit(
            query,
            "✍️ أرسل الآن رسالة الإشعار (نص HTML، صورة، ملف، أو فيديو):"
            if lang == "ar"
            else "✍️ Send your notification message (HTML text, photo, document, or video):",
            reply_markup=build_admin_cancel_input_keyboard(lang),
        )
        return False

    if data.startswith("admin:tpl:"):
        page = int(data.split(":", 2)[2]) if data.split(":", 2)[2].isdigit() else 1
        tpls = await list_all_templates(lang)
        per_page = 8
        total_pages = max(1, math.ceil(len(tpls) / per_page))
        page = max(1, min(total_pages, page))
        slice_tpls = tpls[(page - 1) * per_page : page * per_page]
        await safe_edit(
            query,
            f"📋 <b>قوالب الإشعارات الجاهزة ({len(tpls)})</b>\n⭐️ جاهز | 📝 مخصص — اختر قالباً لفتحه في الاستوديو:"
            if lang == "ar"
            else f"📋 <b>Notification Templates ({len(tpls)})</b>\n⭐️ Built-in | 📝 Custom — tap to open in studio:",
            reply_markup=build_admin_templates_keyboard(slice_tpls, page, total_pages, lang),
        )
        return False

    if data == "admin:tpl_new":
        await save_session(
            f"admin_input:{user_id}",
            "admin_input",
            user_id,
            query.message.chat.id,
            {"action": "tpl_create_new"},
            ttl_seconds=300,
        )
        await safe_edit(
            query,
            "➕ أرسل القالب الجديد بالصيغة:\n<code>عنوان القالب | نص الإشعار</code>\n\nالمتغيرات المتاحة: <code>{portal_url}</code> <code>{bot_username}</code> <code>{total_quizzes}</code> <code>{version}</code>"
            if lang == "ar"
            else "➕ Send new template as:\n<code>Title | Message body</code>\n\nTokens: <code>{portal_url}</code> <code>{bot_username}</code> <code>{total_quizzes}</code> <code>{version}</code>",
            reply_markup=build_admin_cancel_input_keyboard(lang),
        )
        return False

    if data.startswith("admin:tpl_use:"):
        tid = data.split(":", 2)[2]
        draft = await _open_draft_from_template(tid, user_id, query.message.chat.id, lang)
        if not draft:
            with contextlib.suppress(Exception):
                await query.answer("القالب غير موجود." if lang == "ar" else "Template not found.", show_alert=True)
            return True
        card, kb = await _render_bcast_draft_card(draft, lang)
        await safe_edit(query, card, reply_markup=kb)
        return False

    if data.startswith("admin:tpl_del:"):
        tid = data.split(":", 2)[2]
        await delete_notification_template(tid)
        tpls = await list_all_templates(lang)
        await safe_edit(
            query,
            f"📋 <b>قوالب الإشعارات ({len(tpls)})</b>" if lang == "ar" else f"📋 <b>Templates ({len(tpls)})</b>",
            reply_markup=build_admin_templates_keyboard(tpls[:8], 1, max(1, math.ceil(len(tpls) / 8)), lang),
        )
        return False

    if data == "admin:b_draft":
        draft = await load_session(f"admin_bcast_draft:{user_id}")
        if not draft:
            await safe_edit(query, "لا توجد مسودة حالية." if lang == "ar" else "No active draft.", reply_markup=build_admin_bcast_hub_keyboard(lang))
            return False
        card, kb = await _render_bcast_draft_card(draft, lang)
        await safe_edit(query, card, reply_markup=kb)
        return False

    if data == "admin:b_aud_menu":
        draft = await load_session(f"admin_bcast_draft:{user_id}") or {}
        await safe_edit(
            query,
            "🎯 <b>اختر الجمهور المستهدف:</b>" if lang == "ar" else "🎯 <b>Choose Target Audience:</b>",
            reply_markup=build_admin_bcast_audience_keyboard(str(draft.get("audience") or "users"), lang),
        )
        return False

    if data.startswith("admin:b_aud:"):
        aud = data.split(":", 2)[2]
        draft = await load_session(f"admin_bcast_draft:{user_id}")
        if not draft:
            with contextlib.suppress(Exception):
                await query.answer("انتهت المسودة." if lang == "ar" else "Draft expired.", show_alert=True)
            return True
        if aud == "single":
            await save_session(
                f"admin_input:{user_id}",
                "admin_input",
                user_id,
                query.message.chat.id,
                {"action": "bcast_single_target"},
                ttl_seconds=300,
            )
            await safe_edit(
                query,
                "🎯 أرسل معرّف الوجهة (<code>@channel</code> أو رقم المستخدم/المجموعة):" if lang == "ar" else "🎯 Send target <code>@channel</code> or numeric chat/user ID:",
                reply_markup=build_admin_cancel_input_keyboard(lang),
            )
            return False
        draft["audience"] = aud
        await save_session(f"admin_bcast_draft:{user_id}", "admin_bcast", user_id, query.message.chat.id, draft, ttl_seconds=1800)
        card, kb = await _render_bcast_draft_card(draft, lang)
        await safe_edit(query, card, reply_markup=kb)
        return False

    if data == "admin:b_btn_menu":
        await safe_edit(
            query,
            "🔘 <b>إرفاق زر رابط أسفل الإشعار (CTA):</b>" if lang == "ar" else "🔘 <b>Attach CTA URL Button:</b>",
            reply_markup=build_admin_bcast_btn_keyboard(lang),
        )
        return False

    if data.startswith("admin:b_btn:"):
        kind = data.split(":", 2)[2]
        draft = await load_session(f"admin_bcast_draft:{user_id}")
        if not draft:
            with contextlib.suppress(Exception):
                await query.answer("انتهت المسودة." if lang == "ar" else "Draft expired.", show_alert=True)
            return True
        portal = resolve_public_base_url() or "https://mcq-bot35.vercel.app"
        if kind == "exam":
            draft["button_text"] = "🎯 ابدأ اختباراً الآن" if lang == "ar" else "🎯 Start Exam"
            draft["button_url"] = f"{portal.rstrip('/')}/exam"
        elif kind == "home":
            draft["button_text"] = "🌐 زيارة البوابة" if lang == "ar" else "🌐 Open Portal"
            draft["button_url"] = portal.rstrip("/")
        elif kind == "clear":
            draft["button_text"] = ""
            draft["button_url"] = ""
        elif kind == "custom":
            await save_session(
                f"admin_input:{user_id}",
                "admin_input",
                user_id,
                query.message.chat.id,
                {"action": "bcast_custom_btn"},
                ttl_seconds=300,
            )
            await safe_edit(
                query,
                "✍️ أرسل الزر بالصيغة:\n<code>نص الزر | https://example.com</code>" if lang == "ar" else "✍️ Send button as:\n<code>Label | https://example.com</code>",
                reply_markup=build_admin_cancel_input_keyboard(lang),
            )
            return False
        await save_session(f"admin_bcast_draft:{user_id}", "admin_bcast", user_id, query.message.chat.id, draft, ttl_seconds=1800)
        card, kb = await _render_bcast_draft_card(draft, lang)
        await safe_edit(query, card, reply_markup=kb)
        return False

    if data.startswith("admin:b_opt:"):
        opt = data.split(":", 2)[2]
        draft = await load_session(f"admin_bcast_draft:{user_id}")
        if not draft:
            with contextlib.suppress(Exception):
                await query.answer("انتهت المسودة." if lang == "ar" else "Draft expired.", show_alert=True)
            return True
        if opt in {"silent", "pin", "protect"}:
            draft[opt] = not bool(draft.get(opt, False))
            await save_session(f"admin_bcast_draft:{user_id}", "admin_bcast", user_id, query.message.chat.id, draft, ttl_seconds=1800)
        card, kb = await _render_bcast_draft_card(draft, lang)
        await safe_edit(query, card, reply_markup=kb)
        return False

    if data == "admin:b_save":
        draft = await load_session(f"admin_bcast_draft:{user_id}")
        if not draft or not draft.get("text"):
            with contextlib.suppress(Exception):
                await query.answer("أدخل نصاً أولاً لحفظه كقالب." if lang == "ar" else "Only text drafts can be saved as templates.", show_alert=True)
            return True
        await save_session(
            f"admin_input:{user_id}",
            "admin_input",
            user_id,
            query.message.chat.id,
            {"action": "tpl_save_title"},
            ttl_seconds=300,
        )
        await safe_edit(
            query,
            "💾 أرسل عنواناً قصيراً لهذا القالب:" if lang == "ar" else "💾 Send a short title for this template:",
            reply_markup=build_admin_cancel_input_keyboard(lang),
        )
        return False

    if data == "admin:b_prev":
        draft = await load_session(f"admin_bcast_draft:{user_id}")
        if not draft:
            with contextlib.suppress(Exception):
                await query.answer("انتهت المسودة." if lang == "ar" else "Draft expired.", show_alert=True)
            return True
        ok, _ = await _send_single_draft_to_chat(context.bot, user_id, draft)
        targets = await _collect_broadcast_targets(str(draft.get("audience") or "users"), draft.get("single_target"))
        confirm_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"🚀 إرسال الآن للجميع ({len(targets)})" if lang == "ar" else f"🚀 Send Now ({len(targets)})", callback_data="admin:b_go")],
            [
                InlineKeyboardButton("✏️ تعديل" if lang == "ar" else "✏️ Edit", callback_data="admin:b_edit"),
                InlineKeyboardButton("⚙️ إعدادات المسودة" if lang == "ar" else "⚙️ Options", callback_data="admin:b_draft"),
            ],
            [InlineKeyboardButton("❌ إلغاء" if lang == "ar" else "❌ Cancel", callback_data="admin:cancel_input")],
        ])
        with contextlib.suppress(Exception):
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "👁 <b>هذه هي المعاينة الفعلية للإشعار أعلاه!</b>\nهل هو مطابق لما تريد إرساله إلى <b>"
                    f"{len(targets)}</b> وجهة (<code>{esc(draft.get('audience') or 'users')}</code>)؟"
                    if lang == "ar"
                    else f"👁 <b>Exact Preview Sent Above!</b>\nReady to dispatch to <b>{len(targets)}</b> target(s) (<code>{esc(draft.get('audience') or 'users')}</code>)?"
                ),
                parse_mode="HTML",
                reply_markup=confirm_kb,
            )
        with contextlib.suppress(Exception):
            await query.answer("👁 تم إرسال المعاينة إليك!" if ok else "فشلت المعاينة", show_alert=False)
        return True

    if data == "admin:b_go":
        draft = await load_session(f"admin_bcast_draft:{user_id}")
        await delete_session(f"admin_bcast_draft:{user_id}")
        if not draft:
            with contextlib.suppress(Exception):
                await query.answer("انتهت مسودة الإشعار." if lang == "ar" else "Draft expired.", show_alert=True)
            return True
        aud = str(draft.get("audience") or "users")
        sent, failed, pinned = await _execute_broadcast(context.bot, aud, draft=draft, sender_id=user_id, lang=lang)
        await log_audit_event("INFO", "admin_studio_broadcast", user_id=user_id, details=f"aud={aud} sent={sent} failed={failed} pinned={pinned}")
        await safe_edit(
            query,
            f"📢 <b>اكتمل الإرسال بنجاح!</b>\n• الجمهور: <code>{esc(aud)}</code>\n• ✅ ناجح: <b>{sent}</b>\n• ❌ فشل: <b>{failed}</b>\n• 📌 مثبت: <b>{pinned}</b>"
            if lang == "ar"
            else f"📢 <b>Broadcast Complete!</b>\n• Audience: <code>{esc(aud)}</code>\n• ✅ Sent: <b>{sent}</b>\n• ❌ Failed: <b>{failed}</b>\n• 📌 Pinned: <b>{pinned}</b>",
            reply_markup=build_admin_keyboard(lang, await get_all_bot_config(), is_owner_user=is_owner(user_id)),
        )
        return False

    if data == "admin:b_hist":
        rows = await fetch_broadcast_history(limit=10)
        lines = ["📊 <b>سجل الإشعارات المرسلة:</b>" if lang == "ar" else "📊 <b>Broadcast History:</b>", ""]
        for r in rows:
            lines.append(
                f"• <code>{esc(r.get('audience'))}</code> — ✅{r.get('sent_count', 0)} ❌{r.get('failed_count', 0)} 📌{r.get('pinned_count', 0)}\n  <i>{esc((r.get('preview') or '')[:55])}</i>"
            )
        if not rows:
            lines.append("لا توجد حملات مسجلة بعد." if lang == "ar" else "No broadcasts sent yet.")
        await safe_edit(
            query,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« استوديو الإشعارات" if lang == "ar" else "« Studio", callback_data="admin:bcast")]]),
        )
        return False

    # ---- Bank & Full JSON Backup ---- #
    if data in {"admin:bank", "admin:backup"} or data.startswith("admin:catdel:"):
        if not await has_permission_async(user_id, "bank"):
            return await _deny_callback(query, lang, "bank")

    if data == "admin:bank":
        text, kb = await _render_bank_panel(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:backup":
        await _send_backup_document(query.message, lang)
        await log_audit_event("INFO", "admin_backup", user_id=user_id, details="exported via inline hub")
        with contextlib.suppress(Exception):
            await query.answer("💾 تم إرسال النسخة الاحتياطية!" if lang == "ar" else "💾 Backup sent!", show_alert=False)
        return True

    if data.startswith("admin:catdel:"):
        cat = data.split(":", 2)[2]
        removed = await delete_quizzes_by_category(cat)
        await log_audit_event("WARN", "admin_cat_delete", user_id=user_id, details=f"cat={cat} removed={removed}")
        with contextlib.suppress(Exception):
            await query.answer(f"🗑 تم حذف {removed} سؤال من {cat}" if lang == "ar" else f"🗑 Deleted {removed} from {cat}", show_alert=True)
        text, kb = await _render_bank_panel(lang)
        await safe_edit(query, text, reply_markup=kb)
        return True

    # ---- Dynamic Co-Admins & Granular RBAC ---- #
    if data == "admin:admins":
        text, kb = await _render_admins_panel(user_id, lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:adm_add":
        if not is_owner(user_id):
            with contextlib.suppress(Exception):
                await query.answer(get_text("owner_only", lang), show_alert=True)
            return True
        await save_session(f"admin_input:{user_id}", "admin_input", user_id, query.message.chat.id, {"action": "add_admin"}, ttl_seconds=300)
        await safe_edit(
            query,
            "➕ أرسل المعرّف الرقمي للمشرف الجديد (يمكن إضافة اسم بعده، مثال: <code>123456789 علي</code>):"
            if lang == "ar"
            else "➕ Send numeric Telegram ID of the new co-admin (optional note, e.g. <code>123456789 Ali</code>):",
            reply_markup=build_admin_cancel_input_keyboard(lang),
        )
        return False

    if data.startswith("admin:adm_edit:"):
        if not is_owner(user_id):
            with contextlib.suppress(Exception):
                await query.answer(get_text("owner_only", lang), show_alert=True)
            return True
        target_id = int(data.split(":", 2)[2])
        text, kb = await _render_perm_editor(target_id, lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:ap:"):
        if not is_owner(user_id):
            with contextlib.suppress(Exception):
                await query.answer(get_text("owner_only", lang), show_alert=True)
            return True
        parts = data.split(":", 3)
        if len(parts) == 4 and parts[2].lstrip("-").isdigit():
            target_id = int(parts[2])
            perm = parts[3]
            if perm in ADMIN_PERMISSIONS:
                perms = await get_bot_admin_permissions(target_id) or set()
                if perm in perms:
                    perms.discard(perm)
                else:
                    perms.add(perm)
                await set_bot_admin_permissions(target_id, sorted(perms))
                invalidate_admin_cache()
                await log_audit_event("INFO", "owner_perm_toggle", user_id=user_id, details=f"target={target_id} perm={perm}")
            text, kb = await _render_perm_editor(target_id, lang)
            await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:ar:"):
        if not is_owner(user_id):
            with contextlib.suppress(Exception):
                await query.answer(get_text("owner_only", lang), show_alert=True)
            return True
        parts = data.split(":", 3)
        if len(parts) == 4 and parts[2].lstrip("-").isdigit():
            target_id = int(parts[2])
            preset = _ROLE_PRESETS.get(parts[3])
            if preset:
                await set_bot_admin_permissions(target_id, preset)
                invalidate_admin_cache()
                await log_audit_event("INFO", "owner_role_preset", user_id=user_id, details=f"target={target_id} role={parts[3]}")
            text, kb = await _render_perm_editor(target_id, lang)
            await safe_edit(query, text, reply_markup=kb)
        return False

    if data.startswith("admin:adm_del:"):
        if not is_owner(user_id):
            with contextlib.suppress(Exception):
                await query.answer(get_text("owner_only", lang), show_alert=True)
            return True
        target_id = int(data.split(":", 2)[2])
        if not is_owner(target_id):
            await remove_bot_admin(target_id)
            invalidate_admin_cache()
            await log_audit_event("WARN", "owner_del_admin", user_id=user_id, details=f"removed={target_id}")
        text, kb = await _render_admins_panel(user_id, lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    # ---- Health, Webhook, Command Sync & Audit Logs ---- #
    if data in {"admin:health", "admin:webhook"}:
        text, kb = await _render_health_panel(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:webhook_sync":
        base = resolve_public_base_url()
        if not base:
            with contextlib.suppress(Exception):
                await query.answer("PUBLIC_BASE_URL not configured.", show_alert=True)
            return True
        try:
            res = await runtime.register_webhook(base, drop_pending=False)
            msg = get_text("webhook_synced", lang, url=res.get("webhook_url", base))
            with contextlib.suppress(Exception):
                await query.answer(msg[:190], show_alert=True)
        except Exception as exc:
            with contextlib.suppress(Exception):
                await query.answer(f"Sync failed: {str(exc)[:150]}", show_alert=True)
        return True

    if data == "admin:sync_cmds":
        from bot.app import register_bot_commands
        await register_bot_commands(context.bot)
        with contextlib.suppress(Exception):
            await query.answer("📜 تم تحديث قوائم الأوامر!" if lang == "ar" else "📜 Command menus refreshed!", show_alert=True)
        return True

    if data == "admin:logs":
        logs = await fetch_audit_logs(limit=14)
        lines = ["📋 <b>آخر سجلات التدقيق:</b>" if lang == "ar" else "📋 <b>Recent Audit Logs:</b>", ""]
        for row in logs:
            lines.append(f"• [{esc(row.get('level'))}] <b>{esc(row.get('event'))}</b> — {esc((row.get('details') or '')[:60])}")
        if not logs:
            lines.append("—")
        await safe_edit(query, "\n".join(lines), reply_markup=build_admin_keyboard(lang, await get_all_bot_config(), is_owner_user=is_owner(user_id)))
        return False

    if data == "admin:cleanup":
        await run_maintenance_cleanup()
        with contextlib.suppress(Exception):
            await query.answer("🧹 Cleanup completed!" if lang == "en" else "🧹 تم تنظيف قاعدة البيانات بنجاح!", show_alert=True)
        return True

    return False
