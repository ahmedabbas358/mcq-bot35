"""
Built-in and custom notification templates service with safe placeholder rendering
and validated CTA inline button builder for the Admin Notification Studio.
"""

from typing import Any, Dict, List, Optional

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

from bot.config import BOT_VERSION
from bot.database import list_notification_templates

BUILTIN_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "welcome_update": {
        "id": "welcome_update",
        "title_ar": "🚀 تحديث جديد وميزات متقدمة",
        "title_en": "🚀 Major Update Released",
        "body_ar": (
            "🚀 <b>تم إطلاق تحديث جديد — الإصدار v{version}!</b>\n\n"
            "• بنك أسئلة يضم الآن <b>{total_quizzes}</b> سؤالاً متاحاً للاختبار الفوري.\n"
            "• لوحة تحكم متقدمة للمجموعات والقنوات مع مؤقتات وتصنيف مباشر.\n"
            "• وضع القنوات الصامت النظيف وتوقيع مخصص ودعم كامل للملفات.\n\n"
            "جرّب الميزات الجديدة الآن عبر @{bot_username} أو البوابة الإلكترونية!"
        ),
        "body_en": (
            "🚀 <b>New Update Live — v{version}!</b>\n\n"
            "• Quiz bank now features <b>{total_quizzes}</b> ready-to-play questions.\n"
            "• Pro group & channel controls with timers and live poll leaderboards.\n"
            "• Clean silent channel mode, custom signatures, and full file import.\n\n"
            "Explore now via @{bot_username} or the web portal!"
        ),
        "default_btn_ar": "🎯 ابدأ اختباراً الآن",
        "default_btn_en": "🎯 Take an Exam",
        "default_btn_path": "/exam",
    },
    "maintenance_soon": {
        "id": "maintenance_soon",
        "title_ar": "🚧 تنبيه صيانة مجدولة",
        "title_en": "🚧 Scheduled Maintenance Notice",
        "body_ar": (
            "🚧 <b>تنبيه صيانة مجدولة</b>\n\n"
            "سيخضع البوت @{bot_username} لأعمال تحديث وتحسين قصيرة خلال الدقائق القادمة.\n"
            "ستتوقف الخدمة مؤقتاً ثم تعود بشكل أسرع وأكثر استقراراً.\n\n"
            "شكراً لصبركم وتفهمكم ❤️"
        ),
        "body_en": (
            "🚧 <b>Scheduled Maintenance Notice</b>\n\n"
            "@{bot_username} will undergo brief maintenance shortly for upgrades and performance tuning.\n"
            "Service will resume automatically within minutes.\n\n"
            "Thank you for your patience ❤️"
        ),
        "default_btn_ar": "",
        "default_btn_en": "",
        "default_btn_path": "",
    },
    "maintenance_done": {
        "id": "maintenance_done",
        "title_ar": "✅ انتهاء الصيانة وعودة البوت",
        "title_en": "✅ Maintenance Complete",
        "body_ar": (
            "✅ <b>عادت الخدمة للعمل بكفاءة عالية!</b>\n\n"
            "تم الانتهاء من تحديث @{bot_username} (الإصدار v{version}).\n"
            "يمكنكم الآن متابعة الاختبارات وإنشاء الأسئلة دون انقطاع 🎯"
        ),
        "body_en": (
            "✅ <b>We Are Back Online!</b>\n\n"
            "Maintenance on @{bot_username} (v{version}) is complete.\n"
            "You can now continue creating quizzes and taking exams seamlessly 🎯"
        ),
        "default_btn_ar": "🌐 فتح البوابة",
        "default_btn_en": "🌐 Open Portal",
        "default_btn_path": "/",
    },
    "exam_challenge": {
        "id": "exam_challenge",
        "title_ar": "🏆 تحدي الاختبار الأسبوعي",
        "title_en": "🏆 Weekly Quiz Challenge",
        "body_ar": (
            "🏆 <b>حان وقت تحدي الاختبار الأسبوعي!</b>\n\n"
            "اختبر مستواك الآن وسط <b>{total_quizzes}</b> سؤالاً وتنافس على صدارة لوحة الشرف.\n"
            "شارك نتيجتك وتحدَّ أصدقاءك في المجموعات!"
        ),
        "body_en": (
            "🏆 <b>Weekly Quiz Challenge Is Live!</b>\n\n"
            "Test your knowledge across <b>{total_quizzes}</b> questions and climb the leaderboard.\n"
            "Share your score and challenge your friends!"
        ),
        "default_btn_ar": "🎯 ابدأ التحدي",
        "default_btn_en": "🎯 Start Challenge",
        "default_btn_path": "/exam",
    },
    "channel_tips": {
        "id": "channel_tips",
        "title_ar": "📢 دليل مديري القنوات والمجموعات",
        "title_en": "📢 Pro Tips for Channel & Group Admins",
        "body_ar": (
            "📢 <b>نصائح احترافية لإدارة قناتك أو مجموعتك:</b>\n\n"
            "1️⃣ أضف @{bot_username} كمشرف.\n"
            "2️⃣ استخدم <code>/groupsettings</code> في المجموعة لضبط المؤقت والحماية ومضاد الإزعاج.\n"
            "3️⃣ في القناة، اكتب <code>/quiz 5</code> لنشر 5 استفتاءات فورية تلقائياً وحذف الأمر.\n"
            "4️⃣ استخدم <code>/leaderboard</code> لإشعال التنافس بين الأعضاء!"
        ),
        "body_en": (
            "📢 <b>Pro Tips for Managing Channels & Groups:</b>\n\n"
            "1️⃣ Add @{bot_username} as an administrator.\n"
            "2️⃣ Run <code>/groupsettings</code> in groups for timers, privacy, and cooldowns.\n"
            "3️⃣ In channels, post <code>/quiz 5</code> to drop 5 instant polls and auto-clean the command.\n"
            "4️⃣ Use <code>/leaderboard</code> to spark live member competition!"
        ),
        "default_btn_ar": "🌐 زيارة الموقع",
        "default_btn_en": "🌐 Visit Portal",
        "default_btn_path": "/",
    },
    "vip_promo": {
        "id": "vip_promo",
        "title_ar": "⭐ مزايا عضوية VIP",
        "title_en": "⭐ VIP Membership Perks",
        "body_ar": (
            "⭐ <b>مزايا عضوية VIP في @{bot_username}:</b>\n\n"
            "• استخدام غير محدود لأدوات الذكاء الاصطناعي وتوليد الأسئلة.\n"
            "• أولوية كاملة وتجاوز قيود السرعة والاشتراك الإجباري.\n"
            "• تحكم متقدم في الاختبارات والتصدير بكل الصيغ (Excel/Moodle/Anki/HTML)."
        ),
        "body_en": (
            "⭐ <b>VIP Membership Perks on @{bot_username}:</b>\n\n"
            "• Unlimited AI question generation and study packs.\n"
            "• Priority delivery with no rate limits or force-sub prompts.\n"
            "• Full export capabilities (Excel, Moodle GIFT, Anki TSV, Printable HTML)."
        ),
        "default_btn_ar": "",
        "default_btn_en": "",
        "default_btn_path": "",
    },
    "daily_motivation": {
        "id": "daily_motivation",
        "title_ar": "💡 جرعة تحفيزية تعليمية",
        "title_en": "💡 Daily Study Boost",
        "body_ar": (
            "💡 <b>تذكير تعليمي يومي</b>\n\n"
            "المراجعة السريعة بأسئلة الاختيار من متعدد تُضاعف تذكّر المعلومات!\n"
            "خصّص 5 دقائق الآن وحلّ اختباراً قصيراً للحفاظ على سلسلتك 🔥"
        ),
        "body_en": (
            "💡 <b>Daily Study Boost</b>\n\n"
            "Active recall through MCQs dramatically strengthens memory retention!\n"
            "Take 5 minutes right now for a quick quiz and keep your streak alive 🔥"
        ),
        "default_btn_ar": "🎯 اختبار 5 دقائق",
        "default_btn_en": "🎯 Quick 5-Min Quiz",
        "default_btn_path": "/exam",
    },
    "important_alert": {
        "id": "important_alert",
        "title_ar": "⚠️ تنبيه إداري هام",
        "title_en": "⚠️ Important Administrative Notice",
        "body_ar": (
            "⚠️ <b>تنبيه إداري هام من فريق @{bot_username}</b>\n\n"
            "يرجى متابعة القناة الرسمية للاطلاع على آخر التحديثات والإرشادات الهامة.\n"
            "نشكر تفاعلكم وثقتكم المستمرة 🙏"
        ),
        "body_en": (
            "⚠️ <b>Important Notice from @{bot_username} Team</b>\n\n"
            "Please follow the official channel for important updates and announcements.\n"
            "Thank you for your continued support 🙏"
        ),
        "default_btn_ar": "",
        "default_btn_en": "",
        "default_btn_path": "",
    },
}


