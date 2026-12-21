"""statusline.sh: the context percent when the harness sends no context_window_size, so the
window size comes from the model id.

Run: /usr/bin/python3 -m unittest discover -s ~/.claude-dotfiles/scripts/tests -p 'test_statusline*.py' -v
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "statusline.sh"
TOKENS = 100_000  # 10% of a 1M window, 50% of a 200k window


def percent(model_id):
    with tempfile.TemporaryDirectory() as home:
        transcript = Path(home) / "t.jsonl"
        transcript.write_text(json.dumps(
            {"type": "assistant", "message": {"role": "assistant", "usage": {"input_tokens": TOKENS}}}
        ) + "\n")
        blob = {"session_id": "s", "transcript_path": str(transcript), "model": {"id": model_id},
                "workspace": {"current_dir": home}}
        subprocess.run(["bash", str(SCRIPT)], input=json.dumps(blob), env=dict(os.environ, HOME=home),
                       capture_output=True, text=True, check=True)
        return int((Path(home) / ".claude" / "progress" / "ctx-s.txt").read_text())


class ContextWindowFallback(unittest.TestCase):
    def test_current_models_are_1m(self):
        for model in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2",
                      "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6",
                      "claude-sonnet-4-5-20250929[1m]"):
            with self.subTest(model=model):
                self.assertEqual(percent(model), 10)

    def test_older_models_are_200k(self):
        for model in ("claude-haiku-4-5-20251001", "claude-sonnet-4-5", "claude-sonnet-4-20250514",
                      "claude-opus-4-5-20251101", "claude-opus-4-1", "claude-opus-4-20250514",
                      "claude-3-7-sonnet-20250219"):
            with self.subTest(model=model):
                self.assertEqual(percent(model), 50)

    def test_unknown_model_uses_the_smaller_window(self):
        self.assertEqual(percent(""), 50)


if __name__ == "__main__":
    unittest.main()
