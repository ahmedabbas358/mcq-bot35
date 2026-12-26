"""
Async AI Service supporting OpenAI, Gemini, Groq, OpenRouter, Ollama, and compatible
backends via AsyncOpenAI, with timeouts, multi-provider failover, structured result
objects (no global race condition), and offline heuristic fallback.
"""

import asyncio
from dataclasses import dataclass
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from openai import AsyncOpenAI
except Exception:
    AsyncOpenAI = None

from bot.config import (
    AI_BACKEND_FAILURE_COOLDOWN,
    AI_MAX_SOURCE_CHARS,
    AI_OFFLINE_FALLBACK,
    AI_REQUEST_TIMEOUT,
    GEMINI_API_KEY,
    GEMINI_MODEL,
    OPENAI_BASE_URL,
    OPENAI_MODEL,
    OPENAI_REASONING_EFFORT,
    UserSettings,
)
from bot.constants import (
    AI_PROVIDER_CATALOG,
    AI_TOOL_SPECS,
)
from bot.parsers.mcq_parser import validate_mcq
from bot.services.offline_ai import (
    local_ai_tool_text,
    local_quiz_pack,
)
from bot.utils.helpers import (
    normalize_ai_provider,
    normalize_ai_tool,
    resolve_runtime_model,
)

logger = logging.getLogger(__name__)

_async_clients: Dict[Tuple[str, str], Any] = {}
_ai_backend_failure_cache: Dict[Tuple[str, str, str, str], float] = {}


@dataclass
class AIGenerationResult:
    quizzes: List[Tuple[str, List[str], int, str]]
    used_fallback: bool = False
    provider: str = "offline"
    model: str = "local"


@dataclass
class AIToolResult:
    text: str
    used_fallback: bool = False
    provider: str = "offline"
    model: str = "local"


def resolve_ai_runtime(
    settings: Optional[UserSettings] = None,
    model_override: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], str]:
    """Resolve API key, base URL, and model name for the active user settings."""
    provider = normalize_runtime_provider(settings)
    model = (model_override or (settings.ai_model if settings else "") or OPENAI_MODEL).strip() or OPENAI_MODEL

    if provider == "ollama":
        return "ollama", (OPENAI_BASE_URL or "http://localhost:11434/v1"), (model_override or model or "qwen2.5:14b-instruct").strip() or "qwen2.5:14b-instruct"

    if provider == "gemini":
        return GEMINI_API_KEY or None, "https://generativelanguage.googleapis.com/v1beta/openai/", (model_override or GEMINI_MODEL).strip() or GEMINI_MODEL

    preset = AI_PROVIDER_CATALOG.get(provider, AI_PROVIDER_CATALOG["auto"])
    if preset.get("mode") != "compatible" and provider not in {"auto", "custom"}:
        return None, None, model

    base_url = (preset.get("base_url") or OPENAI_BASE_URL or "").strip()
    api_key = ""
    key_env = preset.get("api_key_env") or ""
    if key_env:
        api_key = os.getenv(key_env, "").strip()
    if not api_key:
        api_key = os.getenv("AI_API_KEY", "").strip() or os.getenv("OPENAI_API_KEY", "").strip()

    if provider == "custom":
        base_url = OPENAI_BASE_URL
        api_key = os.getenv("AI_API_KEY", "").strip() or os.getenv("OPENAI_API_KEY", "").strip()

    if not api_key and base_url and (base_url.startswith("http://localhost") or base_url.startswith("http://127.0.0.1")):
        api_key = "ollama"

    if provider == "auto" and settings and settings.ai_model:
        model = settings.ai_model

    return api_key or None, base_url or None, model


