"""Publish a SQLite base once, then transaction deltas and immutable LFS assets.

Operate on the existing research repository, with published data under data/. Detached temporary
worktrees isolate incomplete publications; only a fast-forward push is durable.
"""
from contextlib import closing, contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import hashlib
import json
import os
import re
import shutil
import subprocess

from filelock import FileLock

from research_app import library_changes as changes, storage


REPOSITORY = "BichengNiu/research_v1.0"
DATA = "data"
BASE = "data/base/research.db"
MANIFEST = "data/manifest.json"
ATTRIBUTES = "data/.gitattributes"
LFS_ATTRIBUTES = "base/*.db filter=lfs diff=lfs merge=lfs -text\nartifacts/** filter=lfs diff=lfs merge=lfs -text\n"
INCOMING = "refs/heads/library-incoming"
LFS_HEADER = "version https://git-lfs.github.com/spec/v1"


class SyncError(RuntimeError):
    pass


class PublicationPending(SyncError):
    """A candidate exists but Actions has not yet published it to main."""


def git_failure(operation, stderr, stdout=""):
    """Classify Git failures without returning raw output or credentials."""
    detail = " ".join(part.decode(errors="replace") if isinstance(part, bytes) else part
                      for part in (stderr, stdout)).lower()
    if "quota" in detail or "bandwidth" in detail or "storage limit" in detail:
        return SyncError(f"Git {operation} 失败：Git LFS 存储或流量额度受限。")
    if "duplicate authorization" in detail or "multiple authorization" in detail:
        return SyncError(f"Git {operation} 失败：Git LFS 请求授权头冲突。")
    if "protected branch" in detail or "repository rule" in detail or "gh013" in detail:
        return SyncError(f"Git {operation} 被 GitHub 仓库规则拒绝。")
    if "missing" in detail and ("lfs" in detail or "object" in detail):
        return SyncError(f"Git {operation} 失败：Git LFS 对象缺失。")
    if any(marker in detail for marker in ("authentication failed", "bad credentials", "write access to repository not granted", "permission denied", "403", "401", "could not read username", "invalid username or token")):
        return SyncError(f"Git {operation} 授权失败：检查令牌有效期及仓库 Contents 读写权限。")
    if "git-lfs" in detail or "git lfs" in detail or "lfs" in operation:
        return SyncError(f"Git {operation} 失败：检查 Git LFS 安装、认证和存储额度。")
    if any(marker in detail for marker in ("could not resolve", "failed to connect", "connection timed out", "ssl certificate")):
        return SyncError(f"Git {operation} 网络连接失败。")
    return SyncError(f"Git {operation} 操作失败。")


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
    if path.as_posix() != value or len(path.parts) < 2 or path.parts[0] != "artifacts" or any(
            part in {".", "..", ".git"} for part in path.parts):
        raise SyncError("asset path must be relative to artifacts/")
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
    if (type(value["schema"]) is not int or value["schema"] != changes.SCHEMA_VERSION
            or type(value["base_seq"]) is not int or type(value["seq"]) is not int
            or not 0 <= value["base_seq"] <= value["seq"]
            or any(not hex_hash(value[k]) for k in ("base_hash", "base_head", "head"))
            or (value["base_seq"] == 0 and value["base_head"] != changes.GENESIS)
            or (value["base_seq"] == value["seq"] and value["base_head"] != value["head"])):
        raise SyncError("invalid data manifest versions")
    return value


def batch_path(seq):
    return f"data/changes/{seq:012d}.jsonl"


