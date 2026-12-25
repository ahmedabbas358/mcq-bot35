"""
High-performance MCQ parser with fixed Arabic Abjad/Hijaa'i mapping, multi-line question
stems, category tag extraction, True/False detection, explanation extraction, and diagnostics.
"""

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from bot.config import (
    MAX_MCQ_BLOCK_LINES,
    MAX_OPTION_LENGTH,
    MAX_QUESTION_LENGTH,
)
from bot.constants import (
    ANSWER_KEYWORDS,
    ARABIC_ABJAD_LETTERS,
    ARABIC_DIGITS,
    ARABIC_HIJAAI_LETTERS,
    MCQ_BLOCK_START_RE,
    MCQ_EXPLANATION_RE,
    MCQ_OPTION_PATTERNS,
    MCQ_REFERENCE_ONLY_RE,
    MCQ_UNLABELED_OPTION_PATTERN,
    QUESTION_PREFIXES,
)
from bot.utils.helpers import has_arabic

_CATEGORY_RE = re.compile(r"^\s*(?:Category|Cat|Subject|Topic|Tag|التصنيف|المادة|القسم|الموضوع)\s*[:：\-]\s*(.+)$", re.I)
_INLINE_TAG_RE = re.compile(r"(?:^|\s)#([\w\u0600-\u06FF\-]{2,40})(?=\s|$)")
_ARABIC_OPTION_PREFIX_RE = re.compile(r"^\s*(?:[\(\[]?\s*)?([أاإآبتثجحخدزوهـ])\s*(?:[\)\].:\-–—])")
_INLINE_MARK_RE = re.compile(r"[\u2705\u2713\u2714\u2b50\u2728]|✔️|✅|⭐|\(صحيح\)|\(صح\)|\[صح\]")


def get_options_blob(options: List[str]) -> str:
    """Serialize options list to JSON string."""
    return json.dumps(options, ensure_ascii=False)


def parse_options_blob(blob: str) -> List[str]:
    """Deserialize options from JSON or delimiter string."""
    try:
        data = json.loads(blob)
        if isinstance(data, list):
            return [str(item) for item in data]
    except Exception:
        pass
    return [part for part in (blob or "").split(":::") if part]


def validate_mcq(question: str, options: List[str]) -> bool:
    """Validate question and options lengths and counts according to Telegram constraints."""
    if not question or not options:
        return False
    if len(question) > MAX_QUESTION_LENGTH:
        return False
    if len(options) < 2 or len(options) > 10:
        return False
    if any(len(opt) > MAX_OPTION_LENGTH for opt in options):
        return False
    return True


def is_mcq_question_start(line: str) -> bool:
    """Check if line looks like the start of a question."""
    return bool(MCQ_BLOCK_START_RE.match((line or "").strip()))


def is_mcq_option_line(line: str) -> bool:
    """Check if line matches any MCQ option patterns."""
    stripped = (line or "").strip()
    if stripped.startswith("#"):
        return False
    if _CATEGORY_RE.match(stripped):
        return False
    for pattern in MCQ_OPTION_PATTERNS:
        if re.match(pattern, stripped, re.I | re.U):
            return True
    return False


def is_mcq_answer_line(line: str) -> bool:
    """Check if line contains an answer indicator."""
    lowered = (line or "").strip().lower()
    if not lowered:
        return False
    for keyword in ANSWER_KEYWORDS:
        if keyword.lower() in lowered:
            return True
    return False


def is_mcq_explanation_line(line: str) -> bool:
    """Check if line introduces an explanation or reference note."""
    return bool(MCQ_EXPLANATION_RE.match((line or "").strip()))


def _normalize_arabic_digits(val: str) -> str:
    return "".join(ARABIC_DIGITS.get(char, char) for char in val)


def _select_arabic_map(raw_labels: List[str]) -> Dict[str, str]:
    """Choose Hijaa'i ordering when ت/ث appear as option labels; otherwise Abjad (أ ب ج د)."""
    cleaned = {lbl.strip() for lbl in raw_labels if lbl}
    if "ت" in cleaned or "ث" in cleaned:
        return ARABIC_HIJAAI_LETTERS
    return ARABIC_ABJAD_LETTERS


def _normalize_label(raw_label: str, arabic_map: Dict[str, str]) -> str:
    label = _normalize_arabic_digits((raw_label or "").strip())
    if label == "هـ":
        return arabic_map.get("هـ", "E")
    mapped = []
    for ch in label:
        if ch in arabic_map:
            mapped.append(arabic_map[ch])
        else:
            mapped.append(ch.upper())
    return "".join(mapped).strip()