def _build_failover_candidates(settings: Optional[UserSettings], model_override: Optional[str] = None) -> List[Tuple[str, str, Optional[str], str]]:
    """Return ordered list of (provider, api_key, base_url, model) candidates for failover."""
    candidates: List[Tuple[str, str, Optional[str], str]] = []
    seen = set()

    primary_provider = normalize_runtime_provider(settings)
    p_key, p_url, p_model = resolve_ai_runtime(settings, model_override)
    if p_key:
        sig = (primary_provider, p_key, p_url or "", p_model)
        candidates.append((primary_provider, p_key, p_url, p_model))
        seen.add(sig)

    # Secondary cloud providers if env keys are configured
    fallback_specs = [
        ("gemini", os.getenv("GEMINI_API_KEY", "").strip(), "https://generativelanguage.googleapis.com/v1beta/openai/", GEMINI_MODEL),
        ("groq", os.getenv("GROQ_API_KEY", "").strip(), "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile"),
        ("openrouter", os.getenv("OPENROUTER_API_KEY", "").strip(), "https://openrouter.ai/api/v1", "openai/gpt-4o-mini"),
        ("openai", os.getenv("OPENAI_API_KEY", "").strip(), "https://api.openai.com/v1", OPENAI_MODEL),
    ]
    for prov, key, url, mdl in fallback_specs:
        if not key:
            continue
        sig = (prov, key, url, mdl)
        if sig not in seen:
            candidates.append((prov, key, url, mdl))
            seen.add(sig)

    return candidates


def _ai_backend_signature(settings: Optional[UserSettings] = None, model_override: Optional[str] = None) -> Tuple[str, str, str, str]:
    provider = normalize_runtime_provider(settings)
    api_key, base_url, model = resolve_ai_runtime(settings, model_override)
    return provider, api_key or "", base_url or "", model or ""


def _prune_ai_backend_failures() -> None:
    if not _ai_backend_failure_cache:
        return
    now = time.time()
    for key, expires_at in list(_ai_backend_failure_cache.items()):
        if expires_at <= now:
            _ai_backend_failure_cache.pop(key, None)


def ai_backend_temporarily_disabled(settings: Optional[UserSettings] = None, model_override: Optional[str] = None) -> bool:
    if AI_BACKEND_FAILURE_COOLDOWN <= 0:
        return False
    _prune_ai_backend_failures()
    return _ai_backend_failure_cache.get(_ai_backend_signature(settings, model_override), 0.0) > time.time()


def mark_ai_backend_failed(settings: Optional[UserSettings] = None, model_override: Optional[str] = None, sig: Optional[Tuple[str, str, str, str]] = None) -> None:
    if AI_BACKEND_FAILURE_COOLDOWN <= 0:
        return
    target_sig = sig or _ai_backend_signature(settings, model_override)
    _ai_backend_failure_cache[target_sig] = time.time() + AI_BACKEND_FAILURE_COOLDOWN


def clear_ai_backend_failure(settings: Optional[UserSettings] = None, model_override: Optional[str] = None, sig: Optional[Tuple[str, str, str, str]] = None) -> None:
    target_sig = sig or _ai_backend_signature(settings, model_override)
    _ai_backend_failure_cache.pop(target_sig, None)


def _get_client_for(api_key: str, base_url: Optional[str]) -> Optional[Any]:
    if not api_key or AsyncOpenAI is None:
        return None
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    cache_key = (api_key, base_url or "", loop_id)
    if cache_key not in _async_clients:
        if len(_async_clients) > 32:
            _async_clients.clear()
        kwargs: Dict[str, Any] = {
            "api_key": api_key,
            "timeout": AI_REQUEST_TIMEOUT,
            "max_retries": 1,
        }
        if base_url:
            kwargs["base_url"] = base_url
        _async_clients[cache_key] = AsyncOpenAI(**kwargs)
    return _async_clients[cache_key]


def get_openai_client(settings: Optional[UserSettings] = None) -> Optional[Any]:
    """Return primary AsyncOpenAI client if configured and not cooling down."""
    if ai_backend_temporarily_disabled(settings):
        return None
    api_key, base_url, _ = resolve_ai_runtime(settings)
    if not api_key:
        return None
    return _get_client_for(api_key, base_url)


def ai_service_available(settings: Optional[UserSettings] = None) -> bool:
    if AsyncOpenAI is None:
        return False
    _prune_ai_backend_failures()
    now = time.time()
    for prov, key, url, mdl in _build_failover_candidates(settings):
        sig = (prov, key, url or "", mdl)
        if _ai_backend_failure_cache.get(sig, 0.0) <= now:
            return True
    return False


