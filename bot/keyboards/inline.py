"""
Inline keyboard builders for interactive panels, settings, study tools, quizzes, and exports.
"""

from typing import Dict, List, Optional
try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
except ImportError:
    class InlineKeyboardButton:
        def __init__(self, text, **kwargs):
            self.text = text
            self.__dict__.update(kwargs)
    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

from bot.config import (
    ENABLE_WEB_PREVIEW,
    PUBLIC_BASE_URL,
    UserSettings,
)
from bot.constants import (
    AI_PROVIDER_CATALOG,
    AI_TOOL_CATALOG,
    FREE_MODEL_CATALOG,
)
from bot.i18n.texts import get_text
from bot.utils.helpers import (
    format_target_label,
    humanize_ai_provider,
    humanize_ai_tool,
    humanize_delivery_mode,
    humanize_difficulty,
    humanize_free_model,
    humanize_fun_interval,
    humanize_fun_style,
    humanize_language,
    humanize_share_mode,
    humanize_toggle,
    normalize_ai_provider,
    normalize_ai_tool,
    normalize_free_model,
    normalize_fun_style,
    quote_plus,
)


def _selected_label(label: str, selected: bool) -> str:
    return f"• {label} •" if selected else label


def _back_keyboard(lang: str, back_to: str = "settings") -> InlineKeyboardMarkup:
    back_label = "« رجوع" if lang == "ar" else "« Back"
    return InlineKeyboardMarkup([[InlineKeyboardButton(back_label, callback_data=f"panel:{back_to}")]])


def build_main_keyboard(lang: str = "ar", is_admin_user: bool = False) -> InlineKeyboardMarkup:
    """Build the home quick-access keyboard."""
    if lang == "ar":
        rows = [
            [
                InlineKeyboardButton("✍️ إنشاء سؤال جديد", callback_data="cmd:create"),
                InlineKeyboardButton("🎯 بدء اختبار تفاعلي", callback_data="cmd:exam"),
            ],
            [
                InlineKeyboardButton("📚 بنك الأسئلة", callback_data="bank:1"),
                InlineKeyboardButton("🤖 توليد بالذكاء الاصطناعي", callback_data="panel:ai"),
            ],
            [
                InlineKeyboardButton("📖 أدوات المذاكرة", callback_data="study"),
                InlineKeyboardButton("🏆 لوحة المتصدرين", callback_data="cmd:leaderboard"),
            ],
            [
                InlineKeyboardButton("📤 تصدير بنك الأسئلة", callback_data="panel:export"),
                InlineKeyboardButton("📋 نموذج التنسيق", callback_data="cmd:format"),
            ],
            [
                InlineKeyboardButton("⚙️ الإعدادات والتحكم", callback_data="settings"),
                InlineKeyboardButton("📊 الإحصائيات", callback_data="stats"),
            ],
            [
                InlineKeyboardButton("❓ دليل المساعدة الشامل", callback_data="help"),
                InlineKeyboardButton("➕ أضفني لمجموعتك / قناتك", callback_data="panel:connect"),
            ],
        ]
        if is_admin_user:
            rows.append([InlineKeyboardButton("🛡 لوحة الأدمن الشاملة", callback_data="admin:panel")])
        return InlineKeyboardMarkup(rows)

    rows = [
        [
            InlineKeyboardButton("✍️ Create Question", callback_data="cmd:create"),
            InlineKeyboardButton("🎯 Start Exam", callback_data="cmd:exam"),
        ],
        [
            InlineKeyboardButton("📚 Quiz Bank", callback_data="bank:1"),
            InlineKeyboardButton("🤖 AI Generator", callback_data="panel:ai"),
        ],
        [
            InlineKeyboardButton("📖 Study Pack", callback_data="study"),
            InlineKeyboardButton("🏆 Leaderboard", callback_data="cmd:leaderboard"),
        ],
        [
            InlineKeyboardButton("📤 Export Quizzes", callback_data="panel:export"),
            InlineKeyboardButton("📋 Copyable Template", callback_data="cmd:format"),
        ],
        [
            InlineKeyboardButton("⚙️ Settings", callback_data="settings"),
            InlineKeyboardButton("📊 Stats", callback_data="stats"),
        ],
        [
            InlineKeyboardButton("❓ Help Guide", callback_data="help"),
            InlineKeyboardButton("➕ Add to Group / Channel", callback_data="panel:connect"),
        ],
    ]
    if is_admin_user:
        rows.append([InlineKeyboardButton("🛡 Admin Command Center", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def build_wizard_cancel_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    label = "❌ إلغاء الإنشاء" if lang == "ar" else "❌ Cancel"
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data="wiz:cancel")]])


def build_wizard_choices_keyboard(options: List[str], lang: str = "ar") -> InlineKeyboardMarkup:
    rows = []
    row = []
    for idx, opt in enumerate(options):
        letter = chr(65 + idx)
        short_opt = opt[:22] + "…" if len(opt) > 22 else opt
        btn_label = f"{letter}) {short_opt}"
        row.append(InlineKeyboardButton(btn_label, callback_data=f"wiz_ans:{idx}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    cancel_label = "❌ إلغاء" if lang == "ar" else "❌ Cancel"
    rows.append([InlineKeyboardButton(cancel_label, callback_data="wiz:cancel")])
    return InlineKeyboardMarkup(rows)


def build_wizard_skip_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    skip_label = "⏭ تخطي الشرح ونشر السؤال" if lang == "ar" else "⏭ Skip & Publish"
    cancel_label = "❌ إلغاء" if lang == "ar" else "❌ Cancel"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(skip_label, callback_data="wiz:skip_explanation")],
        [InlineKeyboardButton(cancel_label, callback_data="wiz:cancel")],
    ])


def build_wizard_completed_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    another_label = "➕ إنشاء سؤال آخر" if lang == "ar" else "➕ Create Another"
    home_label = "🏠 القائمة الرئيسية" if lang == "ar" else "🏠 Main Menu"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(another_label, callback_data="cmd:create"),
            InlineKeyboardButton(home_label, callback_data="home"),
        ]
    ])


def build_difficulty_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur = getattr(settings, "difficulty", "medium")
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(_selected_label("سهل 🟢" if is_ar else "Easy 🟢", cur == "easy"), callback_data="set:difficulty:easy"),
            InlineKeyboardButton(_selected_label("متوسط 🟡" if is_ar else "Medium 🟡", cur == "medium"), callback_data="set:difficulty:medium"),
            InlineKeyboardButton(_selected_label("متقدم 🔴" if is_ar else "Hard 🔴", cur == "hard"), callback_data="set:difficulty:hard"),
        ],
        [InlineKeyboardButton("« رجوع" if is_ar else "« Back", callback_data="panel:settings")],
    ])