def extract_explanation_from_lines(lines: List[str]) -> Tuple[List[str], str]:
    """Separate question/options lines from explanation lines."""
    cleaned_lines: List[str] = []
    explanation_parts: List[str] = []
    in_explanation = False

    for raw_line in lines:
        line = (raw_line or "").strip()
        if not line:
            continue
        if is_mcq_explanation_line(line):
            in_explanation = True
            content = re.sub(
                r"^\s*(?:Explanation|Exp|Reason|Note|Reference|Source|شرح|الشرح|تفسير|التفسير|توضيح|التوضيح|ملاحظة|مرجع)\s*[:：\-]\s*",
                "",
                line,
                flags=re.I,
            ).strip()
            if content:
                explanation_parts.append(content)
            continue
        if MCQ_REFERENCE_ONLY_RE.match(line):
            continue
        if in_explanation:
            if is_mcq_question_start(line):
                in_explanation = False
                cleaned_lines.append(line)
            else:
                explanation_parts.append(line)
        else:
            cleaned_lines.append(line)

    return cleaned_lines, " ".join(explanation_parts).strip()


def extract_category_and_clean_lines(lines: List[str]) -> Tuple[List[str], str]:
    """Extract optional Category:/التصنيف: line or standalone #tag metadata."""
    cleaned: List[str] = []
    category = ""
    for line in lines:
        stripped = (line or "").strip()
        cat_match = _CATEGORY_RE.match(stripped)
        if cat_match:
            if not category:
                category = cat_match.group(1).strip()[:60]
            continue
        # Standalone hashtag metadata line (e.g. "#biology")
        if re.fullmatch(r"#[\w\u0600-\u06FF\-]{2,40}", stripped):
            if not category:
                category = stripped[1:61]
            continue
        cleaned.append(stripped)
    return cleaned, category


def looks_like_mcq_batch(text: str) -> bool:
    """Heuristic check to determine if text looks like one or more MCQs."""
    raw = (text or "").strip()
    if not raw:
        return False
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    option_hits = sum(1 for line in lines if is_mcq_option_line(line))
    answer_hits = sum(1 for line in lines if is_mcq_answer_line(line))
    question_hits = sum(1 for line in lines if is_mcq_question_start(line))
    return option_hits >= 2 and (answer_hits >= 1 or question_hits >= 1)


def _match_option_line(line: str) -> Optional[Tuple[str, str]]:
    """Return (raw_label, text) if line is a labeled option (supports هـ)."""
    stripped = (line or "").strip()
    # Special check for Arabic "هـ)" before generic single-char regexes
    haa_match = re.match(r"^\s*(هـ)\s*[).:\-–—]\s*(.+)", stripped)
    if haa_match:
        return haa_match.group(1), haa_match.group(2)

    for pattern in MCQ_OPTION_PATTERNS:
        match = re.match(pattern, stripped, re.I | re.U)
        if match:
            return match.group(1), match.group(2)
    return None


