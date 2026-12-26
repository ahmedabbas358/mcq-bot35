"""
Main Telegram Bot Application Builder, lifecycle hooks, global error handler, and runner.
Supports both serverless webhook mode (Vercel) and long-polling mode cleanly.
"""

import asyncio
import contextlib
import logging
import os

try:
    from telegram import (
        BotCommand,
        BotCommandScopeAllGroupChats,
        BotCommandScopeChat,
        BotCommandScopeDefault,
        Update,
    )
    from telegram.ext import (
        ApplicationBuilder,
        CallbackQueryHandler,
        ChatMemberHandler,
        CommandHandler,
        InlineQueryHandler,
        MessageHandler,
        PollAnswerHandler,
        TypeHandler,
        filters,
    )
except ImportError:
    BotCommand = None
    BotCommandScopeAllGroupChats = None
    BotCommandScopeChat = None
    BotCommandScopeDefault = None
    Update = None
    ApplicationBuilder = None
    CallbackQueryHandler = None
    ChatMemberHandler = None
    CommandHandler = None
    InlineQueryHandler = None
    MessageHandler = None
    PollAnswerHandler = None
    TypeHandler = None
    filters = None

from bot.config import (
    BOT_VERSION,
    CONCURRENT_UPDATES,
    ENABLE_WEB_PREVIEW,
    GLOBAL_SEND_LIMIT,
    LONG_POLL_TIMEOUT,
    OWNER_USER_IDS,
    get_bot_token,
)
from bot.core.middleware import track_activity_middleware
from bot.database import DB, init_db, list_bot_admins, log_audit_event, run_maintenance_cleanup
from bot.handlers import (
    addadmin_handler,
    admin_handler,
    admins_handler,
    ai_handler,
    aidiag_handler,
    ask_handler,
    backup_handler,
    ban_handler,
    bank_handler,
    broadcast_handler,
    callback_query_handler,
    channelsetup_handler,
    clearchannel_handler,
    controls_handler,
    create_handler,
    deladmin_handler,
    delivery_handler,
    difficulty_handler,
    exam_handler,
    examples_handler,
    export_handler,
    forcesub_handler,
    format_handler,
    freeai_handler,
    freemodel_handler,
    freemodels_handler,
    funmode_handler,
    funrate_handler,
    funstyle_handler,
    group_menu_handler,
    group_settings_handler,
    group_stats_handler,
    handle_admin_media_input,
    handle_channel_post,
    handle_document,
    handle_my_chat_member,
    handle_poll_answer,
    handle_poll_message,
    handle_text,
    health_handler,
    help_handler,
    inline_query_handler,
    language_handler,
    leaderboard_handler,
    maintenance_handler,
    menu_handler,
    mystats_handler,
    provider_handler,
    providers_handler,
    publish_handler,
    publishhere_handler,
    quiz_drop_handler,
    quizify_handler,
    search_handler,
    setchannel_handler,
    setcount_handler,
    setmodel_handler,
    setquota_handler,
    settings_handler,
    sharemode_handler,
    specialty_handler,
    start_handler,
    stats_handler,
    study_handler,
    toggleai_handler,
    toggleconfirm_handler,
    toggledelete_handler,
    toggleexplain_handler,
    tool_handler,
    tools_handler,
    unban_handler,
    userinfo_handler,
    vip_handler,
    webhookinfo_handler,
)
from bot.utils.helpers import log_memory_usage
from bot.utils.queue_manager import sender_tasks
from bot.web.app import keep_alive

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


