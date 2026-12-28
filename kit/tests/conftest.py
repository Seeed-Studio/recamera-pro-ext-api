"""The tests load app.py by path. On the device the launcher also puts the app's
directory on sys.path (kit/run.py), which these apps need for their own modules."""
import sys
from pathlib import Path

for _app in ("face-analysis", "facemesh-reader"):
    sys.path.append(str(Path(__file__).resolve().parents[2] / "apps" / _app))
