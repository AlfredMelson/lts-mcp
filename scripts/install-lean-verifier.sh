#!/usr/bin/env bash
# Install the pinned Lean 4 toolchain used by lts-mcp's kernel verifier wrapper.
# Usage: scripts/install-lean-verifier.sh [toolchain]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TOOLCHAIN="${1:-$(tr -d '[:space:]' < "$REPO_ROOT/lean-toolchain")}"
ELAN_HOME="${ELAN_HOME:-$HOME/.elan}"
export ELAN_HOME

if [[ ! -x "$ELAN_HOME/bin/elan" ]]; then
  tmp_init="$(mktemp)"
  trap 'rm -f "$tmp_init"' EXIT
  curl -fsSL https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh -o "$tmp_init"
  sh "$tmp_init" -y --no-modify-path --default-toolchain "$TOOLCHAIN"
fi

if [[ ! -x "$ELAN_HOME/bin/elan" ]]; then
  echo "install-lean-verifier: elan installation failed under $ELAN_HOME" >&2
  exit 1
fi

"$ELAN_HOME/bin/elan" toolchain install "$TOOLCHAIN"
"$ELAN_HOME/bin/elan" default "$TOOLCHAIN" >/dev/null
"$ELAN_HOME/bin/lean" --version
echo "install-lean-verifier: installed $TOOLCHAIN under $ELAN_HOME"
echo "Set LTS_VERIFY_CMD='python3 -m lts_mcp.verifier' and LTS_REQUIRE_VERIFIER=1 to enforce kernel checks."
