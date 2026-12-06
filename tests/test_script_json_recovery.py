import json
import unittest

from studio import mock_ai
from studio.base.script import parse_json


class ParseNarrationJsonTests(unittest.TestCase):
    def test_accepts_strict_json(self):
        self.assertEqual(parse_json('[{"my":"မင်္ဂလာပါ။","en":"Hello."}]'),
                         [{"my": "မင်္ဂလာပါ။", "en": "Hello."}])

    def test_recovers_python_style_single_quoted_json(self):
        raw = "[{'my': 'မင်္ဂလာပါ။', 'en': 'Hello.'}]"
        self.assertEqual(parse_json(raw), [{"my": "မင်္ဂလာပါ။", "en": "Hello."}])

    def test_extracts_json_from_markdown_and_leading_prose(self):
        raw = 'Here is the result:\n```json\n[{"my":"မင်္ဂလာပါ။","en":"Hello."}]\n```'
        self.assertEqual(parse_json(raw), [{"my": "မင်္ဂလာပါ။", "en": "Hello."}])

    def test_keeps_complete_items_from_truncated_array(self):
        raw = '[{"my":"ပထမစာကြောင်း။","en":"First."},{"my":"unfinished'
        self.assertEqual(parse_json(raw), [{"my": "ပထမစာကြောင်း။", "en": "First."}])

    def test_rejects_non_data_response(self):
        with self.assertRaises(ValueError):
            parse_json("I cannot produce a script.")


class MockFactcheckContractTests(unittest.TestCase):
    def test_factcheck_prompt_returns_verdict_object_not_narration_rows(self):
        prompt = """SOURCE VIDEO OBSERVATIONS (primary evidence, chronological):
        [{"time":"0-10s","description":"A character enters."}]
        BURMESE NARRATION + ENGLISH SUBTITLE PAIRS:
        0: MY=သူဝင်လာသည်။ | EN=The character enters.
        Return exactly one JSON object: {"unsupported": []}"""
        result = json.loads(mock_ai.respond(prompt, json_mode=True))
        self.assertEqual(result, {"unsupported": []})


if __name__ == "__main__":
    unittest.main()
