"""
Queue manager, dual-mode Telegram dispatcher (direct serverless delivery for Vercel webhooks
and background worker queues for long-polling deployments), TTL chat-type cache, and rate limiting.
"""

import asyncio
from collections import defaultdict
import contextlib
import hashlib
import logging
import random
import time
from typing import Dict, List, Optional, Set, Tuple

try:
    import telegram
    from telegram import Message, Poll
    from telegram.constants import ChatType
    from telegram.ext import ContextTypes
except ImportError:
    telegram = None

    class _Mock:
        PRIVATE = "private"
        GROUP = "group"
        SUPERGROUP = "supergroup"
        CHANNEL = "channel"
        QUIZ = "quiz"
        DEFAULT_TYPE = object

    class _MockError:
        class RetryAfter(Exception):
            retry_after = 1

        class BadRequest(Exception):
            pass

    class _MockTg:
        error = _MockError

    telegram = _MockTg()
    Message = _Mock
    Poll = _Mock
    ChatType = _Mock
    ContextTypes = _Mock

from bot.config import (
    AI_DEFAULT_COUNT,
    DEFAULT_DELETE_SOURCE,
    DIRECT_DELIVERY,
    FAST_SEND_INTERVAL,
    GLOBAL_SEND_LIMIT,
    MAX_CONCURRENT_SEND,
    MAX_QUEUE_SIZE,
    OPENAI_MODEL,
    PRESERVE_TARGET_ORDER,
    QUIZ_CONFIRMATION_MESSAGE,
    SEND_INTERVAL,
    SendItem,
    Target,
    UserSettings,
)
from bot.database import (
    get_bot_config,
    get_group_settings,
    get_user_settings,
    record_stats,
    register_published_poll,
    save_quiz,
)
from bot.i18n.texts import get_text
from bot.keyboards.inline import build_quiz_keyboard
from bot.parsers.mcq_parser import parse_mcq_with_report, validate_mcq
from bot.services.ai_service import (
    ai_service_available,
    generate_ai_tool_text,
)
from bot.services.offline_ai import local_fun_break_message
from bot.utils.helpers import (
    extract_message_text,
    infer_lang,
    normalize_fun_style,
    resolve_chat_title,
    should_delete_source_message,
)

logger = logging.getLogger(__name__)

# State collections
send_queues: Dict[Target, asyncio.Queue] = defaultdict(lambda: asyncio.Queue(maxsize=MAX_QUEUE_SIZE))
sender_tasks: Dict[Target, List[asyncio.Task]] = defaultdict(list)
deleted_source_messages: Set[Tuple[int, int]] = set()
quiz_answer_rotation_state: Dict[str, int] = defaultdict(int)
group_interlude_state: Dict[str, Dict[str, int]] = defaultdict(dict)
_global_send_semaphore: Optional[asyncio.Semaphore] = None
_global_send_semaphore_loop: Optional[asyncio.AbstractEventLoop] = None
_group_interlude_lock: Optional[asyncio.Lock] = None
_group_interlude_lock_loop: Optional[asyncio.AbstractEventLoop] = None

# Chat metadata cache: str(target) -> (chat_type, expires_at)
_CHAT_TYPE_CACHE_TTL = 600.0
_chat_type_cache: Dict[str, Tuple[str, float]] = {}


def _get_send_semaphore() -> asyncio.Semaphore:
    global _global_send_semaphore, _global_send_semaphore_loop
    loop = asyncio.get_running_loop()
    if _global_send_semaphore is None or _global_send_semaphore_loop is not loop:
        _global_send_semaphore = asyncio.Semaphore(GLOBAL_SEND_LIMIT)
        _global_send_semaphore_loop = loop
    return _global_send_semaphore


def _get_interlude_lock() -> asyncio.Lock:
    global _group_interlude_lock, _group_interlude_lock_loop
    loop = asyncio.get_running_loop()
    if _group_interlude_lock is None or _group_interlude_lock_loop is not loop:
        _group_interlude_lock = asyncio.Lock()
        _group_interlude_lock_loop = loop
    return _group_interlude_lock


def clear_chat_type_cache() -> None:
    """Clear the cached target chat types."""
    _chat_type_cache.clear()


async def resolve_target_chat(bot, target: Target):
    try:
        chat = await bot.get_chat(target)
        if chat is not None:
            ctype = getattr(chat, "type", "") or ""
            if ctype:
                _chat_type_cache[str(target)] = (ctype, time.monotonic() + _CHAT_TYPE_CACHE_TTL)
        return chat
    except Exception as exc:
        logger.warning("Could not resolve target chat %s: %s", target, exc)
        return None


