"""Offline mock provider regression: mock rows survive local story fact filtering and meet QC."""
import json
import unittest
from unittest.mock import patch

from studio import mock_ai
from studio.base import script


class MockAiScriptTests(unittest.TestCase):
    def test_mock_generates_enough_unique_burmese_rows_after_local_factcheck(self):
        facts = '[{"time":"0.0-6.0s","description":"A character opens the wooden door and enters the room."}]'
        prompt = (
            "WORK: Test Cartoon (video recap style: action)\\n"
            "SECTION: Chronological story scenes 1\\n"
            f"SOURCE (ONLY plot evidence for this section; timestamps are chronological):\\n{facts}\\n\\n"
            "Previous section ended with: \\\"\\\"\\nWrite about 400 Burmese characters."
        )
        rows = json.loads(mock_ai.respond(prompt))
        filtered = script.local_check(rows, facts)
        self.assertGreaterEqual(len(rows), 20)
        self.assertGreaterEqual(len(filtered), 8)
        self.assertGreaterEqual(len({row["my"] for row in filtered}), 8)


if __name__ == "__main__":
    unittest.main()