def render_template_body(
    body: str,
    *,
    portal_url: str = "",
    bot_username: str = "",
    total_quizzes: int = 0,
    version: str = BOT_VERSION,
) -> str:
    """Safely substitute supported template tokens without raising KeyError on arbitrary braces."""
    text = str(body or "")
    replacements = {
        "{portal_url}": (portal_url or "").rstrip("/"),
        "{bot_username}": (bot_username or "MCQ_Question_Creator_bot").lstrip("@"),
        "{total_quizzes}": str(int(total_quizzes or 0)),
        "{version}": str(version or BOT_VERSION),
    }
    for token, val in replacements.items():
        text = text.replace(token, val)
    return text


def build_cta_markup(button_text: str, button_url: str) -> Optional[InlineKeyboardMarkup]:
    """Validate URL and build a single-row inline CTA button markup."""
    label = (button_text or "").strip()
    url = (button_url or "").strip()
    if not label or not url:
        return None
    if not (url.startswith("http://") or url.startswith("https://")):
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(label[:64], url=url)]])


async def list_all_templates(lang: str = "ar") -> List[Dict[str, Any]]:
    """Return built-in notification templates followed by custom DB-stored templates."""
    is_ar = lang == "ar"
    items: List[Dict[str, Any]] = []
    for tid, meta in BUILTIN_TEMPLATES.items():
        items.append({
            "tpl_id": tid,
            "title": meta["title_ar"] if is_ar else meta["title_en"],
            "body": meta["body_ar"] if is_ar else meta["body_en"],
            "default_btn_text": meta["default_btn_ar"] if is_ar else meta["default_btn_en"],
            "default_btn_path": meta.get("default_btn_path", ""),
            "button_url": "",
            "builtin": True,
        })
    custom = await list_notification_templates()
    for row in custom:
        items.append({
            "tpl_id": str(row.get("tpl_id") or ""),
            "title": str(row.get("title") or row.get("tpl_id") or "Template"),
            "body": str(row.get("body") or ""),
            "default_btn_text": str(row.get("button_text") or ""),
            "default_btn_path": "",
            "button_url": str(row.get("button_url") or ""),
            "builtin": False,
        })
    return items