def _parse_single_mcq_internal(block: str) -> Tuple[Optional[Tuple[str, List[str], int, str]], str, str]:
    """Internal single-block parser returning ((q, opts, idx, expl) | None, category, error_reason)."""
    block = re.sub(r"[\u200b\u200c\ufeff]", "", block)
    raw_lines = [line.strip() for line in block.splitlines() if line.strip()]
    if not raw_lines:
        return None, "", "empty_block"
    if len(raw_lines) > MAX_MCQ_BLOCK_LINES:
        return None, "", "block_too_long"

    lines, explanation = extract_explanation_from_lines(raw_lines)
    lines, category = extract_category_and_clean_lines(lines)
    if not lines:
        return None, category, "empty_after_metadata"

    # Pre-scan raw option labels to choose Abjad vs Hijaa'i mapping consistently
    prescanned_labels: List[str] = []
    for line in lines:
        m = _match_option_line(line)
        if m:
            prescanned_labels.append(m[0])
    arabic_map = _select_arabic_map(prescanned_labels)

    question_parts: List[str] = []
    options: List[Tuple[str, str]] = []
    raw_answer_label: Optional[str] = None
    answer_line = ""
    unlabeled_options: List[str] = []
    inline_correct_idx: Optional[int] = None
    seen_options_or_answer = False

    for line in lines:
        # Handle first line question prefix stripping before checking options
        if not question_parts:
            question_candidate = re.sub(
                r"^\s*(?:(?:Q(?:uestion)?|MCQ|س(?:ؤال)?)\s*[\d\u0660-\u0669\u06f0-\u06f9]*\s*[\).:\-]?"
                r"|[\[(]?\s*[\d\u0660-\u0669\u06f0-\u06f9]+\s*[\])\.:\-])\s*",
                "",
                line,
                flags=re.I,
            ).strip()
            if question_candidate and question_candidate != line and not is_mcq_option_line(question_candidate):
                question_parts.append(question_candidate)
                continue
            matched_prefix = False
            for prefix in QUESTION_PREFIXES:
                if line.lower().startswith(prefix.lower()):
                    stripped_q = re.sub(f"^{re.escape(prefix)}\\s*[:.\\-]?\\s*", "", line, flags=re.I).strip()
                    if stripped_q:
                        question_parts.append(stripped_q)
                        matched_prefix = True
                        break
            if matched_prefix:
                continue

        # Option line check
        opt_match = _match_option_line(line)
        if opt_match and question_parts:
            raw_lbl, text = opt_match
            is_marked_correct = bool(_INLINE_MARK_RE.search(text))
            if is_marked_correct:
                text = _INLINE_MARK_RE.sub("", text).strip()
                inline_correct_idx = len(options)

            norm_label = _normalize_label(raw_lbl, arabic_map)
            if norm_label:
                options.append((norm_label, text.strip()))
                seen_options_or_answer = True
                continue

        # Unlabeled bullet option
        unlabeled_match = re.match(MCQ_UNLABELED_OPTION_PATTERN, line, re.U)
        if unlabeled_match and question_parts:
            u_text = unlabeled_match.group(1).strip()
            if _INLINE_MARK_RE.search(u_text):
                inline_correct_idx = len(unlabeled_options)
                u_text = _INLINE_MARK_RE.sub("", u_text).strip()
            unlabeled_options.append(u_text)
            seen_options_or_answer = True
            continue

        # Answer line detection
        is_ans = False
        if raw_answer_label is None and any(kw.lower() in line.lower() for kw in ANSWER_KEYWORDS):
            # Avoid mistaking a regular question line containing words like "صحيح" or "key" for an answer line
            if seen_options_or_answer or re.search(r"[:：]|^(?:answer|ans|correct|solution|الإجابة|الجواب|الحل|الاجابة)\b", line, re.I):
                is_ans = True
                seen_options_or_answer = True
                answer_line = line.strip()
                patterns = [
                    r"[:：]\s*(هـ|[a-zأ-ي0-9\u0660-\u0669\u06f0-\u06f9])\s*$",
                    r"\bis\s+(هـ|[a-zأ-ي0-9])(?:\b|$)",
                    r"\bهي\s+(هـ|[a-zأ-ي0-9])(?:\s|$)",
                    r"[\(\[]\s*(هـ|[a-zأ-ي0-9])\s*[\)\]]\s*$",
                    r"\b(?:correct|صح|صحيح)\s*[:：\-]\s*(هـ|[a-zأ-ي0-9])",
                    r"[\u2714\u2705]\s*(هـ|[a-zأ-ي0-9])",
                ]
                for pat in patterns:
                    match = re.search(pat, line, re.I | re.U)
                    if match:
                        raw_answer_label = match.group(1).strip()
                        break
        if is_ans:
            continue

        # Multi-line question continuation (before options/answer appear)
        if not seen_options_or_answer:
            # Guard against standalone option line if question wasn't prefixed
            if opt_match and not question_parts:
                raw_lbl, text = opt_match
                norm_label = _normalize_label(raw_lbl, arabic_map)
                if norm_label:
                    options.append((norm_label, text.strip()))
                    seen_options_or_answer = True
                    continue
            question_parts.append(line)

    question = " ".join(question_parts).strip() if question_parts else None
    if question is None and lines:
        question = lines[0]
        if options and lines[0].startswith(options[0][0]):
            question = None

    if not options and 2 <= len(unlabeled_options) <= 10:
        options = [(chr(65 + idx), option) for idx, option in enumerate(unlabeled_options[:10])]

    # True / False fallback
    if question and not options and answer_line:
        lower_answer_line = answer_line.lower()
        if any(token in lower_answer_line for token in ["true", "false", "صح", "خطأ", "صحيح", "غلط"]):
            if has_arabic(question + answer_line):
                options = [("A", "صح"), ("B", "خطأ")]
            else:
                options = [("A", "True"), ("B", "False")]
            if any(token in lower_answer_line for token in ["true", "صح", "صحيح"]):
                raw_answer_label = "A"
            elif any(token in lower_answer_line for token in ["false", "خطأ", "غلط"]):
                raw_answer_label = "B"

    if not question:
        return None, category, "missing_question"
    if len(options) < 2:
        return None, category, "insufficient_options"

    option_texts = [item for _, item in options]

    # Inline checkmark takes priority
    if inline_correct_idx is not None and 0 <= inline_correct_idx < len(options):
        return (question, option_texts, inline_correct_idx, explanation), category, ""

    label_to_idx: Dict[str, int] = {}
    option_text_to_idx: Dict[str, int] = {}
    for idx, (label, option_text) in enumerate(options):
        clean_label = re.sub(r"[^A-Z0-9]", "", label.upper())
        label_to_idx[clean_label] = idx
        if clean_label.isdigit() and 1 <= int(clean_label) <= 26:
            label_to_idx[chr(64 + int(clean_label))] = idx
        option_text_to_idx[re.sub(r"\s+", " ", option_text).strip().lower()] = idx

    if raw_answer_label:
        norm_ans = _normalize_label(raw_answer_label, arabic_map)
        clean_answer = re.sub(r"[^A-Z0-9]", "", norm_ans)
        if clean_answer in label_to_idx:
            return (question, option_texts, label_to_idx[clean_answer], explanation), category, ""
        # Check raw Arabic word answers as well
        raw_lower = raw_answer_label.strip().lower()
        word_map = {
            "الأول": 0, "أول": 0, "الثاني": 1, "ثاني": 1,
            "الثالث": 2, "ثالث": 2, "الرابع": 3, "رابع": 3,
            "الخامس": 4, "خامس": 4, "first": 0, "second": 1,
        }
        if raw_lower in word_map and word_map[raw_lower] < len(options):
            return (question, option_texts, word_map[raw_lower], explanation), category, ""

    if answer_line:
        normalized_answer_line = re.sub(
            r"^(?:answer|ans|correct answer|correct|الإجابة الصحيحة|الإجابة|الجواب|الحل|solution)\s*[:：\-]?\s*",
            "",
            answer_line,
            flags=re.I,
        ).strip().lower()
        normalized_answer_line = re.sub(r"\s+", " ", normalized_answer_line)
        if normalized_answer_line in option_text_to_idx:
            return (question, option_texts, option_text_to_idx[normalized_answer_line], explanation), category, ""
        # Exact/substring match on option text
        for option_text, idx in option_text_to_idx.items():
            if option_text and len(option_text) >= 2 and option_text in normalized_answer_line:
                return (question, option_texts, idx, explanation), category, ""
        # Check ordinal words inside answer line
        ordinal_map = {
            "الأول": "A", "الثاني": "B", "الثالث": "C", "الرابع": "D", "الخامس": "E",
            "true": "A", "false": "B", "صح": "A", "خطأ": "B", "صحيح": "A", "غلط": "B",
        }
        for token, mapped in ordinal_map.items():
            if token in normalized_answer_line and mapped in label_to_idx:
                return (question, option_texts, label_to_idx[mapped], explanation), category, ""

    # Deferred answer (for bottom Answer Key section)
    return (question, option_texts, -1, explanation), category, "missing_answer"


