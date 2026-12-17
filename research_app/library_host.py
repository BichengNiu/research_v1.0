"""Local and session-scoped temporary research libraries."""
from contextlib import closing, contextmanager
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import Lock

from filelock import FileLock

from research_app import storage


def open_library(data_root):
    root = Path(data_root).resolve() / "unified"
    root.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(root.parent / ".library-host.lock", timeout=30):
        with closing(storage.open_library(root / "research.db")):
            pass
    return root


class TemporaryWorkspace:
    """Only the browser session and its running jobs own this workspace."""

    def __init__(self):
        self.directory = TemporaryDirectory(prefix="jinxuan-")
        self.root = open_library(self.directory.name)
        self.secret = token_urlsafe(32)
        self._lock = Lock()
        self._users = 0
        self._closed = False

    @contextmanager
    def use(self):
        with self._lock:
            if self._closed:
                raise ValueError("临时工作区已清理。")
            self._users += 1
        try:
            yield self.root
        finally:
            with self._lock:
                self._users -= 1

    def retain(self, work):
        # The queued callable also keeps the directory object alive.
        def run(*, progress):
            with self.use():
                return work(progress=progress)
        return run

    def close(self):
        with self._lock:
            if self._users:
                raise ValueError("研究或下载任务仍在使用工作区，请完成后再清理。")
            if not self._closed:
                self.directory.cleanup()
                self._closed = True
