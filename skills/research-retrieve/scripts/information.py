"""Project-local source identities and conservative claim lineage.

The evidence ID and the actual review stay unchanged. Identity fields are
assigned by the host after semantic acceptance; no AI call or fuzzy merge.
"""
from collections import defaultdict
from datetime import datetime, timezone
from common import (key, load_record, save_record, safe_path, nonempty, atomic,
                    canonical, decode, seal, unseal, read_bytes, project_root)

IDENTITY_FIELDS = frozenset({"source_id", "claim_id", "origin_id"})
PRESENTATION_FIELDS = frozenset({"id", "report_label", "classification_reason",
                                "information_type", "information_subtype",
                                "taxonomy_version", "attribute_tags"})


def source_id(source):
    # The relative source path is the persistent identity within this project.
    return "D" + key(["source-1", source])[:24]


def semantic_content(atom, *, include_summary=True):
    ignored = IDENTITY_FIELDS | PRESENTATION_FIELDS
    if not include_summary:
        ignored = ignored | {"summary"}
    return {k: v for k, v in atom.items() if k not in ignored}


def initial_claim_id(atom):
    return "C" + key(["claim-1", semantic_content(atom)])[:24]


def collapse_numeric_copies(bundle, protected=()):
    """Keep one reviewed claim per otherwise identical numeric occurrence."""
    from validate import review_record_hash

    by_chunk = defaultdict(list)
    for atom in bundle["evidence"]:
        by_chunk[atom["chunk_id"]].append(atom)
    if not bundle.get("reviews"):
        return bundle
    removed = set()
    reviews = []
    protected = set(protected)
    for original in bundle["reviews"]:
        rows = by_chunk[original["chunk_id"]]
        # Keep independently checked review receipts intact if the input is invalid.
        if original.get("review_receipt") != review_record_hash(original, rows):
            reviews.append(original)
            continue
        groups = defaultdict(list)
        for atom in rows:
            if atom.get("value") is not None:
                fields = {k: v for k, v in atom.items()
                          if k not in IDENTITY_FIELDS | {"id", "summary", "classification_reason"}}
                groups[key(fields)].append(atom)
        replacements = {}
        for group in groups.values():
            if len(group) < 2 or any(a["id"] in protected for a in group):
                continue
            kept = min(group, key=lambda a: (len(a["summary"]), a["id"]))
            replacements.update({a["id"]: kept["id"] for a in group if a is not kept})
        if not replacements:
            reviews.append(original)
            continue
        note = "程序合并同块同一数值位置且字段一致的重复记录"
        rejected = []
        for row in original.get("rejected_candidates", []):
            if "replacement_ids" in row:
                ids = list(dict.fromkeys(replacements.get(eid, eid) for eid in row["replacement_ids"]))
                row = dict(row, replacement_ids=ids)
            rejected.append(row)
        for atom in rows:
            if atom["id"] in replacements:
                rejected.append(dict({k: atom[k] for k in ("id", "summary", "quote", "quote_start")},
                                     decision="replace", reason=note, replacement_ids=[replacements[atom["id"]]]))
        review = dict(original, final_ids=[eid for eid in original["final_ids"] if eid not in replacements],
                      rejected_candidates=rejected,
                      resolution="\n".join(filter(None, [original.get("resolution"), note])))
        review["review_receipt"] = review_record_hash(review, [a for a in rows if a["id"] not in replacements])
        reviews.append(review)
        removed.update(replacements)
    return dict(bundle, reviews=reviews, evidence=[a for a in bundle["evidence"] if a["id"] not in removed])


def identify(bundle, previous=None, links=None):
    """Attach IDs; inherit an explicitly approved, one-to-one wording correction."""
    old = {e["id"]: e for e in (previous or {}).get("evidence", [])}
    rows = bundle["evidence"]
    new = {e["id"]: e for e in rows}
    links = {} if links is None else links
    if (not isinstance(links, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                               for k, v in links.items())
            or not links.keys() <= new.keys() or not set(links.values()) <= old.keys()
            or len(set(links.values())) != len(links)
            or any(k == v or v in new for k, v in links.items())):
        raise ValueError("invalid or nonexclusive claim continuation links")
    bundle = collapse_numeric_copies(bundle, links)
    rows = bundle["evidence"]
    result = []
    seen = set()
    for atom in rows:
        eid = atom["id"]
        prior = old.get(eid)
        if eid in links:
            prior = old[links[eid]]
            if semantic_content(atom, include_summary=False) != semantic_content(prior, include_summary=False):
                raise ValueError("claim continuation changes anchored semantic fields")
        elif prior is not None and semantic_content(atom) != semantic_content(prior):
            prior = None
        identity = dict(source_id=source_id(atom["source"]),
                        claim_id=(prior.get("claim_id") or initial_claim_id(prior)) if prior else initial_claim_id(atom),
                        origin_id=prior.get("origin_id") if prior else None)
        if any(k in atom and atom[k] != val for k, val in identity.items()):
            raise ValueError("unapproved information identity")
        if identity["claim_id"] in seen:
            raise ValueError("duplicate claim identity")
        seen.add(identity["claim_id"])
        result.append(dict(atom, **identity))
    return dict(bundle, evidence=result)


