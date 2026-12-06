# Unified research library — stage 1 (development candidate)

The approved target separates a single private data library from research
projects. Existing projects remain untouched and archived separately; there
is no implicit migration. This stage adds a SQLite storage contract, transaction-level change capture
and focused deterministic tests. The Git/LFS adapter is not yet wired into the application.

The online deployment will use a separate private GitHub LFS data repository,
not the public code repository. SQLite runs locally on the app server.
Publish a consistent SQLite base once; daily saves contain only ordered,
checksummed transaction changes and newly referenced immutable source files.
The local change log is committed atomically with the actual rows. Recovery
applies verified batches after the base sequence; exact retries are no-ops.
Use a new base only for explicit backup/compaction or schema changes. Never upload credentials or live WAL/SHM
files. Use a single authorized writer and a checked Git revision; reject
conflicting updates instead of force-pushing or merging database binaries.
A push failure is not a successful durable save. Do not enable cloud library
access until the deployment has verified access control and configured
private repository credentials in Streamlit secrets.

Next stages: integrate accepted Retrieve records, replace project-bound
catalog access, add cross-library search/increment/verification, connect
frozen selection and UI, integrate LFS publication and recovery into the host, then run
related integration and real-data tests. No partial stage is a release.

## Incremental remote repository

Create a separate **private**, initialized GitHub repository with a main branch.
Install Git and Git LFS on the deployment host and clone that repository into a
dedicated checkout (skip LFS smudge on initial clone if desired). Configure a
repository-scoped token in the deployment secret store, never in the code
repository or library records. Use `github_library(checkout, "owner/repo", token)`;
the adapter checks repository privacy and both fetch/push URLs before every
operation. The runtime needs an authorized single-writer deployment.

- `initialize(db, asset_root)`: one LFS base and its immutable source objects.
- `publish(db, asset_root)`: append only unpublished transaction JSONL files,
  new content-verified source objects, and the small manifest. The base is
  unchanged. No changes means no commit. Only a successful fast-forward push
  counts as durable; retries reconcile against the current remote manifest.
- `restore(new_directory)`: verify the LFS base, replay the contiguous change
  chain, check SQLite integrity and every referenced source file, then publish
  the restored directory. Refuse to overwrite any existing library.

The dedicated checkout contains only Git metadata and transient worktrees;
failed publications never rewrite the running SQLite database. Source paths
must be immutable and source hashes must be actual SHA-256 values. Research
output persistence and explicit base compaction will be integrated once their
storage contracts exist. No actual private repository is provisioned by tests.

## Independent intake (development candidate)

`library_ingest.initialize_batch` creates a temporary intake workspace outside
research projects. It checks globally accepted SHA-256 hashes before invoking
existing bibliography and extraction workflow. Source paths are scoped by the
batch ID, retaining the existing claim/source identity contract. The existing
workflow handles human confirmation, checkpoints and extraction. After a valid
publication, `publish_batch` transfers only accepted records and immutable
originals into the common library in one SQL transaction. A retry cannot add
already accepted records. No old projects are moved or imported. Staging is
retained until host integration can confirm durable publication and clean it.
The application UI, global increment evaluation and remote publication hook
remain to be integrated.

Intake audit: create schema and change triggers atomically, avoid DDL on normal
reads, enforce immutable paths, remove newly written files on a rolled-back
batch, and verify accepted originals on retry. Staging cleanup remains gated
on durable publication by the host.

## Shared query index

FTS5 trigram search is derived from current atoms and accepted source metadata.
Triggers maintain the index during normal writes and replay, so it is not
part of the logical change log. Reuse existing normalization and aliases.
Chinese short terms use exact matching, not exclusion; longer terms use the
index and exact predicate. Use SQL filters and pagination. Lexical retrieval
does not establish exhaustive semantic recall.

Query audit: short terms prefilter normalized index text before decoding atom
and source JSON. One derived index supports all fields and labels; no parallel
vector database or separate domain-specific storage is required.

## Shared incremental assessment

Reuse the existing comparison prompt, exact duplicate rules, batching,
validation and checkpoints. For small corpora compare all eligible atoms;
for larger ones recall bounded indexed candidates plus exact same-body/source
matches. A truncated candidate set cannot establish that information is new.
Bind decisions to immutable SQLite atom versions. Evaluate before taking the
writer transaction, then check the library revision and commit accepted
sources, atoms and assessments together. Prior explicit origin records will
be wired into this path when the common verification ledger is integrated.

Increment assessment audit: cache a small baseline once per intake, fetch only
candidate body hashes instead of complete source metadata, and compare
signatures only when origin/body rules can establish an exact duplicate.
Model failure and concurrent library revision changes cannot publish intake.

## Shared administration and verification

Retain original source and evidence versions. Deactivate sources or withdraw
current atoms instead of deleting referenced history. Researcher corrections
must pass the existing source/number/classification validator and retain a
reason and old/new version references. Book corrections update the derived
index and are journaled; frozen projects will retain the accepted book values
at selection time. Reuse the original explicit verification/origin validation
and context rules, with indexed version targets in the SQLite ledger. Copies
of the same body cannot count as independent corroboration. A correction's
increment relation is pending rather than silently inherited.

## Online application configuration

Configure the dedicated private LFS repository and repository-scoped token as
RESEARCH_DATA_REPO and RESEARCH_DATA_TOKEN in Streamlit secrets; configure
RESEARCH_ACCESS_KEY (at least 24 characters) before opening the shared library.
An optional RESEARCH_DEEPSEEK_API_KEY is server-side only. Access is checked
before Git or SQLite connections. A committed transaction is synchronized before
reporting durable remote success; failed pushes preserve local data and require
retry. The local application needs no access gate. A real deployment still needs
an authorized data repository and secrets configured by its owner.

The unified project and intake routes are the sole application workflows. Old
local project directories remain untouched, listed as independent archives.
Unconfigured hosted deployments fail closed rather than creating temporary
anonymous project databases. Deleting a research project removes its references
and results, not shared evidence.