def build_controls_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    """Build the settings dashboard panel."""
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"🤖 الذكاء: {humanize_toggle(settings.ai_enabled, lang)}" if is_ar else f"🤖 AI: {humanize_toggle(settings.ai_enabled, lang)}", callback_data="toggle:ai"),
            InlineKeyboardButton(f"🗑 مسح الأصل: {humanize_toggle(settings.delete_source, lang)}" if is_ar else f"🗑 Delete src: {humanize_toggle(settings.delete_source, lang)}", callback_data="toggle:delete"),
        ],
        [
            InlineKeyboardButton(f"💡 التفسير: {humanize_toggle(settings.show_explanation, lang)}" if is_ar else f"💡 Explain: {humanize_toggle(settings.show_explanation, lang)}", callback_data="toggle:explain"),
            InlineKeyboardButton(f"📩 التأكيد: {humanize_toggle(settings.confirmation_message, lang)}" if is_ar else f"📩 Confirm: {humanize_toggle(settings.confirmation_message, lang)}", callback_data="toggle:confirm"),
        ],
        [
            InlineKeyboardButton(f"🌐 اللغة: {humanize_language(settings.preferred_language, lang)}" if is_ar else f"🌐 Language: {humanize_language(settings.preferred_language, lang)}", callback_data="panel:language"),
            InlineKeyboardButton(f"⚡️ الإرسال: {humanize_delivery_mode(settings.delivery_mode, lang)}" if is_ar else f"⚡️ Delivery: {humanize_delivery_mode(settings.delivery_mode, lang)}", callback_data="panel:delivery"),
        ],
        [
            InlineKeyboardButton(f"🔗 المشاركة: {humanize_share_mode(settings.share_mode, lang)}" if is_ar else f"🔗 Share: {humanize_share_mode(settings.share_mode, lang)}", callback_data="panel:share"),
            InlineKeyboardButton(f"🔢 العدد: {settings.ai_count}" if is_ar else f"🔢 Count: {settings.ai_count}", callback_data="panel:count"),
        ],
        [
            InlineKeyboardButton("🏢 المزود والموديل" if is_ar else "🏢 Provider & Model", callback_data="panel:providers"),
            InlineKeyboardButton("🦙 الموديلات المجانية" if is_ar else "🦙 Free Models", callback_data="panel:freemodels"),
        ],
        [
            InlineKeyboardButton("🛠 أداة الذكاء الحالية" if is_ar else "🛠 Active AI Tool", callback_data="panel:tools"),
            InlineKeyboardButton("🎉 الفواصل الترفيهية" if is_ar else "🎉 Fun Breaks", callback_data="panel:fun"),
        ],
        [
            InlineKeyboardButton(f"🎯 مستوى الصعوبة: {humanize_difficulty(getattr(settings, 'difficulty', 'medium'), lang)}" if is_ar else f"🎯 Difficulty: {humanize_difficulty(getattr(settings, 'difficulty', 'medium'), lang)}", callback_data="panel:difficulty"),
            InlineKeyboardButton("📢 هدف النشر" if is_ar else "📢 Publish Target", callback_data="panel:targets"),
        ],
        [
            InlineKeyboardButton(
                f"⚡ شرح الاختبار الفوري: {humanize_toggle(getattr(settings, 'exam_instant_explain', True), lang)}"
                if is_ar
                else f"⚡ Exam Instant Explain: {humanize_toggle(getattr(settings, 'exam_instant_explain', True), lang)}",
                callback_data="toggle:exam_explain",
            ),
        ],
        [
            InlineKeyboardButton("« الرئيسية" if is_ar else "« Home", callback_data="home"),
        ],
    ])


def build_language_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur = settings.preferred_language
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(_selected_label("تلقائي 🔄" if lang == "ar" else "Auto 🔄", cur == "auto"), callback_data="set:language:auto"),
            InlineKeyboardButton(_selected_label("العربية 🇸🇦", cur == "ar"), callback_data="set:language:ar"),
            InlineKeyboardButton(_selected_label("English 🇬🇧", cur == "en"), callback_data="set:language:en"),
        ],
        [InlineKeyboardButton("« رجوع" if lang == "ar" else "« Back", callback_data="panel:settings")],
    ])


def build_delivery_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur = settings.delivery_mode
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(_selected_label("كامل (أزرار وتأكيد) ✨" if lang == "ar" else "Rich (buttons + confirm) ✨", cur == "rich"), callback_data="set:delivery:rich"),
            InlineKeyboardButton(_selected_label("سريع ومباشر ⚡️" if lang == "ar" else "Fast & direct ⚡️", cur == "fast"), callback_data="set:delivery:fast"),
        ],
        [InlineKeyboardButton("« رجوع" if lang == "ar" else "« Back", callback_data="panel:settings")],
    ])


def build_share_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur = settings.share_mode
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(_selected_label("تيليجرام فقط ✈️" if lang == "ar" else "Telegram only ✈️", cur == "telegram"), callback_data="set:share:telegram"),
            InlineKeyboardButton(_selected_label("الويب فقط 🌐" if lang == "ar" else "Web only 🌐", cur == "web"), callback_data="set:share:web"),
        ],
        [
            InlineKeyboardButton(_selected_label("تيليجرام والويب معاً 🔗" if lang == "ar" else "Telegram & Web both 🔗", cur == "both"), callback_data="set:share:both"),
        ],
        [InlineKeyboardButton("« رجوع" if lang == "ar" else "« Back", callback_data="panel:settings")],
    ])


def build_count_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur = settings.ai_count
    rows = []
    current_row = []
    for count in range(1, 11):
        label = _selected_label(str(count), cur == count)
        current_row.append(InlineKeyboardButton(label, callback_data=f"set:count:{count}"))
        if len(current_row) == 5:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)
    rows.append([InlineKeyboardButton("« رجوع" if lang == "ar" else "« Back", callback_data="panel:settings")])
    return InlineKeyboardMarkup(rows)


def build_provider_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur = normalize_ai_provider(settings.ai_provider)
    rows = []
    current_row = []
    for code, meta in list(AI_PROVIDER_CATALOG.items())[:12]:
        label = _selected_label(meta.get("ar" if lang == "ar" else "en", code), cur == code)
        current_row.append(InlineKeyboardButton(label, callback_data=f"set:provider:{code}"))
        if len(current_row) == 2:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)
    rows.append([InlineKeyboardButton("✨ تفعيل الخيار المجاني الأفضل" if lang == "ar" else "✨ Best Free Profile", callback_data="freeai")])
    rows.append([InlineKeyboardButton("« رجوع" if lang == "ar" else "« Back", callback_data="panel:settings")])
    return InlineKeyboardMarkup(rows)


def build_free_models_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur = normalize_free_model(settings.ai_model)
    rows = []
    for code, meta in FREE_MODEL_CATALOG.items():
        title = meta.get("ar" if lang == "ar" else "en", code)
        star = " 🌟" if meta.get("recommended") else ""
        label = _selected_label(f"{title}{star}", cur == code)
        rows.append([InlineKeyboardButton(label, callback_data=f"set:freemodel:{code}")])
    rows.append([InlineKeyboardButton("« رجوع" if lang == "ar" else "« Back", callback_data="panel:settings")])
    return InlineKeyboardMarkup(rows)


def build_tools_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur = normalize_ai_tool(settings.ai_tool_mode)
    rows = []
    current_row = []
    for code, meta in list(AI_TOOL_CATALOG.items())[:16]:
        label = _selected_label(meta.get("ar" if lang == "ar" else "en", code), cur == code)
        current_row.append(InlineKeyboardButton(label, callback_data=f"set:tool:{code}"))
        if len(current_row) == 2:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)
    rows.append([InlineKeyboardButton("« رجوع" if lang == "ar" else "« Back", callback_data="panel:settings")])
    return InlineKeyboardMarkup(rows)