def parse_single_mcq(block: str) -> Optional[Tuple[str, List[str], int, str]]:
    """Parse a single MCQ block into (question, options, correct_index, explanation)."""
    item, _, _ = _parse_single_mcq_internal(block)
    return item


def extract_batch_answer_keys(text: str) -> Dict[int, str]:
    """Parse batch answer keys at bottom of text like: 1-A, 2-C, 3-ج or 1-3."""
    keys: Dict[int, str] = {}
    pattern = re.compile(r"(?:^|[\s,;،])(?:Q|س)?(\d{1,3})[\s.:\-)_]+(هـ|[A-Ja-jأاإآبجدهوزح1-9]|10)(?=$|[\s,;،])", re.M)
    for match in pattern.finditer(text or ""):
        q_num = int(match.group(1))
        ans_raw = _normalize_arabic_digits(match.group(2).strip())
        if ans_raw.isdigit() and 1 <= int(ans_raw) <= 26:
            keys[q_num] = chr(64 + int(ans_raw))
        elif ans_raw == "هـ":
            keys[q_num] = "E"
        elif ans_raw in ARABIC_ABJAD_LETTERS:
            keys[q_num] = ARABIC_ABJAD_LETTERS[ans_raw]
        else:
            keys[q_num] = ans_raw.upper()
    return keys


