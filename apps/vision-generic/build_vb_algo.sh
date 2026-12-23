#!/usr/bin/env bash
# Reproducibly build lib/libvb_algo_c.so (aarch64-linux-gnu, stripped, 7 exports)
# from Seeed-Solution/retail-vision @ 7e773a0549da843e344108fdddb00aa33b6192dd.
set -euo pipefail

RETAIL_VISION_REPO="${1:-/home/harvest/project/retail-vision}"
PINNED_COMMIT="7e773a0549da843e344108fdddb00aa33b6192dd"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

mkdir -p "$TMP_DIR/src" "$SCRIPT_DIR/lib"
git -C "$RETAIL_VISION_REPO" archive "$PINNED_COMMIT" | tar -x -C "$TMP_DIR/src"

cmake -S "$TMP_DIR/src/core-cpp/vb" -B "$TMP_DIR/build" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_COMPILER=aarch64-linux-gnu-gcc \
  -DCMAKE_CXX_COMPILER=aarch64-linux-gnu-g++ \
  -DVB_BUILD_C_API=ON \
  -DVB_TESTS=OFF \
  -DVB_BACKENDS="" \
  -DVB_WITH_TLS=OFF \
  -DVB_WITH_GST=OFF \
  -DVB_WITH_JPEG=OFF

cmake --build "$TMP_DIR/build" --target vb_algo_c -j"$(nproc)"
cp "$TMP_DIR/build"/libvb_algo_c.so.*.*.* "$SCRIPT_DIR/lib/libvb_algo_c.so"
aarch64-linux-gnu-strip --strip-unneeded "$SCRIPT_DIR/lib/libvb_algo_c.so"
sha256sum "$SCRIPT_DIR/lib/libvb_algo_c.so"
nm -D --defined-only "$SCRIPT_DIR/lib/libvb_algo_c.so"
