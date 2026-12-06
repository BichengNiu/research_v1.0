# Unified research library — stage 1 (development candidate)

The approved target separates a single private data library from research
projects. Existing projects remain untouched and archived separately; there
is no implicit migration. This stage adds a SQLite storage contract, transaction-level change capture
and focused deterministic tests only. It is not yet wired into the application.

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
frozen selection and UI, implement LFS publication and recovery, then run
related integration and real-data tests. No partial stage is a release.
