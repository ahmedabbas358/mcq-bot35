"""
Admin control handlers for Telegram (/admin, /ban, /unban, /vip, /maintenance,
/setquota, /broadcast, /webhookinfo) and inline admin dashboard callbacks.
"""

import asyncio
import contextlib
import logging
from typing import Any

try:
    from telegram import Update
    from telegram.ext import ContextTypes
except ImportError:
    class _Mock:
        DEFAULT_TYPE = object
    Update = _Mock
    ContextTypes = _Mock

from bot.config import BOT_MODE, BOT_VERSION, resolve_public_base_url
from bot.core.formatting import esc, safe_edit, safe_reply, safe_send_message
from bot.core.middleware import is_admin
from bot.core.runtime import runtime
from bot.database import (
    fetch_audit_logs,
    get_admin_overview,
    get_all_bot_config,
    list_known_channels,
    list_users,
    log_audit_event,
    resolve_user_lang,
    run_maintenance_cleanup,
    set_bot_config,
    set_user_ban,
    set_user_vip,
)
from bot.i18n.texts import get_text
from bot.keyboards.inline import (
    build_admin_keyboard,
    build_admin_quota_keyboard,
)

logger = logging.getLogger(__name__)


async def _render_admin_overview(lang: str) -> tuple[str, Any]:
    ov = await get_admin_overview()
    cfg = ov["config"]
    maint = cfg.get("maintenance_mode", "false").lower() in {"1", "true", "yes", "on"}
    global_ai = cfg.get("global_ai_enabled", "true").lower() in {"1", "true", "yes", "on"}
    auto_parse = cfg.get("global_group_auto_parse", "true").lower() in {"1", "true", "yes", "on"}
    quota = cfg.get("ai_daily_quota", "30")
    persist = ("دائمة ✅" if ov["db_persistent"] else "مؤقتة ⚠️") if lang == "ar" else ("Yes ✅" if ov["db_persistent"] else "Ephemeral ⚠️")

    if lang == "ar":
        text = (
            f"🛡 <b>لوحة إدارة البوت — v{esc(BOT_VERSION)}</b>\n"
            "───────────────────────\n"
            f"⚙️ <b>الوضع:</b> <code>{esc(BOT_MODE)}</code> | <b>القاعدة:</b> <code>{esc(ov['db_backend'])}</code> ({persist})\n"
            f"👥 <b>المستخدمون:</b> {ov['total_users']} (نشط 24س: {ov['active_24h']} | VIP: {ov['vip_users']} | محظور: {ov['banned_users']})\n"
            f"📚 <b>بنك الأسئلة:</b> {ov['total_quizzes']} سؤال | 🎯 <b>الاختبارات:</b> {ov['total_exams']}\n"
            f"📢 <b>القنوات/المجموعات:</b> {ov['total_channels']} | 📤 <b>إجمالي المنشور:</b> {ov['total_published']}\n"
            f"🧩 <b>الجلسات النشطة:</b> {ov['active_sessions']}\n"
            "───────────────────────\n"
            f"🚧 <b>وضع الصيانة:</b> {'مفعل 🔴' if maint else 'متوقف 🟢'}\n"
            f"🤖 <b>الذكاء العام:</b> {'مفعل 🟢' if global_ai else 'معطل 🔴'}\n"
            f"👥 <b>التحليل التلقائي للمجموعات:</b> {'مفعل 🟢' if auto_parse else 'معطل 🔴'}\n"
            f"📊 <b>الحصة اليومية للذكاء:</b> {esc(quota)}"
        )
    else:
        text = (
            f"🛡 <b>Bot Admin Dashboard — v{esc(BOT_VERSION)}</b>\n"
            "───────────────────────\n"
            f"⚙️ <b>Mode:</b> <code>{esc(BOT_MODE)}</code> | <b>DB:</b> <code>{esc(ov['db_backend'])}</code> ({persist})\n"
            f"👥 <b>Users:</b> {ov['total_users']} (24h active: {ov['active_24h']} | VIP: {ov['vip_users']} | Banned: {ov['banned_users']})\n"
            f"📚 <b>Quiz Bank:</b> {ov['total_quizzes']} | 🎯 <b>Exams:</b> {ov['total_exams']}\n"
            f"📢 <b>Channels/Groups:</b> {ov['total_channels']} | 📤 <b>Published:</b> {ov['total_published']}\n"
            f"🧩 <b>Active Sessions:</b> {ov['active_sessions']}\n"
            "───────────────────────\n"
            f"🚧 <b>Maintenance:</b> {'ON 🔴' if maint else 'OFF 🟢'}\n"
            f"🤖 <b>Global AI:</b> {'ON 🟢' if global_ai else 'OFF 🔴'}\n"
            f"👥 <b>Group Auto-Parse:</b> {'ON 🟢' if auto_parse else 'OFF 🔴'}\n"
            f"📊 <b>Daily AI Quota:</b> {esc(quota)}"
        )
    return text, build_admin_keyboard(lang, cfg)


