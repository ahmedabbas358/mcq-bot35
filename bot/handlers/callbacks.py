"""
Callback query handler for inline menus, admin dashboard, quiz bank, group settings,
persistent question wizard, settings toggles, exports, and persistent interactive exams.
Fixes the premature query.answer() bug by answering exactly once per callback.
"""

import asyncio
import contextlib
import io
import logging
import re

try:
    from telegram import Update
    from telegram.ext import ContextTypes
except ImportError:
    class _Mock:
        DEFAULT_TYPE = object
    Update = _Mock
    ContextTypes = _Mock

from bot.config import OPENAI_MODEL
from bot.constants import AI_PROVIDER_CATALOG
from bot.core.formatting import esc, safe_edit, safe_reply
from bot.core.middleware import enforce_guards, has_permission_async, is_admin_async
from bot.database import (
    DB,
    fetch_quiz,
    fetch_user_quizzes,
    get_user_settings,
    resolve_user_lang,
    save_exam_result,
    update_user_settings,
)
from bot.handlers.admin import handle_admin_callback
from bot.handlers.bank import handle_bank_callback, handle_group_callback
from bot.handlers.commands import (
    build_ai_status_text,
    build_free_models_text,
    build_providers_text,
    build_settings_text,
    build_study_text,
    build_tools_text,
    create_handler,
    exam_handler,
    format_handler,
    launch_exam_for_user,
    leaderboard_handler,
)
from bot.i18n.texts import get_text
from bot.keyboards.inline import (
    build_ai_status_keyboard,
    build_controls_keyboard,
    build_count_keyboard,
    build_delivery_keyboard,
    build_difficulty_keyboard,
    build_exam_question_keyboard,
    build_export_keyboard,
    build_free_models_keyboard,
    build_fun_keyboard,
    build_language_keyboard,
    build_main_keyboard,
    build_provider_keyboard,
    build_share_keyboard,
    build_study_keyboard,
    build_tools_keyboard,
    build_wizard_confirm_keyboard,
)
from bot.services.exam_service import (
    finish_exam_async,
    generate_progress_bar,
    get_exam_async,
    save_exam_async,
)
from bot.services.exporter import create_export_file
from bot.services.wizard_service import (
    cancel_wizard_async,
    finish_wizard_and_publish,
    get_wizard_async,
    save_wizard_async,
)
from bot.utils.helpers import (
    format_target_label,
    normalize_free_model,
    normalize_fun_style,
    resolve_ai_provider_choice,
    resolve_ai_tool_choice,
    select_free_ai_profile,
)
from bot.utils.queue_manager import enqueue_quiz_items

logger = logging.getLogger(__name__)


def _format_panel_html(text: str) -> str:
    """Escape text safely for HTML parse mode while preserving `code` and *bold* markers."""
    safe = esc(text)
    safe = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", safe)
    safe = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", safe)
    return safe


