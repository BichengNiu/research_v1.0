"""One fresh persistent library per deployment, with explicit remote authorization."""
from contextlib import closing
from pathlib import Path
import hashlib
import hmac
import subprocess

from filelock import FileLock

from research_app import library_changes, library_sync, storage


def authorized(secret, supplied):
    if not isinstance(secret,str) or not secret or not isinstance(supplied,str):
        return False
    return hmac.compare_digest(hashlib.sha256(secret.encode()).digest(),
                               hashlib.sha256(supplied.encode()).digest())


def github_remote(data_root, repository, token):
    """Clone a dedicated private data repo without persisting credentials."""
    root = Path(data_root).resolve()
    root.mkdir(parents=True,exist_ok=True)
    checkout = root/".library-git"
    remote = library_sync.github_library(checkout,repository,token)
    url = "https://github.com/"+repository+".git"
    with FileLock(root/".library-clone.lock",timeout=30):
        remote.private_check(url,url)
        if not checkout.exists():
            try:
                result = subprocess.run(["git","clone","--no-checkout","--",url,str(checkout)],
                                        env=remote.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                        timeout=300)
            except (OSError,subprocess.TimeoutExpired):
                raise library_sync.SyncError("Git clone failed") from None
            if result.returncode:
                raise library_sync.SyncError("Git clone failed; verify repository permissions")
        remote._check_remote()
    return remote


class LibraryHost:
    def __init__(self,data_root,remote=None):
        self.root = Path(data_root).resolve()/"unified"
        self.remote = remote
        self.synced_head = None
        self.root.parent.mkdir(parents=True,exist_ok=True)
        self.lock = FileLock(self.root.parent/".library-host.lock",timeout=30)

    def open(self):
        """Initialize once or cold restore; never overwrite existing local work."""
        with self.lock:
            if self.remote is None:
                with closing(storage.open_library(self.root/"research.db")):
                    pass
                return self.root
            manifest = self.remote.manifest()
            if not (self.root/"research.db").is_file():
                if manifest:
                    if self.root.exists():
                        raise library_sync.SyncError("local directory exists without database; archive it before recovery")
                    self.remote.restore(self.root)
                else:
                    if self.root.exists() and any(self.root.iterdir()):
                        raise library_sync.SyncError("nonempty local directory without database")
                    with closing(storage.open_library(self.root/"research.db")) as db:
                        self.remote.initialize(db,self.root)
            else:
                with closing(storage.open_library(self.root/"research.db")) as db:
                    if manifest is None:
                        # New remote: publish the first consistent base, including existing assets.
                        self.remote.initialize(db,self.root)
                    else:
                        self._check_head(db,manifest)
            with closing(storage.open_library(self.root/"research.db")) as db:
                self.synced_head = ((manifest["seq"],manifest["head"]) if manifest is not None
                                    else library_changes.head(db))
            return self.root

    @staticmethod
    def _check_head(db,manifest):
        seq,head = library_changes.head(db)
        if seq < manifest["seq"] or library_changes.hash_at(db,manifest["seq"]) != manifest["head"]:
            raise library_sync.SyncError("remote library differs from local history; preserve local data and recover explicitly")
        return seq == manifest["seq"] and head == manifest["head"]

    def pending(self):
        if self.remote is None:
            return False
        with self.lock, closing(storage.open_library(self.root/"research.db")) as db:
            manifest = self.remote.manifest()
            return manifest is None or not self._check_head(db,manifest)

    def has_local_changes(self):
        if self.remote is None:
            return False
        with closing(storage.open_library(self.root/"research.db")) as db:
            return library_changes.head(db) != self.synced_head

    def sync(self):
        if self.remote is None:
            return None
        with self.lock, closing(storage.open_library(self.root/"research.db")) as db:
            before = library_changes.head(db)
            result = self.remote.publish(db,self.root)
            # A concurrent local commit must not be marked as remotely durable.
            self.synced_head = before
            return result
