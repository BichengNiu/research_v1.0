"""Run changed-feature tests, never discover the full suite implicitly."""
import argparse
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))

# Test modules cover a feature; exact cases cover dependent interfaces.
COLLAB = ("test_checkpoint_identity", "test_collaboration", "test_collaboration_workflow", "test_synthesis_call_budget", "test_synthesis_repair", "test_synthesis_scheduling", "test_synthesis_quality_metrics")
UI = ("test_streamlit_workflow",)
ATOM = ("test_atom_workflow", "test_extraction_quality", "test_checkpoint_identity", "test_xlsx_units", "test_unit_by_model")
UPSTREAM = (
    "test_synthesize.Tests.test_changed_upstream_after_prepare",
    "test_synthesize.Tests.test_reuse_missing_disposition_rejected",
    "test_analyze.AnalyzeContracts.test_reject_tampered_output_and_upstream",
    "test_analyze.AnalyzeContracts.test_publish_verify_and_exact_reuse",
)
WORKFLOW = COLLAB + ATOM + UI + ("test_library_projects", "test_initialization", "test_business_profile", "test_information_verification", "test_library_ingest", "test_shared_catalog_ui", "test_file_sharing", "test_dependencies")
BLOCKS = ("test_source_block_record",)
ROUTES = {
    "tests/selection_fixture.py": ("test_atom_workflow", "test_business_profile", "test_library_projects", "test_library_transfer", "test_selection_groups", "test_shared_catalog_ui", "test_streamlit_workflow", "test_unit_by_model"),
    "tests/ui_fixture.py": ("test_shared_catalog_ui", "test_streamlit_workflow", "test_unit_by_model"),
    ".gitattributes": ("test_checksum_checkout",),
    "SHA256SUMS.txt": ("test_checksum_checkout",),
    "tests/replay_checkpoints.py": ("test_checkpoint_identity",),
    "tests/synthesis_call_budget.py": ("test_synthesis_call_budget", "test_checkpoint_identity"),
    "tests/fixtures/checkpoint_identity.json": ("test_checkpoint_identity",),
    "tests/run_related.py": ("test_related_runner",),
    "tests/live_synthesis_baseline.py": ("test_synthesis_quality_metrics",),
    "tests/synthesis_quality_metrics.py": ("test_synthesis_quality_metrics",),
    "skills/research-master/SKILL.md": ("test_master_integration",),
    "skills/research-retrieve/SKILL.md": ATOM + COLLAB + ("test_master_integration",),
    "skills/research-retrieve/references/": ATOM + COLLAB + ("test_master_integration",),
    "skills/research-synthesize/SKILL.md": ("test_synthesize", "test_collaboration_workflow", "test_checkpoint_identity"),
    "skills/research-synthesize/references/": ("test_synthesize", "test_collaboration_workflow", "test_checkpoint_identity"),
    "skills/research-analyze/SKILL.md": ("test_analyze", "test_analysis_word", "test_collaboration_workflow"),
    "skills/research-analyze/references/": ("test_analyze", "test_analysis_word", "test_collaboration_workflow"),
    ".github/workflows/research-analysis.yml": ("test_related_runner",),
    ".github/workflows/increment-live-profile.yml": ("test_related_runner",),
    ".github/workflows/deepseek-smoke.yml": ("test_streamlit_workflow.StreamlitWorkflow.test_deepseek_transport_uses_supplied_key_and_retries_empty_json",),
    ".github/workflows/retrieve-live-profile.yml": ATOM + ("test_initialization",),
    ".streamlit/config.toml": UI + ("test_shared_catalog_ui",),
    "research_app/__init__.py": WORKFLOW,
    "research_app/archive.py": ("test_archive",),
    "research_app/storage.py": ("test_shared_library", "test_library_changes", "test_library_ingest", "test_library_query", "test_library_increments", "test_library_admin", "test_library_projects", "test_library_transfer", "test_library_host", "test_shared_catalog_ui"),
    "research_app/library_changes.py": ("test_shared_library", "test_library_changes"),
    "research_app/library_host.py": ("test_library_host", "test_shared_catalog_ui"),
    "research_app/library_transfer.py": ("test_library_transfer", "test_library_projects.EndToEndLibrary.test_intake_increment_selection_synthesis_analysis_and_restore"),
    "research_app/library_ingest.py": ("test_library_ingest", "test_library_increments", "test_file_sharing", "test_library_publish"),
    "research_app/library_increments.py": ("test_library_ingest", "test_library_increments", "test_library_publish"),
    "research_app/library_publish.py": ("test_library_publish", "test_library_ingest", "test_shared_catalog_ui"),
    "research_app/library_projects.py": ("test_library_projects", "test_library_transfer"),
    "research_app/library_artifacts.py": ("test_library_projects",),
    "research_app/library_admin.py": ("test_library_admin", "test_information_verification"),
    "research_app/stages/synthesis/collaboration.py": COLLAB,
    "research_app/jobs.py": WORKFLOW + ("test_selection_groups",),
    "research_app/calls.py": WORKFLOW,
    "research_app/projects.py": WORKFLOW,
    "research_app/intake.py": WORKFLOW,
    "research_app/references.py": WORKFLOW,
    "research_app/stages/": WORKFLOW,
    "research_app/stages/selection.py": WORKFLOW + ("test_selection_groups", "test_library_transfer"),
    "research_app/stages/source_blocks.py": WORKFLOW + ("test_selection_groups",) + BLOCKS,
    "research_app/search.py": UI + ("test_information_search", "test_information_increments", "test_library_query"),
    "research_core/increments.py": ("test_information_increments", "test_library_increments", "test_library_ingest", "test_library_query", "test_library_publish") + UPSTREAM,
    "research_core/numbers.py": ATOM + ("test_space_grouped_numbers", "test_synthesize", "test_information_increments"),
    "streamlit_app.py": UI + ("test_shared_catalog_ui",),
    "research_app/transcription.py": UI,
    "research_app/chatgpt.py": UI + COLLAB + ("test_claude_provider", "test_model_cassette"),
    "research_app/claude.py": ("test_claude_provider", "test_shared_catalog_ui", "test_streamlit_workflow"),
    "research_app/subscription.py": UI + COLLAB + ("test_claude_provider", "test_model_cassette"),
    "research_app/host.py": UI + COLLAB,
    "research_app/credentials.py": UI,
    "research_app/local.py": UI,
    "research_core/selection.py": ATOM + COLLAB + UPSTREAM + ("test_library_projects", "test_library_transfer", "test_selection_groups"),
    "research_core/information.py": ATOM + UPSTREAM + BLOCKS + ("test_information_identity", "test_information_verification", "test_library_admin"),
    "research_core/validate.py": ATOM + COLLAB + BLOCKS + (
        "test_library_transfer",
        "test_publication_integrity.FinalReview.test_second_review_receipt_wrong_run_or_mutated_record",
        "test_master_integration.MasterContracts.test_01_current_contract_fixture_chain",
        "test_master_integration.MasterContracts.test_02_current_inventory_reuses_valid_cache",
    ),
    "research_core/common.py": ATOM + ("test_master_integration", "test_publication_integrity", "test_file_sharing"),
    "research_core/ingest.py": ATOM + ("test_master_integration", "test_publication_integrity"),
    "research_core/local_sources.py": ATOM + ("test_master_integration", "test_publication_integrity"),
    "research_core/report.py": ATOM + ("test_master_integration", "test_publication_integrity", "test_report_exports"),
    "research_core/retrieve.py": ATOM + BLOCKS + ("test_master_integration", "test_publication_integrity"),
    "research_core/document/": UPSTREAM + ("test_synthesize", "test_collaboration_workflow", "test_checkpoint_identity"),
    "research_core/analyze.py": ("test_analyze", "test_analysis_word", "test_collaboration_workflow"),
    "research_core/__init__.py": ("test_dependencies",),
    "tests/fixtures/": ("test_master_integration", "test_analysis_word", "test_synthesize"),
    "requirements": UI + ATOM,
}

