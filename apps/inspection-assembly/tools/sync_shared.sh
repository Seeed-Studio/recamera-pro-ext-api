#!/usr/bin/env bash
# 从 edge-inspection-assembly 更新共用的文件，并写 SHARED.lock。
#   tools/sync_shared.sh <assembly 仓库路径> [提交]
# 这些文件只在 edge-inspection-assembly 里修改；在这里改会被 tests/test_shared_files.py 拦下。
set -euo pipefail
cd "$(dirname "$0")/.."
repo=${1:?usage: tools/sync_shared.sh <edge-inspection-assembly> [commit]}
commit=$(git -C "$repo" rev-parse "${2:-HEAD}")
# assembly 仓库里的路径:这里的路径
files="
core-py/core_inspection/checks.py:core_inspection/checks.py
core-py/core_inspection/picture.py:core_inspection/picture.py
core-py/core_inspection/sources.py:core_inspection/sources.py
core-py/core_inspection/types.py:core_inspection/types.py
core-py/core_inspection/video.py:core_inspection/video.py
tests/data/plain-i-frames.h265:tests/data/plain-i-frames.h265
tests/test_sources.py:tests/test_sources.py
"
echo "# edge-inspection-assembly $commit" > SHARED.lock.tmp
for pair in $files; do
    file=${pair#*:}
    mkdir -p "$(dirname "$file")"
    git -C "$repo" show "$commit:${pair%%:*}" > "$file.tmp"
    mv "$file.tmp" "$file"
    sha256sum "$file" >> SHARED.lock.tmp
done
mv SHARED.lock.tmp SHARED.lock
