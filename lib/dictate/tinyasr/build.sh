#!/bin/bash
# Builds libtinyasr.so from the vendored source next to this file (no cargo: the
# crate has no dependencies). usage: build.sh OUTPUT.so
# Needs rustc and libstd-rust-dev (Debian trixie's 1.85 is enough). RUSTC and
# RUSTFLAGS can override the compiler and add flags.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
# RUSTC_BOOTSTRAP + the features: the source uses AVX-512 intrinsics that are
# only stable from Rust 1.89 on.
RUSTC_BOOTSTRAP=1 "${RUSTC:-rustc}" --edition 2024 --crate-name tinyasr --crate-type cdylib \
    --cfg 'feature="std"' --cfg 'feature="c-api"' \
    -C opt-level=3 -C codegen-units=1 -C panic=abort -C strip=symbols --cap-lints allow \
    '-Zcrate-attr=feature(stdarch_x86_avx512,avx512_target_feature,target_feature_11)' \
    ${RUSTFLAGS:-} -o "$1" "$DIR/src/lib.rs"
