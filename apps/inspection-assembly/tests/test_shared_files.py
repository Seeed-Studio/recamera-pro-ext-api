"""与 edge-inspection-assembly 共用的文件不能在本仓库单独修改。"""
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 清单写死在这里：从 SHARED.lock 里删掉一行，不能让那个文件逃过检查。
SHARED = {
    "core_inspection/checks.py",
    "core_inspection/picture.py",
    "core_inspection/sources.py",
    "core_inspection/types.py",
    "core_inspection/video.py",
    "tests/data/plain-i-frames.h265",
    "tests/test_sources.py",
}


def test_shared_files_match_the_lock():
    header, *lines = (ROOT / "SHARED.lock").read_text().splitlines()
    assert header.startswith("# edge-inspection-assembly ")
    assert {line.split()[1] for line in lines} == SHARED
    for line in lines:
        digest, name = line.split()
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest, (
            f"{name}: 请在 edge-inspection-assembly 修改，再运行 tools/sync_shared.sh")
