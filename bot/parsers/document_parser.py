"""
Document and structured file parser supporting .txt, .md, .csv, .json, .gift, and .docx
using pure Python stdlib (no heavy binary dependencies).
"""

import csv
import io
import json
import logging
import re
from typing import List, Optional, Tuple
import xml.etree.ElementTree as ET
import zipfile

from bot.constants import ARABIC_ABJAD_LETTERS, ARABIC_DIGITS
from bot.parsers.mcq_parser import parse_mcq, validate_mcq

logger = logging.getLogger(__name__)


def extract_text_from_bytes(data: bytes, filename: str = "") -> Optional[str]:
    """Decode raw bytes of a file using common encodings."""
    if not data:
        return None
    encodings = ["utf-8", "utf-8-sig", "utf-16", "cp1256", "windows-1256", "latin-1"]
    for enc in encodings:
        try:
            text = data.decode(enc).strip()
            if text:
                return text
        except (UnicodeDecodeError, LookupError):
            continue
    return None


def extract_text_from_docx(data: bytes) -> Optional[str]:
    """Extract paragraph text from a .docx archive using stdlib zipfile + ElementTree."""
    if not data:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs: List[str] = []
        for para in root.iter(f"{ns}p"):
            texts = [node.text for node in para.iter(f"{ns}t") if node.text]
            line = "".join(texts).strip()
            if line:
                paragraphs.append(line)
        return "\n".join(paragraphs).strip() or None
    except Exception as exc:
        logger.warning("Failed to extract text from docx: %s", exc)
        return None


def _parse_correct_index(raw_val: object, options: List[str]) -> Optional[int]:
    if raw_val is None:
        return None
    if isinstance(raw_val, int):
        return raw_val if 0 <= raw_val < len(options) else None
    text = str(raw_val).strip()
    if not text:
        return None
    norm_digits = "".join(ARABIC_DIGITS.get(c, c) for c in text)
    if norm_digits.isdigit():
        num = int(norm_digits)
        # Support 0-based JSON values only when caller explicitly passes int; CSV strings are usually 1-based or letters
        if 1 <= num <= len(options):
            return num - 1
        if num == 0 and len(options) > 0:
            return 0
    if text in ARABIC_ABJAD_LETTERS:
        letter = ARABIC_ABJAD_LETTERS[text]
        idx = ord(letter) - 65
        return idx if 0 <= idx < len(options) else None
    upper = text.upper()
    if len(upper) == 1 and "A" <= upper <= "Z":
        idx = ord(upper) - 65
        return idx if 0 <= idx < len(options) else None
    # Match exact option text
    lower = text.lower()
    for idx, opt in enumerate(options):
        if opt.strip().lower() == lower:
            return idx
    return None


def parse_csv_quizzes(text: str) -> List[Tuple[str, List[str], int, str]]:
    """Parse structured CSV quizzes (Question, Option A..J, Correct Option, Explanation)."""
    results: List[Tuple[str, List[str], int, str]] = []
    if not text or not text.strip():
        return results
    try:
        reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
        rows = [row for row in reader if any(cell.strip() for cell in row)]
        if not rows:
            return results

        header = [h.strip().lower() for h in rows[0]]
        has_header = any("question" in h or "سؤال" in h for h in header)
        data_rows = rows[1:] if has_header else rows

        if has_header:
            q_col = next((i for i, h in enumerate(header) if "question" in h or "سؤال" in h), 0)
            opt_cols = [i for i, h in enumerate(header) if h.startswith("option") or h.startswith("choice") or h.startswith("خيار")]
            ans_col = next((i for i, h in enumerate(header) if "correct" in h or "answer" in h or "إجابة" in h or "اجابة" in h), -1)
            exp_col = next((i for i, h in enumerate(header) if "explain" in h or "explanation" in h or "شرح" in h), -1)
            for row in data_rows:
                question = row[q_col].strip() if q_col < len(row) else ""
                options = [row[i].strip() for i in opt_cols if i < len(row) and row[i].strip()] if opt_cols else []
                ans_raw = row[ans_col].strip() if 0 <= ans_col < len(row) else ""
                explanation = row[exp_col].strip() if 0 <= exp_col < len(row) else ""
                correct_idx = _parse_correct_index(ans_raw, options)
                if correct_idx is not None and validate_mcq(question, options):
                    results.append((question, options, correct_idx, explanation))
        else:
            # Positional fallback: Question, OptA..OptD, Correct, Explanation
            for row in data_rows:
                if len(row) < 4:
                    continue
                question = row[0].strip()
                options = [c.strip() for c in row[1:-1] if c.strip()]
                if len(options) > 10:
                    options = options[:10]
                correct_idx = _parse_correct_index(row[-1].strip(), options)
                if correct_idx is not None and validate_mcq(question, options):
                    results.append((question, options, correct_idx, ""))
    except Exception as exc:
        logger.warning("CSV quiz import error: %s", exc)
    return results