def build_study_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur = normalize_ai_tool(settings.ai_tool_mode)
    study_keys = ["studypack", "summary", "keypoints", "flashcards", "glossary", "truefalse", "shortanswer", "quiz"]
    rows = []
    current_row = []
    for code in study_keys:
        meta = AI_TOOL_CATALOG.get(code, {})
        label = _selected_label(meta.get("ar" if lang == "ar" else "en", code), cur == code)
        current_row.append(InlineKeyboardButton(label, callback_data=f"set:studytool:{code}"))
        if len(current_row) == 2:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)
    rows.append([InlineKeyboardButton("« الرئيسية" if lang == "ar" else "« Home", callback_data="home")])
    return InlineKeyboardMarkup(rows)


def build_fun_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    cur_style = normalize_fun_style(settings.fun_style)
    is_ar = lang == "ar"
    rows = [
        [
            InlineKeyboardButton(
                f"🎉 تفعيل الفواصل: {humanize_toggle(settings.fun_breaks, lang)}" if is_ar else f"🎉 Breaks: {humanize_toggle(settings.fun_breaks, lang)}",
                callback_data="toggle:fun",
            )
        ],
        [
            InlineKeyboardButton(_selected_label("منوع 🎲" if is_ar else "Mixed 🎲", cur_style == "mixed"), callback_data="set:funstyle:mixed"),
            InlineKeyboardButton(_selected_label("معلومات 💡" if is_ar else "Trivia 💡", cur_style == "trivia"), callback_data="set:funstyle:trivia"),
            InlineKeyboardButton(_selected_label("ألغاز 🧩" if is_ar else "Riddles 🧩", cur_style == "riddle"), callback_data="set:funstyle:riddle"),
        ],
        [
            InlineKeyboardButton(_selected_label("نكت 😄" if is_ar else "Jokes 😄", cur_style == "joke"), callback_data="set:funstyle:joke"),
            InlineKeyboardButton(_selected_label("كسر الجليد 🧊" if is_ar else "Icebreaker 🧊", cur_style == "icebreaker"), callback_data="set:funstyle:icebreaker"),
            InlineKeyboardButton(_selected_label("نصائح 📚" if is_ar else "Study 📚", cur_style == "study"), callback_data="set:funstyle:study"),
        ],
        [
            InlineKeyboardButton(_selected_label("كل 4 ⏱" if is_ar else "Every 4", settings.fun_interval == 4), callback_data="set:funrate:4"),
            InlineKeyboardButton(_selected_label("كل 6 ⏱" if is_ar else "Every 6", settings.fun_interval == 6), callback_data="set:funrate:6"),
            InlineKeyboardButton(_selected_label("كل 10 ⏱" if is_ar else "Every 10", settings.fun_interval == 10), callback_data="set:funrate:10"),
            InlineKeyboardButton(_selected_label("كل 15 ⏱" if is_ar else "Every 15", settings.fun_interval == 15), callback_data="set:funrate:15"),
        ],
        [InlineKeyboardButton("« رجوع" if is_ar else "« Back", callback_data="panel:settings")],
    ]
    return InlineKeyboardMarkup(rows)


def build_export_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    """Build keyboard for quiz exporting options."""
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📦 JSON (نسخة كاملة)" if is_ar else "📦 JSON (Full data)", callback_data="export:json"),
            InlineKeyboardButton("📊 CSV (Excel / جداول)" if is_ar else "📊 CSV (Excel / Sheets)", callback_data="export:csv"),
        ],
        [
            InlineKeyboardButton("🎓 Moodle / Anki (GIFT)" if is_ar else "🎓 GIFT (Moodle / Anki)", callback_data="export:gift"),
            InlineKeyboardButton("📝 ملف نصي (TXT)" if is_ar else "📝 Plain Text (TXT)", callback_data="export:text"),
        ],
        [
            InlineKeyboardButton("🃏 Anki TSV (بطاقات)" if is_ar else "🃏 Anki TSV (Flashcards)", callback_data="export:anki_tsv"),
            InlineKeyboardButton("🖨 HTML (ورقة طباعة)" if is_ar else "🖨 HTML (Printable)", callback_data="export:html"),
        ],
        [InlineKeyboardButton("« الرئيسية" if is_ar else "« Home", callback_data="home")],
    ])


def build_ai_status_keyboard(lang: str, settings: UserSettings) -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 تغيير المزود" if is_ar else "🔄 Change Provider", callback_data="panel:providers"),
            InlineKeyboardButton("🦙 الموديلات المجانية" if is_ar else "🦙 Free Models", callback_data="panel:freemodels"),
        ],
        [
            InlineKeyboardButton("⚡️ تفعيل أفضل خيار مجاني" if is_ar else "⚡️ Auto Free Profile", callback_data="freeai"),
        ],
        [InlineKeyboardButton("« رجوع" if is_ar else "« Back", callback_data="panel:settings")],
    ])


def build_external_share_rows(quiz_id: str, lang: str, share_mode: str, question: str = "") -> List[List[InlineKeyboardButton]]:
    if not ENABLE_WEB_PREVIEW or not PUBLIC_BASE_URL:
        return []
    preview_url = f"{PUBLIC_BASE_URL}/quiz/{quiz_id}"
    safe_text = quote_plus(question[:120]) if question else ""
    telegram_share = f"https://t.me/share/url?url={quote_plus(preview_url)}&text={safe_text}"
    whatsapp_share = f"https://wa.me/?text={quote_plus(f'{question[:100]}... {preview_url}') if question else quote_plus(preview_url)}"

    rows = []
    if share_mode in {"web", "both"}:
        rows.append([InlineKeyboardButton(get_text("open_preview", lang), url=preview_url)])
    if share_mode in {"telegram", "both"}:
        rows.append([
            InlineKeyboardButton(get_text("share_quiz", lang), url=telegram_share),
            InlineKeyboardButton("WhatsApp 💬", url=whatsapp_share),
        ])
    return rows


async def build_quiz_keyboard(
    context,
    quiz_id: str,
    lang: str = "ar",
    include_explanation: bool = True,
    share_mode: str = "both",
    question: str = "",
) -> InlineKeyboardMarkup:
    """Build action buttons attached to a published quiz poll."""
    rows = []
    action_row = []
    if include_explanation:
        action_row.append(InlineKeyboardButton(get_text("show_explanation", lang), callback_data=f"explain:{quiz_id}"))
    action_row.append(InlineKeyboardButton(get_text("repost_quiz", lang), callback_data=f"repost:{quiz_id}"))
    if action_row:
        rows.append(action_row)

    external_rows = build_external_share_rows(quiz_id, lang, share_mode, question)
    rows.extend(external_rows)
    return InlineKeyboardMarkup(rows)


def build_exam_question_keyboard(options: List[str], current_idx: int, total_count: int, lang: str = "ar") -> InlineKeyboardMarkup:
    """Build option buttons for interactive exam session."""
    rows = []
    for opt_idx, opt_text in enumerate(options):
        label = chr(65 + opt_idx)
        display = f"{label}) {opt_text[:35]}"
        rows.append([InlineKeyboardButton(display, callback_data=f"exam_ans:{current_idx}:{opt_idx}")])
    
    cancel_label = "❌ إنهاء الاختبار" if lang == "ar" else "❌ Quit Exam"
    rows.append([InlineKeyboardButton(cancel_label, callback_data="exam_quit")])
    return InlineKeyboardMarkup(rows)


