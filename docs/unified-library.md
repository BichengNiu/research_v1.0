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
   for workspace helpers. Direct writes to live staging can repeat
   AI work, leave multiple active batches, or put files out of sync with batch
   state. Shared publication checks source scope, hashes, and the library head
   before committing in one transaction. Separate workspaces are independent.
2. Library and search: browse sources, correct bibliography, deactivate sources,
   search and filter current evidence, record corrections, withdrawal, origins
   and verification. Preserve referenced versions. Review outcomes are not
   independent factual verification.
3. Research: create a question without uploading files, select library evidence,
   freeze selected versions and bibliography, then synthesize or analyze.
   Deleting a project removes its references and project results, not the
   shared sources or evidence.

Increment requests pack up to 8 consecutive targets with the same candidate set. Each
target retains its own ranked candidate order, and no target is reordered across documents.
The request budget (`MAX_BYTES` = 128000 bytes
of serialized request, shared candidates counted once) rests on offline measurement, not on
a live model run: one target and its ranked candidates are bounded by `TARGET_BYTES` (96000).
The retrieval pool remains limited to 96 results; a larger batch can still have partial
coverage when earlier entries from other documents exceed the byte budget. Output is
one short decision per target, far below the model output limit. An unparseable or invalid
batch envelope is retried once as a whole before individual repairs; individual validation
failures are still repaired separately. Every target is validated alone.
Repacking can change candidate aliases and therefore invalidate affected per-target
checkpoints; changing the comparison prompt also invalidates prior comparison
checkpoints because the prompt is part of their identity. Unchanged identities are reused.
Confirming a batch
runs as a background job whose progress is stored beside the batch, so a refresh follows the
same job; a persistent failure to close an already saved batch is shown and retried only on
request.

SQLite FTS5 provides a derived trigram index; short Chinese terms retain exact
matching. Large increment assessments recall bounded candidates; incomplete
candidate coverage cannot establish that information is new. SQLite stores
source metadata, atom versions (including exact quotes and location),
assessments, verification events, project selections and result references.
Original documents, complete parsed chunks and raw web captures are temporary
intake inputs, not published data. Only content-addressed research result objects
are kept outside SQLite. After durable acceptance, committed intake can be
cleared. Only the current SQLite schema 3 is supported. It uses a single
committed revision record. Incompatible or unrelated databases are rejected
without modification; use a new empty library. The independent portable business
record schema remains 2. Corrections only revise summaries of accepted evidence.

## Local and temporary online storage

Local storage is under RESEARCH_DATA_DIR (default .research-data), in the unified
subdirectory. On Windows, start with Start-Jinxuan.bat. Local mode needs no hosted
configuration.

The online application uses a separate temporary SQLite workspace for each
Streamlit session. It never publishes data to GitHub. The session and its queued
jobs hold the temporary directory alive; explicit cleanup is permitted only when
research and download tasks are idle. Session loss or a server restart may lose undownloaded results.
An optional RESEARCH_DEEPSEEK_API_KEY can be configured by the host; personal
credentials are encrypted with a separate random secret per session.

## Portable data exchange

Use the library's export control to download a ZIP of accepted sources and
information, or the complete stable workspace including published selections,
syntheses, analyses and frozen evidence. Reports are downloadable as Markdown
or PDF; report conversion runs only on download. Confirm intake first to export its data; drafts and running or blocked
projects are excluded from complete workspace export until resolved. The ZIP
contains no uploaded originals, credentials, database pages or checkpoints.
Only version 1 of the portable format with schema 2 is supported (200 MiB and
20,000 entries maximum).

On the local library page, import the ZIP, preflight against the destination,
assess newly active information, then explicitly confirm the transaction. Exact
records are skipped, local source metadata and increment judgments are retained,
and conflicting project histories or evidence identities are never overwritten.
Identical originals with different source identities are skipped. Full
workspaces are rejected only if a frozen candidate refers to such a skipped
identity. Use a library-only package in that case. Divergent verification
histories concerning the same evidence are conflicts; local judgments are retained. A changed local
library requires a fresh preflight. Imported projects use local AI credentials.