def parse_json_quizzes(text: str) -> List[Tuple[str, List[str], int, str]]:
    """Parse JSON quiz export payloads (either list or {"quizzes": [...]})."""
    results: List[Tuple[str, List[str], int, str]] = []
    if not text or not text.strip():
        return results
    try:
        payload = json.loads(text.lstrip("\ufeff"))
        items = payload.get("quizzes", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        for item in items:
            if not isinstance(item, dict):
                continue
            question = str(item.get("question", "")).strip()
            options_raw = item.get("options") or []
            if not isinstance(options_raw, list):
                continue
            options = [str(o).strip() for o in options_raw if str(o).strip()]
            raw_ans = item.get("correct_option")
            if raw_ans is None:
                raw_ans = item.get("answer")
            correct_idx = raw_ans if isinstance(raw_ans, int) and 0 <= raw_ans < len(options) else _parse_correct_index(raw_ans, options)
            explanation = str(item.get("explanation", "") or "").strip()
            if correct_idx is not None and validate_mcq(question, options):
                results.append((question, options, correct_idx, explanation))
    except Exception as exc:
        logger.warning("JSON quiz import error: %s", exc)
    return results


def parse_gift_quizzes(text: str) -> List[Tuple[str, List[str], int, str]]:
    """Parse Moodle/Anki GIFT formatted questions."""
    results: List[Tuple[str, List[str], int, str]] = []
    if not text or not text.strip():
        return results
    pattern = re.compile(r"(?:::[^:]+::\s*)?([^{}\n][^{}]*?)\s*\{([^{}]+)\}", re.S)
    for match in pattern.finditer(text):
        question = match.group(1).strip()
        question = re.sub(r"\\([~={}])", r"\1", question)
        body = match.group(2).strip()
        options: List[str] = []
        correct_idx: Optional[int] = None
        explanation = ""
        # Split on unescaped '=' or '~'
        tokens = re.split(r"(?<!\\)(?=[=~])", body)
        for tok in tokens:
            tok = tok.strip()
            if not tok or tok[0] not in {"=", "~"}:
                continue
            is_correct = tok[0] == "="
            content = tok[1:].strip()
            if "#" in content:
                opt_part, expl_part = content.split("#", 1)
                content = opt_part.strip()
                if is_correct and expl_part.strip():
                    explanation = expl_part.strip()
            content = re.sub(r"\\([~={}])", r"\1", content).strip()
            if content:
                if is_correct and correct_idx is None:
                    correct_idx = len(options)
                options.append(content)
        if correct_idx is not None and validate_mcq(question, options):
            results.append((question, options, correct_idx, explanation))
    return results


def parse_uploaded_document(data: bytes, filename: str = "") -> Tuple[List[Tuple[str, List[str], int, str]], str]:
    """Extract raw text and parse quizzes from .txt, .md, .csv, .json, .gift, or .docx files."""
    lower = (filename or "").strip().lower()
    if lower.endswith(".docx"):
        raw_text = extract_text_from_docx(data) or ""
        return (parse_mcq(raw_text) if raw_text else []), raw_text

    raw_text = extract_text_from_bytes(data, filename) or ""
    if not raw_text:
        return [], ""

    if lower.endswith(".json"):
        quizzes = parse_json_quizzes(raw_text)
        return quizzes or parse_mcq(raw_text), raw_text

    if lower.endswith(".csv"):
        quizzes = parse_csv_quizzes(raw_text)
        return quizzes or parse_mcq(raw_text), raw_text

    if lower.endswith(".gift") or lower.endswith(".gift.txt"):
        quizzes = parse_gift_quizzes(raw_text)
        return quizzes or parse_mcq(raw_text), raw_text

    return parse_mcq(raw_text), raw_text


async def read_telegram_file(bot, file_id: str, filename: str = "") -> Optional[str]:
    """Download and decode a Telegram document file."""
    try:
        tg_file = await bot.get_file(file_id)
        file_bytes = await tg_file.download_as_bytearray()
        raw = bytes(file_bytes)
        if (filename or "").lower().endswith(".docx"):
            return extract_text_from_docx(raw)
        return extract_text_from_bytes(raw, filename)
    except Exception as exc:
        logger.warning("Failed to read telegram document %s (%s): %s", file_id, filename, exc)
        return None


async def read_telegram_file_bytes(bot, file_id: str) -> Optional[bytes]:
    """Download raw bytes of a Telegram document file."""
    try:
        tg_file = await bot.get_file(file_id)
        file_bytes = await tg_file.download_as_bytearray()
        return bytes(file_bytes)
    except Exception as exc:
        logger.warning("Failed to download telegram document bytes %s: %s", file_id, exc)
        return None