def build_wizard_confirm_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    """Build Publish Now / Save Only / Cancel buttons for the final step of question wizard."""
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⏭ تخطي الشرح والنشر فوراً" if is_ar else "⏭ Skip & Publish Now", callback_data="wiz:skip_explanation")],
        [InlineKeyboardButton("💾 حفظ في بنك الأسئلة فقط" if is_ar else "💾 Save to Bank Only", callback_data="wiz:save_only")],
        [InlineKeyboardButton("❌ إلغاء" if is_ar else "❌ Cancel", callback_data="wiz:cancel")],
    ])


def build_admin_keyboard(lang: str, cfg: Dict[str, str], is_owner_user: bool = False) -> InlineKeyboardMarkup:
    """Build Telegram /admin 10-section Super-Admin Command Center hub."""
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⚙️ النظام والإعدادات" if is_ar else "⚙️ System & Switches", callback_data="admin:sys"),
            InlineKeyboardButton("👥 المستخدمون" if is_ar else "👥 Users", callback_data="admin:users:1"),
        ],
        [
            InlineKeyboardButton("🏘 المجموعات والقنوات" if is_ar else "🏘 Groups & Channels", callback_data="admin:chats:all:1"),
            InlineKeyboardButton("📢 استوديو الإشعارات" if is_ar else "📢 Notification Studio", callback_data="admin:bcast"),
        ],
        [
            InlineKeyboardButton("📊 التحليلات المتقدمة" if is_ar else "📊 Deep Analytics", callback_data="admin:stats"),
            InlineKeyboardButton("📝 تخصيص النصوص" if is_ar else "📝 Custom Texts", callback_data="admin:texts"),
        ],
        [
            InlineKeyboardButton("📚 البنك والنسخ" if is_ar else "📚 Bank & Backup", callback_data="admin:bank"),
            InlineKeyboardButton("🛡 المشرفون والصلاحيات" if is_ar else "🛡 Admins & RBAC", callback_data="admin:admins"),
        ],
        [
            InlineKeyboardButton("🌐 الصحة والويبهوك" if is_ar else "🌐 Health & Webhook", callback_data="admin:health"),
            InlineKeyboardButton("📋 السجلات" if is_ar else "📋 Audit Logs", callback_data="admin:logs"),
        ],
        [
            InlineKeyboardButton("🔁 تحديث" if is_ar else "🔁 Refresh", callback_data="admin:panel"),
            InlineKeyboardButton("« الرئيسية" if is_ar else "« Home", callback_data="home"),
        ],
    ])


def build_admin_system_keyboard(lang: str, cfg: Dict[str, str]) -> InlineKeyboardMarkup:
    """Global system switches panel for admins."""
    is_ar = lang == "ar"
    maint = cfg.get("maintenance_mode", "false").lower() in {"1", "true", "yes", "on"}
    global_ai = cfg.get("global_ai_enabled", "true").lower() in {"1", "true", "yes", "on"}
    grp_ap = cfg.get("global_group_auto_parse", "true").lower() in {"1", "true", "yes", "on"}
    ch_ap = cfg.get("global_channel_auto_parse", "true").lower() in {"1", "true", "yes", "on"}
    g_prot = cfg.get("global_protect_content", "false").lower() in {"1", "true", "yes", "on"}
    notify_new = cfg.get("notify_owner_new_chat", "true").lower() in {"1", "true", "yes", "on"}
    quota = cfg.get("ai_daily_quota", "30")
    fsub = (cfg.get("force_sub_channel") or "").strip()
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"🚧 {'الصيانة' if is_ar else 'Maint'}: {'ON' if maint else 'OFF'}", callback_data="admin:toggle_maint"),
            InlineKeyboardButton(f"🤖 {'الذكاء العام' if is_ar else 'Global AI'}: {'ON' if global_ai else 'OFF'}", callback_data="admin:toggle_ai"),
        ],
        [
            InlineKeyboardButton(f"👥 {'تحليل المجموعات' if is_ar else 'Group Parse'}: {'ON' if grp_ap else 'OFF'}", callback_data="admin:toggle_autoparse"),
            InlineKeyboardButton(f"📢 {'تحليل القنوات' if is_ar else 'Ch Parse'}: {'ON' if ch_ap else 'OFF'}", callback_data="admin:toggle_ch_parse"),
        ],
        [
            InlineKeyboardButton(f"🔒 {'حماية عامة' if is_ar else 'Protect All'}: {'ON' if g_prot else 'OFF'}", callback_data="admin:toggle_protect"),
            InlineKeyboardButton(f"🔔 {'تنبيه الإضافات' if is_ar else 'New Chat Alert'}: {'ON' if notify_new else 'OFF'}", callback_data="admin:toggle_notify"),
        ],
        [
            InlineKeyboardButton(f"📊 {'الحصة اليومية' if is_ar else 'AI Quota'}: {quota}", callback_data="admin:quota"),
            InlineKeyboardButton(f"📌 {'الاشتراك الإجباري' if is_ar else 'Force-Sub'}: {'✅' if fsub else 'OFF'}", callback_data="admin:fsub_ask"),
        ],
        [InlineKeyboardButton("« لوحة الإدارة" if is_ar else "« Admin Hub", callback_data="admin:panel")],
    ])


def build_admin_quota_keyboard(lang: str, current_quota: int = 30) -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    values = [0, 10, 20, 30, 50, 100]
    rows = []
    row = []
    for v in values:
        label = ("غير محدود" if is_ar else "Unlimited") if v == 0 else str(v)
        row.append(InlineKeyboardButton(_selected_label(label, current_quota == v), callback_data=f"admin:setquota:{v}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("« النظام" if is_ar else "« System", callback_data="admin:sys")])
    return InlineKeyboardMarkup(rows)


def build_admin_users_keyboard(users: List[Dict], page: int, total_pages: int, lang: str = "ar") -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    rows = [
        [InlineKeyboardButton("🔍 بحث عن مستخدم (ID / اسم)" if is_ar else "🔍 Search User (ID / Name)", callback_data="admin:usr_search")]
    ]
    for u in users:
        uid = int(u["user_id"])
        flags = ("🚫" if u.get("is_banned") else "") + ("⭐" if u.get("is_vip") else "")
        name = str(u.get("display_name") or u.get("username") or uid)[:20]
        rows.append([InlineKeyboardButton(f"{flags} {name} ({uid})", callback_data=f"admin:u:{uid}")])

    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"admin:users:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page}/{total_pages}", callback_data=f"admin:users:{page}"))
    if page < total_pages:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"admin:users:{page + 1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("« لوحة الإدارة" if is_ar else "« Admin Hub", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def build_admin_user_detail_keyboard(
    u: Dict,
    lang: str = "ar",
    is_owner_user: bool = False,
    target_is_admin: bool = False,
    target_is_owner: bool = False,
) -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    uid = int(u["user_id"])
    banned = bool(u.get("is_banned"))
    vip = bool(u.get("is_vip"))
    rows = [
        [
            InlineKeyboardButton(
                ("✅ رفع الحظر" if is_ar else "✅ Unban") if banned else ("🚫 حظر المستخدم" if is_ar else "🚫 Ban User"),
                callback_data=f"admin:u_ban:{uid}",
            ),
            InlineKeyboardButton(
                ("⭐ إلغاء VIP" if is_ar else "⭐ Remove VIP") if vip else ("⭐ ترقية VIP" if is_ar else "⭐ Grant VIP"),
                callback_data=f"admin:u_vip:{uid}",
            ),
        ],
        [
            InlineKeyboardButton("✉️ إرسال رسالة" if is_ar else "✉️ Direct Message", callback_data=f"admin:u_dm:{uid}"),
            InlineKeyboardButton("🗑 حذف أسئلته" if is_ar else "🗑 Clear Quizzes", callback_data=f"admin:u_delq:{uid}"),
        ],
    ]
    if is_owner_user and not target_is_owner:
        rows.append([
            InlineKeyboardButton(
                ("🔻 إزالة من المشرفين" if is_ar else "🔻 Remove Admin")
                if target_is_admin
                else ("🛡 ترقية كمشرف" if is_ar else "🛡 Promote to Admin"),
                callback_data=f"admin:u_adm:{uid}",
            )
        ])
    rows.append([InlineKeyboardButton("« قائمة المستخدمين" if is_ar else "« Users List", callback_data="admin:users:1")])
    return InlineKeyboardMarkup(rows)


