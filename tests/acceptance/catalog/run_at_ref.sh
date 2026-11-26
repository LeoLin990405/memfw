#!/usr/bin/env bash
# Run this acceptance suite against any commit of the memfw repository.
#
#   tests/acceptance/catalog/run_at_ref.sh <ref> [pytest args...]
#
# It creates a throwaway worktree for <ref>, copies the suite into it, runs
# pytest there and removes the worktree again.  The repository's working tree
# is never touched and no commit is made.
#
# Examples:
#   tests/acceptance/catalog/run_at_ref.sh main
#   tests/acceptance/catalog/run_at_ref.sh kimi/catalog-contract
set -euo pipefail

REF="${1:?usage: run_at_ref.sh <ref> [pytest args...]}"
shift || true

REPO_GIT_DIR="${MEMFW_GIT_DIR:-/Users/leo/Documents/Codex/memfw-core/.git}"
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="${MEMFW_VENV:-/Users/leo/conductor-wt/mw-minimax-catalog-acceptance/.venv311}"
PYTHON="${VENV}/bin/python"

WORKTREE="$(mktemp -d "${TMPDIR:-/tmp}/catalog-accept.XXXXXX")"
cleanup() {
  git --git-dir "${REPO_GIT_DIR}" worktree remove --force "${WORKTREE}" >/dev/null 2>&1 || true
  rm -rf "${WORKTREE}" 2>/dev/null || true
}
trap cleanup EXIT

git --git-dir "${REPO_GIT_DIR}" worktree add --detach "${WORKTREE}" "${REF}" >/dev/null

mkdir -p "${WORKTREE}/tests/acceptance/catalog"
cp "${SUITE_DIR}"/*.py "${WORKTREE}/tests/acceptance/catalog/"

# The catalog packages are plain source trees: point PYTHONPATH at them when
# they exist on this ref, so no wheel has to be built or downloaded.
PYTHONPATH="${WORKTREE}:${WORKTREE}/src"
for pkg in packages/memfw-catalog-contract/src packages/memfw-catalog/src; do
  if [ -d "${WORKTREE}/${pkg}" ]; then
    PYTHONPATH="${PYTHONPATH}:${WORKTREE}/${pkg}"
  fi
done
export PYTHONPATH
export MEMFW_BIN="${VENV}/bin/memfw"

cd "${WORKTREE}"
echo "=== ${REF} @ $(git rev-parse --short HEAD) ==="
# No exec: it would replace the shell and skip the cleanup trap, leaving a
# registered worktree behind on every run.
# pytest's verbosity is cumulative: passing -q on top of the script's own -q
# turns into -qq, which hides the final count line we need.  Drop a
# caller-supplied -q/-v so the verbosity is never doubled.
ARGS=()
for arg in "$@"; do
  case "$arg" in
    -q|-qq|-qqq|-v|-vv|-vvv|--quiet|--verbose) continue ;;
  esac
  ARGS+=("$arg")
done

"${PYTHON}" -m pytest tests/acceptance/catalog -q -p no:cacheprovider ${ARGS[@]+"${ARGS[@]}"}
