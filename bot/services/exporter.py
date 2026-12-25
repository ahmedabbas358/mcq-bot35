"""
Quiz exporter service outputting quizzes in JSON, CSV (up to 10 options),
Moodle/Anki GIFT, Anki TSV flashcards, printable HTML exam sheet, or plain Text.
"""

import csv
import html
import io
import json
from typing import Any, Dict, List, Tuple


def export_to_json(quizzes: List[Dict[str, Any]]) -> bytes:
    """Export quizzes to clean indented JSON format."""
    data = {
        "count": len(quizzes),
        "quizzes": quizzes,
    }
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def export_to_csv(quizzes: List[Dict[str, Any]]) -> bytes:
    """Export quizzes to CSV compatible with Microsoft Excel and Google Sheets (dynamic up to 10 options)."""
    max_opts = max([5] + [min(10, len(q.get("options") or [])) for q in quizzes]) if quizzes else 5
    output = io.StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_MINIMAL)
    header = ["Question"] + [f"Option {chr(65 + i)}" for i in range(max_opts)] + ["Correct Option", "Explanation"]
    writer.writerow(header)
    for q in quizzes:
        opts = q.get("options") or []
        padded = [opts[i] if i < len(opts) else "" for i in range(max_opts)]
        correct_idx = int(q.get("correct_option", 0) or 0)
        correct_letter = chr(65 + correct_idx) if 0 <= correct_idx < len(opts) else str(correct_idx)
        writer.writerow([q.get("question", ""), *padded, correct_letter, q.get("explanation", "")])
    return output.getvalue().encode("utf-8-sig")


def export_to_gift(quizzes: List[Dict[str, Any]]) -> bytes:
    """Export quizzes to GIFT format for Moodle and Anki flashcards."""
    lines = []
    for idx, q in enumerate(quizzes, start=1):
        question = (q.get("question") or "").strip().replace("~", "\\~").replace("=", "\\=").replace("{", "\\{").replace("}", "\\}")
        opts = q.get("options") or []
        correct_idx = int(q.get("correct_option", 0) or 0)
        explanation = (q.get("explanation") or "").strip()
        expl_suffix = f" #{explanation}" if explanation else ""

        gift_options = []
        for opt_idx, opt in enumerate(opts):
            clean_opt = str(opt).strip().replace("~", "\\~").replace("=", "\\=").replace("{", "\\{").replace("}", "\\}")
            if opt_idx == correct_idx:
                gift_options.append(f"={clean_opt}{expl_suffix}")
            else:
                gift_options.append(f"~{clean_opt}")

        body = " ".join(gift_options)
        lines.append(f"::Q{idx}:: {question} {{\n  {body}\n}}\n")

    return "\n".join(lines).encode("utf-8")


def export_to_anki_tsv(quizzes: List[Dict[str, Any]]) -> bytes:
    """Export quizzes to Anki-compatible tab-separated flashcards (Front<TAB>Back)."""
    lines = []
    for q in quizzes:
        question = str(q.get("question", "")).replace("\t", " ").replace("\n", "<br>")
        opts = q.get("options") or []
        opts_html = "<br>".join(f"{chr(65 + i)}) {str(o).replace(chr(9), ' ')}" for i, o in enumerate(opts))
        front = f"<b>{question}</b><br><br>{opts_html}"
        correct_idx = int(q.get("correct_option", 0) or 0)
        correct_label = chr(65 + correct_idx) if 0 <= correct_idx < len(opts) else "?"
        correct_text = str(opts[correct_idx]) if 0 <= correct_idx < len(opts) else ""
        explanation = str(q.get("explanation", "") or "").replace("\t", " ").replace("\n", "<br>")
        back = f"<b>{correct_label}) {correct_text}</b>"
        if explanation:
            back += f"<br><br><i>{explanation}</i>"
        lines.append(f"{front}\t{back}")
    return "\n".join(lines).encode("utf-8")


