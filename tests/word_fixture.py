"""The real Word fixture is identified by its content hash, never by its file name."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def word_fixture():
    """Return the recorded fixture source key and the bytes of the Word file with that recorded hash."""
    (key, adapter), = json.loads((ROOT / "tests/fixtures/word-visuals.json").read_text(encoding="utf-8")).items()
    for path in sorted((ROOT / "project/sources").glob("*.docx")):
        raw = path.read_bytes()
        if "sha256:" + hashlib.sha256(raw).hexdigest() == adapter["source_hash"]:
            return key, raw
    raise FileNotFoundError("project/sources has no Word file with the recorded fixture hash")