def register_sources(library, inventory, documents, *, books=None, captures=()):
    """One accepted-source directory; editable book drafts remain in the application.

    History is keyed by content hash and never depends on a model's guessed title.
    Frozen research publications remain independent of this current directory.
    """
    path = safe_path(library / "sources.json")
    directory = load_record(path) if path.exists() else {"schema": "source-directory-1", "sources": {}}
    if directory.get("schema") != "source-directory-1" or not isinstance(directory.get("sources"), dict):
        raise ValueError("invalid source directory")
    before = key(directory)
    entries = directory["sources"]
    captures = {row["source"]: row for row in captures}
    current = set()
    for item in inventory:
        source, digest = item["source"], item["source_hash"]
        if not digest or source not in documents:
            continue
        sid = source_id(source)
        current.add(sid)
        entry = entries.setdefault(sid, {"source_id": sid, "source": source, "current_hash": None, "versions": {}})
        if entry["source_id"] != sid or entry["source"] != source:
            raise ValueError("source identity collision")
        book = (books or {}).get(source, {})
        fields = {k: {name: v[name] for name in ("value", "source", "status", "quote") if name in v}
                  for k, v in book.get("fields", {}).items()
                  if isinstance(v, dict) and nonempty(v.get("value"))}
        web = documents[source].get("web", {})
        previous = entry["current_hash"]
        version = dict(entry["versions"].get(digest, {}))
        version.update(source_hash=digest, path=source, size=item["size"],
                       body_hash=key([(chunk["kind"], chunk["text"]) for chunk in documents[source]["chunks"]]))
        if book:
            version["bibliography"] = fields
            version["source_type"] = book.get("source_type")
            version["bibliography_confirmed"] = bool(book.get("confirmed"))
        if web:
            version["web"] = web
        if source in captures:
            version["captured_at"] = captures[source]["last_access"]
            version["raw_hash"] = captures[source]["raw_hash"]
        if digest not in entry["versions"]:
            version["supersedes"] = previous if previous != digest else None
            version["registered_at"] = datetime.now(timezone.utc).isoformat()
        entry["versions"][digest] = version
        entry["current_hash"] = digest
    for sid, entry in entries.items():
        if sid not in current:
            entry["current_hash"] = None
    if not path.exists() or key(directory) != before:
        save_record(path, directory, overwrite=path.exists())
    return directory


STATUSES = {"unverified", "partially_verified", "verified", "contradicted"}


def evidence_version(atom):
    """Selection roles are not part of the underlying evidence version."""
    return key({k: v for k, v in atom.items() if k not in {"relevance", "relevance_reason"}})


def verification_records(project):
    """Read the append-only, checksummed judgement and explicit origin ledger."""
    path = safe_path(project_root(project) / "library/verification.jsonl")
    if not path.exists():
        return []
    records = []
    previous = None
    for line in read_bytes(path).splitlines():
        row = unseal(decode(line))
        if row.get("previous") != previous or row.get("id") != "V" + key(
                {k: v for k, v in row.items() if k != "id"})[:24]:
            raise ValueError("verification ledger chain mismatch")
        if row.get("kind") not in {"verification", "origin"}:
            raise ValueError("unknown verification record type")
        records.append(row)
        previous = row["id"]
    return records


def stamp_event(event, previous):
    event = dict(event, previous=previous, checked_at=datetime.now(timezone.utc).isoformat())
    event["id"] = "V" + key(event)[:24]
    return event


