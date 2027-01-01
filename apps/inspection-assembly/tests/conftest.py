"""`test_sources.py` is shared with edge-inspection-assembly and imports `core_inspection` directly."""
import sys
from pathlib import Path

# At the end: the modules of other apps in the same test run come first.
sys.path.append(str(Path(__file__).resolve().parents[1]))