def build_admin_chats_keyboard(
    chats: List[Dict],
    chat_filter: str,
    page: int,
    total_pages: int,
    lang: str = "ar",
) -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    flt = chat_filter if chat_filter in {"all", "group", "channel"} else "all"
    rows = [
        [
            InlineKeyboardButton(_selected_label("الكل" if is_ar else "All", flt == "all"), callback_data="admin:chats:all:1"),
            InlineKeyboardButton(_selected_label("مجموعات" if is_ar else "Groups", flt == "group"), callback_data="admin:chats:group:1"),
            InlineKeyboardButton(_selected_label("قنوات" if is_ar else "Channels", flt == "channel"), callback_data="admin:chats:channel:1"),
        ]
    ]
    for ch in chats:
        cid = int(ch["chat_id"])
        ctype = str(ch.get("chat_type") or "group").lower()
        icon = "📢" if ctype == "channel" else "👥"
        status = "" if (ch.get("is_active", 1) and ch.get("enabled", 1)) else "⏸"
        title = str(ch.get("title") or cid)[:22]
        sent = int(ch.get("sent") or 0)
        rows.append([InlineKeyboardButton(f"{icon}{status} {title} ({sent})", callback_data=f"admin:chat:{cid}")])

    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"admin:chats:{flt}:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page}/{total_pages}", callback_data=f"admin:chats:{flt}:{page}"))
    if page < total_pages:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"admin:chats:{flt}:{page + 1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("« لوحة الإدارة" if is_ar else "« Admin Hub", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def build_admin_chat_detail_keyboard(chat_id: int, gcfg: Dict, lang: str = "ar") -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    cid = int(chat_id)
    is_channel = str(gcfg.get("chat_type") or "").lower() == "channel"
    en = bool(gcfg.get("enabled", True))
    ap = bool(gcfg.get("auto_parse", True))
    ds = bool(gcfg.get("auto_delete_source", False))
    sb = bool(gcfg.get("show_buttons", not is_channel))
    an = bool(gcfg.get("anonymous_polls", is_channel))
    pc = bool(gcfg.get("protect_content", False))
    ao = bool(gcfg.get("admin_only", False))
    we = bool(gcfg.get("welcome_enabled", not is_channel))
    fb = bool(gcfg.get("fun_breaks", False))
    timer = int(gcfg.get("poll_timer") or 0)
    timer_lbl = f"{timer}s" if timer else ("مفتوح" if is_ar else "Off")
    cd = int(gcfg.get("quiz_cooldown") or 0)
    cd_lbl = f"{cd}s" if cd else ("بلا" if is_ar else "Off")
    rows = [
        [
            InlineKeyboardButton(f"{'▶️ تفعيل' if not en else '⏸ إيقاف مؤقت' if is_ar else ('▶️ Enable' if not en else '⏸ Pause')}", callback_data=f"admin:cs:{cid}:en"),
            InlineKeyboardButton(f"🤖 {'التحليل' if is_ar else 'Parse'}: {'✅' if ap else '❌'}", callback_data=f"admin:cs:{cid}:ap"),
        ],
        [
            InlineKeyboardButton(f"🗑 {'مسح الأصل' if is_ar else 'DelSrc'}: {'✅' if ds else '❌'}", callback_data=f"admin:cs:{cid}:ds"),
            InlineKeyboardButton(f"🔘 {'الأزرار' if is_ar else 'Btns'}: {'✅' if sb else '❌'}", callback_data=f"admin:cs:{cid}:sb"),
        ],
        [
            InlineKeyboardButton(f"⏱ {'المؤقت' if is_ar else 'Timer'}: {timer_lbl}", callback_data=f"admin:cs:{cid}:tm"),
            InlineKeyboardButton(f"🔒 {'الحماية' if is_ar else 'Protect'}: {'✅' if pc else '❌'}", callback_data=f"admin:cs:{cid}:pc"),
        ],
    ]
    if not is_channel:
        rows.append([
            InlineKeyboardButton(f"🕵️ {'مجهول' if is_ar else 'Anon'}: {'✅' if an else '❌'}", callback_data=f"admin:cs:{cid}:an"),
            InlineKeyboardButton(f"👮 {'مشرفون فقط' if is_ar else 'AdminOnly'}: {'✅' if ao else '❌'}", callback_data=f"admin:cs:{cid}:ao"),
        ])
        rows.append([
            InlineKeyboardButton(f"👋 {'الترحيب' if is_ar else 'Welcome'}: {'✅' if we else '❌'}", callback_data=f"admin:cs:{cid}:we"),
            InlineKeyboardButton(f"🎉 {'الفواصل' if is_ar else 'Fun'}: {'✅' if fb else '❌'}", callback_data=f"admin:cs:{cid}:fb"),
        ])
        rows.append([
            InlineKeyboardButton(f"⏳ {'التهدئة' if is_ar else 'Cooldown'}: {cd_lbl}", callback_data=f"admin:cs:{cid}:cd"),
            InlineKeyboardButton("🔄 تصفير المتصدرين" if is_ar else "🔄 Reset Scores", callback_data=f"admin:c_rlb:{cid}"),
        ])
    rows.extend([
        [
            InlineKeyboardButton("✍️ ضبط التوقيع" if is_ar else "✍️ Set Signature", callback_data=f"admin:c_sig:{cid}"),
            InlineKeyboardButton("🏆 المتصدرون" if is_ar else "🏆 Leaderboard", callback_data=f"admin:c_lb:{cid}"),
        ],
        [
            InlineKeyboardButton("🎯 نشر سؤال (1)" if is_ar else "🎯 Drop 1 Quiz", callback_data=f"admin:c_drop:{cid}:1"),
            InlineKeyboardButton("🚀 نشر 5 أسئلة" if is_ar else "🚀 Drop 5 Quizzes", callback_data=f"admin:c_drop:{cid}:5"),
        ],
        [
            InlineKeyboardButton("🚪 مغادرة المحادثة" if is_ar else "🚪 Leave Chat", callback_data=f"admin:c_leave:{cid}"),
            InlineKeyboardButton("« القائمة" if is_ar else "« Back", callback_data="admin:chats:all:1"),
        ],
    ])
    return InlineKeyboardMarkup(rows)