def _append(project, event, *, records=None):
    if records is None:
        records = verification_records(project)
    event = stamp_event(event, records[-1]["id"] if records else None)
    # The existing project single-writer contract applies. Preserve all old rows;
    # atomic replacement avoids a torn JSON line on interrupted writes.
    path = project_root(project) / "library/verification.jsonl"
    atomic(path, b"".join(canonical(seal(row)) + b"\n" for row in [*records, event]))
    return event


def _catalog(project, run):
    from selection import catalog
    _, _, atoms, audit_hash = catalog(project, run)
    return atoms, audit_hash


def _refs(atoms, ids):
    if (not isinstance(ids, list) or not all(isinstance(eid, str) for eid in ids)
            or len(set(ids)) != len(ids) or not set(ids) <= atoms.keys()):
        raise ValueError("unknown or duplicate evidence reference")
    return {eid: evidence_version(atoms[eid]) for eid in sorted(ids)}


def verification_event(atoms, records, evidence_id, status, supporting, contradicting, reason):
    """Validate a researcher's explicit judgement independently of storage."""
    if evidence_id not in atoms or status not in STATUSES or not nonempty(reason):
        raise ValueError("invalid verification target, status or reason")
    support, counter = _refs(atoms, supporting), _refs(atoms, contradicting)
    if evidence_id in support or evidence_id in counter or support.keys() & counter.keys():
        raise ValueError("self-reference or contradictory evidence dispositions")
    if status in {"verified", "partially_verified"} and not support:
        raise ValueError("verification requires supporting evidence")
    if status == "contradicted" and not counter:
        raise ValueError("contradiction requires counterevidence")
    if status == "unverified" and (support or counter):
        raise ValueError("unverified status cannot certify evidence")
    atom = atoms[evidence_id]
    version = evidence_version(atom)
    origins = _context(records, atoms).get("origins", {})
    if not qualifying_reference(atoms, evidence_id, status, support, counter, origins):
        raise ValueError("verification requires another source not documented as the same origin")
    previous = next((row["id"] for row in reversed(records)
                     if row["kind"] == "verification" and row["evidence_id"] == evidence_id
                     and row["evidence_hash"] == version), None)
    return dict(kind="verification", evidence_id=evidence_id, evidence_hash=version,
                 claim_id=atom.get("claim_id") or initial_claim_id(atom),
                 status=status, supporting_evidence=support, contradicting_evidence=counter,
                 reason=reason.strip(), supersedes=previous)


def record_verification(project, run, evidence_id, status, supporting, contradicting, reason):
    atoms, audit_hash = _catalog(project, run)
    records = verification_records(project)
    event = verification_event(atoms, records, evidence_id, status, supporting, contradicting, reason)
    return _append(project, dict(event, catalog_run=run, catalog_audit_hash=audit_hash), records=records)


def origin_event(atoms, records, evidence_ids, origin_reference, reason):
    """Group explicitly documented same-origin claims; no inferred independence."""
    refs = _refs(atoms, evidence_ids)
    if not nonempty(reason):
        raise ValueError("origin judgement requires a reason")
    if origin_reference is None:
        existing = _context(records, atoms).get("origins", {})
        if not refs or not refs.keys() <= existing.keys():
            raise ValueError("only documented origin assignments may be withdrawn")
        reference, origin = None, None
    else:
        if len({atoms[eid]["source"] for eid in refs}) < 2 or not nonempty(origin_reference):
            raise ValueError("same-origin grouping requires distinct sources and original reference")
        reference = origin_reference.strip()
        origin = "O" + key(["origin-1", reference])[:24]
    return dict(kind="origin", evidence=refs, origin_id=origin, origin_reference=reference, reason=reason.strip())


def record_origin(project, run, evidence_ids, origin_reference, reason):
    atoms, audit_hash = _catalog(project, run)
    records = verification_records(project)
    event = origin_event(atoms, records, evidence_ids, origin_reference, reason)
    return _append(project, dict(event, catalog_run=run, catalog_audit_hash=audit_hash), records=records)


def qualifying_reference(evidence, target, status, supporting, contradicting, origins):
    if status == "unverified":
        return True
    refs = contradicting if status == "contradicted" else supporting
    target_origin = origins.get(target, {}).get("origin_id")
    return any(evidence[eid]["source"] != evidence[target]["source"]
               and (target_origin is None or origins.get(eid, {}).get("origin_id") != target_origin)
               for eid in refs)


