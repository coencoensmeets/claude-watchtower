"""The model picked for a session the panel runs: kept, sent live, and passed on start."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from watchtower import owned  # noqa: E402


class OwnedModel(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sent = []
        patches = [
            mock.patch.object(owned, "OWNED_FILE", Path(tmp.name) / "owned.json"),
            mock.patch.object(owned, "owned_running", lambda sid: self.running),
            mock.patch.object(owned, "owned_write", lambda sid, frame: (self.sent.append(frame), True)[1]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.running = False

    def test_not_held_it_is_remembered_and_passed_as_model(self):
        ok, _ = owned.owned_set_model("sid", "sonnet")
        self.assertTrue(ok)
        self.assertEqual(self.sent, [])
        self.assertEqual(owned.load_owned()["sid"]["model"], "sonnet")
        self.assertEqual(owned._model_args("sid"), ["--model", "sonnet"])

    def test_default_passes_no_model(self):
        owned.owned_set_model("sid", "opus")
        owned.owned_set_model("sid", "default")
        self.assertNotIn("model", owned.load_owned()["sid"])
        self.assertEqual(owned._model_args("sid"), [])

    def test_held_it_is_switched_live(self):
        self.running = True
        ok, _ = owned.owned_set_model("sid", "haiku")
        self.assertTrue(ok)
        self.assertEqual(self.sent[0]["request"], {"subtype": "set_model", "model": "haiku"})

    def test_default_on_a_held_session_asks_for_no_model(self):
        self.running = True
        owned.owned_set_model("sid", "default")
        self.assertEqual(self.sent[0]["request"], {"subtype": "set_model"})

    def test_an_unknown_model_is_refused(self):
        ok, _ = owned.owned_set_model("sid", "gpt")
        self.assertFalse(ok)
        self.assertEqual(owned.load_owned(), {})

    def test_changing_the_mode_keeps_the_model(self):
        owned.owned_set_model("sid", "fable")
        owned.owned_set_mode("sid", "plan")
        self.assertEqual(owned.load_owned()["sid"], {"mode": "plan", "here": False, "model": "fable"})


if __name__ == "__main__":
    unittest.main()
