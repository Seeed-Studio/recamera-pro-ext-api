"""`test_sources.py` is shared with edge-inspection-assembly and imports `core_inspection` directly."""
import sys
from pathlib import Path

import pytest

# At the end: the modules of other apps in the same test run come first.
sys.path.append(str(Path(__file__).resolve().parents[1]))

from core_inspection.picture import KeyframeGate  # noqa: E402


@pytest.fixture(autouse=True)
def no_frames_held(monkeypatch):
    """Fake cameras hold no pictures back. Same fixture as in edge-inspection-assembly."""
    monkeypatch.setattr(KeyframeGate, "HOLD_FRAMES", 0)
