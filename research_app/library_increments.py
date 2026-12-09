"""Compare new accepted atoms against the shared corpus without materializing it."""
import json
import re

from research_app import library_admin, search, storage, workflow

increments = workflow.increments
POOL = 4 * increments.MAX_CANDIDATES


def terms(atom):
    structured = [atom.get(k) for k in ("indicator", "geography", "original_institution", "attribution")]
    structured.extend(atom.get("subjects", []))
    words = []
    for value in structured:
        if isinstance(value, str) and search.normalize(value) not in {"", "unknown"}:
            words.extend(search.alternatives(search.normalize(value)))
    text = search.normalize(atom["summary"] + " " + atom["quote"])
    for token in re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]+", text):
        if token.isdecimal():
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]+", token) and len(token) > 3:
            words.extend(token[i:i+3] for i in range(len(token)-2))
        else:
            words.append(token)
    return list(dict.fromkeys(words))


PROJECTION = "SELECT v.hash,v.payload,s.metadata " + search.CURRENT


def candidate_rows(rows):
    return {version: (json.loads(payload), json.loads(metadata))
            for version, payload, metadata in rows}


def recall(db, atom, body_hash):
    # Exact signatures necessarily share their summary. Do not lose an exact
    # same-origin/body duplicate just because a lexical result was truncated.
    rows = db.execute(PROJECTION + " WHERE json_extract(v.payload,'$.summary')=? AND "
                      "(d.id=? OR json_extract(s.metadata,'$.body_hash')=?)",
                      (atom["summary"], atom["source_id"], body_hash)).fetchall()
    phrases = terms(atom)
    indicator = atom.get("indicator")
    subjects = atom.get("subjects", [])
    known = lambda v: isinstance(v, str) and search.normalize(v) not in {"", "unknown"}
    # A complete lexical/structured query is not exhaustive semantic coverage.
    complete = len(phrases) <= 48 and known(indicator) and any(known(v) for v in subjects)
    long = [p for p in phrases[:48] if len(p) >= 3]
    short = [p for p in phrases[:48] if len(p) < 3]
    if long:
        matched = db.execute(PROJECTION + " JOIN atom_search ON atom_search.rowid=a.rowid "
                    "WHERE atom_search MATCH ? ORDER BY bm25(atom_search),a.claim_id LIMIT ?",
                    (" OR ".join(search.fts_phrase(p) for p in long), POOL + 1)).fetchall()
        complete = complete and len(matched) <= POOL
        rows.extend(matched[:POOL])
    if short:
        where = " OR ".join("instr(atom_search.text,?)>0" for _ in short)
        matched = db.execute(PROJECTION + " JOIN atom_search ON atom_search.rowid=a.rowid "
                    "WHERE " + where + " ORDER BY a.claim_id LIMIT ?", (*short, POOL + 1)).fetchall()
        complete = complete and len(matched) <= POOL
        rows.extend(matched[:POOL])
    return candidate_rows(rows), complete


def assess(db, atoms, entries, generate, checkpoint):
    """Only the new batch is evaluated; earlier atoms remain immutable."""
    count = db.execute("SELECT count(*) " + search.CURRENT).fetchone()[0]
    ordered = increments.changed({}, atoms)
    # Uncommitted target versions cannot yet have a researcher origin assignment.
    origins = {}
    earlier = {}
    source_signatures = {}
    small = candidate_rows(db.execute(PROJECTION + " ORDER BY a.claim_id")) if count <= POOL and ordered else None

    def candidates():
        for eid, atom in ordered.items():
            body_hash = increments.version_details(entries, atom).get("body_hash")
            eligible = {}
            if small is not None:
                recalled, scope = small, "all"
            else:
                recalled, complete = recall(db, atom, body_hash)
                scope = "retrieved" if complete else "partial"
            for version, (old, metadata) in recalled.items():
                entries.setdefault(old["source_id"], {"versions": {}})["versions"][old["source_hash"]] = metadata
                eligible[version] = (version, old)
            digest = atom["source_hash"]
            # Incremental value is relative to other documents, not to preceding
            # sentences of the same already-reviewed document.
            total = count
            for other_digest, group in earlier.items():
                if other_digest != digest:
                    eligible.update(group)
                    total += len(group)
            signature = increments.comparable_signature(atom)
            same_document = source_signatures.setdefault(digest, {})
            exact = next((k for k, (_, other) in eligible.items()
                          if (increments.same_origin(atom, other, origins)
                              or increments.same_body(entries, atom, other))
                          and signature == increments.comparable_signature(other)), None)
            if exact is None and signature in same_document:
                exact, prior = same_document[signature]
                eligible[exact] = (exact, prior)
                total += 1
            yield eid, atom, eligible, total, exact, scope
            version = storage.atom_version(digest, atom)
            earlier.setdefault(digest, {})[version] = (version, atom)
            same_document.setdefault(signature, (version, atom))

    def reference(version, atom):
        return {"version_hash": version, "evidence_id": atom["id"]}

    results, metrics = increments.compare_candidates(candidates(), generate, search.related_candidates,
                                     entries, origins, checkpoint, reference=reference,
                                     invalid_output=(workflow.host.InvalidModelOutput,))
    return {storage.atom_version(ordered[eid]["source_hash"], ordered[eid]): row
            for eid, row in results.items()}, metrics


