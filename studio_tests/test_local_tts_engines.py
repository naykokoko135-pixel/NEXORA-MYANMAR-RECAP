import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from studio import local_tts, voice


class LocalTtsSelectionTests(unittest.TestCase):
    def test_local_engines_are_not_enabled_by_default(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertNotIn("myanmar", voice.ladder("story_female", None))
            self.assertNotIn("nara", voice.ladder("story_female", None))

    def test_local_engines_are_added_only_when_explicitly_enabled(self):
        env = {
            "NEXORA_TTS_ENGINES": "myanmar,nara,edge",
            "NEXORA_LOCAL_TTS_ENABLED": "1",
            "NEXORA_NARA_TTS_ENABLED": "true",
        }
        with patch.dict("os.environ", env, clear=True):
            self.assertEqual(voice.ladder("story_female", None), ["myanmar", "nara", "edge"])

    def test_myanmar_dispatches_to_existing_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "speech.wav"
            with patch.object(local_tts, "_synthesize_myanmar") as synth:
                local_tts.synthesize("myanmar", "မင်္ဂလာပါ", "story_female", target)
            synth.assert_called_once_with("မင်္ဂလာပါ", target)

    def test_nara_dispatches_to_nara_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "speech.wav"
            with patch.object(local_tts, "_synthesize_nara") as synth:
                local_tts.synthesize("nara", "မင်္ဂလာပါ Hello", "story_male", target)
            synth.assert_called_once_with("မင်္ဂလာပါ Hello", "story_male", target)


if __name__ == "__main__":
    unittest.main()
