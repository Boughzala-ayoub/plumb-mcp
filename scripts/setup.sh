#!/usr/bin/env bash
# Plumb setup for Linux (x86_64) and macOS (Apple Silicon): pinned Blender (SHA-256 checked), .venv, doctor.
# Usage: bash scripts/setup.sh
# Env:   PLUMB_PYTHON=/path/to/python3.11   PLUMB_SKIP_DOCTOR=1
#        PLUMB_BLENDER=/path/to/blender     use this Blender 5.2.5 instead of downloading one
# Must stay bash 3.2 compatible: that is what macOS ships.
set -euo pipefail

VERSION=5.2.5
BASE="https://download.blender.org/release/Blender${VERSION%.*}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OS="$(uname -s)"

die() { printf 'error: %s\n' "$*" >&2; exit 1; }

# --- Python 3.11 -----------------------------------------------------------
is_python311() {  # ensurepip too: Debian splits it out, and venv fails without it
    "$1" -c 'import sys, venv, ensurepip; sys.exit(sys.version_info[:2] != (3, 11))' >/dev/null 2>&1
}

find_python() {
    local c
    if [ -n "${PLUMB_PYTHON:-}" ]; then
        is_python311 "$PLUMB_PYTHON" || die "PLUMB_PYTHON=$PLUMB_PYTHON is not a Python 3.11 with venv and ensurepip"
        echo "$PLUMB_PYTHON"
        return
    fi
    for c in python3.11 python3 python /opt/homebrew/bin/python3.11 /opt/homebrew/opt/python@3.11/bin/python3.11 \
             /usr/local/bin/python3.11 /usr/local/opt/python@3.11/bin/python3.11 "$(uv python find 3.11 2>/dev/null || true)"; do
        if [ -n "$c" ] && is_python311 "$c"; then
            command -v "$c"
            return
        fi
    done
    if [ "$OS" = Darwin ]; then
        die "Python 3.11 is required. Install it with: brew install python@3.11   (or: uv python install 3.11)"
    fi
    die "Python 3.11 with venv is required. Install it with: uv python install 3.11   (uv: https://docs.astral.sh/uv/)
       or, where the distro has it: sudo apt install python3.11 python3.11-venv"
}

# --- Blender ---------------------------------------------------------------
sha256() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }

install_blender() {  # sets BLENDER
    local home name archive exe expected part mnt
    case "$OS" in
        Linux)
            [ "$(uname -m)" = x86_64 ] || die "blender.org has no Blender $VERSION for Linux $(uname -m); set PLUMB_BLENDER to your own build"
            command -v xz >/dev/null || die "xz is required to unpack Blender (sudo apt install xz-utils)"
            home="${XDG_DATA_HOME:-$HOME/.local/share}/plumb"
            name="blender-$VERSION-linux-x64"; archive="$name.tar.xz"; exe=blender ;;
        Darwin)
            # hw.optional.arm64 also tells the truth inside a Rosetta shell, where uname -m says x86_64
            [ "$(sysctl -n hw.optional.arm64 2>/dev/null || true)" = 1 ] ||
                die "blender.org has no Blender $VERSION for Intel Macs (4.5 was the last); set PLUMB_BLENDER to your own build"
            home="$HOME/Library/Application Support/plumb"
            name="blender-$VERSION-macos-arm64"; archive="$name.dmg"; exe=Blender.app/Contents/MacOS/Blender ;;
        *) die "unsupported OS: $OS (on Windows run install.ps1)" ;;
    esac
    mkdir -p "$home/downloads" "$home/blender"
    BLENDER="$home/blender/$name/$exe"

    expected="$(curl -fsSL --retry 3 "$BASE/blender-$VERSION.sha256" | tr -d '\r' | awk -v f="$archive" '$2 == f {print $1}')"
    [ -n "$expected" ] || die "no SHA-256 line for $archive in blender-$VERSION.sha256"
    archive="$home/downloads/$archive"
    if [ ! -f "$archive" ] || [ "$(sha256 "$archive")" != "$expected" ]; then
        echo "Downloading $BASE/${archive##*/} ..."
        curl -fL --retry 3 --silent --show-error -o "$archive" "$BASE/${archive##*/}"
    fi
    [ "$(sha256 "$archive")" = "$expected" ] || die "SHA-256 mismatch for $archive (expected $expected)"
    echo "SHA-256 ok: $expected"

    if [ ! -x "$BLENDER" ]; then
        echo "Extracting to $home/blender/$name ..."
        part="$home/blender/$name.part"  # renamed when complete, so an interrupted run never looks installed
        rm -rf "$part" "${home:?}/blender/$name"
        mkdir -p "$part"
        if [ "$OS" = Darwin ]; then
            mnt="$(mktemp -d)"
            hdiutil attach -nobrowse -readonly -quiet -mountpoint "$mnt" "$archive"
            # shellcheck disable=SC2064  # expand now: mnt is local
            trap "hdiutil detach -quiet '$mnt' || hdiutil detach -force -quiet '$mnt' || true; rmdir '$mnt' 2>/dev/null || true" EXIT
            ditto "$mnt/Blender.app" "$part/Blender.app"
            hdiutil detach -quiet "$mnt" || hdiutil detach -force -quiet "$mnt"
            rmdir "$mnt" 2>/dev/null || true
            trap - EXIT
        else
            tar -xJf "$archive" -C "$part" --strip-components=1
        fi
        mv "$part" "$home/blender/$name"
    fi
    [ -x "$BLENDER" ] || die "Blender missing after extract: $BLENDER"
    printf '{"version": "%s", "archive": "%s", "sha256": "%s"}\n' "$VERSION" "${archive##*/}" "$expected" \
        > "$home/blender/$name.json"
}

check_blender_runs() {
    "$BLENDER" --version >/dev/null 2>&1 && return
    "$BLENDER" --version 2>&1 | tail -5 >&2 || true
    if [ "$OS" = Linux ]; then
        ldd "$BLENDER" 2>/dev/null | grep 'not found' >&2 || true
        die "Blender does not start. On Debian/Ubuntu its system libraries are:
       sudo apt install libx11-6 libxext6 libxfixes3 libxi6 libxrender1 libxkbcommon0 libsm6 libgl1"
    fi
    die "Blender does not start: $BLENDER"
}

main() {
    local python venv_py
    python="$(find_python)"
    echo "Using Python 3.11: $python"

    if [ -n "${PLUMB_BLENDER:-}" ]; then
        BLENDER="$PLUMB_BLENDER"
        [ -x "$BLENDER" ] || die "PLUMB_BLENDER is not an executable file: $BLENDER"
    else
        install_blender
    fi
    check_blender_runs

    venv_py="$ROOT/.venv/bin/python"
    [ -x "$venv_py" ] || "$python" -m venv "$ROOT/.venv"
    "$venv_py" -m pip install --quiet --upgrade pip
    "$venv_py" -m pip install --quiet -e "${ROOT}[bench,dev]"

    if [ "${PLUMB_SKIP_DOCTOR:-}" != 1 ]; then
        PLUMB_BLENDER="$BLENDER" "$venv_py" "$ROOT/scripts/doctor.py"
    fi
    echo "setup ok. Blender: $BLENDER"
}

main