def build_channel_self_keyboard(chat_id: int, gcfg: Dict, lang: str = "ar") -> InlineKeyboardMarkup:
    """Compact keyboard allowing regular Channel Admins to control their own channel safely."""
    is_ar = lang == "ar"
    cid = int(chat_id)
    en = bool(gcfg.get("enabled", True))
    ap = bool(gcfg.get("auto_parse", True))
    ds = bool(gcfg.get("auto_delete_source", True))
    sb = bool(gcfg.get("show_buttons", False))
    pc = bool(gcfg.get("protect_content", False))
    timer = int(gcfg.get("poll_timer") or 0)
    timer_lbl = f"{timer}s" if timer else ("مفتوح" if is_ar else "Off")
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"{'▶️ تفعيل' if not en else '⏸ إيقاف' if is_ar else ('▶️ Enable' if not en else '⏸ Pause')}", callback_data=f"ch:{cid}:en"),
            InlineKeyboardButton(f"🤖 {'التحليل' if is_ar else 'Parse'}: {'✅' if ap else '❌'}", callback_data=f"ch:{cid}:ap"),
        ],
        [
            InlineKeyboardButton(f"🗑 {'مسح الأصل' if is_ar else 'DelSrc'}: {'✅' if ds else '❌'}", callback_data=f"ch:{cid}:ds"),
            InlineKeyboardButton(f"🔘 {'الأزرار' if is_ar else 'Btns'}: {'✅' if sb else '❌'}", callback_data=f"ch:{cid}:sb"),
        ],
        [
            InlineKeyboardButton(f"⏱ {'المؤقت' if is_ar else 'Timer'}: {timer_lbl}", callback_data=f"ch:{cid}:tm"),
            InlineKeyboardButton(f"🔒 {'الحماية' if is_ar else 'Protect'}: {'✅' if pc else '❌'}", callback_data=f"ch:{cid}:pc"),
        ],
        [
            InlineKeyboardButton("🎯 نشر سؤال" if is_ar else "🎯 Drop 1 Quiz", callback_data=f"ch:{cid}:d1"),
            InlineKeyboardButton("🚀 نشر 3 أسئلة" if is_ar else "🚀 Drop 3 Quizzes", callback_data=f"ch:{cid}:d3"),
        ],
    ])


def build_admin_broadcast_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    return build_admin_bcast_hub_keyboard(lang)


def build_admin_bcast_hub_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    """Notification Studio Hub keyboard."""
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✍️ إشعار حر (نص / وسائط)" if is_ar else "✍️ Free Message / Media", callback_data="admin:b_free"),
            InlineKeyboardButton("📋 قوالب جاهزة" if is_ar else "📋 Ready Templates", callback_data="admin:tpl:1"),
        ],
        [
            InlineKeyboardButton("➕ حفظ قالب جديد" if is_ar else "➕ New Custom Template", callback_data="admin:tpl_new"),
            InlineKeyboardButton("📊 سجل الإشعارات" if is_ar else "📊 Broadcast History", callback_data="admin:b_hist"),
        ],
        [InlineKeyboardButton("« لوحة الإدارة" if is_ar else "« Admin Hub", callback_data="admin:panel")],
    ])


def build_admin_templates_keyboard(
    templates: List[Dict],
    page: int,
    total_pages: int,
    lang: str = "ar",
) -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    rows = []
    for tpl in templates:
        tid = str(tpl["tpl_id"])[:24]
        prefix = "⭐️ " if tpl.get("builtin") else "📝 "
        title = str(tpl.get("title") or tid)[:28]
        if tpl.get("builtin"):
            rows.append([InlineKeyboardButton(f"{prefix}{title}", callback_data=f"admin:tpl_use:{tid}")])
        else:
            rows.append([
                InlineKeyboardButton(f"{prefix}{title}", callback_data=f"admin:tpl_use:{tid}"),
                InlineKeyboardButton("🗑", callback_data=f"admin:tpl_del:{tid}"),
            ])
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"admin:tpl:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page}/{total_pages}", callback_data=f"admin:tpl:{page}"))
    if page < total_pages:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"admin:tpl:{page + 1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("« استوديو الإشعارات" if is_ar else "« Notification Studio", callback_data="admin:bcast")])
    return InlineKeyboardMarkup(rows)


def build_admin_bcast_draft_keyboard(draft: Dict, target_count: int, lang: str = "ar") -> InlineKeyboardMarkup:
    """Pro Broadcast Studio Draft Card with prominent Preview-to-Self button."""
    is_ar = lang == "ar"
    aud = str(draft.get("audience") or "users")
    aud_labels_ar = {
        "users": "المستخدمون",
        "vip": "VIP",
        "active24h": "نشط 24س",
        "groups": "المجموعات",
        "channels": "القنوات",
        "all": "الجميع",
        "single": "معرّف محدد",
    }
    aud_lbl = aud_labels_ar.get(aud, aud) if is_ar else aud
    silent = bool(draft.get("silent", False))
    pin = bool(draft.get("pin", False))
    protect = bool(draft.get("protect", False))
    has_btn = bool(draft.get("button_text") and draft.get("button_url"))
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👁 عرض على نفسي للتحقق" if is_ar else "👁 Preview to Myself", callback_data="admin:b_prev")],
        [
            InlineKeyboardButton(f"🎯 {'الجمهور' if is_ar else 'Audience'}: {aud_lbl}", callback_data="admin:b_aud_menu"),
            InlineKeyboardButton(f"🔘 {'الزر' if is_ar else 'CTA'}: {'✅' if has_btn else '—'}", callback_data="admin:b_btn_menu"),
        ],
        [
            InlineKeyboardButton(f"🔕 {'صامت' if is_ar else 'Silent'}: {'ON' if silent else 'OFF'}", callback_data="admin:b_opt:silent"),
            InlineKeyboardButton(f"📌 {'تثبيت' if is_ar else 'Pin'}: {'ON' if pin else 'OFF'}", callback_data="admin:b_opt:pin"),
        ],
        [
            InlineKeyboardButton(f"🔒 {'حماية' if is_ar else 'Protect'}: {'ON' if protect else 'OFF'}", callback_data="admin:b_opt:protect"),
            InlineKeyboardButton("✏️ تعديل النص" if is_ar else "✏️ Edit Message", callback_data="admin:b_edit"),
        ],
        [
            InlineKeyboardButton("💾 حفظ كقالب" if is_ar else "💾 Save Template", callback_data="admin:b_save"),
            InlineKeyboardButton(f"🚀 {'إرسال الآن' if is_ar else 'Send Now'} ({target_count})", callback_data="admin:b_go"),
        ],
        [InlineKeyboardButton("❌ إلغاء المسودة" if is_ar else "❌ Cancel Draft", callback_data="admin:cancel_input")],
    ])


