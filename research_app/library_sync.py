"""Publish a SQLite base once, then transaction deltas and immutable LFS assets.

Operate on a dedicated, already cloned data repository. Detached temporary
worktrees isolate incomplete publications; only a fast-forward push is durable.
"""
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess

from filelock import FileLock

from research_app import library_changes as changes, storage


BASE = "base/research.db"
MANIFEST = "manifest.json"
LFS_HEADER = "version https://git-lfs.github.com/spec/v1"


class SyncError(RuntimeError):
    pass


def file_hash(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def hex_hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def asset_path(value):
    if not isinstance(value, str) or "\\" in value:
        raise SyncError("invalid source path")
    path = PurePosixPath(value)
    if path.as_posix() != value or len(path.parts) < 2 or path.parts[0] not in {"sources","artifacts"} or any(
            part in {".", "..", ".git"} for part in path.parts):
        raise SyncError("asset path must be relative to sources/ or artifacts/")
    if path.parts[0] == "artifacts" and (len(path.parts) != 2 or not hex_hash(path.parts[1])):
        raise SyncError("invalid content-addressed artifact")
    return value


def safe_file(root, relative):
    path = Path(root) / relative
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise SyncError("symbolic links are not accepted in data storage")
    return path


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(changes.encode(value) + "\n", encoding="utf-8")


def read_manifest(root):
    return validate_manifest(json.loads((root / MANIFEST).read_text(encoding="utf-8")))


def validate_manifest(value):
    if not isinstance(value, dict) or set(value) != {"schema", "base_hash", "base_seq", "base_head", "seq", "head"}:
        raise SyncError("invalid data manifest")
    if (type(value["schema"]) is not int or value["schema"] != 1
            or type(value["base_seq"]) is not int or type(value["seq"]) is not int
            or not 0 <= value["base_seq"] <= value["seq"]
            or any(not hex_hash(value[k]) for k in ("base_hash", "base_head", "head"))
            or (value["base_seq"] == 0 and value["base_head"] != changes.GENESIS)
            or (value["base_seq"] == value["seq"] and value["base_head"] != value["head"])):
        raise SyncError("invalid data manifest versions")
    return value


def batch_path(seq):
    return f"changes/{seq:012d}.jsonl"


def asset_rows(db):
    return db.execute("SELECT path,hash FROM source_versions UNION "
                      "SELECT 'artifacts/' || substr(hash,8),hash FROM project_files UNION "
                      "SELECT 'artifacts/' || substr(json_extract(metadata,'$.acceptance.capture.raw_hash'),8),"
                      "json_extract(metadata,'$.acceptance.capture.raw_hash') FROM source_versions "
                      "WHERE json_extract(metadata,'$.acceptance.capture.raw_hash') IS NOT NULL ORDER BY hash").fetchall()


def digest_from_source(value):
    if not isinstance(value, str) or not value.startswith("sha256:") or not hex_hash(value[7:]):
        raise SyncError("invalid source digest")
    return value[7:]


def pointer_hash(text):
    lines = text.splitlines()
    if len(lines) != 3 or lines[0] != LFS_HEADER or not lines[1].startswith("oid sha256:") or not re.fullmatch(r"size [0-9]+", lines[2]):
        raise SyncError("expected a Git LFS pointer")
    result = lines[1][11:]
    if not hex_hash(result):
        raise SyncError("invalid Git LFS object digest")
    return result


class GitLibrary:
    def __init__(self, checkout, *, env=None, private_check=None):
        self.checkout = Path(checkout).resolve()
        self.env = dict(os.environ, **(env or {}), GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1")
        self.private_check = private_check
        self.lock = FileLock(self.checkout.parent / ("." + self.checkout.name + ".sync.lock"), timeout=30)

    def _git(self, root, *args, smudge=False):
        env = dict(self.env)
        if smudge:
            env.pop("GIT_LFS_SKIP_SMUDGE", None)
        result = subprocess.run(["git", "-C", str(root), *args], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace", timeout=300)
        if result.returncode:
            # Git errors can contain credentials, URLs or private paths.
            raise SyncError("Git operation failed: " + args[0])
        return result.stdout.strip()

    def _check_remote(self):
        origin = self._git(self.checkout, "remote", "get-url", "origin")
        push = self._git(self.checkout, "remote", "get-url", "--push", "origin")
        if self.private_check is not None:
            self.private_check(origin, push)
        elif not (origin == push and (origin.startswith("file://") or Path(origin).is_absolute())):
            raise SyncError("network data repositories require private GitHub verification")

    def _fetch_head(self):
        self._check_remote()
        self._git(self.checkout,"fetch","origin","refs/heads/main")
        return self._git(self.checkout,"rev-parse","FETCH_HEAD")

    @contextmanager
    def _tree(self):
        with self.lock:
            head = self._fetch_head()
            self._git(self.checkout, "lfs", "install", "--local")
            with TemporaryDirectory(prefix="library-publish-") as temp:
                root = Path(temp) / "tree"
                self._git(self.checkout, "worktree", "add", "--detach", str(root), head)
                try:
                    yield root, head
                finally:
                    self._git(self.checkout, "worktree", "remove", "--force", str(root))

    def _asset(self, root, asset_root, relative, source_hash):
        relative = asset_path(relative)
        expected = digest_from_source(source_hash)
        dest = safe_file(root, relative)
        if dest.exists():
            # Old objects remain LFS pointers in the detached worktree.
            if pointer_hash(self._git(root, "show", "HEAD:" + relative)) != expected:
                raise SyncError("immutable source path conflict")
            return None
        original = safe_file(asset_root, relative)
        if not original.is_file() or file_hash(original) != expected:
            raise SyncError("missing or changed source file")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, dest)
        if file_hash(dest) != expected:
            raise SyncError("source changed while preparing publication")
        return relative, expected

    def _push(self, root, paths, objects, message):
        self._git(root, "add", "--", *sorted(set(paths)))
        for path, expected in objects:
            if pointer_hash(self._git(root, "show", ":" + path)) != expected:
                raise SyncError("LFS object was not staged correctly")
        self._git(root, "-c", "user.name=Jinxuan library", "-c",
                  "user.email=library@users.noreply.github.com", "commit", "-m", message)
        commit = self._git(root, "rev-parse", "HEAD")
        # No force or merge: a competing writer is rejected.
        self._git(root, "push", "origin", "HEAD:refs/heads/main")
        return commit

    def manifest(self):
        """Read the authoritative remote head, or None for a new data repository."""
        with self.lock:
            head = self._fetch_head()
            if not self._git(self.checkout,"ls-tree","--name-only",head,"--",MANIFEST):
                return None
            return validate_manifest(json.loads(self._git(self.checkout,"show",head+":"+MANIFEST)))

    def initialize(self, db, asset_root):
        """Publish the first consistent base. Never replace an existing base."""
        with self._tree() as (root, _):
            if any((root / path).exists() for path in (MANIFEST, "base", "sources", "changes", "artifacts")):
                raise SyncError("data repository is already initialized")
            self._git(root, "lfs", "track", "base/*.db", "sources/**", "artifacts/**")
            base = storage.backup_library(db, root / BASE)
            snapshot = storage.open_library(base)
            try:
                seq, head = changes.head(snapshot)
                assets = asset_rows(snapshot)
            finally:
                snapshot.close()
            # Hash the exact backup bytes, after all database handles are closed.
            base_hash = file_hash(base)
            objects = [(BASE, base_hash)]
            for relative, digest in assets:
                result = self._asset(root, asset_root, relative, digest)
                if result is not None:
                    objects.append(result)
            write_json(root / MANIFEST, {"schema": 1, "base_hash": base_hash,
                       "base_seq": seq, "base_head": head, "seq": seq, "head": head})
            return self._push(root, [MANIFEST, ".gitattributes"] + [p for p, _ in objects],
                              objects, "Initialize research library base")

    def publish(self, db, asset_root):
        """Commit only unpublished transaction records and newly referenced objects."""
        if db.in_transaction:
            raise SyncError("commit the local transaction before publication")
        with self._tree() as (root, remote_commit):
            manifest = read_manifest(root)
            db.execute("BEGIN")
            try:
                seq, head = changes.head(db)
                if seq < manifest["seq"] or changes.hash_at(db, manifest["seq"]) != manifest["head"]:
                    raise SyncError("remote database has diverged; restore it before writing")
                pending = list(changes.batches_after(db, manifest["seq"]))
                if not pending:
                    return remote_commit
                paths, objects = [MANIFEST], {}
                previous = manifest["head"]
                for number, batch in enumerate(pending, manifest["seq"] + 1):
                    changes.validate(batch)
                    if batch["seq"] != number or batch["previous"] != previous:
                        raise SyncError("local transaction history has a gap")
                    relative = batch_path(number)
                    if (root / relative).exists():
                        raise SyncError("unexpected existing transaction file")
                    write_json(root / relative, batch)
                    paths.append(relative)
                    previous = batch["hash"]
                    for row in batch["changes"]:
                        asset = row["after"]
                        if asset is None:
                            continue
                        if row["table"] == "source_versions" and row["before"] is None:
                            path = asset["path"]
                        elif row["table"] == "project_files":
                            path = "artifacts/" + digest_from_source(asset["hash"])
                        else:
                            continue
                        referenced = [(path, asset["hash"])]
                        if row["table"] == "source_versions":
                            capture = (json.loads(asset["metadata"]).get("acceptance", {}).get("capture") or {})
                            if raw_hash := capture.get("raw_hash"):
                                referenced.append(("artifacts/" + digest_from_source(raw_hash), raw_hash))
                        for path, digest in referenced:
                            expected = digest_from_source(digest)
                            if path in objects:
                                if objects[path] != expected:
                                    raise SyncError("asset path conflicts within transaction batch")
                                continue
                            result = self._asset(root, asset_root, path, digest)
                            if result is not None:
                                objects[result[0]] = result[1]
                if previous != head or pending[-1]["seq"] != seq:
                    raise SyncError("local transaction history is incomplete")
            finally:
                db.rollback()  # end the read-only snapshot
            manifest.update(seq=seq, head=head)
            write_json(root / MANIFEST, manifest)
            return self._push(root, paths + list(objects), list(objects.items()),
                              f"Publish library transactions {pending[0]['seq']}-{seq}")

    def restore(self, destination):
        """Cold recovery to a NEW directory; never overwrite a working library."""
        destination = Path(destination).absolute()
        if destination.exists():
            raise FileExistsError(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._tree() as (root, _):
            manifest = read_manifest(root)
            self._git(root, "lfs", "pull", "origin", "--include=base/*.db,sources/**,artifacts/**", "--exclude=", smudge=True)
            if file_hash(root / BASE) != manifest["base_hash"]:
                raise SyncError("base checksum mismatch")
            with TemporaryDirectory(prefix=".library-restore-", dir=destination.parent) as tmp:
                staged = Path(tmp) / "library"
                staged.mkdir()
                target = staged / "research.db"
                shutil.copyfile(root / BASE, target)
                db = storage.open_library(target)
                try:
                    if changes.head(db) != (manifest["base_seq"], manifest["base_head"]):
                        raise SyncError("base version mismatch")
                    for seq in range(manifest["base_seq"] + 1, manifest["seq"] + 1):
                        batch = json.loads((root / batch_path(seq)).read_text(encoding="utf-8"))
                        if batch.get("seq") != seq:
                            raise SyncError("transaction file sequence mismatch")
                        changes.apply(db, batch)
                    if changes.head(db) != (manifest["seq"], manifest["head"]):
                        raise SyncError("restored version mismatch")
                    if db.execute("PRAGMA integrity_check").fetchone() != ("ok",) or db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                        raise SyncError("restored database failed integrity checks")
                    for relative, digest in asset_rows(db):
                        relative = asset_path(relative)
                        original = safe_file(root, relative)
                        if file_hash(original) != digest_from_source(digest):
                            raise SyncError("restored source checksum mismatch")
                        dest = staged / relative
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(original, dest)
                finally:
                    db.close()
                if destination.exists():
                    raise FileExistsError(destination)
                staged.rename(destination)
        return destination / "research.db"


def github_library(checkout, repository, token):
    """Verify a private GitHub repository on every operation; never persist its token."""
    if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("expected owner/private-repository")
    if not token:
        raise ValueError("private data repository token required")
    expected = ("https://github.com/" + repository).lower()

    def verify(origin, push):
        if any(url.lower().removesuffix(".git") != expected for url in (origin, push)):
            raise SyncError("configured origin is not the authorized data repository")
        request = Request("https://api.github.com/repos/" + repository,
                          headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"})
        try:
            with urlopen(request, timeout=15) as response:
                info = json.load(response)
        except Exception:
            raise SyncError("cannot verify private data repository") from None
        if info.get("private") is not True or info.get("full_name", "").lower() != repository.lower():
            raise SyncError("data repository must be private")

    auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
    return GitLibrary(checkout, private_check=verify, env={
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
        "GIT_CONFIG_VALUE_0": "AUTHORIZATION: basic " + auth,
        "GIT_CONFIG_KEY_1": "http.followRedirects",
        "GIT_CONFIG_VALUE_1": "false",
    })
