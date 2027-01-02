"""Freeze offline model requests and section records across synthesis paths."""
from collections import Counter
from pathlib import Path
import unittest
from unittest.mock import patch

from research_app import calls
from research_app.stages.synthesis import collaboration, wire
from research_core import common
import test_collaboration_workflow as workflow
import test_synthesis_repair as repair
import test_reply_cache as cache


CASES = (
    (cache.InterruptedSynthesis, 'test_resume_asks_only_the_failed_checks_again'),
    (workflow.CollaborationWorkflow, 'test_review_revision_that_drops_important_evidence_is_rejected'),
    (repair.SemanticReview, 'test_located_finding_is_revised_through_the_bounded_repair_and_not_disclosed'),
    (workflow.CollaborationWorkflow, 'test_partitioned_synthesis_and_targeted_revision'),
    (workflow.CollaborationWorkflow, 'test_returned_section_takes_over_the_evidence_its_request_needs'),
)
GOLDEN = Path(__file__).parent / 'fixtures/section_contract_baseline.json'
COMPACT = wire.compact_synthesis_call
WRITE_TEXT = Path.write_text


def write_lf(path, data, encoding=None, errors=None, newline=None):
    # Fixture sources are hashed into requests, so their line endings must not follow the platform.
    return WRITE_TEXT(path, data, encoding, errors, '\n')


def capture(case, name):
    requests, compact_requests, records = [], [], []
    judged, save = calls.judged_call, common.save_record

    def request(generate, prompt, payload):
        requests.append(common.key([prompt, payload]))
        def capture_compact(instructions, data):
            compact_requests.append(common.key([instructions, data]))
            return {}
        COMPACT(prompt, payload, generate=capture_compact)
        return judged(generate, prompt, payload)

    def record(path, payload, **kwargs):
        if Path(path).name.startswith('section-') and 'result' in payload:
            records.append(common.key(payload))
        return save(path, payload, **kwargs)

    result = unittest.TestResult()
    with patch.object(Path, 'write_text', write_lf), patch.object(calls, 'judged_call', request), patch.object(collaboration, 'judged_call', request), \
            patch.object(common, 'save_record', record), patch.object(collaboration, 'save_record', record):
        case(name).run(result)
    if not result.wasSuccessful():
        raise AssertionError(result.errors or result.failures)
    return {'requests': dict(sorted(Counter(requests).items())),
            'compact_requests': dict(sorted(Counter(compact_requests).items())),
            'section_records': dict(sorted(Counter(records).items()))}


class SectionContractBaseline(unittest.TestCase):
    def test_requests_and_section_records(self):
        baseline = common.read_json(GOLDEN)
        for case, name in CASES:
            with self.subTest(path=name):
                self.assertEqual(capture(case, name), baseline[name])