async def resolve_target_chat_type(bot, target: Target) -> str:
    key = str(target)
    now = time.monotonic()
    cached = _chat_type_cache.get(key)
    if cached and cached[1] > now:
        return cached[0]
    chat = await resolve_target_chat(bot, target)
    ctype = getattr(chat, "type", "") if chat else ""
    if ctype:
        if len(_chat_type_cache) > 2000:
            _chat_type_cache.clear()
        _chat_type_cache[key] = (ctype, now + _CHAT_TYPE_CACHE_TTL)
    return ctype


def prepare_quiz_poll_payload(item: SendItem, target: Target) -> Tuple[List[str], int]:
    options = list(item.options or [])
    if not options:
        return options, item.correct_option
    correct_index = item.correct_option if 0 <= item.correct_option < len(options) else 0
    if len(options) == 1:
        return options, correct_index

    rotation_key = f"{item.owner_user_id or 0}:{target}"
    desired_position = quiz_answer_rotation_state[rotation_key] % len(options)
    quiz_answer_rotation_state[rotation_key] = quiz_answer_rotation_state[rotation_key] + 1

    correct_option = options[correct_index]
    distractors = [option for idx, option in enumerate(options) if idx != correct_index]
    seed_bytes = hashlib.sha256(f"{item.quiz_id}:{rotation_key}:{desired_position}".encode()).digest()
    rnd = random.Random(int.from_bytes(seed_bytes[:8], "big"))
    rnd.shuffle(distractors)

    shuffled = distractors[:desired_position] + [correct_option] + distractors[desired_position:]
    if len(shuffled) != len(options):
        shuffled = options
        desired_position = correct_index
    return shuffled, desired_position