def related(paths, *, deleted_paths=()):
    names = set()
    deletion_by_path = dict.fromkeys(deleted_paths, True)
    deletion_by_path.update(dict.fromkeys(paths, False))
    for raw, deleted in deletion_by_path.items():
        path = raw.replace("\\", "/")
        if path.startswith("./"):
            path = path[2:]
        if path.startswith("tests/test_") and path.endswith(".py"):
            if (ROOT / path).is_file():
                names.add(Path(path).stem)
            continue
        if path in ROUTES:
            names.update(ROUTES[path])
            continue
        matched = False
        for prefix, tests in ROUTES.items():
            if (prefix.endswith("/") or prefix == "requirements") and path.startswith(prefix):
                names.update(tests)
                matched = True
        if not matched and not deleted and (
            (path.startswith(("research_app/", "research_core/")) and path.endswith(".py"))
            or (path.startswith("skills/") and (
                ("/references/" in path and path.endswith(".md"))
                or path.endswith("/SKILL.md")))
            or (path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml")))
        ):
            raise ValueError("No related test route for runtime file: " + path)
    return sorted(name for name in names if not any(
        name.startswith(module + ".") for module in names if module != name))

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--deleted", action="append", default=[], help="deleted path, which may have no remaining route")
    parser.add_argument("--test", action="append", default=[], help="explicit unittest module or method")
    args = parser.parse_args()
    try:
        names = sorted(set(related(args.paths, deleted_paths=args.deleted)) | set(args.test))
    except ValueError as exc:
        parser.error(str(exc))
    print("Related tests:", ", ".join(names) or "none (no affected executable feature)", flush=True)
    if not names:
        return 0
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1

if __name__ == "__main__":
    raise SystemExit(main())
