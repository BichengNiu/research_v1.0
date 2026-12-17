"""Local and session-scoped temporary research libraries."""
from contextlib import closing
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory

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

    def retain(self, work):
        # Keep this workspace alive until the queued job releases its callable.
        def run(*, progress):
            _ = self.root
            return work(progress=progress)
        return run

    def close(self):
        self.directory.cleanup()