async def deliver_quiz_item(
    item: SendItem,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    max_retries: int = 3,
    serverless_cap: bool = False,
    owner_settings: Optional[UserSettings] = None,
    chat_settings: Optional[Dict] = None,
    global_protect: Optional[bool] = None,
) -> bool:
    """Deliver a single SendItem directly to Telegram and persist quiz + stats."""
    target = item.target
    attempts = 0
    while attempts < max(1, max_retries):
        attempts += 1
        try:
            async with _get_send_semaphore():
                target_chat_type = await resolve_target_chat_type(context.bot, target)
                poll_options, poll_correct_index = prepare_quiz_poll_payload(item, target)

                is_negative_target = isinstance(target, int) and target < 0
                chat_cfg = chat_settings
                if chat_cfg is None and is_negative_target:
                    with contextlib.suppress(Exception):
                        chat_cfg = await get_group_settings(target, chat_type=target_chat_type)

                # Build explanation with optional channel/group signature (or global default_signature) within 200-char Telegram limit
                base_exp = (item.explanation or "").strip()
                sig = (chat_cfg.get("signature") or "").strip() if isinstance(chat_cfg, dict) else ""
                if not sig and is_negative_target:
                    with contextlib.suppress(Exception):
                        sig = (await get_bot_config("default_signature", "") or "").strip()
                if sig:
                    if base_exp:
                        max_base = max(0, 200 - len(sig) - 1)
                        exp_combined = f"{base_exp[:max_base].rstrip()}\n{sig}"[:200]
                    else:
                        exp_combined = sig[:200]
                else:
                    exp_combined = base_exp[:200]
                explanation_payload = exp_combined if exp_combined else None

                # Compute anonymity: channels are always anonymous; groups respect anonymous_polls setting
                if target_chat_type == ChatType.CHANNEL:
                    is_anonymous = True
                elif isinstance(chat_cfg, dict):
                    is_anonymous = bool(chat_cfg.get("anonymous_polls", False))
                else:
                    is_anonymous = False

                poll_kwargs = {}
                if isinstance(chat_cfg, dict):
                    timer = int(chat_cfg.get("poll_timer") or 0)
                    if 5 <= timer <= 600:
                        poll_kwargs["open_period"] = timer

                protect_flag = bool(chat_cfg.get("protect_content", False)) if isinstance(chat_cfg, dict) else False
                if not protect_flag:
                    if global_protect is None:
                        with contextlib.suppress(Exception):
                            gp_raw = (await get_bot_config("global_protect_content", "false") or "false").strip().lower()
                            global_protect = gp_raw in {"1", "true", "yes", "on"}
                    protect_flag = bool(global_protect)
                if protect_flag:
                    poll_kwargs["protect_content"] = True

                sent_message = await context.bot.send_poll(
                    chat_id=target,
                    question=item.question,
                    options=poll_options,
                    type=Poll.QUIZ,
                    correct_option_id=poll_correct_index,
                    explanation=explanation_payload,
                    is_anonymous=is_anonymous,
                    **poll_kwargs,
                )

                await save_quiz(
                    quiz_id=item.quiz_id,
                    question=item.question,
                    options=poll_options,
                    correct_option=poll_correct_index,
                    user_id=item.owner_user_id,
                    explanation=item.explanation,
                    category=item.category,
                )

                # Register non-anonymous group polls for live PollAnswer scoring
                if not is_anonymous and target_chat_type in {ChatType.GROUP, ChatType.SUPERGROUP}:
                    sent_poll = getattr(sent_message, "poll", None)
                    sent_poll_id = getattr(sent_poll, "id", "") if sent_poll else ""
                    if sent_poll_id:
                        with contextlib.suppress(Exception):
                            await register_published_poll(
                                poll_id=str(sent_poll_id),
                                quiz_id=item.quiz_id,
                                chat_id=int(target),
                                correct_option=poll_correct_index,
                                question=item.question,
                            )

                resolved_owner_settings = owner_settings
                if resolved_owner_settings is None:
                    resolved_owner_settings = (
                        await get_user_settings(item.owner_user_id)
                        if item.owner_user_id
                        else UserSettings(
                            default_target=None,
                            default_target_title="",
                            delete_source=DEFAULT_DELETE_SOURCE,
                            ai_enabled=True,
                            ai_model=OPENAI_MODEL,
                            ai_provider="auto",
                            ai_count=AI_DEFAULT_COUNT,
                            preferred_language="auto",
                            ai_specialty="",
                            delivery_mode="rich",
                            share_mode="both",
                            show_explanation=True,
                            confirmation_message=QUIZ_CONFIRMATION_MESSAGE,
                            ai_tool_mode="quiz",
                            fun_breaks=False,
                            fun_interval=6,
                            fun_style="mixed",
                        )
                    )

                if item.delete_source and item.source_chat_id and item.source_message_id:
                    delete_key = (item.source_chat_id, item.source_message_id)
                    if (
                        delete_key not in deleted_source_messages
                        and should_delete_source_message(item.delete_source, item.source_chat_type, item.source_chat_id)
                    ):
                        with contextlib.suppress(Exception):
                            await context.bot.delete_message(chat_id=item.source_chat_id, message_id=item.source_message_id)
                            deleted_source_messages.add(delete_key)
                            if len(deleted_source_messages) > 5000:
                                deleted_source_messages.clear()

                sent_chat = getattr(sent_message, "chat", None)
                await record_stats(
                    user_id=item.owner_user_id,
                    target=target,
                    chat_type=getattr(sent_chat, "type", target_chat_type) or "",
                    title=resolve_chat_title(sent_chat),
                )

                # Confirmation/action buttons: clean silent channels by default
                should_send_buttons = False
                if target_chat_type == ChatType.CHANNEL:
                    should_send_buttons = bool(isinstance(chat_cfg, dict) and chat_cfg.get("show_buttons", False))
                elif target_chat_type in {ChatType.GROUP, ChatType.SUPERGROUP}:
                    grp_btns = bool(chat_cfg.get("show_buttons", True)) if isinstance(chat_cfg, dict) else True
                    should_send_buttons = (
                        grp_btns
                        and resolved_owner_settings.confirmation_message
                        and resolved_owner_settings.delivery_mode != "fast"
                    )
                else:
                    should_send_buttons = (
                        resolved_owner_settings.confirmation_message
                        and resolved_owner_settings.delivery_mode != "fast"
                    )

                if should_send_buttons:
                    keyboard = await build_quiz_keyboard(
                        context,
                        quiz_id=item.quiz_id,
                        lang=item.lang,
                        include_explanation=bool(item.explanation) and resolved_owner_settings.show_explanation,
                        share_mode=resolved_owner_settings.share_mode,
                        question=item.question,
                    )
                    with contextlib.suppress(Exception):
                        msg_kwargs = {"protect_content": True} if protect_flag else {}
                        await context.bot.send_message(
                            chat_id=target,
                            text=get_text("quiz_sent", item.lang),
                            reply_markup=keyboard,
                            **msg_kwargs,
                        )

                await maybe_send_group_interlude(
                    context,
                    target,
                    target_chat_type,
                    resolved_owner_settings,
                    item.lang,
                    chat_settings=chat_cfg,
                )

                wait_interval = FAST_SEND_INTERVAL if resolved_owner_settings.delivery_mode == "fast" else SEND_INTERVAL
                if wait_interval > 0:
                    await asyncio.sleep(min(wait_interval, 0.5) if serverless_cap else wait_interval)
                return True
        except telegram.error.RetryAfter as exc:
            raw_wait = float(getattr(exc, "retry_after", 1)) + 0.5
            retry_wait = min(raw_wait, 15.0) if serverless_cap else raw_wait
            logger.warning("Flood control hit for target %s (attempt %s/%s). Waiting %.1fs...", target, attempts, max_retries, retry_wait)
            await asyncio.sleep(retry_wait)
        except telegram.error.BadRequest as exc:
            logger.warning("BadRequest while sending poll to %s: %s", target, exc)
            return False
        except Exception as exc:
            logger.exception("Error sending poll to %s: %s", target, exc)
            if attempts >= max_retries:
                return False
            await asyncio.sleep(1.0 if serverless_cap else 2.5)
    return False


