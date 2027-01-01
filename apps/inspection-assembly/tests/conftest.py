"""`test_sources.py` is shared with edge-inspection-assembly and imports `core_inspection` directly."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

# At the end: the modules of other apps in the same test run come first.
sys.path.append(str(Path(__file__).resolve().parents[1]))


class NoPyAV(types.ModuleType):
    def __getattr__(self, name):
        pytest.skip("PyAV is not installed")


@pytest.fixture(autouse=True)
def skip_without_pyav(request, monkeypatch):
    """This app decodes with the ffmpeg of the camera. Some shared tests need PyAV."""
    if request.path.name == "test_sources.py" and not importlib.util.find_spec("av"):
        monkeypatch.setitem(sys.modules, "av", NoPyAV("av"))