def normalize_runtime_provider(settings: Optional[UserSettings] = None) -> str:
    provider = normalize_ai_provider(settings.ai_provider if settings else "auto")
    if provider != "auto":
        return provider
    has_openai_like_runtime = bool(OPENAI_BASE_URL or os.getenv("AI_API_KEY", "").strip() or os.getenv("OPENAI_API_KEY", "").strip())
    if not has_openai_like_runtime and os.getenv("GEMINI_API_KEY", "").strip():
        return "gemini"
    return provider


def is_gemini_runtime(settings: Optional[UserSettings] = None) -> bool:
    return normalize_runtime_provider(settings) == "gemini"


def extract_ai_response_text(response: Any, gemini_runtime: bool = False) -> str:
    """Extract string content from diverse OpenAI / Gemini SDK response objects."""
    if hasattr(response, "choices") and response.choices:
        choice = response.choices[0]
        if hasattr(choice, "message") and hasattr(choice.message, "content"):
            return choice.message.content or ""
    if hasattr(response, "output_text") and response.output_text:
        return str(response.output_text)
    if hasattr(response, "text"):
        return response.text or ""
    if hasattr(response, "content"):
        return response.content or ""
    if hasattr(response, "output") and response.output:
        return str(response.output)
    return str(response)


def normalize_ai_correct_option(raw_value: Any, options_len: int) -> Optional[int]:
    """Map AI response correct_option (integer, letter, or string) to valid 0-based index."""
    if isinstance(raw_value, int):
        return raw_value if 0 <= raw_value < options_len else None
    if isinstance(raw_value, str):
        val = raw_value.strip().upper()
        if val.isdigit():
            idx = int(val)
            return idx if 0 <= idx < options_len else None
        if len(val) == 1 and "A" <= val <= "Z":
            idx = ord(val) - ord("A")
            return idx if 0 <= idx < options_len else None
    return None


