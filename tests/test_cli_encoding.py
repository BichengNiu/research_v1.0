from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
COMMON_SCRIPTS = ROOT / "skills" / "research-retrieve" / "scripts"
UNICODE_TEXT = "研究😀"


def run_cli(code, *args):
    env = os.environ.copy()
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)
    setup = (
        "import sys\n"
        f"sys.path.insert(0, {str(COMMON_SCRIPTS)!r})\n"
        # Expose locale-dependent writes even on Linux with a UTF-8 locale.
        "sys.stdout.reconfigure(encoding='ascii', errors=sys.stdout.errors)\n"
        "sys.stderr.reconfigure(encoding='ascii', errors=sys.stderr.errors)\n"
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", setup + code, *args],
        cwd=ROOT, env=env, capture_output=True, timeout=30,
    )


def json_bytes(value, *, indent=None):
    text = json.dumps(value, ensure_ascii=False, indent=indent)
    return (text + "\n").replace("\n", os.linesep).encode("utf-8")


class CliEncoding(unittest.TestCase):
    def test_shared_cli_result_writes_utf8_to_both_streams(self):
        success = run_cli(
            "from common import cli_result\n"
            f"raise SystemExit(cli_result(lambda: {{'name': {UNICODE_TEXT!r}}}))\n"
        )
        with self.subTest(stream="stdout"):
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertEqual(success.stdout, json_bytes({"name": UNICODE_TEXT}, indent=2))
            self.assertEqual(success.stderr, b"")

        blocked = run_cli(
            "from common import cli_result\n"
            "def operation():\n"
            f"    raise ValueError({UNICODE_TEXT!r})\n"
            "raise SystemExit(cli_result(operation))\n"
        )
        with self.subTest(stream="stderr"):
            self.assertEqual(blocked.returncode, 2)
            self.assertEqual(blocked.stdout, b"")
            self.assertEqual(blocked.stderr, json_bytes({
                "status": "blocked", "reason": "validation_failed", "error": UNICODE_TEXT,
            }))

    def test_increment_audit_writes_utf8_report(self):
        evidence_id = "E" + UNICODE_TEXT
        with TemporaryDirectory() as temp:
            database = Path(temp) / "minimal.db"
            with closing(sqlite3.connect(database)) as db, db:
                db.executescript("""
                    CREATE TABLE increments(target_hash, payload);
                    CREATE TABLE atom_versions(hash, payload, source_hash);
                    CREATE TABLE source_versions(hash, metadata);
                """)
                db.execute("INSERT INTO source_versions VALUES ('S', '{}')")
                atom = {"id": evidence_id, "source_id": "S", "source_hash": "S"}
                db.execute("INSERT INTO atom_versions VALUES ('A', ?, 'S')", (json.dumps(atom),))
                db.execute("INSERT INTO increments VALUES ('A', '{}')")
            result = run_cli(
                "import runpy\n"
                "runpy.run_module('research_app.library_increments', run_name='__main__', alter_sys=True)\n",
                str(database),
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, json_bytes({
            "checked": 1, "flagged": 1,
            "findings": [{
                "target_hash": "A", "evidence_id": evidence_id, "relation": None,
                "related_versions": [], "matching_versions": [],
                "reasons": ["target_version_mismatch", "invalid_comparison_count", "'relation'"],
            }],
        }, indent=2))
        self.assertEqual(result.stderr, b"")
