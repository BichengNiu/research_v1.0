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
        self.assertEqual(budget.category("Repair only the supplied failing blocks"), "repair")
        self.assertEqual(budget.category("Synthesize global abstract from"), "abstract")
        self.assertEqual(budget.category("Synthesize all evidence under this task."), "draft")
        self.assertEqual(budget.category("unknown"), "other")

    def test_cassette_counts_exclude_selection_and_separate_failures(self):
        rows = [("Select each source group as a whole", {}), ("Classify every supplied selected evidence ID", {}),
                ("Synthesize all evidence", {}),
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

    def test_located_semantic_findings_add_at_most_the_bounded_repairs(self):
        with TemporaryDirectory() as temp:
            plain = budget.run_profile(temp)
        with TemporaryDirectory() as temp:
            located = budget.run_profile(temp, located=True)
        self.assertEqual(located["repair"] - plain["repair"], 5)
        self.assertEqual(sum(located.values()) - sum(plain.values()), 5)
        self.assertLessEqual(sum(located.values()), CALL_BUDGET, budget.report(located))

    def test_estimate_is_within_thirty_percent_of_actual_calls(self):
        from research_app.stages.synthesis import context as context_mod
        with TemporaryDirectory() as temp:
            calls = budget.run_profile(temp)
        actual = sum(calls.values())
        estimate, sections = context_mod.synthesis_call_estimate(budget.profile_evidence())
        self.assertLessEqual(abs(estimate - actual) / actual, 0.30,
                             f"estimate {estimate} ({sections} sections) vs actual {actual}: "
                             + budget.report(calls))

    def test_worst_case_bound_is_explicit(self):
        # 11 sections, 3 bounded repairs each, 4 section review units + the abstract unit,
        # the collaboration's two verdict/verify rounds (5 calls per unit), 2 merged repeated-fact repairs
        # the located AI semantic findings (one repair call per affected section) and one abstract sentence patch.
        from research_app.stages.synthesis import contracts as synthesis_contracts_mod
        sections, assignment_batches, unit_calls = 11, 4, 5
        units = min(4, -(-sections // 3)) + 1
        worst = (1 + assignment_batches + sections * (1 + synthesis_contracts_mod.SYNTHESIS_MAX_REPAIRS)
                 + units * unit_calls + 1 + 1 + synthesis_contracts_mod.MERGE_REPEAT_REPAIRS + sections
                 + synthesis_contracts_mod.SYNTHESIS_ABSTRACT_REPAIRS)
        self.assertEqual(worst, 90)


if __name__ == "__main__":
    unittest.main()
