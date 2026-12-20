#!/usr/bin/env bash
# Build the host, standalone producers, C ABI and Python runtime in this clone.
set -euo pipefail
cd -- "$(dirname -- "$(realpath -- "$0")")/sranipal-linux"
uv sync --locked --no-dev --extra images
cmake -S . -B build/native -DCMAKE_BUILD_TYPE=Release
cmake --build build/native --parallel
cargo build --manifest-path rust/Cargo.toml --release --workspace --locked
echo "Tracking engine built. See sranipal-linux/MODELS.md for local model setup."
