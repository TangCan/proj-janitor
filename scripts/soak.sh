#!/usr/bin/env bash
# Bounded soak test for V-02: repeated backup/verify/restore cycles (CR-258/CR-259).
# Usage: scripts/soak.sh [cycles] [python|rust|both] [full|incremental|encrypted|bundle|prune|mixed]
# Defaults: 50 cycles, both implementations, full mode.
# Each cycle overwrites a file, backs up with --keep 5 --yes, verifies the latest
# manifest, restores to a fresh directory, checks content, then removes it.
# Modes: full, incremental (delta chain), encrypted (openssl), bundle (git bundle
# strategy), prune (backup then prune --apply --keep 5), mixed (rotates
# plain/encrypted and full/incremental snapshots in one destination).
# Fails on: non-zero CLI exit, wrong restored content, stray temp dirs, a
# manifest count above the retention bound (full/encrypted), or dangling
# archives in an incremental chain.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

cycles="${1:-50}"
impl="${2:-both}"
mode="${3:-full}"
case "$cycles" in
  ''|*[!0-9]*)
    echo "cycles must be a positive integer: $cycles" >&2
    exit 2
    ;;
esac
if [ "$cycles" -lt 1 ]; then
  echo "cycles must be >= 1: $cycles" >&2
  exit 2
fi
case "$mode" in
  full|incremental|encrypted|bundle|prune|mixed) ;;
  *)
    echo "mode must be full, incremental, encrypted, bundle, prune, or mixed: $mode" >&2
    exit 2
    ;;
esac
if [ "$mode" = "bundle" ] && ! command -v git >/dev/null 2>&1; then
  echo "bundle soak requires git in PATH" >&2
  exit 1
fi
if { [ "$mode" = "encrypted" ] || [ "$mode" = "mixed" ]; } && ! command -v openssl >/dev/null 2>&1; then
  echo "encrypted soak requires openssl in PATH" >&2
  exit 1
fi

python_cmd=(python3 -m proj_janitor)
case "$impl" in
  rust) rust_cmd=(target/release/projjan) ;;
  both) rust_cmd=(target/release/projjan) ;;
  python) rust_cmd=() ;;
  *)
    echo "impl must be python, rust, or both: $impl" >&2
    exit 2
    ;;
esac

if [ "${#rust_cmd[@]}" -gt 0 ] && [ ! -x "${rust_cmd[0]}" ]; then
  echo "missing Rust binary ${rust_cmd[0]}; run: cargo build --release --locked" >&2
  exit 1
fi

