"""The coil meanings shown to users must match what the app writes.

A PLC wired from swapped text passes defective parts, so the expected meaning
comes from the encoder, never from a second copy of the text.
"""
import json
from pathlib import Path
import re
import sys

import pytest


APP_DIR = Path(__file__).parents[1]
ROOT = APP_DIR.parents[1]
sys.path.insert(0, str(APP_DIR))
try:
    from core_inspection.modbus_map import encode_verdict
    from core_inspection.modbus_server import ModbusService
    from core_inspection.rules import Rules, VerdictEngine
    from core_inspection.types import Detection
finally:
    sys.path.remove(str(APP_DIR))

# "coil 0 is OK", "Coil0=NG", "| Coil 0 | NG", "线圈 0 是 OK", "线圈 0（NG）"
CLAIM = re.compile(
    r"(?:coils?|线圈)\s*([01])\s*(?:is|means|为|是|=|:|：|\||\(|（)\s*(OK|NG)\b", re.I)
SWAPPED = ["coil 0 is OK and coil 1 is NG.", "线圈 0 是 OK、线圈 1 是 NG。",
           "| Coil 0 | OK |\n| Coil 1 | NG |", "(Coil0=OK, Coil1=NG)"]


def actual_meaning():
    """Map each coil to the verdict that sets it, from a real NG and OK verdict."""
    defect = Detection(3, "spur", 0.9, 0.5, 0.5, 0.2, 0.1)
    meaning = {}
    for detections in ([defect], []):
        verdict = VerdictEngine(Rules()).evaluate(detections)
        coils = encode_verdict(verdict, 0).coils
        assert sum(coils) == 1
        meaning[coils.index(True)] = verdict.verdict
    return meaning


def claims(text):
    return {(int(coil), verdict.upper()) for coil, verdict in CLAIM.findall(text)}


def modbus_setting():
    manifest = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    return next(item for group in manifest["config_schema"]["groups"]
                for item in group["items"] if item["key"] == "modbus_enabled")


def user_texts():
    manifest = json.loads((APP_DIR / "manifest.json").read_text(encoding="utf-8"))
    setting = modbus_setting()
    return {
        "help": setting["help"], "help_zh": setting["help_zh"],
        "description": manifest["description"],
        "description_zh": manifest["description_zh"],
        "MODBUS.md": (APP_DIR / "contracts/MODBUS.md").read_text(encoding="utf-8"),
        "README.md": (APP_DIR / "README.md").read_text(encoding="utf-8"),
    }


@pytest.mark.parametrize("name", sorted(user_texts()))
def test_user_text_states_the_meaning_of_both_coils(name):
    assert claims(user_texts()[name]) == set(actual_meaning().items())


def test_no_other_text_in_the_repository_contradicts_the_contract():
    expected = set(actual_meaning().items())
    paths = [p for p in APP_DIR.rglob("*")
             if p.suffix in {".json", ".md", ".py"} and p != Path(__file__)]
    paths += [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md"),
              *(ROOT / "market/catalog").glob("*.json")]
    wrong = {str(p.relative_to(ROOT)): claims(p.read_text(encoding="utf-8")) - expected
             for p in paths}
    assert not {path: found for path, found in wrong.items() if found}


@pytest.mark.parametrize("text", SWAPPED)
def test_swapped_text_is_detected(text):
    assert claims(text) == {(0, "OK"), (1, "NG")}
    assert not claims(text) & set(actual_meaning().items())


def test_both_coils_are_zero_before_the_first_verdict_and_text_says_not_a_pass():
    service = ModbusService({"enabled": True, "bind": "127.0.0.1", "port": 0})
    service.start()
    try:
        assert service.store.read_coils() == [0, 0]
    finally:
        service.stop()
    setting = modbus_setting()
    assert "both are 0 there is no valid result" in setting["help"]
    assert "never treat that as a pass" in setting["help"]
    assert "两个都为 0 表示没有有效结果" in setting["help_zh"]
    assert "不能当合格" in setting["help_zh"]