def clean_json_text(raw_text: str) -> str:
    """Extract raw JSON substring from markdown code blocks or wrappers."""
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def extract_json_object(raw_text: str) -> Dict[str, Any]:
    """Robustly parse JSON object even when surrounded by markdown fences or prose."""
    cleaned = clean_json_text(raw_text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            return {"quizzes": parsed}
    except Exception:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(cleaned[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    a_start = cleaned.find("[")
    a_end = cleaned.rfind("]")
    if a_start != -1 and a_end > a_start:
        parsed = json.loads(cleaned[a_start : a_end + 1])
        if isinstance(parsed, list):
            return {"quizzes": parsed}

    raise ValueError("Could not extract valid JSON object from AI output")


def validate_ai_response(payload: dict, expected_count: int) -> List[Tuple[str, List[str], int, str]]:
    """Validate structure of AI JSON response."""
    quizzes = payload.get("quizzes")
    if not isinstance(quizzes, list) or not quizzes:
        raise ValueError("AI returned no quizzes")

    valid_items: List[Tuple[str, List[str], int, str]] = []
    for item in quizzes[:expected_count]:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question", "")).strip()
        options_raw = item.get("options") or []
        if not isinstance(options_raw, list):
            continue
        options = [str(opt).strip() for opt in options_raw if str(opt).strip()]
        correct = normalize_ai_correct_option(item.get("correct_option"), len(options))
        explanation = str(item.get("explanation", "")).strip()
        if validate_mcq(question, options) and correct is not None:
            valid_items.append((question, options, correct, explanation[:700]))

    if not valid_items:
        raise ValueError("AI output did not contain valid quizzes")
    return valid_items


async def _call_chat_completion(
    client: Any,
    provider: str,
    model: str,
    messages: List[Dict[str, str]],
    temperature: float,
    max_tokens: int,
    json_mode: bool = False,
) -> Any:
    kwargs: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode and provider in {"openai", "groq", "openrouter", "deepseek", "mistral"}:
        kwargs["response_format"] = {"type": "json_object"}
    try:
        return await client.chat.completions.create(**kwargs)
    except Exception:
        # Retry without response_format if provider/model rejects it
        kwargs.pop("response_format", None)
        return await client.chat.completions.create(**kwargs)


async def generate_quizzes_with_meta(
    mode: str,
    payload: str,
    lang: str,
    count: int,
    model: str,
    specialty: str = "",
    settings: Optional[UserSettings] = None,
) -> AIGenerationResult:
    """Generate MCQs using failover chain and return structured AIGenerationResult."""
    count = max(1, min(10, count))
    trimmed = payload.strip()[:AI_MAX_SOURCE_CHARS]
    language_name = "Arabic" if lang == "ar" else "English"
    specialty_text = specialty.strip() or ("general education" if lang == "en" else "التعليم العام")
    diff = getattr(settings, "difficulty", "medium") if settings else "medium"
    if diff == "easy":
        diff_instruction = "Difficulty Level: Easy (focus on direct recall, clear facts, and foundational concepts)."
    elif diff == "hard":
        diff_instruction = "Difficulty Level: Hard (focus on deep analysis, complex application, edge cases, and critical thinking)."
    else:
        diff_instruction = "Difficulty Level: Medium (balanced mix of understanding and practical application)."

    system_prompt = (
        "You are an assessment designer. Return JSON only. "
        "Create high-quality multiple-choice questions with exactly 4 options each. "
        "Use zero-based integers for correct_option. "
        "Keep questions concise, avoid duplicate options, and keep explanations brief. "
        "Do not invent facts. If the source is insufficient, only ask about explicit content. "
        f"Return exactly {count} quizzes and do not stop early. "
        f"Act like a specialist in this domain: {specialty_text}. {diff_instruction} "
        "The response JSON must be an object with a single key named quizzes."
    )
    if mode == "topic":
        user_prompt = (
            f"Generate {count} MCQ quizzes in {language_name} from this topic:\n"
            f"{trimmed}\n\n"
            'Return JSON: {"quizzes":[{"question":"...","options":["...","...","...","..."],"correct_option":0,"explanation":"..."}]}'
        )
    else:
        user_prompt = (
            f"Read the following source text and create {count} MCQ quizzes in {language_name} that test understanding.\n\n"
            f"Source text:\n{trimmed}\n\n"
            'Return JSON: {"quizzes":[{"question":"...","options":["...","...","...","..."],"correct_option":0,"explanation":"..."}]}'
        )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    _prune_ai_backend_failures()
    now = time.time()
    candidates = _build_failover_candidates(settings, model) if AsyncOpenAI is not None else []
    valid_items: List[Tuple[str, List[str], int, str]] = []
    used_provider = "offline"
    used_model = "local"

    for prov, key, url, cand_model in candidates:
        sig = (prov, key, url or "", cand_model)
        if _ai_backend_failure_cache.get(sig, 0.0) > now:
            continue
        client = _get_client_for(key, url)
        if client is None:
            continue
        try:
            response = await _call_chat_completion(
                client=client,
                provider=prov,
                model=cand_model,
                messages=messages,
                temperature=0.1,
                max_tokens=min(6000, 1000 + count * 420),
                json_mode=True,
            )
            raw_text = extract_ai_response_text(response, gemini_runtime=(prov == "gemini"))
            payload_json = extract_json_object(raw_text)
            valid_items = validate_ai_response(payload_json, count)
            clear_ai_backend_failure(sig=sig)
            used_provider = prov
            used_model = cand_model
            if len(valid_items) >= count:
                return AIGenerationResult(quizzes=valid_items[:count], used_fallback=False, provider=prov, model=cand_model)
            break
        except Exception as exc:
            mark_ai_backend_failed(sig=sig)
            logger.warning("AI quiz provider %s (%s) failed: %s", prov, cand_model, exc)

    if not valid_items and not AI_OFFLINE_FALLBACK:
        raise RuntimeError("AI is unavailable")

    used_fallback = len(valid_items) < count
    if used_fallback and AI_OFFLINE_FALLBACK:
        seen = {
            (q.strip().lower(), tuple(o.strip().lower() for o in opts), c)
            for q, opts, c, _ in valid_items
        }
        for q, opts, c, expl in local_quiz_pack(trimmed, lang, count, mode):
            sig_q = (q.strip().lower(), tuple(o.strip().lower() for o in opts), c)
            if sig_q in seen:
                continue
            valid_items.append((q, opts, c, expl))
            seen.add(sig_q)
            if len(valid_items) >= count:
                break

    return AIGenerationResult(
        quizzes=valid_items[:count],
        used_fallback=used_fallback,
        provider=used_provider,
        model=used_model,
    )


async def generate_quizzes_with_ai(
    mode: str,
    payload: str,
    lang: str,
    count: int,
    model: str,
    specialty: str = "",
    settings: Optional[UserSettings] = None,
) -> List[Tuple[str, List[str], int, str]]:
    """Backward-compatible wrapper returning only the quiz tuples list."""
    result = await generate_quizzes_with_meta(mode, payload, lang, count, model, specialty, settings=settings)
    generate_quizzes_with_ai.last_used_fallback = result.used_fallback  # type: ignore[attr-defined]
    return result.quizzes


def build_ai_tool_prompt(tool: str, payload: str, lang: str, specialty: str) -> Tuple[str, str, float, int]:
    raw_tool = (tool or "").strip().lower().replace(" ", "")
    selected = "trivia" if raw_tool == "trivia" else normalize_ai_tool(raw_tool)
    spec = AI_TOOL_SPECS.get(selected, AI_TOOL_SPECS["summary"])
    language_name = "Arabic" if lang == "ar" else "English"
    specialty_text = specialty.strip() or ("general education" if lang == "en" else "التعليم العام")
    system_prompt = (
        f"You are a precise educational assistant specialized in {specialty_text}. "
        f"Reply only in {language_name}. "
        f"Follow this task: {spec['instruction']}"
    )
    user_prompt = payload.strip() or ("Give a useful response." if lang == "en" else "قدّم رداً مفيداً.")
    return system_prompt, user_prompt, float(spec["temperature"]), int(spec["max_tokens"])


async def generate_ai_tool_with_meta(
    tool: str,
    payload: str,
    lang: str,
    model: str,
    specialty: str = "",
    settings: Optional[UserSettings] = None,
) -> AIToolResult:
    """Generate specialized AI study tool output with failover and structured metadata."""
    raw_tool = (tool or "").strip().lower().replace(" ", "")
    selected = "trivia" if raw_tool == "trivia" else normalize_ai_tool(raw_tool)
    if selected == "quiz":
        raise ValueError("quiz tool should use quiz flow")

    system_prompt, user_prompt, temperature, max_tokens = build_ai_tool_prompt(selected, payload, lang, specialty)
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    _prune_ai_backend_failures()
    now = time.time()
    candidates = _build_failover_candidates(settings, model) if AsyncOpenAI is not None else []
    for prov, key, url, cand_model in candidates:
        sig = (prov, key, url or "", cand_model)
        if _ai_backend_failure_cache.get(sig, 0.0) > now:
            continue
        client = _get_client_for(key, url)
        if client is None:
            continue
        try:
            response = await _call_chat_completion(
                client=client,
                provider=prov,
                model=cand_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=False,
            )
            text = clean_json_text(extract_ai_response_text(response, gemini_runtime=(prov == "gemini")))
            if not text:
                raise ValueError("AI returned empty text")
            clear_ai_backend_failure(sig=sig)
            return AIToolResult(text=text, used_fallback=False, provider=prov, model=cand_model)
        except Exception as exc:
            mark_ai_backend_failed(sig=sig)
            logger.warning("AI tool provider %s (%s) failed: %s", prov, cand_model, exc)

    if not AI_OFFLINE_FALLBACK:
        raise RuntimeError("AI is unavailable")
    return AIToolResult(text=local_ai_tool_text(selected, payload, lang), used_fallback=True, provider="offline", model="local")


async def generate_ai_tool_text(
    tool: str,
    payload: str,
    lang: str,
    model: str,
    specialty: str = "",
    settings: Optional[UserSettings] = None,
) -> str:
    """Backward-compatible wrapper returning only the generated string."""
    result = await generate_ai_tool_with_meta(tool, payload, lang, model, specialty, settings=settings)
    generate_ai_tool_text.last_used_fallback = result.used_fallback  # type: ignore[attr-defined]
    return result.text
