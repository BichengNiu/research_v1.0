"""Compare new accepted atoms against the shared corpus without materializing it."""
if __name__ == "__main__":
    raise SystemExit("未知命令: python -m research_app.library_increments")


import json
import re

from research_app import search, storage
from research_app import host

from research_core import increments
POOL = 96


def terms(atom):
    structured = [atom.get(k) for k in ("indicator", "geography", "original_institution", "attribution")]
    structured.extend(atom.get("subjects", []))
    words = []
    for value in structured:
        if isinstance(value, str):
            term = search.normalize(value)
            if term not in {"", "unknown"}:
                words.extend(search.alternatives(term))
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
    unique = {version: (payload, metadata) for version, payload, metadata in rows}
    return {version: (json.loads(payload), json.loads(metadata))
            for version, (payload, metadata) in unique.items()}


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


def assess(db, atoms, entries, generate, checkpoint, progress=None):
    """Only the new batch is evaluated; earlier atoms remain immutable."""
    count = db.execute("SELECT count(*) " + search.CURRENT).fetchone()[0]
    ordered = increments.changed({}, atoms)
    # Uncommitted target versions cannot yet have a researcher origin assignment.
    origins = {}
    earlier = {}
    source_signatures = {}
    slots = {}  # batch signature (includes the source) -> summary -> first such atom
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
            # Other documents are eligible; same-document matches are paired below.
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
            batch = increments.batch_signature(atom)
            slot = slots.setdefault(batch, {}) if batch is not None else {}
            matched = same_document.get(signature) or slot.get(atom["summary"])
            # An identical summary merges; differently worded ones are only offered to the model.
            for version, prior in [matched] if matched else slot.values():
                if version not in eligible:
                    eligible[version] = (version, prior)
                    total += 1
            if exact is None and matched:
                exact = matched[0]
            yield eid, atom, eligible, total, exact, scope
            version = storage.atom_version(digest, atom)
            earlier.setdefault(digest, {})[version] = (version, atom)
            same_document.setdefault(signature, (version, atom))
            slot.setdefault(atom["summary"], (version, atom))

    def reference(version, atom):
        return {"version_hash": version, "evidence_id": atom["id"]}

    results, metrics = increments.compare_candidates(candidates(), generate, search.related_candidates,
                                     entries, origins, checkpoint, reference=reference,
                                     invalid_output=(host.InvalidModelOutput,), progress=progress)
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
