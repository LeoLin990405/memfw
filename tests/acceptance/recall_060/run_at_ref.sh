#!/usr/bin/env bash
# Run the 0.6.0 recall-line acceptance suite against any commit of memfw.
#
#   tests/acceptance/recall_060/run_at_ref.sh <ref> [pytest args...]
#
# It creates a throwaway worktree for <ref>, copies the suite into it, runs
# pytest there and removes the worktree again.  The repository's working tree
# is never touched and no commit is made.
#
# The suite is black box: it only calls the public API of the packages that
# the ref ships.  The packages are plain source trees, so PYTHONPATH is
# pointed at them instead of building or downloading wheels.
#
# Examples:
#   tests/acceptance/recall_060/run_at_ref.sh gemini/mcp
#   tests/acceptance/recall_060/run_at_ref.sh gemini/remote -rxXs
set -euo pipefail

REF="${1:?usage: run_at_ref.sh <ref> [pytest args...]}"
shift || true

REPO_GIT_DIR="${MEMFW_GIT_DIR:-/Users/leo/Documents/Codex/memfw-core/.git}"
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The default points at a venv that actually exists.  MEMFW_VENV overrides it
# when another interpreter is wanted (the suite is run on 3.11 and 3.14).
VENV="${MEMFW_VENV:-/Users/leo/conductor-wt/mw-minimax-catalog-acceptance/.venv311}"
PYTHON="${VENV}/bin/python"
if [ ! -x "${PYTHON}" ]; then
  echo "run_at_ref.sh: no interpreter at ${PYTHON} -- set MEMFW_VENV to a venv that has one" >&2
  exit 2
fi

WORKTREE="$(mktemp -d "${TMPDIR:-/tmp}/recall060.XXXXXX")"
cleanup() {
  git --git-dir "${REPO_GIT_DIR}" worktree remove --force "${WORKTREE}" >/dev/null 2>&1 || true
  rm -rf "${WORKTREE}" 2>/dev/null || true
}
trap cleanup EXIT

git --git-dir "${REPO_GIT_DIR}" worktree add --detach "${WORKTREE}" "${REF}" >/dev/null

mkdir -p "${WORKTREE}/tests/acceptance/recall_060"
cp "${SUITE_DIR}"/*.py "${WORKTREE}/tests/acceptance/recall_060/"

# The memfw packages are plain source trees: point PYTHONPATH at them when
# they exist on this ref, so no wheel has to be built or downloaded.  A ref
# that does not ship a package simply does not get it -- the tests then fail
# loudly instead of silently measuring the wrong thing.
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

# Some acceptance items live on a different development branch than the rest
# of the suite (the write-gate shadow indicator is on gemini/memory-write while
# the recall fixes are on gemini/recall-fixes).  MEMFW_SUITE_TARGET selects
# which file(s) of the suite to run at this ref; it defaults to the whole
# directory.  Every file is still copied, so conftest.py is always available.
TARGET="${MEMFW_SUITE_TARGET:-tests/acceptance/recall_060}"

"${PYTHON}" -m pytest ${TARGET} -q -p no:cacheprovider ${ARGS[@]+"${ARGS[@]}"}