def build_admin_bcast_audience_keyboard(current_aud: str, lang: str = "ar") -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(_selected_label("👤 المستخدمون" if is_ar else "👤 Users", current_aud == "users"), callback_data="admin:b_aud:users"),
            InlineKeyboardButton(_selected_label("⭐ VIP", current_aud == "vip"), callback_data="admin:b_aud:vip"),
        ],
        [
            InlineKeyboardButton(_selected_label("🔥 نشط 24س" if is_ar else "🔥 Active 24h", current_aud == "active24h"), callback_data="admin:b_aud:active24h"),
            InlineKeyboardButton(_selected_label("👥 المجموعات" if is_ar else "👥 Groups", current_aud == "groups"), callback_data="admin:b_aud:groups"),
        ],
        [
            InlineKeyboardButton(_selected_label("📢 القنوات" if is_ar else "📢 Channels", current_aud == "channels"), callback_data="admin:b_aud:channels"),
            InlineKeyboardButton(_selected_label("🌐 الجميع" if is_ar else "🌐 Everyone", current_aud == "all"), callback_data="admin:b_aud:all"),
        ],
        [
            InlineKeyboardButton(_selected_label("🎯 معرّف محدد (ID/@ch)" if is_ar else "🎯 Specific ID/@ch", current_aud == "single"), callback_data="admin:b_aud:single"),
        ],
        [InlineKeyboardButton("« رجوع للمسودة" if is_ar else "« Back to Draft", callback_data="admin:b_draft")],
    ])


def build_admin_bcast_btn_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎯 اختبار الويب" if is_ar else "🎯 Web Exam Button", callback_data="admin:b_btn:exam"),
            InlineKeyboardButton("🌐 البوابة الرئيسية" if is_ar else "🌐 Portal Home Button", callback_data="admin:b_btn:home"),
        ],
        [
            InlineKeyboardButton("✍️ زر مخصص (نص | رابط)" if is_ar else "✍️ Custom (Label | URL)", callback_data="admin:b_btn:custom"),
            InlineKeyboardButton("🗑 إزالة الزر" if is_ar else "🗑 Remove Button", callback_data="admin:b_btn:clear"),
        ],
        [InlineKeyboardButton("« رجوع للمسودة" if is_ar else "« Back to Draft", callback_data="admin:b_draft")],
    ])


def build_admin_texts_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏠 رسالة ترحيب إضافية (/start)" if is_ar else "🏠 Extra /start Banner", callback_data="admin:txt:start")],
        [InlineKeyboardButton("🚧 رسالة وضع الصيانة" if is_ar else "🚧 Maintenance Reason", callback_data="admin:txt:maint")],
        [InlineKeyboardButton("✍️ توقيع القنوات الافتراضي" if is_ar else "✍️ Global Default Signature", callback_data="admin:txt:sig")],
        [InlineKeyboardButton("❓ تذييل دليل المساعدة" if is_ar else "❓ Help Footer Text", callback_data="admin:txt:help")],
        [InlineKeyboardButton("« لوحة الإدارة" if is_ar else "« Admin Hub", callback_data="admin:panel")],
    ])


def build_admin_admins_keyboard(
    admins: List[Dict],
    owner_ids: set,
    lang: str = "ar",
    is_owner_user: bool = False,
) -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    rows = []
    if is_owner_user:
        rows.append([InlineKeyboardButton("➕ إضافة مشرف جديد (ID)" if is_ar else "➕ Add Co-Admin (ID)", callback_data="admin:adm_add")])
    for row in admins:
        uid = int(row["user_id"])
        note = str(row.get("note") or "").strip()[:12]
        perms_cnt = len(row.get("permissions") or [])
        label = f"🛡 {uid}" + (f" ({note})" if note else "") + f" [{perms_cnt}/5]"
        if is_owner_user and uid not in owner_ids:
            rows.append([
                InlineKeyboardButton(label, callback_data=f"admin:adm_edit:{uid}"),
                InlineKeyboardButton("🗑", callback_data=f"admin:adm_del:{uid}"),
            ])
        else:
            rows.append([InlineKeyboardButton(label, callback_data=f"admin:u:{uid}")])
    rows.append([InlineKeyboardButton("« لوحة الإدارة" if is_ar else "« Admin Hub", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def build_admin_perm_editor_keyboard(target_uid: int, perms: set, lang: str = "ar") -> InlineKeyboardMarkup:
    """Granular RBAC permission editor for a co-admin (Owner only)."""
    is_ar = lang == "ar"
    uid = int(target_uid)
    perm_meta = [
        ("users", "👥 المستخدمون" if is_ar else "👥 Users"),
        ("chats", "🏘 القنوات والمجموعات" if is_ar else "🏘 Chats"),
        ("broadcast", "📢 الإشعارات" if is_ar else "📢 Broadcast"),
        ("bank", "📚 بنك الأسئلة" if is_ar else "📚 Bank"),
        ("system", "⚙️ النظام" if is_ar else "⚙️ System"),
    ]
    rows = []
    cur = []
    for key, label in perm_meta:
        mark = "✅" if key in perms else "❌"
        cur.append(InlineKeyboardButton(f"{mark} {label}", callback_data=f"admin:ap:{uid}:{key}"))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)
    rows.append([
        InlineKeyboardButton("👑 صلاحية كاملة" if is_ar else "👑 Full", callback_data=f"admin:ar:{uid}:full"),
        InlineKeyboardButton("📢 ناشر" if is_ar else "📢 Publisher", callback_data=f"admin:ar:{uid}:pub"),
        InlineKeyboardButton("🛡 مراقب" if is_ar else "🛡 Moderator", callback_data=f"admin:ar:{uid}:mod"),
    ])
    rows.append([
        InlineKeyboardButton("🗑 إزالة المشرف" if is_ar else "🗑 Remove Admin", callback_data=f"admin:adm_del:{uid}"),
        InlineKeyboardButton("« المشرفون" if is_ar else "« Admins", callback_data="admin:admins"),
    ])
    return InlineKeyboardMarkup(rows)


def build_admin_health_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 مزامنة الويبهوك" if is_ar else "🔄 Sync Webhook", callback_data="admin:webhook_sync"),
            InlineKeyboardButton("📜 تحديث الأوامر" if is_ar else "📜 Refresh Menus", callback_data="admin:sync_cmds"),
        ],
        [
            InlineKeyboardButton("🧹 تنظيف قاعدة البيانات" if is_ar else "🧹 Run DB Cleanup", callback_data="admin:cleanup"),
        ],
        [InlineKeyboardButton("« لوحة الإدارة" if is_ar else "« Admin Hub", callback_data="admin:panel")],
    ])


