import unittest
from run_related import ROOT, related

class RelatedRunner(unittest.TestCase):
    def test_docs_only_runs_no_feature_tests(self):
        self.assertEqual(related(["README.md", "docs/acceptance.md"]), [])

    def test_checkout_inputs_run_checksum_regression(self):
        for path in (".gitattributes", "SHA256SUMS.txt"):
            with self.subTest(path=path):
                self.assertEqual(related([path]), ["test_checksum_checkout"])

    def test_deleted_paths_may_have_retired_routes(self):
        self.assertEqual(
            related(["research_app/transcription.py"], deleted_paths=["research_app/old_transcription.py"]),
            ["test_streamlit_workflow"],
        )
        self.assertEqual(related([], deleted_paths=["research_app/transcription.py"]), ["test_streamlit_workflow"])
        with self.assertRaisesRegex(ValueError, "No related test route"):
            related(["research_app/new_feature.py"], deleted_paths=["research_app/old_transcription.py"])

    def test_skill_instructions_route_to_affected_features(self):
        for skill, expected in (
            ("master", "test_master_integration"),
            ("retrieve", "test_atom_workflow"),
            ("synthesize", "test_synthesize"),
            ("analyze", "test_analyze"),
        ):
            root = "skills/research-" + skill
            with self.subTest(skill=skill):
                self.assertIn(expected, related([root + "/SKILL.md"]))
                if skill != "master":
                    self.assertIn(expected, related([root + "/references/model.md"]))
        self.assertNotIn("test_atom_workflow",
                         related(["skills/research-synthesize/references/model.md"]))

    def test_runtime_files_have_explicit_test_routes(self):
        patterns = ("research_app/*.py", "skills/*/scripts/*.py", "skills/*/SKILL.md",
                    "skills/*/references/*.md", ".github/workflows/*.yml")
        for pattern in patterns:
            for path in ROOT.glob(pattern):
                relative = path.relative_to(ROOT).as_posix()
                with self.subTest(path=relative):
                    self.assertTrue(related([relative]))
        self.assertIn("test_shared_catalog_ui", related(["research_app/workflow.py"]))
        with self.assertRaisesRegex(ValueError, "No related test route"):
            related(["research_app/new_feature.py"])

    def test_collaboration_is_scoped(self):
        self.assertEqual(related(["research_app/collaboration.py"]),
                         ["test_checkpoint_identity", "test_collaboration", "test_collaboration_workflow",
                          "test_review_patch",
                          "test_semantic_review.SemanticReview.test_malformed_advisory_review_replays_disclosure",
                          "test_synthesis_call_budget"])

    def test_contract_changes_keep_specialized_regression_coverage(self):
        names = related(["skills/research-synthesize/scripts/synthesize.py",
                         "skills/research-retrieve/scripts/increments.py"])
        for name in ("test_synthesize", "test_collaboration_workflow", "test_information_increments",
                     "test_library_increments", "test_library_ingest", "test_library_query", "test_library_sync"):
            self.assertIn(name, names)

    def test_selection_includes_downstream(self):
        names = related(["skills/research-retrieve/scripts/selection.py"])
        self.assertIn("test_atom_workflow", names)
        self.assertIn("test_synthesize.Tests.test_changed_upstream_after_prepare", names)
        self.assertNotIn("test_streamlit_workflow", names)
