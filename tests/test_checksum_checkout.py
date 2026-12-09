import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ChecksumCheckout(unittest.TestCase):
    def test_source_manifest_verifies_with_autocrlf(self):
        manifest = "SHA256SUMS.txt"
        entries = [
            line.split("  ", 1)
            for line in (ROOT / manifest).read_text(encoding="utf-8").splitlines()
        ]
        paths = [manifest, *(path for _, path in entries)]

        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            subprocess.run(
                [
                    "git", "-c", "core.autocrlf=true", "-c", "core.eol=crlf",
                    "checkout-index", f"--prefix={checkout.as_posix()}/", "-z", "--stdin",
                ],
                cwd=ROOT,
                input=("\0".join(paths) + "\0").encode("utf-8"),
                check=True,
            )
            mismatches = [
                path for digest, path in entries
                if hashlib.sha256((checkout / path).read_bytes()).hexdigest() != digest
            ]
            self.assertEqual(mismatches, [], "Checksum mismatch after Git checkout")
            self.assertNotIn(b"\r\n", (checkout / manifest).read_bytes())
