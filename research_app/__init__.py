"""Research application. Importing it makes the Skill scripts importable."""
from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
for _skill in ("research-retrieve", "research-synthesize", "research-analyze"):
    sys.path.insert(0, str(_ROOT / "skills" / _skill / "scripts"))
