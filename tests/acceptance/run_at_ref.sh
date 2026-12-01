#!/usr/bin/env bash
# Run one acceptance suite against any commit of the memfw repository.
#
#   tests/acceptance/run_at_ref.sh <suite> <ref> [pytest args...]
#
# It creates a throwaway worktree for <ref>, copies the suite into it, runs
# pytest there and removes the worktree again.  The repository's working tree
# is never touched and no commit is made.
#
# This runner is shared by every suite under ``tests/acceptance/`` -- each
# suite directory keeps a thin shim of the same name, so the old invocation
# path (``tests/acceptance/<suite>/run_at_ref.sh <ref>``) keeps working.
#
# The suites are black box: they only call the public API that the ref under
# test ships.  The memfw packages are plain source trees, so PYTHONPATH is
# pointed at them instead of building or downloading wheels.
#
# Examples:
#   tests/acceptance/run_at_ref.sh recall_060 gemini/remote
#   tests/acceptance/run_at_ref.sh fts_punct 85a86945 -rxXs --tb=line
set -euo pipefail

SUITE="${1:?usage: run_at_ref.sh <suite> <ref> [pytest args...]}"
REF="${2:?usage: run_at_ref.sh <suite> <ref> [pytest args...]}"
shift 2

ACCEPTANCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The repository this runner is checked out in (its shared git dir, so a
# linked worktree resolves to the same object store).  MEMFW_GIT_DIR
# overrides it.
REPO_GIT_DIR="${MEMFW_GIT_DIR:-$(git -C "${ACCEPTANCE_DIR}" rev-parse --path-format=absolute --git-common-dir)}"
REPO_ROOT="$(cd "${ACCEPTANCE_DIR}/../.." && pwd)"
SUITE_DIR="${ACCEPTANCE_DIR}/${SUITE}"
# The default is the .venv at the root of this checkout.  MEMFW_VENV overrides
# it when another interpreter is wanted (the suites are run on 3.11 and 3.14).
VENV="${MEMFW_VENV:-${REPO_ROOT}/.venv}"
PYTHON="${VENV}/bin/python"
if [ ! -x "${PYTHON}" ]; then
  echo "run_at_ref.sh: no interpreter at ${PYTHON} -- set MEMFW_VENV to a venv that has one" >&2
  exit 2
fi

WORKTREE="$(mktemp -d "${TMPDIR:-/tmp}/accept.XXXXXX")"
cleanup() {
  git --git-dir "${REPO_GIT_DIR}" worktree remove --force "${WORKTREE}" >/dev/null 2>&1 || true
  rm -rf "${WORKTREE}" 2>/dev/null || true
}
trap cleanup EXIT

git --git-dir "${REPO_GIT_DIR}" worktree add --detach "${WORKTREE}" "${REF}" >/dev/null

mkdir -p "${WORKTREE}/tests/acceptance/${SUITE}"
cp "${SUITE_DIR}"/*.py "${WORKTREE}/tests/acceptance/${SUITE}/"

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
echo "=== ${SUITE} @ ${REF} @ $(git rev-parse --short HEAD) ==="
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

# MEMFW_SUITE_TARGET still selects a narrower target inside the suite (a
# single file, a single test), the way it always has.
TARGET="${MEMFW_SUITE_TARGET:-tests/acceptance/${SUITE}}"

"${PYTHON}" -m pytest "${TARGET}" -q -p no:cacheprovider ${ARGS[@]+"${ARGS[@]}"}
