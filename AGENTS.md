# Repository Guidelines

## Project Structure

- skills/research-master/SKILL.md coordinates the research workflow. The four active skill directories (research-master, research-retrieve, research-synthesize, research-analyze) now hold only SKILL.md and references/, which define each skill's contracts. The Python code they describe lives in research_core/ (ingestion, retrieval, validation, reporting, synthesis, analysis, publication) and research_app/ (the application, in per-stage packages). Keep the four skill directories adjacent and consult each skill's references/ for its contracts.
- `project/` contains the original Word source under `sources/` and the synthesis task at `task.json`.
- `tests/` contains Python tests, simulated inputs in `fixtures/`, and focused regression tests. See `docs/acceptance.md` for release acceptance checks.

## Development and Verification

Run commands from the repository root.

- `python -m pip install -r requirements.txt` installs the full application and test dependencies, including `filelock` and the PDF and HTML parsing libraries.
- `python tests/run_related.py PATH [PATH ...]` runs only tests for changed files and affected interfaces. Use explicit test module/method names when narrowing further.
- `python tests/test_master_integration.py` checks the current Word catalogue and selection pipeline with temporary projects.
- `sha256sum -c SHA256SUMS.txt` checks the packaged files on systems with `sha256sum`.
- Real-model profiles run only by manual dispatch, never as a push gate. To diagnose a live failure, download its artifact and replay it offline with `RESEARCH_MODEL_CASSETTE=replay:<cassette.jsonl>` (no API calls) before changing prompts or contracts; fix deterministic defects in program code, not prompts.
- Limit program validation in every stage (parsing, extraction, selection, incremental intake, synthesis, analysis) to mechanical invariants: existing evidence IDs, quotes and anchors locatable in the source, values equal to the printed numbers, numbers in cited sentences present in the cited evidence, nonempty required structures, legal classification values, and correct pipeline data and context. Do not add program rules for semantic judgments, including units, qualifiers and direction: the model decides them, the program only checks that the model's text is printed, and marks what it cannot find. Use evidence-grounded AI review and bounded revision for attribution, repetition, forecast versions, and other semantic issues. A defect that survives its retries withholds only that item and lists it; disclose unresolved findings (`unresolved`, `limitations`) for the researcher. Fix deterministic pipeline defects in program code without relying on prompt changes.

## Coding Style and Contracts

Use four-space Python indentation and `snake_case` for modules, functions, and variables. Reuse research_core/common.py helpers for shared serialization, integrity checks, and file operations. Keep CLI behavior and schema references aligned when changing a contract. Preserve the shared run ID and single-writer workflow. Use a separate project when working with a subset of sources.

## Testing

Use standard-library `unittest` with `test_*.py` files and descriptive `test_*` methods. Add focused regressions for behavior changes, especially validation, interrupted publication, and reuse. Use temporary projects for tests that write files. Use Word test fixtures only for engineering regression. There is no documented numeric coverage target. Do not run the full suite by default. Use relevant feature tests and necessary integration checks on a Unix-like UTF-8 system.

## Branch and Commit Policy

Keep `main` as the only permanent branch. Create temporary branches from the latest `main` and run only relevant feature tests. Merge into `main` only after the automatic `Related research tests` check passes for the exact PR head. Local verification and manual Actions dispatch remain available for diagnosis or when automatic CI is unavailable. A GitHub-enforced required check must still pass before merge. Recheck the `main` head before merging, and delete temporary branches after merge or abandonment. If deletion is unavailable, report the remaining branch. Do not create other branches unless explicitly authorized by the repository owner. Keep commits focused. Use a short, imperative commit subject. Record contract changes and actual verification results. Never force-push or overwrite unrelated changes.