def ensure_sender(target: Target, context: ContextTypes.DEFAULT_TYPE) -> None:
    active_tasks = [task for task in sender_tasks[target] if not task.done()]
    sender_tasks[target] = active_tasks
    target_sender_limit = 1 if PRESERVE_TARGET_ORDER else max(1, MAX_CONCURRENT_SEND)
    missing = target_sender_limit - len(active_tasks)
    for worker_idx in range(missing):
        task = context.application.create_task(_sender(target, context, worker_idx + len(active_tasks) + 1))
        sender_tasks[target].append(task)


async def _sender(target: Target, context: ContextTypes.DEFAULT_TYPE, worker_idx: int) -> None:
    logger.info("Sender task started for target %s worker %s", target, worker_idx)
    try:
        while True:
            item: SendItem = await send_queues[target].get()
            try:
                await deliver_quiz_item(item, context, max_retries=3, serverless_cap=False)
            finally:
                with contextlib.suppress(ValueError):
                    send_queues[target].task_done()
    except asyncio.CancelledError:
        logger.info("Sender task cancelled for %s worker %s", target, worker_idx)
        raise


async def enqueue_quiz_items(
    target: Target,
    quizzes: List[Tuple[str, List[str], int, str]],
    context: ContextTypes.DEFAULT_TYPE,
    owner_user_id: int,
    lang: str,
    source_chat_id: Optional[int] = None,
    source_chat_type: str = "",
    source_message_id: Optional[int] = None,
    delete_source: bool = False,
    category: str = "",
    direct: Optional[bool] = None,
) -> int:
    """Validate and deliver quizzes immediately (serverless/webhook) or queue for background workers (polling)."""
    use_direct = DIRECT_DELIVERY if direct is None else bool(direct)
    items: List[SendItem] = []
    for item in quizzes:
        question = item[0]
        options = item[1]
        correct_index = item[2]
        explanation = item[3] if len(item) > 3 else ""
        if not validate_mcq(question, options):
            continue
        quiz_id = hashlib.md5((question + ":::" + ":::".join(options)).encode()).hexdigest()
        items.append(
            SendItem(
                target=target,
                question=question,
                options=options,
                correct_option=correct_index,
                quiz_id=quiz_id,
                explanation=explanation,
                owner_user_id=owner_user_id,
                source_chat_id=source_chat_id,
                source_chat_type=source_chat_type,
                source_message_id=source_message_id,
                delete_source=delete_source,
                lang=lang,
                category=category,
            )
        )

    if not items:
        return 0

    if use_direct:
        # Batch-cache settings once per direct serverless delivery
        owner_cfg: Optional[UserSettings] = None
        if owner_user_id:
            with contextlib.suppress(Exception):
                owner_cfg = await get_user_settings(owner_user_id)
        chat_cfg: Optional[Dict] = None
        if isinstance(target, int) and target < 0:
            with contextlib.suppress(Exception):
                target_type_hint = source_chat_type if source_chat_id == target else ""
                chat_cfg = await get_group_settings(target, chat_type=target_type_hint)
        gp_flag = False
        with contextlib.suppress(Exception):
            gp_raw = (await get_bot_config("global_protect_content", "false") or "false").strip().lower()
            gp_flag = gp_raw in {"1", "true", "yes", "on"}

        delivered = 0
        deadline = time.monotonic() + 200.0
        for send_item in items:
            if time.monotonic() >= deadline:
                logger.warning("Direct delivery time budget reached after %s/%s items", delivered, len(items))
                break
            ok = await deliver_quiz_item(
                send_item,
                context,
                max_retries=3,
                serverless_cap=True,
                owner_settings=owner_cfg,
                chat_settings=chat_cfg,
                global_protect=gp_flag,
            )
            if ok:
                delivered += 1
        return delivered

    queued = 0
    for send_item in items:
        await send_queues[target].put(send_item)
        queued += 1
    if queued:
        ensure_sender(target, context)
    return queued