def export_to_html(quizzes: List[Dict[str, Any]], title: str = "MCQ Exam Sheet") -> bytes:
    """Export quizzes to a clean, self-contained printable HTML exam sheet with separate answer key."""
    has_ar = any("\u0600" <= ch <= "\u06FF" for q in quizzes for ch in str(q.get("question", "")))
    direction = "rtl" if has_ar else "ltr"
    lang_code = "ar" if has_ar else "en"
    cards = []
    key_rows = []
    for idx, q in enumerate(quizzes, start=1):
        opts = q.get("options") or []
        correct_idx = int(q.get("correct_option", 0) or 0)
        correct_letter = chr(65 + correct_idx) if 0 <= correct_idx < len(opts) else "?"
        opt_items = "".join(f"<li><strong>{chr(65 + i)})</strong> {html.escape(str(o))}</li>" for i, o in enumerate(opts))
        cards.append(
            f'<div class="q-card"><h3>{idx}. {html.escape(str(q.get("question", "")))}</h3><ul>{opt_items}</ul></div>'
        )
        expl = html.escape(str(q.get("explanation", "") or ""))
        expl_html = f'<div class="exp">{expl}</div>' if expl else ""
        key_rows.append(f"<tr><td>{idx}</td><td><strong>{correct_letter}</strong></td><td>{expl_html}</td></tr>")

    doc = f"""<!doctype html>
<html lang="{lang_code}" dir="{direction}">
<head>
<meta charset="utf-8">
<title>{html.escape(title)}</title>
<style>
  body {{ font-family: system-ui, -apple-system, 'Segoe UI', Tahoma, sans-serif; max-width: 820px; margin: 28px auto; padding: 0 20px; color: #0f172a; line-height: 1.6; }}
  h1 {{ border-bottom: 2px solid #2563eb; padding-bottom: 10px; }}
  .q-card {{ border: 1px solid #cbd5e1; border-radius: 10px; padding: 14px 18px; margin-bottom: 14px; page-break-inside: avoid; }}
  .q-card h3 {{ margin: 0 0 8px 0; font-size: 16px; }}
  .q-card ul {{ list-style: none; padding: 0; margin: 0; }}
  .q-card li {{ padding: 3px 0; }}
  .answer-key {{ margin-top: 32px; page-break-before: always; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 8px 10px; text-align: {'right' if has_ar else 'left'}; }}
  th {{ background: #eff6ff; }}
  .exp {{ color: #475569; font-size: 13px; }}
  @media print {{ .no-print {{ display: none; }} }}
</style>
</head>
<body>
  <div class="no-print" style="margin-bottom:16px;"><button onclick="window.print()">🖨️ {'طباعة / حفظ PDF' if has_ar else 'Print / Save PDF'}</button></div>
  <h1>{html.escape(title)} ({len(quizzes)})</h1>
  {''.join(cards)}
  <section class="answer-key">
    <h2>{'مفتاح الإجابات' if has_ar else 'Answer Key'}</h2>
    <table><thead><tr><th>#</th><th>{'الإجابة' if has_ar else 'Answer'}</th><th>{'التفسير' if has_ar else 'Explanation'}</th></tr></thead>
    <tbody>{''.join(key_rows)}</tbody></table>
  </section>
</body>
</html>"""
    return doc.encode("utf-8")


def export_to_text(quizzes: List[Dict[str, Any]]) -> bytes:
    """Export quizzes to formatted plain text."""
    lines = []
    for idx, q in enumerate(quizzes, start=1):
        lines.append(f"Q{idx}: {q.get('question', '')}")
        opts = q.get("options") or []
        for opt_idx, opt in enumerate(opts):
            label = chr(65 + opt_idx)
            lines.append(f"  {label}) {opt}")
        correct_idx = int(q.get("correct_option", 0) or 0)
        correct_label = chr(65 + correct_idx) if 0 <= correct_idx < len(opts) else str(correct_idx)
        lines.append(f"Answer: {correct_label}")
        if q.get("explanation"):
            lines.append(f"Explanation: {q['explanation']}")
        lines.append("")
    return "\n".join(lines).encode("utf-8")


def create_export_file(quizzes: List[Dict[str, Any]], format_type: str = "json") -> Tuple[str, bytes]:
    """Generate filename and byte payload based on chosen format."""
    fmt = format_type.strip().lower()
    if fmt == "csv":
        return "quizzes_export.csv", export_to_csv(quizzes)
    if fmt in {"gift", "moodle", "anki"}:
        return "quizzes_export.gift.txt", export_to_gift(quizzes)
    if fmt in {"anki_tsv", "tsv"}:
        return "quizzes_anki.tsv", export_to_anki_tsv(quizzes)
    if fmt == "html":
        return "quizzes_exam.html", export_to_html(quizzes)
    if fmt in {"text", "txt"}:
        return "quizzes_export.txt", export_to_text(quizzes)
    return "quizzes_export.json", export_to_json(quizzes)
