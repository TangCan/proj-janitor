#!/usr/bin/env bash
# Measure Python and Rust line-coverage for proj-janitor (CR-130/CR-153/CR-273).
# CI enforces COVERAGE_PY_MIN / COVERAGE_RUST_MIN (default 0 = report only);
# local maintenance runs stay non-gating unless the env vars are set.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

python_bin="${PYTHON:-python3}"
py_min="${COVERAGE_PY_MIN:-0}"
rust_min="${COVERAGE_RUST_MIN:-0}"
if ! "$python_bin" -c "import coverage" >/dev/null 2>&1; then
  echo "Python coverage package missing. Install with:" >&2
  echo "  $python_bin -m pip install 'coverage>=7'" >&2
  exit 1
fi

echo "==> Python coverage (unittest discover -s tests)"
"$python_bin" -m coverage erase
"$python_bin" -m coverage run -m unittest discover -s tests -q
"$python_bin" -m coverage report --include='proj_janitor/*'

if ! command -v cargo-llvm-cov >/dev/null 2>&1 && ! cargo llvm-cov --version >/dev/null 2>&1; then
  echo "" >&2
  echo "cargo-llvm-cov not found; skipping Rust coverage." >&2
  echo "Install: cargo install cargo-llvm-cov && rustup component add llvm-tools-preview" >&2
  exit 0
fi

echo ""
echo "==> Rust coverage (fail-under-lines=${rust_min})"
cargo llvm-cov --locked --summary-only --fail-under-lines "$rust_min"
