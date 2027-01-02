"""Freeze checkpoint names, identities and the collaboration protocol."""
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import replay_checkpoints
import synthesis_call_budget as budget
import test_synthesize as synthesis
import test_atom_workflow as atoms
import test_collaboration as reviews

from research_app import jobs as jobs_mod
from research_core import common
from research_core import document
from research_app.stages.synthesis import pipeline as pipeline_mod
from research_app.stages.synthesis import collaboration as collaboration_mod
from research_app.stages.synthesis import wire as wire_mod
from research_app import calls as calls_mod, projects as projects_mod

GOLDEN = Path(__file__).parent / "fixtures/checkpoint_identity.json"


def checkpoints(root):
    chunk = dict(chunk_id="CHr", kind="paragraph", text="The UAE reported higher oil output.",
                 location="word/document.xml/body/1")
    document = dict(parse_status="parsed", source="sources/report.docx", source_hash="sha256:" + "0" * 64, chunks=[chunk])
    calls = Counter()
    def model(prompt, payload):
        calls["extract" if "extraction pass" in prompt else "check"] += 1
        if "target" not in payload:
            return {"reviews": {"CHr": dict(reason="Checked", reject={}, add=[], numbers={})}}
        atom = dict(chunk_id="CHr", quote=chunk["text"], quote_start=0, summary=chunk["text"], subjects=["oil"],
                    information_type="事实事件", information_subtype="客观状态", classification_reason="Source wording")
        return {"evidence": [atom], "reasons": {"CHr": "Reviewed"}}

    atoms.extract_bundle(document, dict(parse_checksum=common.key(document)), [], root / "extract",
                         model, report_label="Report", on_progress=lambda *args, **kwargs: None)
    prompts = []
    factory = budget.profile_model

    def capture(model):
        def generate(prompt, payload):
            if prompt.startswith("COLLABORATION"):
                prompts.append(prompt)
            return model(prompt, payload)
        return generate

    collaboration_mod.run(capture(reviews.CollaborationTests().model()), "produce", {}, stage="test")
    with patch.multiple(budget, TOPICS=2, PER_SECTION=3,
                        profile_model=lambda *args: capture(factory(*args))):
        counts = budget.run_profile(root / "synthesis", located=True)
    records = {}
    for path in sorted(root.rglob("*.json")):
        record = common.load_record(path)
        records[path.relative_to(root).as_posix()] = record.get("identity") if isinstance(record, dict) else None
    return records, calls, counts, common.key(sorted(prompts))


