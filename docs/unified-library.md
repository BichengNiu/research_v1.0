# Unified research library

One independent library stores accepted sources and versioned evidence; research
projects refer to frozen evidence rather than owning duplicate source libraries.
Historical project directories remain independent read-only archives. No
implicit migration or deletion of historical projects is performed.

## Application workflow

1. Intake: upload documents or explicitly confirm a public HTTPS page. Reuse
   Retrieve bibliography review, image transcription, extraction and acceptance.
   Globally identical source bytes are skipped; new and revised information is
   assessed against the existing library and earlier distinct documents in the
   same batch. Within one accepted document, identical assertions are linked
   deterministically; different assertions are not re-reviewed as cross-document
   increments. This scope does not imply factual verification. Local Codex can search explicitly
   approved public search terms without transmitting private evidence.

   The UI creates upload and web batches through `library_ingest.initialize_batch`
   and `library_ingest.initialize_web_batch`. Creation takes the intake lock and
   allows one active batch. Resuming work takes the batch folder lock. Reserve
   `.intake` for this workflow and use separate project directories
   for workspace helpers and skills CLIs. Direct writes to live staging can repeat
   AI work, leave multiple active batches, or put files out of sync with batch
   state. Shared publication checks source scope, hashes, and the library head
   before committing in one transaction. Separate host roots can repeat AI work for
   the same input, but promotion rejects divergent transaction histories.
2. Library and search: browse sources, correct bibliography, deactivate sources,
   search and filter current evidence, record corrections, withdrawal, origins
   and verification. Preserve referenced versions. Review outcomes are not
   independent factual verification.
3. Research: create a question without uploading files, select library evidence,
   freeze selected versions and bibliography, then synthesize or analyze.
   Deleting a project removes its references and project results, not the
   shared sources or evidence.

SQLite FTS5 provides a derived trigram index; short Chinese terms retain exact
matching. Large increment assessments recall bounded candidates; incomplete
candidate coverage cannot establish that information is new. SQLite stores
source metadata, atom versions (including exact quotes and location),
assessments, verification events, project selections and result references.
Original documents, complete parsed chunks and raw web captures are temporary
intake inputs, not published data. Only content-addressed research result objects
are kept outside SQLite. After durable acceptance, committed intake can be
cleared. The only supported database, manifest and transaction schema is version 2.
Older schemas are rejected, not migrated or used as a fallback. Start with a
new empty library; existing data is not automatically deleted. Corrections
only revise summaries of accepted evidence.

## Historical increment review

Run `python -m research_app.library_increments /path/to/research.db` to output a
read-only JSON review queue of retained increment records. The report flags
invalid version references, incomplete novelty scope, repeated release assertions,
and ambiguous numeric direction or type. A match in retained history is a review
hint, not evidence that it preceded the original judgment. It does not change
atoms, decisions, selections or published results, and makes no AI requests.

## Local and hosted persistence

Local storage is under RESEARCH_DATA_DIR (default .research-data), in the
unified subdirectory. On Windows, start with Start-Jinxuan.bat. Local mode requires no hosted configuration.

The hosted application uses a separate **private** GitHub LFS data repository,
not the code repository. Initialize main and copy `docs/data-repo-workflow.yml`
from this code repository into that data repository as
`.github/workflows/publish-library.yml`. It invokes the reusable Actions workflow
with the data repository's automatically issued GITHUB_TOKEN. Configure these
values in Streamlit secrets or the server environment:

- RESEARCH_DATA_REPO: owner/private-data-repository, initialized with main.
- RESEARCH_DATA_TOKEN: repository-scoped submission credential with content write access. It submits candidates, not the published main ref.
- RESEARCH_DEEPSEEK_API_KEY: optional server-side AI credential.

Use Streamlit's private app permissions (or equivalent host access control);
the application has no separate login or access password. Do not expose this
single shared library as a public writable service. The server verifies
repository privacy and both Git URLs. The existing per-project credential
cipher uses the server token to protect local DeepSeek credentials; after
token rotation, re-enter them if needed. Credentials are never part of the data journal. Missing repository
configuration fails closed.

## Incremental publication and recovery

A consistent SQLite base is published once through Git LFS. Later saves
append ordered, checksummed transaction files, newly referenced immutable LFS
objects, and the small manifest. Streamlit stages a candidate on the temporary
library-incoming ref. GitHub Actions validates its append-only diff and restores
the candidate to verify integrity before fast-forwarding main; it then deletes
the exact published staging ref. No changes means no commit; the base is not
rewritten. While publication is pending, retain local staging and check the
Actions result. A failed workflow can be rerun from the data repository's
Actions page; a competing writer is rejected, not force-pushed.

Unlike HTFA's read-only dashboard, the Streamlit app accepts new user data.
Its external submission still requires authentication; GITHUB_TOKEN only
exists inside Actions. No additional access password or publication token is
needed. Never submit private research data to a public repository.

Cold recovery verifies the base, replays the contiguous transaction history,
checks SQLite integrity and foreign keys, verifies every referenced
result object, and restores into a new directory. A fresh base for
compaction would be a separate explicit maintenance operation, not a daily save.

Integration tests use deterministic model fixtures and an isolated local
Git/LFS remote. Provisioning the actual private repository and deployment
secrets, plus an authorized live-data acceptance run, are deployment tasks.