async def enqueue_mcq(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    explicit_target: Optional[Target] = None,
    owner_user_id: int = 0,
    is_private: bool = False,
    notify_fail: bool = False,
    text_override: Optional[str] = None,
    delete_source_override: Optional[bool] = None,
) -> bool:
    """Parse text and enqueue/deliver questions with skipped-block reporting."""
    raw_message_text = extract_message_text(message)
    try:
        settings = await get_user_settings(owner_user_id) if owner_user_id else UserSettings()
    except Exception:
        settings = UserSettings()
    lang = (
        settings.preferred_language
        if settings.preferred_language in {"ar", "en"}
        else infer_lang(getattr(getattr(message, "from_user", None), "language_code", None), raw_message_text)
    )

    target = explicit_target or settings.default_target or message.chat.id
    raw_text = text_override if text_override is not None else raw_message_text

    try:
        report = parse_mcq_with_report(raw_text)
        results = report["valid"]
        skipped = report["skipped"]
        categories = report["categories"]
    except Exception as exc:
        logger.exception("Parsing failed: %s", exc)
        if notify_fail:
            with contextlib.suppress(Exception):
                await message.reply_text(get_text("invalid_format", lang))
        return False

    if not results:
        if notify_fail:
            with contextlib.suppress(Exception):
                await message.reply_text(get_text("no_q", lang))
        return False

    should_del = (
        bool(delete_source_override)
        if delete_source_override is not None
        else should_delete_source_message(settings.delete_source, message.chat.type, message.chat.id)
    )
    first_category = next((c for c in categories if c), "")
    try:
        queued = await enqueue_quiz_items(
            target=target,
            quizzes=results,
            context=context,
            owner_user_id=owner_user_id,
            lang=lang,
            source_chat_id=message.chat.id,
            source_chat_type=message.chat.type,
            source_message_id=message.message_id,
            delete_source=should_del,
            category=first_category,
        )
        if queued > 0 and is_private:
            with contextlib.suppress(Exception):
                if skipped:
                    await message.reply_text(get_text("parse_report_partial", lang, valid=queued, skipped=len(skipped)))
                else:
                    await message.reply_text(get_text("batch_success", lang, count=queued))
    except asyncio.QueueFull:
        if notify_fail:
            with contextlib.suppress(Exception):
                await message.reply_text(get_text("queue_full", lang))
        return False

    return queued > 0


async def maybe_send_group_interlude(
    context: ContextTypes.DEFAULT_TYPE,
    target: Target,
    target_chat_type: str,
    owner_settings: UserSettings,
    lang: str,
    *,
    chat_settings: Optional[Dict] = None,
) -> None:
    if target_chat_type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return

    fun_enabled = owner_settings.fun_breaks
    interval = max(1, min(30, int(owner_settings.fun_interval or 6)))
    fun_style = owner_settings.fun_style

    if isinstance(target, int) and target < 0:
        with contextlib.suppress(Exception):
            gcfg = chat_settings if isinstance(chat_settings, dict) else await get_group_settings(target)
            if gcfg.get("fun_breaks"):
                fun_enabled = True
                interval = max(1, min(30, int(gcfg.get("fun_interval") or interval)))
                fun_style = gcfg.get("fun_style") or fun_style

    if not fun_enabled:
        return

    key = str(target)
    should_fire = False
    async with _get_interlude_lock():
        state = group_interlude_state[key]
        state["count"] = int(state.get("count", 0)) + 1
        if state["count"] >= interval:
            now = int(time.time())
            if now - int(state.get("last", 0)) >= 45:
                state["count"] = 0
                state["last"] = now
                should_fire = True
    if not should_fire:
        return

    selected_style = normalize_fun_style(fun_style)
    if selected_style == "mixed":
        fun_tool = random.choice(["trivia", "joke", "riddle", "icebreaker", "poll", "study"])
    else:
        fun_tool = selected_style if selected_style in {"joke", "riddle", "icebreaker", "poll", "study"} else "trivia"
    text = None
    if ai_service_available(owner_settings):
        try:
            text = await generate_ai_tool_text(
                fun_tool,
                "Create one short group break that is playful, relevant, and not distracting.",
                lang,
                owner_settings.ai_model,
                owner_settings.ai_specialty,
                settings=owner_settings,
            )
        except Exception:
            text = None
    if not text:
        text = local_fun_break_message(selected_style, lang)
    header = get_text("fun_break_header", lang)
    with contextlib.suppress(Exception):
        await context.bot.send_message(chat_id=target, text=f"{header}: {text}")