async def edit_panel(query, user_id: int, lang: str, panel: str) -> None:
    """Edit message text and keyboard according to requested sub-panel."""
    settings = await get_user_settings(user_id)
    panel_map = {
        "settings": (build_settings_text(settings, lang), build_controls_keyboard(lang, settings)),
        "language": (get_text("usage_language", lang), build_language_keyboard(lang, settings)),
        "delivery": (get_text("usage_delivery", lang), build_delivery_keyboard(lang, settings)),
        "share": (get_text("usage_sharemode", lang), build_share_keyboard(lang, settings)),
        "count": (get_text("usage_setcount", lang), build_count_keyboard(lang, settings)),
        "providers": (build_providers_text(lang), build_provider_keyboard(lang, settings)),
        "freemodels": (build_free_models_text(lang), build_free_models_keyboard(lang, settings)),
        "tools": (build_tools_text(lang), build_tools_keyboard(lang, settings)),
        "study": (build_study_text(lang), build_study_keyboard(lang, settings)),
        "fun": (get_text("fun_help", lang), build_fun_keyboard(lang, settings)),
        "ai": (build_ai_status_text(settings, lang), build_ai_status_keyboard(lang, settings)),
        "export": (get_text("export_help", lang), build_export_keyboard(lang)),
        "difficulty": (get_text("usage_difficulty", lang), build_difficulty_keyboard(lang, settings)),
    }
    if panel not in panel_map:
        return
    text, keyboard = panel_map[panel]
    breadcrumbs = {
        "settings": "🏠 الرئيسية » ⚙️ الإعدادات والتحكم" if lang == "ar" else "🏠 Home » ⚙️ Settings Dashboard",
        "language": "🏠 الرئيسية » ⚙️ الإعدادات » 🌐 لغة البوت" if lang == "ar" else "🏠 Home » ⚙️ Settings » 🌐 Language",
        "delivery": "🏠 الرئيسية » ⚙️ الإعدادات » ⚡️ نمط الإرسال" if lang == "ar" else "🏠 Home » ⚙️ Settings » ⚡️ Delivery Mode",
        "share": "🏠 الرئيسية » ⚙️ الإعدادات » 🔗 نمط المشاركة" if lang == "ar" else "🏠 Home » ⚙️ Settings » 🔗 Share Mode",
        "count": "🏠 الرئيسية » ⚙️ الإعدادات » 🔢 عدد الأسئلة" if lang == "ar" else "🏠 Home » ⚙️ Settings » 🔢 AI Question Count",
        "providers": "🏠 الرئيسية » 🤖 الذكاء » 🏢 مزود الخدمة والموديل" if lang == "ar" else "🏠 Home » 🤖 AI » 🏢 Provider & Model",
        "freemodels": "🏠 الرئيسية » 🤖 الذكاء » 🦙 الموديلات المجانية" if lang == "ar" else "🏠 Home » 🤖 AI » 🦙 Free Models",
        "tools": "🏠 الرئيسية » 🤖 الذكاء » 🛠 الأدوات المتخصصة" if lang == "ar" else "🏠 Home » 🤖 AI » 🛠 Specialized Tools",
        "study": "🏠 الرئيسية » 📚 أدوات المذاكرة والدراسة" if lang == "ar" else "🏠 Home » 📚 Study Pack Tools",
        "fun": "🏠 الرئيسية » 🎉 الفواصل الترفيهية للمجموعات" if lang == "ar" else "🏠 Home » 🎉 Fun Breaks for Groups",
        "ai": "🏠 الرئيسية » 🤖 لوحة تحكم الذكاء الاصطناعي" if lang == "ar" else "🏠 Home » 🤖 AI Control Center",
        "export": "🏠 الرئيسية » 📤 تصدير بنك الأسئلة" if lang == "ar" else "🏠 Home » 📤 Export Quizzes",
        "difficulty": "🏠 الرئيسية » ⚙️ الإعدادات » 🎯 مستوى الصعوبة" if lang == "ar" else "🏠 Home » ⚙️ Settings » 🎯 Difficulty Level",
    }
    crumb = breadcrumbs.get(panel, "")
    body_html = _format_panel_html(text)
    display_text = f"📍 <b>{esc(crumb)}</b>\n───────────────────────\n\n{body_html}" if crumb else body_html
    await safe_edit(query, display_text, reply_markup=keyboard, parse_mode="HTML")