class CheckpointIdentity(unittest.TestCase):
    def test_patch_protocol_invalidates_review_without_rebuilding_sections(self):
        with TemporaryDirectory() as first, TemporaryDirectory() as second:
            original, _, _, _ = checkpoints(Path(first))
            with patch.object(collaboration_mod, 'SYNTHESIS_PATCH_PROTOCOL', 'sentence-patch-next'):
                changed, _, _, _ = checkpoints(Path(second))
        def sections(records):
            return {name: value for name, value in records.items()
                    if name.startswith('synthesis/section-')}
        self.assertEqual(sections(original), sections(changed))
        self.assertNotEqual({name for name in original if name.startswith('synthesis/review-unit-')},
                            {name for name in changed if name.startswith('synthesis/review-unit-')})

    def test_review_evidence_protocol_only_invalidates_review_and_global(self):
        with TemporaryDirectory() as first, TemporaryDirectory() as second:
            original, _, _, _ = checkpoints(Path(first))
            with patch.object(wire_mod, "REVIEW_EVIDENCE_PROTOCOL", "review-evidence-pool-next"):
                changed, _, _, _ = checkpoints(Path(second))
        def unaffected(records):
            return {name: value for name, value in records.items()
                    if not name.startswith("synthesis/review-unit-") and name != "synthesis/global-issues.json"}
        self.assertEqual(unaffected(original), unaffected(changed))
        self.assertNotEqual(original["synthesis/global-issues.json"], changed["synthesis/global-issues.json"])
        self.assertNotEqual({name for name in original if name.startswith("synthesis/review-unit-")},
                            {name for name in changed if name.startswith("synthesis/review-unit-")})

    def test_strict_replay_and_model_identity_miss(self):
        with TemporaryDirectory() as temp:
            folder = synthesis.project(Path(temp) / "project")
            synthesis.retrieval(folder, "r")
            _, evidence = document.upstream(folder, "r")
            books = {row["source"]: {"fields": {}} for row in evidence.values()}
            state = dict(retrieve_run="r", synth_run="s", phase="synthesis_queued", task=synthesis.TASK,
                         feedback=[], frozen_books=books, provider="deepseek", ai_settings={"model_name": "mock"})
            candidate, markdown = synthesis.candidate(evidence)

            def model(prompt, payload):
                if prompt.startswith("COLLABORATION independent"):
                    return {"issues": []}
                return synthesis.model_draft(candidate, markdown)

            identity = jobs_mod.job_generator(state, "offline").execution_identity
            pipeline_mod.synthesis_job(folder, state, calls_mod.bounded(synthesis.section_model(model), identity=identity))
            projects_mod.save(folder / "state.json", state)
            before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
            replay_checkpoints.replay(folder, "s")
            self.assertEqual(before, {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()})
            state["ai_settings"]["model_name"] = "different"
            projects_mod.save(folder / "state.json", state)
            with self.assertRaisesRegex(AssertionError, "Synthesize all evidence"):
                replay_checkpoints.replay(folder, "s")

    def test_checkpoint_identity(self):
        with TemporaryDirectory() as temp:
            records, calls, counts, digest = checkpoints(Path(temp))
        self.assertEqual(calls, {"extract": 1, "check": 1})
        self.assertGreater(counts["review"], 0)
        self.assertGreater(counts["repair"], 0)
        self.assertEqual(records, json.loads(GOLDEN.read_text(encoding="utf-8")))

        # Updating prompts requires a new protocol version and a reviewed baseline.
        hashes = {
            "68a1e9bb5972fdd86d5998bb83cdd44c59c0f45b4839648c00a7fcbaa84c39be": "c7bf727e2cacbd49dc13c4b04ac2a7801cf46107d3be8004cdb6b264382da88a",
            "c7df9355190fdebb29066dc195c1ff394529d70acd74e7fba2b0982089122a59": "c89131c42a8540b5da6acb1d663a03cdb56dcd3c7be188e30f17a53317b53df6",
            "9306487b65995f5a8daed255baabd3ffea8013865a297bde4250d014ccc2954f": "904c985f4e2e4ad1cf94480878c45a71ff6dfd067d605f84bb59c2835a78a090",
            "7a9da37cfd7ee180ece91deea61af5a85c279567e66aae0cddb457127248a522": "c081abe098e6d2705064bb30672ef0ec89c41f78c40586d9f146c231db2b5808",
            "56a95c834d1feee428bc6c16e9ca58494966cb5628d7b47869ba02b2f425508d": "1d28021dfaa4e14fc0a5ae609e03b38b2034a50ffa5ba6dda65d568b5df39047",
        }
        synthesis_hashes = {
            ("56a95c834d1feee428bc6c16e9ca58494966cb5628d7b47869ba02b2f425508d", "sentence-patch-3"):
                "d57e5c6cc35049f760124239bf5dc1f28c84950124340e70797cfaeae6e2beeb",
            ("56a95c834d1feee428bc6c16e9ca58494966cb5628d7b47869ba02b2f425508d", "sentence-patch-4"):
                "f45f65c59a55dd451a8cac95187ee8e6ba4b9ccc5e267036ad4d78a9891933db",
            ("56a95c834d1feee428bc6c16e9ca58494966cb5628d7b47869ba02b2f425508d", "sentence-patch-5"):
                "15edb815da889569c0502ec815574b21cef208ceeb9d0707864bbae9679b1cd6",
            ("56a95c834d1feee428bc6c16e9ca58494966cb5628d7b47869ba02b2f425508d", "sentence-patch-6"):
                "d31b8df8583dbbe32f434adfc3ec92b2d1b34e79098a481d4be4ac15f967ccae",
            ("56a95c834d1feee428bc6c16e9ca58494966cb5628d7b47869ba02b2f425508d", "sentence-patch-7"):
                "baba97e5e9cbfbfbb220dbabc0717aaab85460955ab4d3db9d43c3a611b491f7",
        }
        self.assertIn(collaboration_mod._PROTOCOL, hashes)
        self.assertEqual(digest, synthesis_hashes[(collaboration_mod._PROTOCOL,
                                                  collaboration_mod.SYNTHESIS_PATCH_PROTOCOL)])
