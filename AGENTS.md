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
- Give each rule one owner: the model writes and organizes, the program checks exact data integrity and only pairs candidates such as equal numbers, the model judges which pairs repeat a fact and which way a revision moves (identical summaries within one source file still merge automatically), and advisory AI review checks semantic issues. Explain why each new program rule cannot be assigned to the model. Record suspected duplicates for human review without changing the draft. Do not add word lists, similarity tests, or programmatic rewriting of model wording. Check evidence IDs, source anchors, numbers, structure, numbering, citations, bibliography, and pipeline identity. Values may use exact magnitude conversions without rounding; explicit same-unit, same-scope addition, subtraction or part-of-total share uses cited operands and program-calculated results. A claim's numbers must be supported by its cited evidence, title, publication date, or an explicit validated calculation. The model and review judge attribution, scope, direction, contradictions and nonnumeric repetition. After bounded retries, withhold only the invalid sentence or cell and disclose it; unresolved review findings do not block publication. Normalize or escape formatting without a model retry. Fix deterministic pipeline defects in program code.
- Before work, state acceptance criteria as pass or fail. Fix content loss or incorrect numbers; record other issues for later.
- If the same problem is not fixed after two attempts, stop, report it and change approach. Fix the class of problem, never add rules or prompts for a particular sample.
- Code review blocks merging only for content loss, incorrect numbers or crashes.

## Coding Style and Contracts

Use four-space Python indentation and `snake_case` for modules, functions, and variables. Reuse research_core/common.py helpers for shared serialization, integrity checks, and file operations. Keep CLI behavior and schema references aligned when changing a contract. Preserve the shared run ID and single-writer workflow. Use a separate project when working with a subset of sources.

## Testing

Use standard-library `unittest` with `test_*.py` files and descriptive `test_*` methods. Add focused regressions for behavior changes, especially validation, interrupted publication, and reuse. Use temporary projects for tests that write files. Use Word test fixtures only for engineering regression. There is no documented numeric coverage target. Do not run the full suite by default. Use relevant feature tests and necessary integration checks on a Unix-like UTF-8 system.

## Branch and Commit Policy

Keep `main` as the only permanent branch. Create temporary branches from the latest `main` and run only relevant feature tests. Merge into `main` only after the automatic `Related research tests` check passes for the exact PR head. Local verification and manual Actions dispatch remain available for diagnosis or when automatic CI is unavailable. A GitHub-enforced required check must still pass before merge. Recheck the `main` head before merging, and delete temporary branches after merge or abandonment. If deletion is unavailable, report the remaining branch. Do not create other branches unless explicitly authorized by the repository owner. Keep commits focused. Use a short, imperative commit subject. Record contract changes and actual verification results. Never force-push or overwrite unrelated changes.
