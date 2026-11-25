#!/usr/bin/env bash
# Run the 0.8.0 acceptance suite against any commit of the memfw repository.
#
#   tests/acceptance/v08/run_at_ref.sh <ref> [pytest args...]
#
# Same shape as tests/acceptance/catalog/run_at_ref.sh: a throwaway worktree
# for <ref>, the suite copied into it, PYTHONPATH pointed at the source trees
# that exist on that ref, pytest, then the worktree is removed again.  The
# repository's working tree is never touched and no commit is made.
#
# Examples:
#   tests/acceptance/v08/run_at_ref.sh main
#   tests/acceptance/v08/run_at_ref.sh kimi/rerank
#   tests/acceptance/v08/run_at_ref.sh kimi/catalog-contract
set -euo pipefail

REF="${1:?usage: run_at_ref.sh <ref> [pytest args...]}"
shift || true

REPO_GIT_DIR="${MEMFW_GIT_DIR:-/Users/leo/Documents/Codex/memfw-core/.git}"
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="${MEMFW_VENV:-/Users/leo/conductor-wt/mw-minimax-catalog-acceptance/.venv311}"
PYTHON="${VENV}/bin/python"

WORKTREE="$(mktemp -d "${TMPDIR:-/tmp}/v08-accept.XXXXXX")"
cleanup() {
  git --git-dir "${REPO_GIT_DIR}" worktree remove --force "${WORKTREE}" >/dev/null 2>&1 || true
  rm -rf "${WORKTREE}" 2>/dev/null || true
}
trap cleanup EXIT

git --git-dir "${REPO_GIT_DIR}" worktree add --detach "${WORKTREE}" "${REF}" >/dev/null

mkdir -p "${WORKTREE}/tests/acceptance/v08"
cp "${SUITE_DIR}"/*.py "${WORKTREE}/tests/acceptance/v08/"

# The workspace packages are plain source trees: point PYTHONPATH at the ones
# that exist on this ref, so no wheel has to be built or downloaded.
PYTHONPATH="${WORKTREE}:${WORKTREE}/src"
for pkg in "${WORKTREE}"/packages/*/src "${WORKTREE}"/packages/adapters/*/src; do
  if [ -d "${pkg}" ]; then
    PYTHONPATH="${PYTHONPATH}:${pkg}"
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

"${PYTHON}" -m pytest tests/acceptance/v08 -q -p no:cacheprovider ${ARGS[@]+"${ARGS[@]}"}