async def register_bot_commands(bot) -> None:
    """Register native Arabic, English, Group, and Owner private Telegram command menus."""
    if BotCommand is None or bot is None:
        return
    with contextlib.suppress(Exception):
        commands_ar = [
            BotCommand("start", "فتح القائمة الرئيسية التفاعلية"),
            BotCommand("create", "إنشاء سؤال اختيار من متعدد خطوة بخطوة"),
            BotCommand("exam", "بدء اختبار تفاعلي فوري"),
            BotCommand("quiz", "إسقاط أسئلة عشوائية فوراً"),
            BotCommand("bank", "تصفح وإدارة بنك الأسئلة"),
            BotCommand("ai", "توليد أسئلة بالذكاء الاصطناعي"),
            BotCommand("study", "إنشاء حزمة مذاكرة وبطاقات استذكار"),
            BotCommand("quizify", "تحويل نص أو مقال إلى أسئلة"),
            BotCommand("leaderboard", "لوحة الشرف لأعلى الدرجات"),
            BotCommand("groupstats", "إحصائيات المجموعة وأبطالها"),
            BotCommand("export", "تصدير بنك الأسئلة (Excel/Moodle/Anki)"),
            BotCommand("search", "البحث في بنك الأسئلة"),
            BotCommand("mystats", "بطاقة إنجازاتي وسجل أدائي"),
            BotCommand("format", "نموذج كتابة وتنسيق الأسئلة"),
            BotCommand("difficulty", "تحديد مستوى الصعوبة"),
            BotCommand("groupsettings", "إعدادات المجموعة (للمشرفين)"),
            BotCommand("settings", "لوحة التحكم والإعدادات"),
            BotCommand("stats", "إحصائيات الأسئلة والقنوات"),
            BotCommand("help", "دليل المساعدة والتعليمات"),
        ]
        await bot.set_my_commands(commands_ar, scope=BotCommandScopeDefault(), language_code="ar")

        commands_en = [
            BotCommand("start", "Open Main Interactive Menu"),
            BotCommand("create", "Step-by-step Question Builder"),
            BotCommand("exam", "Start Interactive Quiz Exam"),
            BotCommand("quiz", "Drop Random Quizzes"),
            BotCommand("bank", "Browse & Manage Quiz Bank"),
            BotCommand("ai", "Generate MCQs with AI"),
            BotCommand("study", "Generate Study Pack & Flashcards"),
            BotCommand("quizify", "Convert Text to MCQs"),
            BotCommand("leaderboard", "View Top Scores Leaderboard"),
            BotCommand("groupstats", "Live Group Analytics"),
            BotCommand("export", "Export Quizzes (Excel/Moodle/Anki)"),
            BotCommand("search", "Search Quiz Bank"),
            BotCommand("mystats", "My Performance Report Card"),
            BotCommand("format", "Copyable Question Template"),
            BotCommand("difficulty", "Set AI Difficulty Level"),
            BotCommand("groupsettings", "Group Settings (Admins)"),
            BotCommand("settings", "Settings Dashboard"),
            BotCommand("stats", "Usage Statistics"),
            BotCommand("help", "Help & Usage Guide"),
        ]
        await bot.set_my_commands(commands_en, scope=BotCommandScopeDefault())

        if BotCommandScopeAllGroupChats is not None:
            group_cmds = [
                BotCommand("groupmenu", "قائمة المجموعة السريعة / Group Hub"),
                BotCommand("quiz", "إسقاط أسئلة عشوائية / Drop Quizzes"),
                BotCommand("exam", "اختبار تفاعلي / Interactive Exam"),
                BotCommand("leaderboard", "أبطال المجموعة / Champions"),
                BotCommand("groupstats", "إحصائيات المجموعة / Analytics"),
                BotCommand("groupsettings", "إعدادات المجموعة / Settings"),
                BotCommand("format", "نموذج الأسئلة / Format"),
                BotCommand("help", "المساعدة / Help"),
            ]
            with contextlib.suppress(Exception):
                await bot.set_my_commands(group_cmds, scope=BotCommandScopeAllGroupChats())

        if BotCommandScopeChat is not None:
            owner_cmds = [
                BotCommand("admin", "لوحة القيادة والتحكم الشاملة"),
                BotCommand("publish", "نشر أسئلة مباشرة إلى قناة/مجموعة"),
                BotCommand("channelsetup", "إعداد قناة أو مجموعة عن بُعد"),
                BotCommand("broadcast", "استوديو الإشعارات والبث والمعاينة"),
                BotCommand("userinfo", "عرض ملف مستخدم تفصيلي"),
                BotCommand("backup", "نسخة احتياطية كاملة JSON"),
                BotCommand("forcesub", "إدارة قناة الاشتراك الإجباري"),
                BotCommand("addadmin", "إضافة مشرف إضافي بصلاحيات"),
                BotCommand("deladmin", "إزالة مشرف إضافي"),
                BotCommand("admins", "عرض المالك والمشرفين وصلاحياتهم"),
                BotCommand("ban", "حظر مستخدم"),
                BotCommand("unban", "رفع الحظر"),
                BotCommand("vip", "إدارة عضوية VIP"),
                BotCommand("maintenance", "تبديل وضع الصيانة"),
                BotCommand("setquota", "ضبط حصة الذكاء اليومية"),
                BotCommand("webhookinfo", "حالة الصحة والويبهوك"),
                BotCommand("start", "القائمة الرئيسية"),
                BotCommand("bank", "بنك الأسئلة"),
            ]
            for oid in OWNER_USER_IDS:
                with contextlib.suppress(Exception):
                    await bot.set_my_commands(owner_cmds, scope=BotCommandScopeChat(chat_id=oid))

            with contextlib.suppress(Exception):
                dyn_admins = await list_bot_admins()
                for adm in dyn_admins:
                    uid = int(adm.get("user_id") or 0)
                    if not uid or uid in OWNER_USER_IDS:
                        continue
                    perms = set(adm.get("permissions") or [])
                    adm_cmds = [
                        BotCommand("admin", "لوحة الإدارة (حسب صلاحياتك)"),
                        BotCommand("start", "القائمة الرئيسية"),
                    ]
                    if "chats" in perms:
                        adm_cmds.extend([
                            BotCommand("publish", "نشر أسئلة إلى قناة/مجموعة"),
                            BotCommand("channelsetup", "إعداد قناة أو مجموعة"),
                        ])
                    if "broadcast" in perms:
                        adm_cmds.append(BotCommand("broadcast", "استوديو الإشعارات والمعاينة"))
                    if "users" in perms:
                        adm_cmds.extend([
                            BotCommand("userinfo", "ملف مستخدم"),
                            BotCommand("ban", "حظر مستخدم"),
                            BotCommand("unban", "رفع الحظر"),
                            BotCommand("vip", "عضوية VIP"),
                        ])
                    if "bank" in perms:
                        adm_cmds.extend([
                            BotCommand("backup", "نسخة احتياطية JSON"),
                            BotCommand("bank", "بنك الأسئلة"),
                        ])
                    if "system" in perms:
                        adm_cmds.extend([
                            BotCommand("forcesub", "الاشتراك الإجباري"),
                            BotCommand("maintenance", "وضع الصيانة"),
                            BotCommand("setquota", "حصة الذكاء اليومية"),
                            BotCommand("webhookinfo", "حالة الصحة والويبهوك"),
                        ])
                    with contextlib.suppress(Exception):
                        await bot.set_my_commands(adm_cmds[:100], scope=BotCommandScopeChat(chat_id=uid))

        logger.info("Native Telegram bot command menus registered successfully")