def build_admin_bank_keyboard(categories: List[tuple], lang: str = "ar") -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    rows = [
        [
            InlineKeyboardButton("💾 نسخ احتياطي شامل (JSON)" if is_ar else "💾 Full JSON Backup", callback_data="admin:backup"),
            InlineKeyboardButton("📚 تصفح بنك الأسئلة" if is_ar else "📚 Browse Quiz Bank", callback_data="bank:1"),
        ],
    ]
    for cname, cnt in categories[:6]:
        rows.append([
            InlineKeyboardButton(f"🏷 {cname[:16]} ({cnt})", callback_data=f"bank_cat:{cname[:18]}"),
            InlineKeyboardButton("🗑", callback_data=f"admin:catdel:{cname[:18]}"),
        ])
    rows.append([InlineKeyboardButton("« لوحة الإدارة" if is_ar else "« Admin Hub", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def build_admin_cancel_input_keyboard(lang: str = "ar") -> InlineKeyboardMarkup:
    is_ar = lang == "ar"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ إلغاء العملية" if is_ar else "❌ Cancel", callback_data="admin:cancel_input")]
    ])


def build_bank_keyboard(
    items: List[Dict],
    page: int,
    total_pages: int,
    category: str,
    categories: List[tuple],
    lang: str = "ar",
) -> InlineKeyboardMarkup:
    """Build paginated Quiz Bank inline controls."""
    is_ar = lang == "ar"
    rows = []
    for q in items:
        qid = q["quiz_id"]
        short_lbl = q["question"][:18] + "…" if len(q["question"]) > 18 else q["question"]
        rows.append([
            InlineKeyboardButton(f"📤 {short_lbl}", callback_data=f"repost:{qid}"),
            InlineKeyboardButton("🗑", callback_data=f"bank_del:{qid}:{page}:{category[:16]}"),
        ])

    if categories:
        cat_row = [InlineKeyboardButton(_selected_label("الكل" if is_ar else "All", not category), callback_data="bank_cat:all")]
        for cname, cnt in categories[:2]:
            cat_row.append(InlineKeyboardButton(_selected_label(f"{cname[:10]} ({cnt})", category == cname), callback_data=f"bank_cat:{cname[:20]}"))
        rows.append(cat_row)

    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"bank:{page - 1}:{category[:16]}"))
    nav.append(InlineKeyboardButton(f"{page}/{total_pages}", callback_data=f"bank:{page}:{category[:16]}"))
    if page < total_pages:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"bank:{page + 1}:{category[:16]}"))
    rows.append(nav)

    rows.append([
        InlineKeyboardButton("🎯 اختبار من هذه الأسئلة" if is_ar else "🎯 Start Exam", callback_data=f"exam_start:mine:10:{category[:16]}"),
        InlineKeyboardButton("« الرئيسية" if is_ar else "« Home", callback_data="home"),
    ])
    return InlineKeyboardMarkup(rows)


def build_exam_setup_keyboard(lang: str = "ar", categories: Optional[List[tuple]] = None) -> InlineKeyboardMarkup:
    """Build interactive exam length and source selector."""
    is_ar = lang == "ar"
    rows = [
        [
            InlineKeyboardButton("5 " + ("أسئلة" if is_ar else "Qs"), callback_data="exam_start:auto:5:"),
            InlineKeyboardButton("10 " + ("أسئلة" if is_ar else "Qs"), callback_data="exam_start:auto:10:"),
            InlineKeyboardButton("15 " + ("سؤالاً" if is_ar else "Qs"), callback_data="exam_start:auto:15:"),
            InlineKeyboardButton("20 " + ("سؤالاً" if is_ar else "Qs"), callback_data="exam_start:auto:20:"),
        ],
        [
            InlineKeyboardButton("👤 أسئلتي فقط (10)" if is_ar else "👤 My Quizzes (10)", callback_data="exam_start:mine:10:"),
            InlineKeyboardButton("🌐 بنك الأسئلة عشوائي (10)" if is_ar else "🌐 All Bank Random (10)", callback_data="exam_start:all:10:"),
        ],
    ]
    if categories:
        cat_row = []
        for cname, cnt in categories[:3]:
            cat_row.append(InlineKeyboardButton(f"🏷 {cname[:12]} ({cnt})", callback_data=f"exam_start:all:10:{cname[:16]}"))
        rows.append(cat_row)
    rows.append([InlineKeyboardButton("« الرئيسية" if is_ar else "« Home", callback_data="home")])
    return InlineKeyboardMarkup(rows)


def build_group_settings_keyboard(lang: str, gcfg: Dict, callback_prefix: str = "grp") -> InlineKeyboardMarkup:
    """Build pro per-group/per-channel admin settings inline keyboard."""
    is_ar = lang == "ar"
    p = callback_prefix
    en = bool(gcfg.get("enabled", True))
    ap = bool(gcfg.get("auto_parse", True))
    ds = bool(gcfg.get("auto_delete_source", False))
    sb = bool(gcfg.get("show_buttons", True))
    an = bool(gcfg.get("anonymous_polls", False))
    pc = bool(gcfg.get("protect_content", False))
    ao = bool(gcfg.get("admin_only", False))
    we = bool(gcfg.get("welcome_enabled", True))
    fb = bool(gcfg.get("fun_breaks", False))
    timer = int(gcfg.get("poll_timer") or 0)
    timer_lbl = f"{timer}s" if timer else ("مفتوح" if is_ar else "Off")
    cd = int(gcfg.get("quiz_cooldown") or 0)
    cd_lbl = f"{cd}s" if cd else ("بلا" if is_ar else "Off")
    interval = gcfg.get("fun_interval", 6)
    style = gcfg.get("fun_style", "mixed")
    glang = gcfg.get("language", "auto")
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"{'▶️ تفعيل البوت' if not en else '⏸ إيقاف البوت' if is_ar else ('▶️ Enable' if not en else '⏸ Pause')}", callback_data=f"{p}:toggle_enabled"),
            InlineKeyboardButton(f"🤖 {'التحليل' if is_ar else 'Auto-Parse'}: {'✅' if ap else '❌'}", callback_data=f"{p}:toggle_autoparse"),
        ],
        [
            InlineKeyboardButton(f"🗑 {'مسح الأصل' if is_ar else 'Auto-Del'}: {'✅' if ds else '❌'}", callback_data=f"{p}:toggle_delsrc"),
            InlineKeyboardButton(f"🔘 {'الأزرار' if is_ar else 'Buttons'}: {'✅' if sb else '❌'}", callback_data=f"{p}:toggle_buttons"),
        ],
        [
            InlineKeyboardButton(f"🕵️ {'مجهول' if is_ar else 'Anon Poll'}: {'✅' if an else '❌'}", callback_data=f"{p}:toggle_anon"),
            InlineKeyboardButton(f"⏱ {'المؤقت' if is_ar else 'Timer'}: {timer_lbl}", callback_data=f"{p}:cycle_timer"),
        ],
        [
            InlineKeyboardButton(f"🔒 {'الحماية' if is_ar else 'Protect'}: {'✅' if pc else '❌'}", callback_data=f"{p}:toggle_protect"),
            InlineKeyboardButton(f"👮 {'مشرفون فقط' if is_ar else 'Admin-Only'}: {'✅' if ao else '❌'}", callback_data=f"{p}:toggle_adminonly"),
        ],
        [
            InlineKeyboardButton(f"👋 {'الترحيب' if is_ar else 'Welcome'}: {'✅' if we else '❌'}", callback_data=f"{p}:toggle_welcome"),
            InlineKeyboardButton(f"🎉 {'الفواصل' if is_ar else 'Fun'}: {'✅' if fb else '❌'}", callback_data=f"{p}:toggle_fun"),
        ],
        [
            InlineKeyboardButton(f"⏳ {'التهدئة' if is_ar else 'Cooldown'}: {cd_lbl}", callback_data=f"{p}:cycle_cooldown"),
            InlineKeyboardButton("🔄 تصفير المتصدرين" if is_ar else "🔄 Reset Scores", callback_data=f"{p}:reset_lb"),
        ],
        [
            InlineKeyboardButton(f"⏱ {'المعدل' if is_ar else 'Every'}: {interval}", callback_data=f"{p}:cycle_interval"),
            InlineKeyboardButton(f"🎨 {'النمط' if is_ar else 'Style'}: {style}", callback_data=f"{p}:cycle_style"),
        ],
        [
            InlineKeyboardButton(f"🌐 {'اللغة' if is_ar else 'Lang'}: {glang}", callback_data=f"{p}:cycle_lang"),
        ],
    ])