def save(db, assessments):
    storage.require_transaction(db)
    for version, row in assessments.items():
        refs = [ref["version_hash"] for ref in row["related_ids"]]
        for ref in refs:
            if not db.execute("SELECT 1 FROM atom_versions WHERE hash=?", (ref,)).fetchone():
                raise ValueError("increment references missing evidence")
        db.execute("INSERT INTO increments VALUES (?,?)", (version, storage.encode(row)))


def audit_history(db):
    """Read-only review queue, including inactive versions; not a reclassification."""
    findings = []
    checked = 0
    for version, payload, atom_payload, source_metadata in db.execute(
            "SELECT i.target_hash,i.payload,v.payload,s.metadata FROM increments i "
            "JOIN atom_versions v ON v.hash=i.target_hash "
            "JOIN source_versions s ON s.hash=v.source_hash ORDER BY i.target_hash"):
        checked += 1
        row, atom = json.loads(payload), json.loads(atom_payload)
        reasons, candidates, entries = [], {}, {}
        related = []
        refs = row.get("related_ids", [])
        linked = {}
        if refs:
            linked = {version_hash: (json.loads(other), json.loads(metadata))
                      for version_hash, other, metadata in db.execute(
                          "SELECT v.hash,v.payload,s.metadata FROM atom_versions v "
                          "JOIN source_versions s ON s.hash=v.source_hash "
                          "WHERE v.hash IN (SELECT value FROM json_each(?))",
                          (json.dumps([ref["version_hash"] for ref in refs]),))}
        for ref in refs:
            candidate = linked.get(ref["version_hash"])
            if candidate is None:
                reasons.append("missing_reference")
                continue
            other, metadata = candidate
            k = ref["version_hash"]
            if k == version or ref["evidence_id"] != other["id"]:
                reasons.append("invalid_reference_identity")
                continue
            candidates[k] = (k, other)
            related.append(k)
            entries.setdefault(other["source_id"], {"versions": {}})["versions"][other["source_hash"]] = metadata
        entries.setdefault(atom["source_id"], {"versions": {}})["versions"][atom["source_hash"]] = json.loads(source_metadata)
        if row.get("evidence_hash") != increments.evidence_version(atom):
            reasons.append("target_version_mismatch")
        coverage = row.get("coverage")
        compared, eligible = row.get("compared"), row.get("eligible")
        complete = type(compared) is int and type(eligible) is int and (
            compared == eligible or coverage == "retrieved")
        if (type(compared) is not int or type(eligible) is not int
                or not len(related) <= compared <= eligible):
            reasons.append("invalid_comparison_count")
        if row.get("relation") == "new" and (not complete or coverage not in {"all", "retrieved"}):
            reasons.append("novelty_scope_requires_review")
        origins = {}
        if row.get("relation") == "corroboration" and related:
            records = library_admin.records_for(db, [version, *related])
            # Each lookup is version-specific, even if history includes two
            # versions with the same evidence ID.
            for member in [atom, *(other for _, other in candidates.values())]:
                context = workflow.information._context(records, {member["id"]: member})
                if origin := context.get("origins", {}).get(member["id"]):
                    origins[member["id"], member["source_hash"]] = origin
        try:
            increments.decision({**{k: row[k] for k in ("relation", "increment", "reason")},
                                 "related_ids": related}, candidates, complete, target=atom,
                                candidates=candidates, entries=entries, origins=origins)
        except (ValueError, KeyError, TypeError) as exc:
            reasons.append(str(exc))
        if row.get("relation") in {"duplicate", "corroboration"} and atom.get("value") is not None:
            for _, other in candidates.values():
                if other.get("value") is None:
                    continue
                first, second = map(workflow.validate.numeric_meaning, (atom, other))
                if first is None or second is None or first != second:
                    reasons.append("numeric_direction_or_type_requires_review")
        # Same-release matches elsewhere in retained history are review hints,
        # not proof that the match existed at the original assessment date.
        matches = []
        if row.get("relation") in {"new", "correction", "update"}:
            for other_version, other_payload in db.execute(
                    "SELECT hash,payload FROM atom_versions WHERE json_extract(payload,'$.summary')=? AND hash<>?",
                    (atom["summary"], version)):
                if increments.same_statement(atom, json.loads(other_payload)):
                    matches.append(other_version)
            if matches:
                reasons.append("same_release_assertion_in_retained_history")
        if reasons:
            findings.append(dict(target_hash=version, evidence_id=atom["id"], relation=row.get("relation"),
                                 related_versions=related, matching_versions=sorted(matches),
                                 reasons=list(dict.fromkeys(reasons))))
    return dict(checked=checked, flagged=len(findings), findings=findings)


if __name__ == "__main__":
    import argparse
    from contextlib import closing
    from pathlib import Path
    import sqlite3
    from common import print_cli_json

    parser = argparse.ArgumentParser(description="Read-only historical increment review")
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    with closing(sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        print_cli_json(audit_history(db), indent=2)
