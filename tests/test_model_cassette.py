"""A recorded live run replays offline without API calls and fails loudly on changed requests."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import chatgpt, host


class ModelCassette(unittest.TestCase):
    def test_record_then_replay_results_and_errors_without_transport(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "cassette.jsonl"
            outcomes = iter([{"answer": 1}, host.OutputTruncated("limit")])
            def post(request, api_key, timeout):
                outcome = next(outcomes)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            with patch.dict(os.environ, {"RESEARCH_MODEL_CASSETTE": f"record:{path}"}), \
                    patch.object(host, "_post", post):
                self.assertEqual(host.model("ask", {"n": 1}, api_key="k"), {"answer": 1})
                with self.assertRaises(host.OutputTruncated):
                    host.model("ask", {"n": 2}, api_key="k")
            with patch.dict(os.environ, {"RESEARCH_MODEL_CASSETTE": f"replay:{path}"}), \
                    patch.object(host, "_post", side_effect=AssertionError("network call")):
                self.assertEqual(host.model("ask", {"n": 1}, api_key="replay"), {"answer": 1})
                with self.assertRaisesRegex(host.OutputTruncated, "limit"):
                    host.model("ask", {"n": 2}, api_key="replay")
                with self.assertRaisesRegex(AssertionError, "no recorded response"):
                    host.model("changed prompt", {"n": 1}, api_key="replay")
                with self.assertRaisesRegex(AssertionError, r"first difference at /messages/1/content/n: now '3'"):
                    host.model("ask", {"n": 3}, api_key="replay")

    def test_chatgpt_calls_record_then_replay_without_the_cli(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "cassette.jsonl"
            outcomes = iter([{"answer": 1}, host.ModelNetworkError("reset")])
            def codex(*args, **kwargs):
                outcome = next(outcomes)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            with patch.dict(os.environ, {"RESEARCH_MODEL_CASSETTE": f"record:{path}"}), \
                    patch.object(chatgpt, "_codex_generate", codex):
                self.assertEqual(chatgpt.generate("ask", {"n": 1}), {"answer": 1})
                with self.assertRaises(host.ModelNetworkError):
                    chatgpt.generate("ask", {"n": 2}, reasoning_effort="high")
                with self.assertRaisesRegex(ValueError, "纯文本"):
                    chatgpt.generate("ask", {"n": 3}, image=b"x")
            with patch.dict(os.environ, {"RESEARCH_MODEL_CASSETTE": f"replay:{path}"}), \
                    patch.object(chatgpt, "_codex_generate", side_effect=AssertionError("cli call")):
                self.assertEqual(chatgpt.generate("ask", {"n": 1}), {"answer": 1})
                with self.assertRaisesRegex(host.ModelNetworkError, "reset"):
                    chatgpt.generate("ask", {"n": 2}, reasoning_effort="high")
                with self.assertRaisesRegex(AssertionError, "no recorded response"):
                    chatgpt.generate("ask", {"n": 2})


if __name__ == "__main__":
    unittest.main()