async def _require_admin(update: Update, lang: str) -> bool:
    user = update.effective_user
    if not user or not is_admin(user.id):
        msg = update.effective_message
        if msg:
            await safe_reply(msg, get_text("admin_only", lang))
        return False
    return True


async def admin_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open interactive bot admin dashboard (/admin)."""
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_admin(update, lang):
        return
    text, kb = await _render_admin_overview(lang)
    await safe_reply(msg, text, reply_markup=kb, parse_mode="HTML")


async def ban_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_admin(update, lang):
        return
    raw = context.args[0].strip() if context.args else ""
    if not raw.lstrip("-").isdigit():
        await safe_reply(msg, "Usage: <code>/ban &lt;user_id&gt;</code>" if lang == "en" else "الاستخدام: <code>/ban &lt;user_id&gt;</code>")
        return
    target_id = int(raw)
    if is_admin(target_id):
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
    if not await _require_admin(update, lang):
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
    if not await _require_admin(update, lang):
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
    if not await _require_admin(update, lang):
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
    if not await _require_admin(update, lang):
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
    """Broadcast a message to known users (rate-limited safely)."""
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_admin(update, lang):
        return
    text = " ".join(context.args).strip()
    if not text:
        await safe_reply(msg, "Usage: <code>/broadcast &lt;message&gt;</code>" if lang == "en" else "الاستخدام: <code>/broadcast &lt;الرسالة&gt;</code>")
        return

    users = await list_users(limit=100, offset=0)
    sent = 0
    failed = 0
    for row in users:
        uid = int(row["user_id"])
        if row.get("is_banned"):
            continue
        res = await safe_send_message(context.bot, uid, f"📢 <b>{'إشعار الإدارة' if lang == 'ar' else 'Admin Notice'}:</b>\n\n{esc(text)}")
        if res is not None:
            sent += 1
        else:
            failed += 1
        await asyncio.sleep(0.05)

    await log_audit_event("INFO", "admin_broadcast", user_id=user.id, details=f"sent={sent} failed={failed}")
    await safe_reply(
        msg,
        f"📢 Broadcast done: <b>{sent}</b> sent, <b>{failed}</b> failed."
        if lang == "en"
        else f"📢 تم إرسال الإشعار: <b>{sent}</b> ناجح، <b>{failed}</b> فشل.",
    )


async def webhookinfo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not msg or not user:
        return
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
    if not await _require_admin(update, lang):
        return
    st = await runtime.get_webhook_status()
    text = (
        f"🌐 <b>Webhook Status</b>\n"
        f"• URL: <code>{esc(st.get('url') or 'not set')}</code>\n"
        f"• Expected: <code>{esc(st.get('expected_url') or 'not configured')}</code>\n"
        f"• Match: {'✅' if st.get('url_matches') else '⚠️'}\n"
        f"• Pending updates: {st.get('pending_update_count', 0)}\n"
        f"• Last error: <code>{esc(st.get('last_error_message') or 'none')}</code>"
    )
    await safe_reply(msg, text)


async def handle_admin_callback(query: Any, user_id: int, lang: str, data: str, context: Any) -> bool:
    """Handle admin:* callbacks. Returns True if query.answer was already called."""
    if not is_admin(user_id):
        with contextlib.suppress(Exception):
            await query.answer(get_text("admin_only", lang), show_alert=True)
        return True

    if data == "admin:panel":
        text, kb = await _render_admin_overview(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:toggle_maint":
        cfg = await get_all_bot_config()
        cur = cfg.get("maintenance_mode", "false").lower() in {"1", "true", "yes", "on"}
        await set_bot_config("maintenance_mode", not cur)
        await log_audit_event("INFO", "admin_toggle_maint", user_id=user_id, details=f"new={not cur}")
        text, kb = await _render_admin_overview(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:toggle_ai":
        cfg = await get_all_bot_config()
        cur = cfg.get("global_ai_enabled", "true").lower() in {"1", "true", "yes", "on"}
        await set_bot_config("global_ai_enabled", not cur)
        await log_audit_event("INFO", "admin_toggle_ai", user_id=user_id, details=f"new={not cur}")
        text, kb = await _render_admin_overview(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:toggle_autoparse":
        cfg = await get_all_bot_config()
        cur = cfg.get("global_group_auto_parse", "true").lower() in {"1", "true", "yes", "on"}
        await set_bot_config("global_group_auto_parse", not cur)
        await log_audit_event("INFO", "admin_toggle_autoparse", user_id=user_id, details=f"new={not cur}")
        text, kb = await _render_admin_overview(lang)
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
        text, kb = await _render_admin_overview(lang)
        await safe_edit(query, text, reply_markup=kb)
        return False

    if data == "admin:users":
        users = await list_users(limit=15, offset=0)
        lines = ["👥 <b>أحدث المستخدمين:</b>" if lang == "ar" else "👥 <b>Recent Users:</b>", ""]
        for u in users:
            flags = ""
            if u.get("is_banned"):
                flags += " 🚫"
            if u.get("is_vip"):
                flags += " ⭐"
            name = esc(u.get("display_name") or u.get("username") or u["user_id"])
            lines.append(f"• <code>{u['user_id']}</code> {name}{flags} — {u.get('sent', 0)}")
        await safe_edit(query, "\n".join(lines), reply_markup=build_admin_keyboard(lang, await get_all_bot_config()))
        return False

    if data == "admin:channels":
        channels = await list_known_channels(limit=15)
        lines = ["📢 <b>القنوات والمجموعات:</b>" if lang == "ar" else "📢 <b>Channels &amp; Groups:</b>", ""]
        for ch in channels:
            lines.append(f"• <code>{ch['chat_id']}</code> {esc(ch.get('title') or '')} — {ch.get('sent', 0)}")
        if not channels:
            lines.append("—" if lang == "ar" else "None recorded yet.")
        await safe_edit(query, "\n".join(lines), reply_markup=build_admin_keyboard(lang, await get_all_bot_config()))
        return False

    if data == "admin:logs":
        logs = await fetch_audit_logs(limit=12)
        lines = ["📋 <b>آخر السجلات:</b>" if lang == "ar" else "📋 <b>Recent Audit Logs:</b>", ""]
        for row in logs:
            lines.append(f"• [{esc(row.get('level'))}] <b>{esc(row.get('event'))}</b> — {esc((row.get('details') or '')[:60])}")
        if not logs:
            lines.append("—")
        await safe_edit(query, "\n".join(lines), reply_markup=build_admin_keyboard(lang, await get_all_bot_config()))
        return False

    if data == "admin:webhook":
        st = await runtime.get_webhook_status()
        text = (
            "🌐 <b>حالة الويبهوك:</b>\n"
            f"• URL: <code>{esc(st.get('url') or 'none')}</code>\n"
            f"• Expected: <code>{esc(st.get('expected_url') or 'none')}</code>\n"
            f"• Match: {'✅' if st.get('url_matches') else '⚠️'}\n"
            f"• Pending: {st.get('pending_update_count', 0)}\n"
            f"• Error: <code>{esc(st.get('last_error_message') or 'none')}</code>"
        )
        await safe_edit(query, text, reply_markup=build_admin_keyboard(lang, await get_all_bot_config()))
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

    if data == "admin:cleanup":
        await run_maintenance_cleanup()
        with contextlib.suppress(Exception):
            await query.answer("🧹 Cleanup completed!" if lang == "en" else "🧹 تم تنظيف قاعدة البيانات بنجاح!", show_alert=True)
        return True

    return False
