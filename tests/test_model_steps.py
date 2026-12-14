"""Retry and checkpoint paths of the shared model-step primitives."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research_app import calls, host
from research_core import common


class Scripted:
    """A model stand-in that returns or raises the next scripted item and records each payload."""

    def __init__(self, *steps):
        self.steps, self.payloads = list(steps), []

    def __call__(self, prompt, payload):
        self.payloads.append(payload)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def positive(response):
    if response["n"] <= 0:
        raise ValueError("n must be positive")
    return response["n"]


class Progress(calls.RunProgress):
    reused = 0

    def record_reuse(self):
        self.reused += 1


class CheckedCall(unittest.TestCase):
    def test_failure_is_retried_with_feedback(self):
        generate = Scripted({"n": 0}, {"n": 2})
        response, value = calls.checked_call(generate, "p", {"a": 1}, positive, attempts=3, error_prefix="失败：")
        self.assertEqual((response, value), ({"n": 2}, 2))
        self.assertEqual([row["validation_feedback"] for row in generate.payloads], ["", "n must be positive"])
        self.assertEqual(generate.payloads[1]["a"], 1)

    def test_exhausted_attempts_raise_prefixed_last_error(self):
        generate = Scripted({"n": 0}, {"n": -1})
        with self.assertRaises(ValueError) as caught:
            calls.checked_call(generate, "p", {}, positive, attempts=2, error_prefix="失败：")
        self.assertEqual(str(caught.exception), "失败：n must be positive")
        self.assertEqual(generate.steps, [])

    def test_transport_and_truncation_are_not_retried(self):
        for error in (host.ModelTransportError("down"), host.OutputTruncated("cut")):
            generate = Scripted(error, {"n": 1})
            with self.assertRaises(type(error)):
                calls.checked_call(generate, "p", {}, positive, attempts=3, error_prefix="")
            self.assertEqual(len(generate.payloads), 1)

    def test_call_errors_limit_what_the_call_may_retry(self):
        generate = Scripted(ValueError("plain"), {"n": 1})
        with self.assertRaises(ValueError):
            calls.checked_call(generate, "p", {}, positive, attempts=3, error_prefix="",
                               call_errors=(host.InvalidModelOutput,))
        self.assertEqual(len(generate.payloads), 1)
        generate = Scripted(host.InvalidModelOutput("bad json"), {"n": 1})
        _, value = calls.checked_call(generate, "p", {}, positive, attempts=3, error_prefix="",
                                      call_errors=(host.InvalidModelOutput,))
        self.assertEqual(value, 1)

    def test_rejected_response_is_kept_as_it_was_before_validation(self):
        kept = []

        def mutating(response):
            response["n"] = 0
            raise ValueError("refused")

        generate = Scripted({"n": 5})
        with self.assertRaises(ValueError):
            calls.checked_call(generate, "p", {}, mutating, attempts=1, error_prefix="",
                               reject=lambda response, exc: kept.append((response, str(exc))))
        self.assertEqual(kept, [({"n": 5}, "refused")])

    def test_feedback_function_and_seed_feedback(self):
        generate = Scripted({"n": 0}, {"n": 1})
        calls.checked_call(generate, "p", {}, positive, attempts=3, error_prefix="", error="seed",
                           feedback=lambda exc: "FB:" + str(exc))
        self.assertEqual([row["validation_feedback"] for row in generate.payloads], ["seed", "FB:n must be positive"])


class Cached(unittest.TestCase):
    def test_hit_skips_compute_and_counts_reuse(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "step.json"
            common.save_record(path, {"n": 3})
            progress = Progress()
            generate = lambda prompt, payload: None
            generate.run_progress = progress
            result = calls.cached(path, lambda: self.fail("computed"), read=lambda record: record["n"], reused=generate)
            self.assertEqual(result, 3)
            self.assertEqual(progress.reused, 1)

    def test_miss_stores_record_and_returns_result(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "sub" / "step.json"
            result = calls.cached(path, lambda: ({"n": 4}, 4))
            self.assertEqual(result, 4)
            self.assertEqual(common.load_record(path), {"n": 4})
            self.assertEqual(calls.cached(path, lambda: self.fail("computed")), {"n": 4})


if __name__ == "__main__":
    unittest.main()
