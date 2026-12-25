#!/usr/bin/env bash
# Builds the libpixlstash wheel for PyPI inside a manylinux_2_28 image, so it
# runs on Linux with glibc 2.28 or newer, not only on the machine that built it.
#
#   docker run --rm -v "$PWD:/io" -w /io quay.io/pypa/manylinux_2_28_x86_64 \
#       bash libpixlstash/native/build_manylinux.sh dist
#
# Run from the repository root, which the image sees as /io. The wheel goes to
# the folder given, relative to that root. Every tool is pinned: rustup-init
# by version and SHA-256, the Rust toolchain by rust-toolchain.toml, and the
# Python build tools by hash (build-requirements.txt). nasm comes from the
# digest-pinned image's own package repository, checked by its GPG key. The image's own compiler (gcc-toolset) links
# libstdc++ so that the wheel needs only the libstdc++ glibc 2.28 systems have.
set -euo pipefail

out=${1:?usage: build_manylinux.sh OUTPUT_DIR}
root=$(pwd)
mkdir -p "$out"

RUSTUP_VERSION=1.29.4
case "$(uname -m)" in
  x86_64)
    rustup_sha=dd881cd289f588cae10e098b675fe77e2dc66cba7246a2ef2381f33a0f363c13
    platform=manylinux_2_28_x86_64
    ;;
  aarch64)
    rustup_sha=62688ed6e38d7331725d3d7d6029811188350be85d74f07f6edf22929a8a9125
    platform=manylinux_2_28_aarch64
    ;;
  *)
    echo "build_manylinux.sh: no pinned rustup-init for $(uname -m)" >&2
    exit 1
    ;;
esac

# nasm assembles dav1d on x86-64; the image has git and cmake already.
if [ "$(uname -m)" = x86_64 ] && ! command -v nasm >/dev/null; then
  dnf install -y -q nasm
fi
if [ "$(uname -m)" = x86_64 ]; then nasm -v; fi
cmake --version | head -n 1
git --version

# rustup, then the toolchain rust-toolchain.toml names.
triple="$(uname -m)-unknown-linux-gnu"
tmp=$(mktemp -d)
curl --proto '=https' --tlsv1.2 -sSfL -o "$tmp/rustup-init" \
  "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/${triple}/rustup-init"
echo "${rustup_sha}  $tmp/rustup-init" | sha256sum -c -
chmod +x "$tmp/rustup-init"
"$tmp/rustup-init" -y -q --no-modify-path --profile minimal --default-toolchain none
export PATH="$HOME/.cargo/bin:$PATH"
rm -rf "$tmp"

# The wheel is abi3 (Python 3.11 and newer), so one interpreter builds it.
python=/opt/python/cp312-cp312/bin/python
"$python" -m venv /tmp/build-venv
/tmp/build-venv/bin/pip install -q --require-hashes \
  -r "$root/libpixlstash/native/build-requirements.txt"
export PATH="/tmp/build-venv/bin:$PATH"

cd "$root/libpixlstash"
rustup show active-toolchain || rustup toolchain install
python native/build.py
# --compatibility makes maturin refuse a wheel that needs newer symbols than
# the platform allows, rather than mislabel it.
maturin build --release --locked --compatibility "$platform" \
  --interpreter "$python" --out "$root/$out"

# The checkout belongs to the runner's user, not to root in the image.
owner=$(stat -c '%u:%g' "$root")
chown -R "$owner" "$root/$out" "$root/libpixlstash/target"
ls -l "$root/$out"
