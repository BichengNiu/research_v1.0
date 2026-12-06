"""Project-local source identities and conservative claim lineage.

The evidence ID and the actual review stay unchanged. Identity fields are
assigned by the host after semantic acceptance; no AI call or fuzzy merge.
"""
from common import key, load_record, save_record, safe_path, nonempty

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


def register_sources(library, inventory, documents, *, books=None):
    """One accepted-source directory; editable book drafts remain in the application.

    History is keyed by content hash and never depends on a model's guessed title.
    Frozen research publications remain independent of this current directory.
    """
    path = safe_path(library / "sources.json")
    directory = load_record(path) if path.exists() else {"schema": "source-directory-1", "sources": {}}
    if directory.get("schema") != "source-directory-1" or not isinstance(directory.get("sources"), dict):
        raise ValueError("invalid source directory")
    entries = directory["sources"]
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
        fields = {k: v["value"] for k, v in book.get("fields", {}).items()
                  if isinstance(v, dict) and nonempty(v.get("value"))}
        web = documents[source].get("web", {})
        previous = entry["current_hash"]
        version = dict(entry["versions"].get(digest, {}))
        version.update(source_hash=digest, path=source, size=item["size"])
        if book:
            version["bibliography"] = fields
            version["source_type"] = book.get("source_type")
        if web:
            version["web"] = web
        if digest not in entry["versions"]:
            version["supersedes"] = previous
        entry["versions"][digest] = version
        entry["current_hash"] = digest
    for sid, entry in entries.items():
        if sid not in current:
            entry["current_hash"] = None
    if not path.exists() or load_record(path) != directory:
        save_record(path, directory, overwrite=path.exists())
    return directory
