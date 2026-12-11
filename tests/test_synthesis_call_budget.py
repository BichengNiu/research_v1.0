"""Model-call budget of one complete partitioned synthesis, counted by call category."""
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import synthesis_call_budget as budget

# Batch J target: one complete synthesis of the step-3 material (7-11 sections) within 50 calls.
CALL_BUDGET = 50


class SynthesisCallBudget(unittest.TestCase):
    def test_categories_follow_instruction_prefixes(self):
        self.assertEqual(budget.category("COLLABORATION targeted verification. Check x"), "verify")
        self.assertEqual(budget.category("Repair only the abstract. Return"), "repair")
        self.assertEqual(budget.category("Synthesize global abstract from"), "abstract")
        self.assertEqual(budget.category("Synthesize all evidence under this task."), "draft")
        self.assertEqual(budget.category("unknown"), "other")

    def test_cassette_counts_exclude_selection_and_separate_failures(self):
        rows = [("Select evidence for this research question", {}), ("Synthesize all evidence", {}),
                ("Synthesize all evidence", {"error": ["ModelBalanceError", "余额不足"]}),
                ("COLLABORATION independent review.", {})]
        with TemporaryDirectory() as temp:
            path = Path(temp) / "run.jsonl"
            path.write_text("".join(json.dumps(dict(key=str(i), request={"messages": [
                {"role": "system", "content": prompt}]}, **({"result": {}} | outcome))) + "\n"
                for i, (prompt, outcome) in enumerate(rows)), encoding="utf-8")
            done, failed = budget.cassette_counts(path)
        self.assertEqual(done, Counter(draft=1, review=1))
        self.assertEqual(failed, Counter(draft=1))

    def test_complete_synthesis_of_eleven_sections_within_budget(self):
        with TemporaryDirectory() as temp:
            calls = budget.run_profile(temp)
        self.assertLessEqual(sum(calls.values()), CALL_BUDGET, budget.report(calls))

    def test_estimate_is_within_thirty_percent_of_actual_calls(self):
        from research_app import workflow as app
        with TemporaryDirectory() as temp:
            calls = budget.run_profile(temp)
        actual = sum(calls.values())
        estimate, sections = app.synthesis_call_estimate(budget.profile_evidence())
        self.assertLessEqual(abs(estimate - actual) / actual, 0.30,
                             f"estimate {estimate} ({sections} sections) vs actual {actual}: "
                             + budget.report(calls))


if __name__ == "__main__":
    unittest.main()
