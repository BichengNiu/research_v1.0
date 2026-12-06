# Unified research library

One independent library stores accepted sources and versioned evidence; research
projects refer to frozen evidence rather than owning duplicate source libraries.
Historical project directories remain independent read-only archives. No
implicit migration or deletion of historical projects is performed.

## Application workflow

1. Intake: upload documents or explicitly confirm a public HTTPS page. Reuse
   Retrieve bibliography review, image transcription, extraction and acceptance.
   Globally identical source bytes are skipped; new and revised information is
   assessed against the existing library. Local Codex can search explicitly
   approved public search terms without transmitting private evidence.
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
cleared. Previously saved original files are not destructively migrated.
Corrections use existing accepted quotations; new original-text evidence
requires the source again.

## Local and hosted persistence

Local storage is under RESEARCH_DATA_DIR (default .research-data), in the
unified subdirectory. On Windows, start with Start-Jinxuan.bat. Local mode requires no hosted configuration.

The hosted application uses a separate **private** GitHub LFS data repository,
not the code repository. Install Git and Git LFS on the host. Configure these
values in Streamlit secrets or the server environment:

- RESEARCH_DATA_REPO: owner/private-data-repository, initialized with main.
- RESEARCH_DATA_TOKEN: repository-scoped credential with content write access.
- RESEARCH_DEEPSEEK_API_KEY: optional server-side AI credential.

Use Streamlit's private app permissions (or equivalent host access control);
the application has no separate login or access password. Do not expose this
single shared library as a public writable service. The server verifies
repository privacy and both Git URLs. The existing per-project credential
cipher uses the server token to protect local DeepSeek credentials; after
token rotation or upgrading from the old access password, re-enter them if
needed. Credentials are never part of the data journal. Missing repository
configuration fails closed.

## Incremental publication and recovery

A consistent SQLite base is published once through Git LFS. Later saves
append ordered, checksummed transaction files, newly referenced immutable LFS
objects, and the small manifest. No changes means no commit; the base is not
rewritten. A failed push does not count as durable publication; retain local
data and retry. A competing writer is rejected, not force-pushed.

Cold recovery verifies the base, replays the contiguous transaction history,
checks SQLite integrity and foreign keys, verifies every referenced
result object, and restores into a new directory. A fresh base for
compaction would be a separate explicit maintenance operation, not a daily save.

Integration tests use deterministic model fixtures and an isolated local
Git/LFS remote. Provisioning the actual private repository and deployment
secrets, plus an authorized live-data acceptance run, are deployment tasks.