async def schedule_cleanup() -> None:
    """Daily cleanup loop for polling mode (webhook mode uses Vercel Cron)."""
    while True:
        await asyncio.sleep(86400)
        try:
            await run_maintenance_cleanup()
            log_memory_usage()
            logger.info("Daily cleanup completed successfully")
        except Exception as exc:
            logger.exception("Cleanup task error: %s", exc)


async def error_handler(update: object, context) -> None:
    """Global Telegram error handler logging uncaught exceptions cleanly."""
    err = getattr(context, "error", None)
    logger.exception("Unhandled Telegram error: %s", err)
    with contextlib.suppress(Exception):
        user = getattr(update, "effective_user", None)
        uid = int(getattr(user, "id", 0) or 0)
        await log_audit_event("ERROR", "telegram_handler_error", user_id=uid, details=str(err)[:500])


async def post_init(application) -> None:
    """Initialize DB schema, command menus, and background cleanup (polling mode only)."""
    await init_db()
    me = await application.bot.get_me()
    application.bot_data["bot_username"] = me.username or ""
    application.bot_data["bot_id"] = me.id
    await register_bot_commands(application.bot)
    application.create_task(schedule_cleanup())
    logger.info("Bot v%s initialized as @%s (ID: %s)", BOT_VERSION, me.username, me.id)


async def on_shutdown(application) -> None:
    """Graceful cancellation of queue workers and closing DB pool."""
    logger.info("Shutting down bot gracefully...")
    all_tasks = [task for tasks in sender_tasks.values() for task in tasks]
    for task in all_tasks:
        task.cancel()
    if all_tasks:
        await asyncio.gather(*all_tasks, return_exceptions=True)
    await DB.close()
    logger.info("Shutdown completed successfully")