run_impl() {
  local label="$1"
  shift
  local command=("$@")
  local work="$ROOT/.soak-$label-$mode"
  local project="$work/soak"
  local dest="$work/backups"
  local started
  started="$(date +%s)"
  rm -rf "$work"
  mkdir -p "$project"
  chmod 700 "$work"
  printf '[project]\nname = "soak"\n' > "$project/pyproject.toml"
  printf 'cycle 0\n' > "$project/file.txt"
  local passphrase="$work/pass.txt"
  printf 'soak-pass\n' > "$passphrase"
  chmod 600 "$passphrase"

  if [ "$mode" = "bundle" ]; then
    git -C "$project" init -q -b main >/dev/null 2>&1
    git -C "$project" config user.email soak@example.com
    git -C "$project" config user.name "Soak Test"
    git -C "$project" add . >/dev/null 2>&1
    git -C "$project" commit -q -m "cycle 0" >/dev/null 2>&1
  fi

  local backup_args=(--always-archive --keep 5 --yes)
  case "$mode" in
    bundle) backup_args=(--keep 5 --yes) ;;
    prune) backup_args=(--always-archive --yes) ;;
  esac
  local verify_args=()
  local restore_args=()
  if [ "$mode" = "mixed" ]; then
    verify_args+=(--decrypt-passphrase-file "$passphrase")
    restore_args+=(--decrypt-passphrase-file "$passphrase")
  fi
  case "$mode" in
    incremental) backup_args+=(--incremental) ;;
    encrypted)
      backup_args+=(--encrypt-passphrase-file "$passphrase")
      verify_args+=(--decrypt-passphrase-file "$passphrase")
      restore_args+=(--decrypt-passphrase-file "$passphrase")
      ;;
  esac

  local i
  for ((i = 1; i <= cycles; i++)); do
    printf 'cycle %s\n' "$i" > "$project/file.txt"
    if [ "$mode" = "bundle" ]; then
      git -C "$project" add . >/dev/null 2>&1
      git -C "$project" commit -q -m "cycle $i" >/dev/null 2>&1
    fi
    local cycle_args=("${backup_args[@]}")
    if [ "$mode" = "mixed" ]; then
      # Rotate plain full, plain incremental, encrypted full, encrypted
      # incremental so retention and chain protection see mixed snapshots.
      case $((i % 4)) in
        1) cycle_args=(--always-archive --keep 5 --yes) ;;
        2) cycle_args=(--always-archive --keep 5 --yes --incremental) ;;
        3) cycle_args=(--always-archive --keep 5 --yes --encrypt-passphrase-file "$passphrase") ;;
        0) cycle_args=(--always-archive --keep 5 --yes --incremental --encrypt-passphrase-file "$passphrase") ;;
      esac
    fi
    "${command[@]}" backup "$project" --backup-dest "$dest" \
      "${cycle_args[@]}" >/dev/null 2>&1
    if [ "$mode" = "prune" ]; then
      "${command[@]}" prune "$dest" --keep 5 --apply --yes >/dev/null 2>&1
    fi
    local manifest
    manifest="$(ls -t "$dest/soak"/manifest-*.json | sed -n 1p)"
    "${command[@]}" verify "$manifest" "${verify_args[@]}" >/dev/null 2>&1
    local out="$work/restore-$i"
    "${command[@]}" restore "$manifest" --dest "$out" --yes \
      "${restore_args[@]}" >/dev/null 2>&1
    if [ "$(cat "$out/soak/file.txt")" != "cycle $i" ]; then
      echo "FAIL: $label/$mode cycle $i restored wrong content" >&2
      exit 1
    fi
    rm -rf "$out"
  done

  local manifests
  manifests="$(find "$dest/soak" -maxdepth 1 -name 'manifest-*.json' | wc -l)"
  if [ "$mode" != "incremental" ] && [ "$mode" != "mixed" ] && [ "$manifests" -gt 5 ]; then
    echo "FAIL: $label/$mode kept $manifests manifests (expected <= 5)" >&2
    exit 1
  fi
  if [ "$mode" = "incremental" ] || [ "$mode" = "mixed" ]; then
    # Every retained manifest must still reference an existing archive.
    local missing=0
    while IFS= read -r manifest; do
      local archive
      archive="$(python3 - "$manifest" <<'PY'
import json, sys
from pathlib import Path
record = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["records"][0]
print(record["archive"])
PY
)"
      [ -f "$archive" ] || missing=$((missing + 1))
    done < <(find "$dest/soak" -maxdepth 1 -name 'manifest-*.json')
    if [ "$missing" -ne 0 ]; then
      echo "FAIL: $label/$mode has $missing manifest(s) without archives" >&2
      exit 1
    fi
  fi
  local leftovers
  leftovers="$(find "$work" -maxdepth 1 -name '.*-restore-*' | wc -l)"
  if [ "$leftovers" -ne 0 ]; then
    echo "FAIL: $label/$mode left $leftovers restore temp dir(s)" >&2
    exit 1
  fi
  local elapsed=$(( $(date +%s) - started ))
  echo "soak $label/$mode: $cycles cycles OK (${elapsed}s, $manifests manifest(s) retained)"
  rm -rf "$work"
}

if [ "$impl" = "both" ] || [ "$impl" = "python" ]; then
  run_impl python "${python_cmd[@]}"
fi
if [ "$impl" = "both" ] || [ "$impl" = "rust" ]; then
  run_impl rust "${rust_cmd[@]}"
fi
echo "soak passed"