def asset_rows(db):
    return db.execute("SELECT DISTINCT 'artifacts/' || substr(hash,8),hash FROM project_files ORDER BY hash").fetchall()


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
    """Stage candidates; only the Actions publisher advances main."""
    def __init__(self, checkout, *, env=None, remote_check=None):
        self.checkout = Path(checkout).resolve()
        self.env = dict(os.environ, **(env or {}), GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1")
        self.remote_check = remote_check
        self.lock = FileLock(self.checkout.parent / ("." + self.checkout.name + ".sync.lock"), timeout=30)

    def _git(self, root, *args, smudge=False):
        env = dict(self.env)
        if smudge:
            env.pop("GIT_LFS_SKIP_SMUDGE", None)
        operation = " ".join(args[:2]) if args[0] == "lfs" else "commit" if args[0] == "-c" else args[0]
        try:
            result = subprocess.run(["git", "-C", str(root), *args], env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    encoding="utf-8", errors="replace", timeout=300)
        except FileNotFoundError:
            raise SyncError("Git 未安装或不可执行。") from None
        except subprocess.TimeoutExpired:
            raise SyncError(f"Git {operation} 操作超时。") from None
        if result.returncode:
            raise git_failure(operation, result.stderr, result.stdout)
        return result.stdout.strip()

    def _check_remote(self):
        origin = self._git(self.checkout, "remote", "get-url", "origin")
        push = self._git(self.checkout, "remote", "get-url", "--push", "origin")
        if self.remote_check is not None:
            self.remote_check(origin, push)
        elif not (origin == push and (origin.startswith("file://") or Path(origin).is_absolute())):
            raise SyncError("network repositories require GitHub verification")

    def _fetch_head(self, ref="refs/heads/main"):
        if ref not in {"refs/heads/main", INCOMING}:
            raise SyncError("invalid data publication ref")
        self._check_remote()
        self._git(self.checkout,"fetch","origin",ref)
        return self._git(self.checkout,"rev-parse","FETCH_HEAD")

    def incoming(self):
        self._check_remote()
        value = self._git(self.checkout, "ls-remote", "--heads", "origin", INCOMING)
        return value.split()[0] if value else None

    @contextmanager
    def _tree(self, ref="refs/heads/main"):
        with self.lock:
            head = self._fetch_head(ref)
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
        remote_path = DATA + "/" + relative
        dest = safe_file(root, remote_path)
        if dest.exists():
            # Old objects remain LFS pointers in the detached worktree.
            if pointer_hash(self._git(root, "show", "HEAD:" + remote_path)) != expected:
                raise SyncError("immutable source path conflict")
            return None
        original = safe_file(asset_root, relative)
        if not original.is_file() or file_hash(original) != expected:
            raise SyncError("missing or changed source file")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, dest)
        if file_hash(dest) != expected:
            raise SyncError("source changed while preparing publication")
        return remote_path, expected

    def _push(self, root, paths, objects, message):
        self._git(root, "add", "--", *sorted(set(paths)))
        for path, expected in objects:
            if pointer_hash(self._git(root, "show", ":" + path)) != expected:
                raise SyncError("LFS object was not staged correctly")
        self._git(root, "-c", "user.name=Jinxuan library", "-c",
                  "user.email=library@users.noreply.github.com", "commit", "-m", message)
        commit = self._git(root, "rev-parse", "HEAD")
        return self._submit_commit(root, commit)

    def _require_no_incoming(self):
        if self.incoming():
            raise PublicationPending("GitHub Actions publication is pending; check its run")

    def _submit_commit(self, root, commit):
        self._require_no_incoming()
        if self._fetch_head() != self._git(root, "rev-parse", commit + "^"):
            raise SyncError("published head changed before submission")
        # A second concurrent non-fast-forward submission is rejected by Git.
        self._git(root, "push", "origin", "HEAD:" + INCOMING)
        raise PublicationPending("candidate submitted to GitHub Actions")

    def manifest(self):
        """Read the authoritative remote head, or None for a new data repository."""
        self._require_no_incoming()
        with self.lock:
            head = self._fetch_head()
            if not self._git(self.checkout,"ls-tree","--name-only",head,"--",MANIFEST):
                return None
            return validate_manifest(json.loads(self._git(self.checkout,"show",head+":"+MANIFEST)))

    def initialize(self, db, asset_root):
        """Submit the first consistent base. Never replace an existing base."""
        self._require_no_incoming()
        with self._tree() as (root, _):
            if (root / DATA).exists():
                raise SyncError("data repository is already initialized")
            (root / DATA).mkdir()
            (root / ATTRIBUTES).write_text(LFS_ATTRIBUTES, encoding="utf-8")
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
            write_json(root / MANIFEST, {"schema": changes.SCHEMA_VERSION, "base_hash": base_hash,
                       "base_seq": seq, "base_head": head, "seq": seq, "head": head})
            return self._push(root, [MANIFEST, ATTRIBUTES] + [p for p, _ in objects],
                              objects, "Initialize research library base")

    def publish(self, db, asset_root):
        """Submit only unpublished transactions and newly referenced objects."""
        self._require_no_incoming()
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
                        if row["table"] != "project_files":
                            continue
                        expected = digest_from_source(asset["hash"])
                        relative = "artifacts/" + expected
                        path = DATA + "/" + relative
                        if path in objects:
                            continue
                        result = self._asset(root, asset_root, relative, asset["hash"])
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

    def restore(self, destination, *, ref="refs/heads/main", expected_commit=None):
        """Cold recovery to a NEW directory; never overwrite a working library."""
        destination = Path(destination).absolute()
        if destination.exists():
            raise FileExistsError(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._tree(ref) as (root, head):
            if expected_commit is not None and head != expected_commit:
                raise SyncError("candidate changed during verification")
            manifest = read_manifest(root)
            self._git(root, "lfs", "pull", "origin", "--include=data/base/*.db,data/artifacts/**", "--exclude=", smudge=True)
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
                        original = safe_file(root, DATA + "/" + relative)
                        if file_hash(original) != digest_from_source(digest):
                            raise SyncError("restored result checksum mismatch")
                        dest = staged / relative
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(original, dest)
                finally:
                    db.close()
                if destination.exists():
                    raise FileExistsError(destination)
                staged.rename(destination)
        return destination / "research.db"



def verify_candidate(store, main, candidate):
    """Only append transactions and immutable artifacts to an existing base."""
    proposed = validate_manifest(json.loads(store._git(store.checkout, "show", candidate + ":" + MANIFEST)))
    previous = None
    if store._git(store.checkout, "ls-tree", "--name-only", main, "--", MANIFEST):
        previous = validate_manifest(json.loads(store._git(store.checkout, "show", main + ":" + MANIFEST)))
    if previous:
        if any(proposed[k] != previous[k] for k in ("schema", "base_hash", "base_seq", "base_head")) or proposed["seq"] <= previous["seq"]:
            raise SyncError("publication must extend the existing base and transaction history")
        required = {MANIFEST: "M", **{batch_path(n): "A" for n in range(previous["seq"] + 1, proposed["seq"] + 1)}}
    else:
        if proposed["seq"] != proposed["base_seq"]:
            raise SyncError("first publication must be a consistent base")
        required = {MANIFEST: "A", BASE: "A", ATTRIBUTES: "A"}
        if store._git(store.checkout, "show", candidate + ":" + ATTRIBUTES) != LFS_ATTRIBUTES.strip():
            raise SyncError("invalid library LFS attributes")
        if pointer_hash(store._git(store.checkout, "show", candidate + ":" + BASE)) != proposed["base_hash"]:
            raise SyncError("base pointer checksum mismatch")
    added = set()
    for row in store._git(store.checkout, "diff", "--name-status", "--no-renames", main, candidate).splitlines():
        status, path = row.split("\t", 1)
        if path in required:
            if status != required.pop(path):
                raise SyncError("invalid publication change")
        elif status == "A" and re.fullmatch(r"data/artifacts/[0-9a-f]{64}", path):
            if pointer_hash(store._git(store.checkout, "show", candidate + ":" + path)) != path.rsplit("/", 1)[1]:
                raise SyncError("artifact pointer does not match its content address")
            added.add(path.removeprefix(DATA + "/"))
        else:
            raise SyncError("candidate modifies a non-incremental or unauthorized path")
    if required:
        raise SyncError("candidate is missing required publication files")
    with TemporaryDirectory(prefix="library-verify-") as temp:
        restored = store.restore(Path(temp) / "verified", ref=INCOMING, expected_commit=candidate)
        with closing(storage.open_library(restored)) as db:
            referenced = {path for path, _ in asset_rows(db)}
            if previous:
                referenced.update("artifacts/" + digest_from_source(row["after"]["hash"])
                                  for batch in changes.batches_after(db, previous["seq"])
                                  for row in batch["changes"]
                                  if row["table"] == "project_files" and row["after"] is not None)
            if not added <= referenced:
                raise SyncError("candidate contains an unreferenced artifact")


def promote(store, candidate):
    """Actions-only final publication; verify first, then fast-forward main."""
    if not isinstance(candidate, str) or not re.fullmatch(r"[0-9a-f]{40}", candidate):
        raise SyncError("invalid candidate commit")
    with store.lock:
        main = store._fetch_head()
        incoming = store.incoming()
        if incoming is None and main == candidate:
            return main  # successful workflow rerun
        if incoming != candidate or store._fetch_head(INCOMING) != candidate:
            raise SyncError("candidate ref changed; refusing to publish")
        if main != candidate:
            if store._git(store.checkout, "merge-base", main, candidate) != main:
                raise SyncError("candidate no longer extends published main")
            verify_candidate(store, main, candidate)
            if store.incoming() != candidate:
                raise SyncError("candidate changed after verification")
            # No force update of main; any competing publication is rejected.
            store._git(store.checkout, "push", "origin", candidate + ":refs/heads/main")
        # Compare-and-delete only the published staging ref, never a newer submission.
        store._git(store.checkout, "push", "--force-with-lease=" + INCOMING + ":" + candidate,
                   "origin", ":" + INCOMING)
        return candidate


def github_library(checkout, repository, token):
    """Verify the fixed GitHub repository on every operation; never persist its token."""
    if repository != REPOSITORY:
        raise ValueError("unexpected research repository")
    if not token:
        raise ValueError("research repository token required")
    expected = ("https://github.com/" + repository).lower()

    def verify(origin, push):
        if any(url.lower().removesuffix(".git") != expected for url in (origin, push)):
            raise SyncError("configured origin is not the authorized data repository")
        request = Request("https://api.github.com/repos/" + repository,
                          headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"})
        try:
            with urlopen(request, timeout=15) as response:
                info = json.load(response)
        except HTTPError as exc:
            if exc.code in (401, 403, 404):
                raise SyncError(f"GitHub API {exc.code}：请检查令牌有效期及仓库授权。") from None
            raise SyncError(f"GitHub API 请求失败（HTTP {exc.code}）。") from None
        except (URLError, OSError, ValueError):
            raise SyncError("GitHub API 无法连接或返回无效响应。") from None
        if info.get("full_name", "").lower() != repository.lower():
            raise SyncError("unexpected research repository identity")

    # Git LFS upload requests may carry a separate server-issued Authorization
    # header. A fixed http.extraHeader can duplicate it; use Git's credential
    # protocol instead, scoped to GitHub, and keep the token in child process env.
    helper = (
        '!f() { [ "$1" = get ] || return 0; protocol=; host=; '
        'while IFS= read -r line && [ -n "$line" ]; do '
        'case "$line" in protocol=*) protocol="${line#protocol=}";; '
        'host=*) host="${line#host=}";; esac; done; '
        'if [ "$protocol" = https ] && [ "$host" = github.com ]; then '
        'printf "%s\\n" username=x-access-token "password=$RESEARCH_GIT_TOKEN"; '
        'fi; }; f'
    )
    return GitLibrary(checkout, remote_check=verify, env={
        "RESEARCH_GIT_TOKEN": token,
        "GIT_CONFIG_COUNT": "4",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_1": helper,
        "GIT_CONFIG_KEY_2": "http.https://github.com/.extraHeader",
        "GIT_CONFIG_VALUE_2": "",
        "GIT_CONFIG_KEY_3": "http.followRedirects",
        "GIT_CONFIG_VALUE_3": "false",
    })