def build_application(for_webhook: bool = False):
    """Build and configure the Telegram Application for webhook (Vercel) or polling mode."""
    if ApplicationBuilder is None:
        raise RuntimeError("python-telegram-bot is missing. Please run: pip install -r requirements.txt")

    token = get_bot_token()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is missing!")

    builder = ApplicationBuilder().token(token)
    if not for_webhook:
        builder = builder.post_init(post_init)
        if hasattr(builder, "post_shutdown"):
            builder = builder.post_shutdown(on_shutdown)
    else:
        # Serverless webhook calls process_update directly without Updater polling
        if hasattr(builder, "updater"):
            builder = builder.updater(None)

    if hasattr(builder, "concurrent_updates"):
        builder = builder.concurrent_updates(CONCURRENT_UPDATES)
    if hasattr(builder, "connection_pool_size"):
        builder = builder.connection_pool_size(max(GLOBAL_SEND_LIMIT, CONCURRENT_UPDATES * 2))
    if hasattr(builder, "pool_timeout"):
        builder = builder.pool_timeout(60.0)
    if hasattr(builder, "connect_timeout"):
        builder = builder.connect_timeout(30.0)
    if hasattr(builder, "read_timeout"):
        builder = builder.read_timeout(float(LONG_POLL_TIMEOUT + 5))
    if hasattr(builder, "write_timeout"):
        builder = builder.write_timeout(60.0)
    app = builder.build()

    # Global Activity Tracking (runs before all handlers without blocking them)
    if TypeHandler is not None and Update is not None:
        app.add_handler(TypeHandler(Update, track_activity_middleware), group=-1)

    # Core Navigation & Info Commands
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("help", help_handler))
    app.add_handler(CommandHandler("menu", menu_handler))
    app.add_handler(CommandHandler("stats", stats_handler))
    app.add_handler(CommandHandler(["settings", "controls"], settings_handler))
    app.add_handler(CommandHandler("health", health_handler))
    app.add_handler(CommandHandler("examples", examples_handler))

    # Channel & Target Configuration
    app.add_handler(CommandHandler("setchannel", setchannel_handler))
    app.add_handler(CommandHandler("publishhere", publishhere_handler))
    app.add_handler(CommandHandler("clearchannel", clearchannel_handler))
    app.add_handler(CommandHandler("toggledelete", toggledelete_handler))
    app.add_handler(CommandHandler("groupsettings", group_settings_handler))

    # AI Configuration & Profiles
    app.add_handler(CommandHandler("toggleai", toggleai_handler))
    app.add_handler(CommandHandler("setmodel", setmodel_handler))
    app.add_handler(CommandHandler("providers", providers_handler))
    app.add_handler(CommandHandler("provider", provider_handler))
    app.add_handler(CommandHandler("freeai", freeai_handler))
    app.add_handler(CommandHandler("aidiag", aidiag_handler))
    app.add_handler(CommandHandler("freemodels", freemodels_handler))
    app.add_handler(CommandHandler("freemodel", freemodel_handler))
    app.add_handler(CommandHandler("setcount", setcount_handler))
    app.add_handler(CommandHandler(["difficulty", "level"], difficulty_handler))

    # User Preferences
    app.add_handler(CommandHandler(["language", "lang"], language_handler))
    app.add_handler(CommandHandler("specialty", specialty_handler))
    app.add_handler(CommandHandler("delivery", delivery_handler))
    app.add_handler(CommandHandler("sharemode", sharemode_handler))
    app.add_handler(CommandHandler("toggleexplain", toggleexplain_handler))
    app.add_handler(CommandHandler("toggleconfirm", toggleconfirm_handler))

    # Study Tools & AI Generation
    app.add_handler(CommandHandler("tools", tools_handler))
    app.add_handler(CommandHandler("tool", tool_handler))
    app.add_handler(CommandHandler("ask", ask_handler))
    app.add_handler(CommandHandler("study", study_handler))
    app.add_handler(CommandHandler("ai", ai_handler))
    app.add_handler(CommandHandler("quizify", quizify_handler))

    # Fun Breaks
    app.add_handler(CommandHandler("funmode", funmode_handler))
    app.add_handler(CommandHandler("funrate", funrate_handler))
    app.add_handler(CommandHandler("funstyle", funstyle_handler))

    # Quiz Bank, Export, Exam, Format, Groups & Leaderboard
    app.add_handler(CommandHandler(["create", "new"], create_handler))
    app.add_handler(CommandHandler(["bank", "myquizzes"], bank_handler))
    app.add_handler(CommandHandler("groupmenu", group_menu_handler))
    app.add_handler(CommandHandler(["quiz", "drop"], quiz_drop_handler))
    app.add_handler(CommandHandler("groupstats", group_stats_handler))
    app.add_handler(CommandHandler("search", search_handler))
    app.add_handler(CommandHandler(["mystats", "my_stats"], mystats_handler))
    app.add_handler(CommandHandler("export", export_handler))
    app.add_handler(CommandHandler(["exam", "test"], exam_handler))
    app.add_handler(CommandHandler(["leaderboard", "top"], leaderboard_handler))
    app.add_handler(CommandHandler("format", format_handler))

    # Admin Management Commands
    app.add_handler(CommandHandler("admin", admin_handler))
    app.add_handler(CommandHandler("addadmin", addadmin_handler))
    app.add_handler(CommandHandler("deladmin", deladmin_handler))
    app.add_handler(CommandHandler("admins", admins_handler))
    app.add_handler(CommandHandler("userinfo", userinfo_handler))
    app.add_handler(CommandHandler("forcesub", forcesub_handler))
    app.add_handler(CommandHandler("publish", publish_handler))
    app.add_handler(CommandHandler("channelsetup", channelsetup_handler))
    app.add_handler(CommandHandler("backup", backup_handler))
    app.add_handler(CommandHandler("ban", ban_handler))
    app.add_handler(CommandHandler("unban", unban_handler))
    app.add_handler(CommandHandler("vip", vip_handler))
    app.add_handler(CommandHandler("maintenance", maintenance_handler))
    app.add_handler(CommandHandler("setquota", setquota_handler))
    app.add_handler(CommandHandler("broadcast", broadcast_handler))
    app.add_handler(CommandHandler("webhookinfo", webhookinfo_handler))

    # Lifecycle & Live Poll Scoring
    if ChatMemberHandler is not None:
        app.add_handler(ChatMemberHandler(handle_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    if PollAnswerHandler is not None:
        app.add_handler(PollAnswerHandler(handle_poll_answer))

    # Inline Query & Callbacks
    if InlineQueryHandler is not None:
        app.add_handler(InlineQueryHandler(inline_query_handler))
    app.add_handler(CallbackQueryHandler(callback_query_handler))

    # Channel Posts & Channel Documents
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & filters.ChatType.CHANNEL & (filters.TEXT | filters.Caption), handle_channel_post))
    app.add_handler(MessageHandler(filters.UpdateType.EDITED_CHANNEL_POST & filters.ChatType.CHANNEL & (filters.TEXT | filters.Caption), handle_channel_post))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & filters.ChatType.CHANNEL & filters.Document.ALL, handle_document))

    # Native Quiz Poll Capture
    if hasattr(filters, "POLL"):
        app.add_handler(MessageHandler(filters.POLL, handle_poll_message))

    # File / Document Uploads (.txt, .md, .csv, .json, .gift, .docx)
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))

    # Private media capture for Admin Broadcast Composer
    media_parts = [getattr(filters, attr) for attr in ("PHOTO", "VIDEO", "AUDIO", "VOICE") if hasattr(filters, attr)]
    if media_parts:
        media_filter = media_parts[0]
        for mp in media_parts[1:]:
            media_filter = media_filter | mp
        app.add_handler(MessageHandler(filters.ChatType.PRIVATE & media_filter, handle_admin_media_input))

    # Regular Messages & Captions
    app.add_handler(MessageHandler((filters.TEXT | filters.Caption) & ~filters.COMMAND, handle_text))

    # Global Error Handler
    app.add_error_handler(error_handler)

    return app


def main() -> None:
    """Start polling loop for bot and single web preview server."""
    if ENABLE_WEB_PREVIEW:
        with contextlib.suppress(Exception):
            keep_alive()
    app = build_application(for_webhook=False)
    logger.info("MCQ Bot v%s is starting long polling...", BOT_VERSION)
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        close_loop=False,
        timeout=LONG_POLL_TIMEOUT,
    )


if __name__ == "__main__":
    main()
