"""Everything in the folder of the app goes into its package."""
import sys
from pathlib import Path

APP_DIR = Path(__file__).parents[1]
sys.path.insert(0, str(APP_DIR.parents[1] / "market" / "packaging"))
try:
    from build import _members
finally:
    sys.path.pop(0)

KINDS = {".h265", ".json", ".lock", ".md", ".png", ".py", ".rknn", ".whl"}
SCRIPTS = {"tools/sync_shared.sh"}


def test_package_has_no_programs_or_leftover_scripts():
    names = [name.split("/", 1)[-1] if name.startswith(APP_DIR.name) else name
             for _, name in _members(str(APP_DIR))]
    assert "app.py" in names
    unexpected = [n for n in names if Path(n).suffix not in KINDS and n not in SCRIPTS]
    assert not unexpected, "remove these from the folder, or allow them here"
    programs = [n for n in names if (APP_DIR / n).read_bytes()[:4] == b"\x7fELF"]
    assert not programs
