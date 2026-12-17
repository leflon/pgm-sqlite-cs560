#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$ROOT/third_party/sqlite"

clone_at() {
    local url="$1"
    local commit="$2"
    local dest="$3"
    if [[ -d "$dest" ]]; then
        if [[ ! -f "$dest/.git" && ! -d "$dest/.git" ]]; then
            echo "Dependency directory already exists without Git metadata: $dest" >&2
            echo "Remove it or verify its source/version manually, then rerun." >&2
            exit 1
        fi
        git -C "$dest" fetch --depth 1 origin "$commit"
        git -C "$dest" checkout --detach "$commit"
    else
        git clone --filter=blob:none "$url" "$dest"
        git -C "$dest" checkout --detach "$commit"
    fi
}

# Pinned source snapshots used by the implementation; SOSD contributes its
# uniform-data generator, STX B+tree and a pinned RadixSpline submodule.
clone_at https://github.com/gvinciguerra/PGM-index.git \
    c6fcf3d34e55eb0061b01e2f49dfcbdb711f1407 "$ROOT/third_party/PGM-index"
clone_at https://github.com/learnedsystems/SOSD.git \
    f52f4cba01dfcd37f1574551fccef00198863b88 "$ROOT/third_party/SOSD"
git -C "$ROOT/third_party/SOSD" submodule update --init --depth 1 -- competitors/rs

SQLITE_VERSION=3460100
SQLITE_DIR="$ROOT/third_party/sqlite"
if [[ ! -f "$SQLITE_DIR/sqlite3.c" || ! -f "$SQLITE_DIR/sqlite3.h" ]]; then
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    sqlite_url="https://www.sqlite.org/2024/sqlite-amalgamation-${SQLITE_VERSION}.zip"
    if ! curl -fL --connect-timeout 10 --max-time 45 "$sqlite_url" \
        -o "$tmp/sqlite.zip"; then
        echo "Primary SQLite download failed; retrying the official sqlite.org host." >&2
        curl -fL --connect-timeout 10 --max-time 90 \
            "https://sqlite.org/2024/sqlite-amalgamation-${SQLITE_VERSION}.zip" \
            -o "$tmp/sqlite.zip"
    fi
    unzip -q "$tmp/sqlite.zip" -d "$tmp"
    cp "$tmp/sqlite-amalgamation-${SQLITE_VERSION}/sqlite3.c" "$SQLITE_DIR/"
    cp "$tmp/sqlite-amalgamation-${SQLITE_VERSION}/sqlite3.h" "$SQLITE_DIR/"
    cp "$tmp/sqlite-amalgamation-${SQLITE_VERSION}/sqlite3ext.h" "$SQLITE_DIR/"
    cp "$tmp/sqlite-amalgamation-${SQLITE_VERSION}/shell.c" "$SQLITE_DIR/"
fi

printf 'PGM-index %s\nSOSD %s\nSQLite amalgamation 3.46.1 (%s)\n' \
    c6fcf3d34e55eb0061b01e2f49dfcbdb711f1407 \
    f52f4cba01dfcd37f1574551fccef00198863b88 \
    "$SQLITE_VERSION" > "$ROOT/third_party/VERSIONS.txt"
printf 'RadixSpline %s\n' "$(git -C "$ROOT/third_party/SOSD/competitors/rs" rev-parse HEAD)" >> "$ROOT/third_party/VERSIONS.txt"
echo "Dependencies ready. Versions recorded in third_party/VERSIONS.txt"
