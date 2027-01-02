"""Start-up and data-directory code shared by the live (real-model) profiles; importing it makes `research_app` importable."""
from contextlib import contextmanager
from functools import wraps
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research_app import host


def require_key(message="Missing API secret"):
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise SystemExit(message)
    return key


def ai_settings():
    return {"model_name": host.MODEL, "reasoning_effort": "none"}


@contextmanager
def data_dir(**environment):
    """A temporary RESEARCH_DATA_DIR (and any further environment); yields (scratch, library root)."""
    with TemporaryDirectory() as scratch:
        os.environ["RESEARCH_DATA_DIR"] = scratch
        os.environ["RESEARCH_ARCHIVE_DIR"] = str(Path(scratch) / "archives")
        os.environ.update(environment)
        yield Path(scratch), Path(scratch) / "unified"


def observe_posts(begin_row, record, on_data=None):
    """Wrap Session.post for model API calls only; return the original post.

    `begin_row(kwargs)` starts the call's row, `on_data(row, data, kwargs)` adds fields from a 200 body and
    `record(row)` receives the finished row (http, usage, finish, error_type, seconds) in every case.
    """
    session = host.requests.Session
    original = session.post

    @wraps(original)
    def post(self, url, *args, **kwargs):
        if url != host.API_URL:
            return original(self, url, *args, **kwargs)
        started = monotonic()
        row = begin_row(kwargs)
        try:
            response = original(self, url, *args, **kwargs)
            row["http"] = response.status_code
            if response.status_code == 200:
                data = response.json()
                row["usage"] = data.get("usage", {})
                row["finish"] = data.get("choices", [{}])[0].get("finish_reason")
                if on_data:
                    on_data(row, data, kwargs)
            return response
        except Exception as exc:
            row["error_type"] = type(exc).__name__
            raise
        finally:
            row["seconds"] = monotonic() - started
            record(row)

    session.post = post
    return original
