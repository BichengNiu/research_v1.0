# Repository Guidelines

## Project Structure

- `skills/research-master/SKILL.md` coordinates the research workflow. `skills/research-retrieve/` contains ingestion, retrieval, validation, and reporting code. `skills/research-synthesize/` contains synthesis and reuse code. `skills/research-analyze/` contains structured analysis, dialogue and publication. Keep the four active skill directories adjacent and consult each skill’s `references/` for its contracts.
- `project/` contains the original Word source under `sources/`, the topic contract at `library/topics.json`, and the synthesis task at `task.json`.
- `tests/` contains Python tests, simulated inputs in `fixtures/`, and recorded regression artifacts in `results/`. See `docs/acceptance.md` for release acceptance checks.

## Development and Verification

Run commands from the repository root. The Python CLIs run directly from source.

- `python -m pip install -r skills/research-retrieve/requirements.txt` installs the PDF and HTML parsing dependencies.
- `python -m unittest discover -s tests -v` runs the full automated suite.
- `python skills/research-retrieve/scripts/retrieve.py --project tests/results/word-regression verify --run retrieve-current` checks the bundled retrieval sample in read-only mode.
- `sha256sum -c SHA256SUMS.txt` checks the packaged files on systems with `sha256sum`.

## Coding Style and Contracts

Use four-space Python indentation and `snake_case` for modules, functions, and variables. Reuse `research-retrieve/scripts/common.py` helpers for shared serialization, integrity checks, and file operations. Keep CLI behavior and schema references aligned when changing a contract. Preserve the shared run ID and single-writer workflow. Use a separate project when working with a subset of sources.

## Testing

Use standard-library `unittest` with `test_*.py` files and descriptive `test_*` methods. Add focused regressions for behavior changes, especially validation, interrupted publication, and reuse. Use temporary projects for tests that write files. Treat the bundled Word regression outputs as engineering fixtures. There is no documented numeric coverage target. Run the full suite on a Unix-like system with a UTF-8 locale and support for FIFOs and symbolic links.

## Branch and Commit Policy

Develop directly on `main`. Do not create feature, development, or temporary branches or pull requests unless the repository owner explicitly overrides this policy. Before committing, verify the current `main` head, run relevant tests, and keep commits focused. Use a short, imperative commit subject. Record contract changes and actual verification results. Never force-push or overwrite unrelated changes.