async def callback_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return

    data = query.data or ""
    user = update.effective_user
    chat = update.effective_chat
    lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "") if user else "en"

    if not await enforce_guards(update, context, lang=lang, is_callback=True):
        return

    answered = False

    async def answer_once(text: str = "", show_alert: bool = False) -> None:
        nonlocal answered
        if answered:
            return
        answered = True
        with contextlib.suppress(Exception):
            if text:
                await query.answer(text, show_alert=show_alert)
            else:
                await query.answer()

    try:
        # Force-Subscribe Verify
        if data == "fsub:check" and user:
            from bot.core.middleware import check_force_subscribe, invalidate_forcesub_cache, is_admin_async
            invalidate_forcesub_cache(user.id)
            ok, _ = await check_force_subscribe(context.bot, user.id)
            if ok:
                await answer_once(get_text("forcesub_verified", lang), show_alert=False)
                admin_flag = await is_admin_async(user.id)
                await safe_edit(query, get_text("start", lang), reply_markup=build_main_keyboard(lang, is_admin_user=admin_flag), parse_mode=None)
            else:
                await answer_once(get_text("forcesub_required", lang), show_alert=True)
            return

        # Admin Dashboard
        if data.startswith("admin:") and user:
            answered = await handle_admin_callback(query, user.id, lang, data, context)
            return

        # Channel Admin Self-Service
        if data.startswith("ch:") and user:
            from bot.handlers.admin import handle_channel_self_callback
            answered = await handle_channel_self_callback(query, user.id, lang, data, context)
            return

        # Connect Bot to Group/Channel Guide
        if data == "panel:connect":
            from telegram import InlineKeyboardButton as _Btn, InlineKeyboardMarkup as _Mk
            from bot.core.runtime import runtime
            bot_user = context.bot_data.get("bot_username") or await runtime.get_bot_username() or "MCQ_Question_Creator_bot"
            if lang == "ar":
                txt = (
                    "➕ <b>أضف البوت إلى مجموعتك أو قناتك</b>\n"
                    "───────────────────────\n"
                    "1️⃣ اضغط أحد الأزرار أدناه لاختيار مجموعتك أو قناتك.\n"
                    "2️⃣ امنح البوت صلاحية المشرف (نشر وتعديل وحذف الرسائل).\n"
                    "3️⃣ استخدم <code>/groupsettings</code> في المجموعات أو <code>/channelsetup @channel</code> في القنوات للتحكم الكامل!"
                )
                kb = _Mk([
                    [_Btn("👥 إضافة إلى مجموعة", url=f"https://t.me/{bot_user}?startgroup=true")],
                    [_Btn("📢 إضافة إلى قناة (مشرف)", url=f"https://t.me/{bot_user}?startchannel=true&admin=post_messages+edit_messages+delete_messages")],
                    [_Btn("« الرئيسية", callback_data="home")],
                ])
            else:
                txt = (
                    "➕ <b>Add Bot to Your Group or Channel</b>\n"
                    "───────────────────────\n"
                    "1️⃣ Tap one of the buttons below.\n"
                    "2️⃣ Grant administrator permissions (post/edit/delete).\n"
                    "3️⃣ Use <code>/groupsettings</code> in groups or <code>/channelsetup @channel</code> for channels!"
                )
                kb = _Mk([
                    [_Btn("👥 Add to Group", url=f"https://t.me/{bot_user}?startgroup=true")],
                    [_Btn("📢 Add to Channel (Admin)", url=f"https://t.me/{bot_user}?startchannel=true&admin=post_messages+edit_messages+delete_messages")],
                    [_Btn("« Home", callback_data="home")],
                ])
            await safe_edit(query, txt, reply_markup=kb, parse_mode="HTML")
            return

        # Quick Publish Target Switcher
        if data == "panel:targets" and user:
            from telegram import InlineKeyboardButton as _Btn, InlineKeyboardMarkup as _Mk
            from bot.database import list_managed_chats
            cur_s = await get_user_settings(user.id)
            can_manage_all = await has_permission_async(user.id, "chats")
            chats, _ = await list_managed_chats(
                active_only=True,
                limit=10 if can_manage_all else 15,
                offset=0,
            )
            visible_chats = []
            seen_ids = set()
            for ch in chats:
                cid = int(ch["chat_id"])
                if can_manage_all or str(cur_s.default_target or "") == str(cid):
                    visible_chats.append(ch)
                    seen_ids.add(cid)
                    continue
                with contextlib.suppress(Exception):
                    member = await context.bot.get_chat_member(cid, user.id)
                    if getattr(member, "status", "") in {"administrator", "creator"}:
                        visible_chats.append(ch)
                        seen_ids.add(cid)
            rows = [[_Btn(("• هذا الخاص •" if not cur_s.default_target else "هذا الخاص") if lang == "ar" else ("• This Private Chat •" if not cur_s.default_target else "This Private Chat"), callback_data="set_target:private")]]
            if cur_s.default_target and str(cur_s.default_target).lstrip("-").isdigit():
                cur_cid = int(cur_s.default_target)
                if cur_cid not in seen_ids:
                    cur_lbl = str(cur_s.default_target_title or cur_cid)[:24]
                    rows.append([_Btn(f"• 📌 {cur_lbl} •", callback_data=f"set_target:{cur_cid}")])
            for ch in visible_chats:
                cid = int(ch["chat_id"])
                ctype = str(ch.get("chat_type") or "group").lower()
                icon = "📢" if ctype == "channel" else "👥"
                title = str(ch.get("title") or cid)[:24]
                selected = str(cur_s.default_target or "") == str(cid)
                rows.append([_Btn(f"• {icon} {title} •" if selected else f"{icon} {title}", callback_data=f"set_target:{cid}")])
            rows.append([_Btn("« الإعدادات" if lang == "ar" else "« Settings", callback_data="panel:settings")])
            txt = (
                "📢 <b>اختر هدف النشر الافتراضي للأسئلة:</b>\n<i>لإضافة قناة/مجموعة أخرى استخدم <code>/setchannel @channel</code> أو <code>/publishhere</code> داخلها.</i>"
                if lang == "ar"
                else "📢 <b>Select Default Publishing Target:</b>\n<i>To link another chat, use <code>/setchannel @channel</code> or <code>/publishhere</code> inside it.</i>"
            )
            await safe_edit(query, txt, reply_markup=_Mk(rows), parse_mode="HTML")
            return

        if data.startswith("set_target:") and user:
            val = data.split(":", 1)[1]
            if val == "private":
                await update_user_settings(user.id, default_target=None, default_target_title="")
            elif val.lstrip("-").isdigit():
                cid = int(val)
                authorized = await has_permission_async(user.id, "chats")
                if not authorized:
                    with contextlib.suppress(Exception):
                        member = await context.bot.get_chat_member(cid, user.id)
                        authorized = getattr(member, "status", "") in {"administrator", "creator"}
                if not authorized:
                    await answer_once(
                        "⛔ يجب أن تكون مشرفاً في هذه المحادثة لتحديدها كهدف نشر."
                        if lang == "ar"
                        else "⛔ You must be an administrator of that chat to set it as your publish target.",
                        show_alert=True,
                    )
                    return
                from bot.database import get_group_settings
                gcfg = await get_group_settings(cid)
                await update_user_settings(user.id, default_target=cid, default_target_title=gcfg.get("title") or str(cid))
            await answer_once("✅ تم حفظ الإعداد" if lang == "ar" else "✅ Setting saved", show_alert=False)
            await edit_panel(query, user.id, lang, "settings")
            return

        # Quiz Bank Management
        if (data.startswith("bank:") or data.startswith("bank_cat:") or data.startswith("bank_del:")) and user:
            answered = await handle_bank_callback(query, user.id, lang, data)
            return

        # Group Settings & Actions
        if (data.startswith("grp:") or data.startswith("grp_act:")) and user:
            answered = await handle_group_callback(query, chat, user.id, lang, data, context)
            return

        # Navigation & Home
        if data in {"home", "start"}:
            from bot.core.middleware import is_admin_async
            admin_flag = await is_admin_async(user.id) if user else False
            await safe_edit(query, get_text("start", lang), reply_markup=build_main_keyboard(lang, is_admin_user=admin_flag), parse_mode=None)
            return
        if data == "help":
            await safe_edit(query, get_text("help", lang), reply_markup=build_main_keyboard(lang), parse_mode=None)
            return
        if data == "examples":
            await safe_edit(query, f"{get_text('examples', lang)}\n\n{get_text('free_ai_help', lang)}", reply_markup=build_main_keyboard(lang), parse_mode=None)
            return
        if data == "cmd:create":
            await create_handler(update, context)
            return
        if data == "wiz:cancel" and user:
            await cancel_wizard_async(user.id)
            text = "❌ تم إلغاء إنشاء السؤال بنجاح." if lang == "ar" else "❌ Question creation canceled."
            await safe_edit(query, text, reply_markup=build_main_keyboard(lang), parse_mode=None)
            return
        if data.startswith("wiz_ans:") and user:
            wizard = await get_wizard_async(user.id)
            if not wizard:
                await answer_once("انتهت جلسة إنشاء السؤال أو تم إلغاؤها." if lang == "ar" else "Wizard expired or canceled.", show_alert=True)
                return
            idx = int(data.split(":")[1])
            wizard.correct_option = max(0, min(len(wizard.options) - 1, idx)) if wizard.options else 0
            wizard.step = "explanation"
            await save_wizard_async(wizard)
            letter = chr(65 + wizard.correct_option)
            chosen_text = wizard.options[wizard.correct_option] if wizard.correct_option < len(wizard.options) else ""
            if lang == "ar":
                prompt = (
                    "💡 <b>إضافة تفسير أو شرح تعليمي (اختياري)</b>\n"
                    "───────────────────────\n"
                    f"✅ تم تحديد الإجابة الصحيحة: <b>{letter}) {esc(chosen_text)}</b>\n\n"
                    "أرسل الآن نص <b>الشرح أو التفسير</b>، أو اختر النشر الفوري / الحفظ في البنك فقط:"
                )
            else:
                prompt = (
                    "💡 <b>Add Educational Explanation (Optional)</b>\n"
                    "───────────────────────\n"
                    f"✅ Correct choice selected: <b>{letter}) {esc(chosen_text)}</b>\n\n"
                    "Send the <b>explanation text</b> now, or choose Publish Now / Save to Bank Only:"
                )
            await safe_edit(query, prompt, reply_markup=build_wizard_confirm_keyboard(lang), parse_mode="HTML")
            return
        if data in {"wiz:skip_explanation", "wiz:save_only"} and user and query.message:
            wizard = await get_wizard_async(user.id)
            if not wizard:
                await answer_once("انتهت جلسة إنشاء السؤال." if lang == "ar" else "Wizard session expired.", show_alert=True)
                return
            wizard.explanation = ""
            await finish_wizard_and_publish(wizard, query.message, context, save_only=(data == "wiz:save_only"))
            return
        if data == "cmd:exam":
            await exam_handler(update, context)
            return
        if data.startswith("exam_start:") and user and chat and query.message:
            parts = data.split(":", 3)
            source = parts[1] if len(parts) > 1 else "auto"
            count = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 10
            category = parts[3] if len(parts) > 3 else ""
            await launch_exam_for_user(
                target_msg=query.message,
                user_id=user.id,
                chat_id=chat.id,
                lang=lang,
                source=source,
                count=count,
                category=category,
            )
            return
        if data == "cmd:leaderboard":
            await leaderboard_handler(update, context)
            return
        if data == "cmd:format":
            await format_handler(update, context)
            return
        if data in {"tools", "study", "providers", "freemodels", "fun"} and user:
            await edit_panel(query, user.id, lang, data)
            return

        # Free AI shortcut
        if data == "freeai" and user:
            provider, model = select_free_ai_profile()
            updated = await update_user_settings(user.id, ai_provider=provider, ai_model=model, ai_enabled=True)
            await answer_once("✅ تم حفظ الإعداد" if lang == "ar" else "✅ Setting saved", show_alert=False)
            await safe_edit(query, build_ai_status_text(updated, lang), reply_markup=build_ai_status_keyboard(lang, updated), parse_mode=None)
            return

        # Panels
        if data == "settings" or data.startswith("panel:"):
            panel = "settings" if data == "settings" else data.split(":", 1)[1]
            if user:
                await edit_panel(query, user.id, lang, panel)
            return

        # Toggles
        if data.startswith("toggle:") and user:
            action = data.split(":", 1)[1]
            settings = await get_user_settings(user.id)
            if action == "ai":
                await update_user_settings(user.id, ai_enabled=not settings.ai_enabled)
            elif action == "delete":
                await update_user_settings(user.id, delete_source=not settings.delete_source)
            elif action == "explain":
                await update_user_settings(user.id, show_explanation=not settings.show_explanation)
            elif action == "exam_explain":
                await update_user_settings(user.id, exam_instant_explain=not settings.exam_instant_explain)
            elif action == "confirm":
                await update_user_settings(user.id, confirmation_message=not settings.confirmation_message)
            elif action == "fun":
                await update_user_settings(user.id, fun_breaks=not settings.fun_breaks)

            await answer_once("✅ تم حفظ الإعداد" if lang == "ar" else "✅ Setting saved", show_alert=False)
            await edit_panel(query, user.id, lang, "fun" if action == "fun" else "settings")
            return

        # Set parameters
        if data.startswith("set:") and user:
            parts = data.split(":", 2)
            if len(parts) == 3:
                _, kind, value = parts
                save_msg = "✅ تم الحفظ" if lang == "ar" else "✅ Saved"
                if kind == "language" and value in {"auto", "ar", "en"}:
                    await update_user_settings(user.id, preferred_language=value)
                    new_lang = await resolve_user_lang(user.id, getattr(user, "language_code", None), "")
                    await answer_once("✅ تم الحفظ" if new_lang == "ar" else "✅ Saved", show_alert=False)
                    await edit_panel(query, user.id, new_lang, "language")
                    return
                if kind == "delivery" and value in {"fast", "rich"}:
                    await update_user_settings(user.id, delivery_mode=value)
                    await answer_once(save_msg, show_alert=False)
                    await edit_panel(query, user.id, lang, "delivery")
                    return
                if kind == "share" and value in {"telegram", "web", "both"}:
                    await update_user_settings(user.id, share_mode=value)
                    await answer_once(save_msg, show_alert=False)
                    await edit_panel(query, user.id, lang, "share")
                    return
                if kind == "count" and value.isdigit():
                    await update_user_settings(user.id, ai_count=max(1, min(10, int(value))))
                    await answer_once(save_msg, show_alert=False)
                    await edit_panel(query, user.id, lang, "count")
                    return
                if kind == "provider":
                    provider = resolve_ai_provider_choice(value)
                    if provider:
                        cur = await get_user_settings(user.id)
                        sugg_model = AI_PROVIDER_CATALOG.get(provider, {}).get("default_model", "") or cur.ai_model
                        if provider == "ollama" and (not sugg_model or sugg_model == OPENAI_MODEL):
                            sugg_model = "qwen2.5:14b-instruct"
                        await update_user_settings(user.id, ai_provider=provider, ai_model=sugg_model, ai_enabled=True)
                        await answer_once(save_msg, show_alert=False)
                        await edit_panel(query, user.id, lang, "providers")
                    return
                if kind == "freemodel":
                    model = normalize_free_model(value)
                    if model:
                        await update_user_settings(user.id, ai_provider="ollama", ai_model=model, ai_enabled=True)
                        await answer_once(save_msg, show_alert=False)
                        await edit_panel(query, user.id, lang, "freemodels")
                    return
                if kind in {"tool", "studytool"}:
                    tool = resolve_ai_tool_choice(value)
                    if tool:
                        await update_user_settings(user.id, ai_tool_mode=tool)
                        await answer_once(save_msg, show_alert=False)
                        await edit_panel(query, user.id, lang, "study" if kind == "studytool" else "tools")
                    return
                if kind == "funstyle":
                    await update_user_settings(user.id, fun_style=normalize_fun_style(value))
                    await answer_once(save_msg, show_alert=False)
                    await edit_panel(query, user.id, lang, "fun")
                    return
                if kind == "funrate" and value.isdigit():
                    await update_user_settings(user.id, fun_interval=max(1, min(30, int(value))))
                    await answer_once(save_msg, show_alert=False)
                    await edit_panel(query, user.id, lang, "fun")
                    return
                if kind == "difficulty" and value in {"easy", "medium", "hard"}:
                    await update_user_settings(user.id, difficulty=value)
                    await answer_once(save_msg, show_alert=False)
                    await edit_panel(query, user.id, lang, "difficulty")
                    return

        # Stats
        if data == "stats" and user:
            be = await DB.backend()
            settings = await get_user_settings(user.id)
            user_row = await be.fetchone("SELECT sent FROM user_stats WHERE user_id=?", (user.id,))
            total_row = await be.fetchone("SELECT COALESCE(SUM(sent), 0) AS sent FROM target_stats")
            text = get_text(
                "stats",
                lang,
                private_count=user_row["sent"] if user_row else 0,
                total_targets=total_row["sent"] if total_row else 0,
                target=format_target_label(settings.default_target, settings.default_target_title, lang),
            )
            await safe_edit(query, text, reply_markup=build_main_keyboard(lang), parse_mode=None)
            return

        # Repost quiz
        if data.startswith("repost:") and query.message:
            quiz_id = data.split(":", 1)[1]
            quiz = await fetch_quiz(quiz_id)
            if quiz is None:
                await answer_once(get_text("quiz_missing", lang), show_alert=True)
                return
            question, options, correct_option, explanation, owner_user_id = quiz
            try:
                owner_settings = await get_user_settings(owner_user_id) if owner_user_id else None
                target = owner_settings.default_target if owner_settings and owner_settings.default_target else query.message.chat.id
                await enqueue_quiz_items(
                    target=target,
                    quizzes=[(question, options, correct_option, explanation)],
                    context=context,
                    owner_user_id=owner_user_id or (user.id if user else 0),
                    lang=lang,
                    source_chat_id=None,
                    source_message_id=None,
                    delete_source=False,
                )
                await answer_once(get_text("quiz_loaded", lang), show_alert=False)
            except asyncio.QueueFull:
                await answer_once(get_text("queue_full", lang), show_alert=True)
            return

        # Explain popup/message
        if data.startswith("explain:") and query.message:
            quiz_id = data.split(":", 1)[1]
            quiz = await fetch_quiz(quiz_id)
            if quiz is None:
                await answer_once(get_text("quiz_missing", lang), show_alert=True)
                return
            explanation = quiz[3]
            if not explanation:
                await answer_once(get_text("explanation_missing", lang), show_alert=True)
                return
            await safe_reply(
                query.message,
                f"💡 <b>{'التفسير' if lang == 'ar' else 'Explanation'}:</b>\n\n{esc(explanation)}",
                parse_mode="HTML",
            )
            return

        # Export formats
        if data.startswith("export:") and user and query.message:
            fmt = data.split(":", 1)[1]
            quizzes = await fetch_user_quizzes(None if await is_admin_async(user.id) else user.id, limit=500)
            if not quizzes:
                await answer_once(get_text("export_empty", lang), show_alert=True)
                return
            filename, data_bytes = create_export_file(quizzes, fmt)
            file_obj = io.BytesIO(data_bytes)
            file_obj.name = filename
            caption = get_text("export_success", lang, count=len(quizzes))
            with contextlib.suppress(Exception):
                await query.message.reply_document(document=file_obj, caption=caption)
            return

        # Interactive Exam (persisted in DB)
        if data.startswith("exam_ans:") and user and chat and query.message:
            session = await get_exam_async(user.id, chat.id)
            if not session:
                await answer_once("انتهى الاختبار أو انتهت صلاحيته." if lang == "ar" else "Exam expired or finished.", show_alert=True)
                return
            parts = data.split(":")
            if len(parts) != 3:
                return
            q_idx = int(parts[1])
            chosen_opt = int(parts[2])
            if q_idx != session.current_index:
                return

            cur_quiz = session.quizzes[q_idx]
            opts = cur_quiz.get("options") or []
            correct_idx = int(cur_quiz.get("correct_option", 0) or 0)
            is_correct = chosen_opt == correct_idx
            if is_correct:
                session.correct_count += 1
                session.streak += 1
                session.best_streak = max(session.best_streak, session.streak)
                streak_note = f" 🔥{session.streak}" if session.streak >= 2 else ""
                feedback_note = (f"✅ إجابة صحيحة!{streak_note}" if session.lang == "ar" else f"✅ Correct!{streak_note}")
            else:
                session.streak = 0
                correct_label = chr(65 + correct_idx)
                correct_text = str(opts[correct_idx]) if 0 <= correct_idx < len(opts) else ""
                session.wrong_items.append({
                    "question": cur_quiz.get("question", ""),
                    "correct": f"{correct_label}) {correct_text}",
                    "explanation": cur_quiz.get("explanation", ""),
                })
                feedback_note = f"❌ خطأ! الصحيح: {correct_label}" if session.lang == "ar" else f"❌ Wrong! Correct: {correct_label}"
            session.answers_history.append(is_correct)

            await answer_once(feedback_note[:190], show_alert=False)

            session.current_index += 1
            if session.current_index >= len(session.quizzes):
                await save_exam_async(session)
                summary = await finish_exam_async(user.id, chat.id)
                if summary:
                    with contextlib.suppress(Exception):
                        await save_exam_result(
                            user_id=user.id,
                            chat_id=chat.id,
                            user_name=user.full_name or getattr(user, "username", "") or "Anonymous",
                            score=summary["correct"],
                            total=summary["total"],
                            percentage=summary["score"],
                            duration=summary.get("duration", 0),
                        )
                    bar_display = f"\n\n📊 <b>{'سجل الإجابات' if session.lang == 'ar' else 'Answers'}:</b> [{summary.get('progress_bar', '')}]" if summary.get("progress_bar") else ""
                    streak_display = f"\n🔥 <b>{'أطول سلسلة صحيحة' if session.lang == 'ar' else 'Best Streak'}:</b> {summary.get('best_streak', 0)}" if summary.get("best_streak", 0) >= 2 else ""
                    review_lines = []
                    for i, w in enumerate(summary.get("wrong_items", [])[:5], start=1):
                        line = f"<b>{i}.</b> {esc(w['question'][:80])}\n   ✅ {esc(w['correct'])}"
                        if w.get("explanation"):
                            line += f"\n   💡 <i>{esc(w['explanation'][:100])}</i>"
                        review_lines.append(line)
                    review_block = ""
                    if review_lines:
                        review_block = f"\n\n<b>{esc(get_text('exam_review_header', session.lang))}</b>\n" + "\n".join(review_lines)

                    result_text = (
                        esc(
                            get_text(
                                "exam_finished",
                                session.lang,
                                total=summary["total"],
                                correct=summary["correct"],
                                wrong=summary["wrong"],
                                score=summary["score"],
                                feedback=summary["feedback"],
                            ).replace("*", "")
                        )
                        + bar_display
                        + streak_display
                        + review_block
                    )
                    await safe_edit(query, result_text, reply_markup=build_main_keyboard(session.lang), parse_mode="HTML")
                return

            await save_exam_async(session)
            next_idx = session.current_index
            next_quiz = session.quizzes[next_idx]
            keyboard = build_exam_question_keyboard(next_quiz["options"], next_idx, len(session.quizzes), session.lang)
            bar = generate_progress_bar(session.answers_history, len(session.quizzes))
            expl_hint = ""
            if not is_correct and session.instant_explain and cur_quiz.get("explanation"):
                expl_hint = f"💡 <i>{esc(cur_quiz['explanation'][:140])}</i>\n\n"
            header = (
                f"🎯 <b>السؤال {next_idx + 1} من {len(session.quizzes)}</b> [{bar}]"
                if session.lang == "ar"
                else f"🎯 <b>Question {next_idx + 1} of {len(session.quizzes)}</b> [{bar}]"
            )
            next_text = f"{expl_hint}{header}\n───────────────────────\n\n{esc(next_quiz['question'])}"
            await safe_edit(query, next_text, reply_markup=keyboard, parse_mode="HTML")
            return

        if data == "exam_quit" and user and chat:
            await finish_exam_async(user.id, chat.id)
            await safe_edit(query, "❌ تم إنهاء الاختبار." if lang == "ar" else "❌ Exam terminated.", reply_markup=build_main_keyboard(lang), parse_mode=None)
            return

        await answer_once(get_text("unsupported", lang), show_alert=True)
    finally:
        if not answered:
            with contextlib.suppress(Exception):
                await query.answer()
