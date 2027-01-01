"""Shared-library management, versioned human corrections and verification."""
from datetime import datetime, timezone
import json
from uuid import uuid4

from research_app import library_changes, storage
from research_core import common
from research_app import host
from research_app import intake as intake_mod

from research_core import information
from research_core import validate


def source_version(db, digest):
    row = db.execute("SELECT source_id,path,metadata FROM source_versions WHERE hash=?", (digest,)).fetchone()
    if not row:
        raise ValueError("找不到该资料版本，请刷新后重试。")
    return row[0], row[1], json.loads(row[2])


def require_reason(reason):
    if not common.nonempty(reason):
        raise ValueError("请填写依据。")


def update_book(db, digest, values, source_type, reason):
    require_reason(reason)
    if source_type not in intake_mod.SOURCE_TYPES or not isinstance(values, dict) or not set(values) <= set(host.FIELDS):
        raise ValueError("资料信息字段无效。")
    with storage.transaction(db):
        _, _, metadata = source_version(db, digest)
        fields = dict(metadata.get("bibliography", {}))
        for key, value in values.items():
            if not isinstance(value, str):
                raise ValueError("资料信息必须是文字。")
            value = value.strip()
            if not value:
                fields.pop(key, None)
            elif fields.get(key, {}).get("value") != value:
                fields[key] = dict(value=value, source="研究者录入", status="人工修订")
        if fields == metadata.get("bibliography", {}) and source_type == metadata.get("source_type"):
            return False
        metadata.update(bibliography=fields, source_type=source_type, bibliography_confirmed=True,
                        bibliography_revision={"reason": reason.strip(), "checked_at": datetime.now(timezone.utc).isoformat()})
        db.execute("UPDATE source_versions SET metadata=? WHERE hash=?", (storage.encode(metadata), digest))
    return True


def set_source_active(db, source_id, digest):
    """Deactivate by setting NULL; restore by choosing a retained version."""
    with storage.transaction(db):
        if not db.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone():
            raise ValueError("找不到该资料，请刷新后重试。")
        if digest is not None and source_version(db, digest)[0] != source_id:
            raise ValueError("该版本不属于这份资料。")
        db.execute("UPDATE sources SET current_hash=? WHERE id=?", (digest, source_id))


def read_atom(db, version):
    row = db.execute("SELECT payload FROM atom_versions WHERE hash=?", (version,)).fetchone()
    if row is None:
        raise ValueError("找不到该信息版本，请刷新后重试。")
    return json.loads(row[0])


def active_atom(db, version):
    atom = read_atom(db, version)
    if db.execute("SELECT version_hash FROM atoms WHERE claim_id=?", (atom["claim_id"],)).fetchone() != (version,):
        raise ValueError("该信息已被修订或撤回，请刷新后重试。")
    return atom


def revision(db, previous, current, reason):
    db.execute("INSERT INTO atom_revisions VALUES (?,?,?,?,?)",
               (uuid4().hex, previous, current, reason.strip(), datetime.now(timezone.utc).isoformat()))


def pending_increment(db, version, atom):
    db.execute("INSERT INTO increments VALUES (?,?) ON CONFLICT(target_hash) DO NOTHING",
               (version, storage.encode({"evidence_hash": information.evidence_version(atom),
                "relation": "pending", "related_ids": [], "increment": "",
                "reason": "人工修订，需重新评估增量关系", "compared": 0, "eligible": 0, "method": "human"})))


def revise_atom(db, version, changes, reason):
    """Only revise the summary of retained, accepted evidence."""
    require_reason(reason)
    if (not isinstance(changes, dict) or set(changes) != {"summary"}
            or not common.nonempty(changes["summary"])):
        raise ValueError("原件不保留；仅允许修订已验收信息摘要")
    with storage.transaction(db):
        old = active_atom(db, version)
        if old["summary"] == changes["summary"]:
            return version
        bare = {k: v for k, v in dict(old, **changes).items() if k not in information.IDENTITY_FIELDS}
        bare["id"] = validate.evidence_id(bare)
        corrected, = information.identify({"evidence": [bare]}, {"evidence": [old]},
                                          {bare["id"]: old["id"]})["evidence"]
        new = storage.put_atom(db, old["source_hash"], corrected)
        revision(db, version, new, reason)
        pending_increment(db, new, corrected)
        return new


def withdraw_atom(db, version, reason):
    require_reason(reason)
    with storage.transaction(db):
        atom = active_atom(db, version)
        db.execute("DELETE FROM atoms WHERE claim_id=?", (atom["claim_id"],))
        revision(db, version, None, reason)


def evidence_map(db, versions):
    if not isinstance(versions, (list, tuple)) or len(set(versions)) != len(versions):
        raise ValueError("同一条信息不能重复选择。")
    payloads = dict(db.execute(
        "SELECT hash,payload FROM atom_versions WHERE hash IN (SELECT value FROM json_each(?))",
        (storage.encode(list(versions)),)))
    if any(version not in payloads for version in versions):
        raise ValueError("找不到该信息版本，请刷新后重试。")
    atoms = {version: json.loads(payloads[version]) for version in versions}
    by_id = {atom["id"]: atom for atom in atoms.values()}
    if len(by_id) != len(atoms):
        raise ValueError("同一条信息的多个版本不能同时选择。")
    return atoms, by_id


def records_for(db, versions):
    return [json.loads(payload) for (payload,) in db.execute(
        "SELECT e.payload FROM verification_events e WHERE e.id IN "
        "(SELECT event_id FROM verification_targets WHERE version_hash IN (SELECT value FROM json_each(?))) "
        "ORDER BY e.seq", (storage.encode(list(versions)),))]


def verification_context(db, versions):
    _, atoms = evidence_map(db, versions)
    return information._context(records_for(db, versions), atoms)


def append_verification(db, event, targets):
    last = db.execute("SELECT id,seq FROM verification_events ORDER BY seq DESC LIMIT 1").fetchone()
    event = information.stamp_event(dict(event, library_version=library_changes.head(db)[1]), last[0] if last else None)
    seq = int(last[1]) + 1 if last else 1
    db.execute("INSERT INTO verification_events VALUES (?,?,?)", (event["id"], f"{seq:020d}", storage.encode(event)))
    db.executemany("INSERT INTO verification_targets VALUES (?,?)", [(event["id"], version) for version in targets])
    return event


def record_origin(db, versions, origin_reference, reason):
    with storage.transaction(db):
        _, atoms = evidence_map(db, versions)
        event = information.origin_event(atoms, records_for(db, versions), list(atoms), origin_reference, reason)
        return append_verification(db, event, versions)


def record_verification(db, version, status, supporting, contradicting, reason):
    versions = [version, *supporting, *contradicting]
    with storage.transaction(db):
        refs, atoms = evidence_map(db, versions)
        records = records_for(db, versions)
        target = refs[version]
        event = information.verification_event(atoms, records, target["id"], status,
                    [refs[k]["id"] for k in supporting], [refs[k]["id"] for k in contradicting], reason)
        if status != "unverified":
            # Copies of the same underlying text cannot corroborate each other.
            body = source_version(db, target["source_hash"])[2].get("body_hash")
            relevant = contradicting if status == "contradicted" else supporting
            for key in relevant:
                other = refs[key]
                other_body = source_version(db, other["source_hash"])[2].get("body_hash")
                if body and body == other_body:
                    raise ValueError("正文相同的复制资料不能相互佐证。")
        return append_verification(db, event, [version])