def verification_context(project, evidence, *, run=None):
    """Latest applicable records, restricted to the exact supplied evidence versions.

    A later record supersedes an earlier one even if its corroboration falls
    outside the present scope. Never substitute a stale earlier conclusion.
    """
    if run is not None:
        from common import run_paths
        from selection import SHARED_SELECTION
        final, _ = run_paths(project, run, 'retrieve')
        plan = load_record(final / 'plan.json')
        if plan.get('selection_version') == SHARED_SELECTION:
            validate_context(plan['verification'], evidence)
            return plan['verification']
    return _context(verification_records(project), evidence)


def _context(records, evidence):
    if not records:
        return {}
    versions = {eid: evidence_version(atom) for eid, atom in evidence.items()}
    judgments, origins = {}, {}
    for row in records:
        if row["kind"] == "verification":
            eid = row["evidence_id"]
            if versions.get(eid) != row["evidence_hash"]:
                continue
            judgments.pop(eid, None)
            refs = row["supporting_evidence"] | row["contradicting_evidence"]
            if (all(versions.get(k) == v for k, v in refs.items())
                    and qualifying_reference(evidence, eid, row["status"], row["supporting_evidence"],
                                             row["contradicting_evidence"], origins)):
                judgments[eid] = row
        else:
            affected = set()
            for eid, version in row["evidence"].items():
                if versions.get(eid) != version:
                    continue
                affected.add(eid)
                if row["origin_id"] is None:
                    origins.pop(eid, None)
                else:
                    origins[eid] = {k: row[k] for k in ("id", "origin_id", "origin_reference", "reason")}
            if affected:
                # Do not silently revive an earlier judgement after a later origin correction.
                for eid, judgement in list(judgments.items()):
                    if not qualifying_reference(evidence, eid, judgement["status"], judgement["supporting_evidence"],
                                                judgement["contradicting_evidence"], origins):
                        del judgments[eid]
    return {"judgments": judgments, "origins": origins} if judgments or origins else {}


def validate_context(context, evidence):
    """Validate a frozen subset of the ledger without re-reading current records."""
    if not context:
        return
    versions = {eid: evidence_version(atom) for eid, atom in evidence.items()}
    if set(context) != {"judgments", "origins"}:
        raise ValueError("invalid frozen verification context")
    for eid, row in context["judgments"].items():
        if (row["evidence_id"] != eid or versions.get(eid) != row["evidence_hash"]
                or row["status"] not in STATUSES or not nonempty(row["reason"])
                or not all(versions.get(k) == v for k, v in
                           (row["supporting_evidence"] | row["contradicting_evidence"]).items())
                or not qualifying_reference(evidence, eid, row["status"], row["supporting_evidence"],
                                            row["contradicting_evidence"], context["origins"])):
            raise ValueError("verification context evidence changed")
    if not context["origins"].keys() <= versions.keys():
        raise ValueError("origin context outside evidence scope")
    for row in context["origins"].values():
        if (not nonempty(row.get("origin_reference")) or not nonempty(row.get("reason"))
                or row.get("origin_id") != "O" + key(["origin-1", row["origin_reference"]])[:24]):
            raise ValueError("invalid frozen origin assignment")


def restrict_context(context, evidence):
    """Scope frozen researcher records to a section without re-reading the ledger."""
    if not context:
        return {}
    judgments = {eid: row for eid, row in context["judgments"].items()
                 if eid in evidence and (row["supporting_evidence"].keys()
                     | row["contradicting_evidence"].keys()) <= evidence.keys()}
    origins = {eid: row for eid, row in context["origins"].items() if eid in evidence}
    return {"judgments": judgments, "origins": origins} if judgments or origins else {}


def source_books(project, evidence):
    """Use accepted version-specific metadata rather than live editable drafts."""
    path = safe_path(project_root(project) / "library/sources.json")
    if not path.exists():
        return {}
    entries = load_record(path)["sources"]
    books = {}
    for atom in evidence.values():
        source = atom["source"]
        if source in books:
            continue
        entry = entries.get(source_id(source), {})
        version = entry.get("versions", {}).get(atom["source_hash"])
        if version is None:
            continue
        web = version.get("web", {})
        fields = {key: value for key, value in (("title", web.get("title")),
                   ("publisher", web.get("publisher")), ("date", web.get("publication_date")),
                   ("url", web.get("url")), ("language", web.get("language"))) if nonempty(value)}
        fields = {k: {"value": v} for k, v in fields.items()}
        fields.update(version.get("bibliography", {}))
        books[source] = {"fields": fields}
    return books
