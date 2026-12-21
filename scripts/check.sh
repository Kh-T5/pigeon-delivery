#!/usr/bin/env bash
# Run the same checks as CI (.github/workflows/ci.yml) on this machine.
# Usage: scripts/check.sh [--app]   (--app also builds the macOS app, unsigned)
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

echo "==> backend: ruff + pytest"
uv sync --locked --quiet
uv run ruff check .
uv run pytest -q

echo "==> app: swift test (PigeonKit)"
if [[ "$(xcode-select -p)" == *CommandLineTools* ]]; then
  echo "error: full Xcode is required (see app/CLAUDE.md)." >&2
  exit 1
fi
(cd app/PigeonKit && swift test)

if [[ "${1:-}" == "--app" ]]; then
  echo "==> app: xcodegen + unsigned xcodebuild"
  (cd app && xcodegen --quiet && xcodebuild -quiet -scheme Pigeon -destination 'platform=macOS' \
    CODE_SIGNING_ALLOWED=NO CODE_SIGN_IDENTITY="" build)
fi

echo "==> all checks passed"