def parse_mcq_with_report(text: str) -> Dict[str, Any]:
    """Parse text into valid MCQs plus detailed skipped-block diagnostics."""
    raw = (text or "").strip()
    if "|" in raw:
        raw = re.sub(r"\s*\|\s*", "\n", raw)
    # Only split inline options that follow non-whitespace text on the same line
    raw = re.sub(r"(?<=[^\s])[ \t]+([A-Da-dأ-د1-9][).:\-][ \t]+)(?=[^\s])", lambda m: "\n" + m.group(1).strip() + " ", raw)
    raw = re.sub(
        r"(?<=[^\s])[ \t]+((?:Answer|Ans|Correct Answer|الإجابة|الجواب)[ \t]*[:：\-][ \t]*)",
        lambda m: "\n" + m.group(1).strip() + " ",
        raw,
        flags=re.I,
    )

    bottom_keys: Dict[int, str] = {}
    key_section_match = re.search(
        r"(?:\n|^)\s*(?:Answers|Answer Key|مفتاح الحل|مفتاح الإجابة|الإجابات)\s*[:：\-]\s*(.+)$",
        raw,
        re.I | re.S,
    )
    if key_section_match:
        bottom_keys = extract_batch_answer_keys(key_section_match.group(1))
        raw = raw[:key_section_match.start()].strip()

    blocks: List[str] = []
    current: List[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            if current:
                blocks.append("\n".join(current))
                current = []
            continue
        # Keep a category/tag header line glued to the following question block
        if current and is_mcq_question_start(stripped):
            only_metadata = all(_CATEGORY_RE.match(l) or re.fullmatch(r"#[\w\u0600-\u06FF\-]{2,40}", l) for l in current)
            if only_metadata:
                current.append(stripped)
            else:
                blocks.append("\n".join(current))
                current = [stripped]
        else:
            current.append(stripped)
    if current:
        blocks.append("\n".join(current))

    candidates: List[Tuple[Optional[Tuple[str, List[str], int, str]], str, str, str]] = []
    for block in blocks:
        item, cat, err = _parse_single_mcq_internal(block)
        if item:
            candidates.append((item, cat, err, block))
            continue
        sub_blocks = re.split(
            r"(?=^\s*(?:(?:Q(?:uestion)?|MCQ|س(?:ؤال)?)\s*[\d\u0660-\u0669\u06f0-\u06f9]*\s*[\).:\-]?"
            r"|[\[(]?\s*[\d\u0660-\u0669\u06f0-\u06f9]+\s*[\])\.:\-]))",
            block,
            flags=re.M | re.I,
        )
        added_sub = False
        for sub_block in sub_blocks:
            if sub_block.strip() and sub_block.strip() != block.strip():
                sub_item, sub_cat, sub_err = _parse_single_mcq_internal(sub_block)
                if sub_item:
                    candidates.append((sub_item, sub_cat, sub_err, sub_block))
                    added_sub = True
        if not added_sub:
            candidates.append((None, cat, err or "unparseable", block))

    valid: List[Tuple[str, List[str], int, str]] = []
    categories: List[str] = []
    skipped: List[Dict[str, Any]] = []

    q_counter = 0
    for idx, (item, cat, err, block_text) in enumerate(candidates, start=1):
        if item is None:
            skipped.append({"index": idx, "reason": err, "preview": block_text[:80]})
            continue
        q_counter += 1
        q, opts, ans_idx, expl = item
        if (ans_idx is None or ans_idx < 0) and bottom_keys:
            key = bottom_keys.get(q_counter)
            if key:
                key_idx = ord(key) - 65 if "A" <= key <= "Z" else -1
                if 0 <= key_idx < len(opts):
                    ans_idx = key_idx
        if ans_idx is None or ans_idx < 0:
            skipped.append({"index": idx, "reason": "missing_answer", "preview": q[:80]})
            continue
        if not validate_mcq(q, opts):
            skipped.append({"index": idx, "reason": "length_or_count_limit", "preview": q[:80]})
            continue
        valid.append((q, opts, ans_idx, expl))
        categories.append(cat)

    return {
        "valid": valid,
        "categories": categories,
        "skipped": skipped,
        "total_blocks": len(candidates),
    }


def parse_mcq(text: str) -> List[Tuple[str, List[str], int, str]]:
    """Parse entire text into a list of (question, options, correct_index, explanation) tuples."""
    return parse_mcq_with_report(text)["valid"]
