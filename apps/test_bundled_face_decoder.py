"""The face apps carry the kit's face decoder, because released firmware has a kit
without YuNet support. The copies must stay the file the kit has."""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("app", ["face-analysis", "facemesh-reader"])
def test_bundled_decoder_is_the_kit_decoder(app):
    kit = ROOT / "kit/runtime/postprocess/face_detect.py"
    assert (ROOT / "apps" / app / "face_detect.py").read_bytes() == kit.read_bytes()
    source = (ROOT / "apps" / app / "app.py").read_text()
    assert "\nimport face_detect as face_post\n" in source
