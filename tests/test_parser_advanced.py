"""
Advanced parser & document importer tests: Arabic Abjad/Hijaa'i mapping,
multi-line stems, category extraction, diagnostics, CSV, JSON, GIFT, and DOCX.
"""

import io
import json
import os
import sys
import unittest
import zipfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bot.parsers.document_parser import (
    parse_csv_quizzes,
    parse_gift_quizzes,
    parse_json_quizzes,
    parse_uploaded_document,
)
from bot.parsers.mcq_parser import (
    extract_batch_answer_keys,
    parse_mcq,
    parse_mcq_with_report,
)


def _make_minimal_docx(paragraphs):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        body = "".join(
            f'<w:p><w:r><w:t>{p}</w:t></w:r></w:p>' for p in paragraphs
        )
        xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:body>{body}</w:body></w:document>'
        )
        zf.writestr("word/document.xml", xml.encode("utf-8"))
    return buf.getvalue()


class TestParserAdvanced(unittest.TestCase):
    def test_arabic_abjad_options_and_answer_key(self):
        text = """
        التصنيف: جغرافيا
        س1: ما عاصمة السودان؟
        أ) القاهرة
        ب) عمان
        ج) الخرطوم
        د) الرياض

        س2: أكبر قارة؟
        أ) أوروبا
        ب) أفريقيا
        ج) أمريكا
        د) آسيا

        الإجابات:
        1 - ج
        2 - د
        """
        report = parse_mcq_with_report(text)
        self.assertEqual(len(report["valid"]), 2)
        self.assertEqual(report["valid"][0][2], 2)  # ج -> index 2 (الخرطوم)
        self.assertEqual(report["valid"][1][2], 3)  # د -> index 3 (آسيا)
        self.assertEqual(report["categories"][0], "جغرافيا")

    def test_arabic_hijaai_ordering(self):
        text = """
        س1: ما نتيجة 2+2؟
        أ) 3
        ب) 5
        ت) 4
        ث) 6
        الإجابة: ت
        """
        results = parse_mcq(text)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][2], 2)  # ت -> index 2 (4)
        self.assertEqual(results[0][1][2], "4")

    def test_multiline_question_stem_and_diagnostics(self):
        text = """
        Q1: Consider a right triangle with sides 3 and 4.
        What is the length of the hypotenuse?
        A) 4
        B) 5
        C) 6
        Answer: B

        Q2: Broken question without answer
        A) One
        B) Two
        """
        report = parse_mcq_with_report(text)
        self.assertEqual(len(report["valid"]), 1)
        self.assertIn("hypotenuse", report["valid"][0][0])
        self.assertEqual(report["valid"][0][2], 1)
        self.assertEqual(len(report["skipped"]), 1)
        self.assertEqual(report["skipped"][0]["reason"], "missing_answer")

    def test_extract_batch_answer_keys_arabic_and_numeric(self):
        keys = extract_batch_answer_keys("1 - أ, 2-ج, 3:د, 4)2")
        self.assertEqual(keys[1], "A")
        self.assertEqual(keys[2], "C")
        self.assertEqual(keys[3], "D")
        self.assertEqual(keys[4], "B")

    def test_csv_json_gift_and_docx_imports(self):
        csv_text = "Question,Option A,Option B,Option C,Correct Option,Explanation\nWhat is 1+1?,1,2,3,B,Basic math"
        self.assertEqual(len(parse_csv_quizzes(csv_text)), 1)
        self.assertEqual(parse_csv_quizzes(csv_text)[0][2], 1)

        json_text = json.dumps({
            "quizzes": [{"question": "Color of sky?", "options": ["Blue", "Green"], "correct_option": 0, "explanation": "Rayleigh"}]
        })
        self.assertEqual(len(parse_json_quizzes(json_text)), 1)

        gift_text = "::Q1:: Capital of Egypt? { ~Paris =Cairo #Capital ~Rome }"
        gift_parsed = parse_gift_quizzes(gift_text)
        self.assertEqual(len(gift_parsed), 1)
        self.assertEqual(gift_parsed[0][1][gift_parsed[0][2]], "Cairo")
        self.assertEqual(gift_parsed[0][3], "Capital")

        docx_bytes = _make_minimal_docx([
            "Q1: Fastest land animal?",
            "A) Lion",
            "B) Cheetah",
            "Answer: B",
        ])
        parsed_docx, raw = parse_uploaded_document(docx_bytes, "questions.docx")
        self.assertEqual(len(parsed_docx), 1)
        self.assertEqual(parsed_docx[0][2], 1)
        self.assertIn("Cheetah", raw)


if __name__ == "__main__":
    unittest.main()
