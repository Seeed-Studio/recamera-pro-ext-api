"""retail-vision carries the kit's tracker and line counter, because released firmware
has a kit without the steady line counts. The copies must stay the files the kit has,
and must run on that older kit."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "apps" / "retail-vision"

# The people stand on the line and walk through the middle of the frame. On kit 0.4.0
# `LineCounter.update` takes the tracks only and `Tracker` has no `all_tracks`.
_RUN = """
import json
import app
counter = app.RetailVisionApp._new_line_counter({"a": [0.5, 0], "b": [0.5, 1], "in": "right"})
tracker, dirs = app.Tracker(app.TrackerConfig()), []
def step(i, x):
    box = [x * 1000 - 50, 300, x * 1000 + 50, 700]
    tracker.update([{"box": box, "score": 0.9}], i / 25, 1000, 1000)
    dirs.extend(e["dir"] for e in counter.update(tracker.all_tracks(), i / 25, tracker.removed_ids))
for i in range(100):                                  # on the line, the box jitters
    step(i, 0.47 if i < 10 else 0.5 + 0.02 * (-1) ** i)
on_line = len(dirs)
for i in range(100, 200):                             # then walks on to the right
    step(i, 0.5 + (i - 100) * 0.004)
print(json.dumps([on_line, dirs, app.Tracker.__module__, app.LineCounter.__module__]))
"""


@pytest.mark.parametrize("name", ["tracker.py", "line_crossing.py"])
def test_copies_are_the_kit_files(name):
    assert (APP / name).read_bytes() == (ROOT / "kit" / "logic" / name).read_bytes()


def test_app_counts_with_its_copies_on_a_kit_without_them(tmp_path):
    old = tmp_path / "kit"
    shutil.copytree(ROOT / "kit", old, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (old / "logic" / "tracker.py").unlink()
    (old / "logic" / "line_crossing.py").unlink()
    zones = old / "logic" / "zones.py"
    zones.write_text("".join(line for line in zones.read_text().splitlines(keepends=True)
                             if "line_crossing import" not in line))
    out = subprocess.run([sys.executable, "-c", _RUN], check=True, capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": f"{APP}{os.pathsep}{tmp_path}"})
    on_line, dirs, *modules = json.loads(out.stdout.splitlines()[-1])
    assert on_line == 0 and dirs == ["in"]
    assert modules == ["tracker", "line_crossing"]


def test_released_firmware_can_install_it(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "market"))
    from appmgr import kitversion
    (tmp_path / "__init__.py").write_text('__version__ = "0.4.0"\n__api_version__ = "0.4.0"\n')
    manifest = json.loads((APP / "manifest.json").read_text())
    assert kitversion.check(manifest, str(tmp_path)) == "0.4.0"
