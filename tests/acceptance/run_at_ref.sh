#!/usr/bin/env bash
# Run one acceptance suite against any commit of the memfw repository.
#
#   tests/acceptance/run_at_ref.sh <suite> <ref> [pytest args...]
#
# Creates a throwaway detached worktree for <ref>, copies the suite into it,
# runs pytest there, and removes the worktree on exit.
set -euo pipefail

SUITE="${1:?usage: run_at_ref.sh <suite> <ref> [pytest args...]}"
REF="${2:?usage: run_at_ref.sh <suite> <ref> [pytest args...]}"
shift 2

ACCEPTANCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_GIT_DIR="${MEMFW_GIT_DIR:-$(git -C "${ACCEPTANCE_DIR}" rev-parse --path-format=absolute --git-common-dir)}"
REPO_ROOT="$(cd "${ACCEPTANCE_DIR}/../.." && pwd)"
SUITE_DIR="${ACCEPTANCE_DIR}/${SUITE}"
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
ARGS=()
for arg in "$@"; do
  case "$arg" in
    -q|-qq|-qqq|-v|-vv|-vvv|--quiet|--verbose) continue ;;
  esac
  ARGS+=("$arg")
done

TARGET="${MEMFW_SUITE_TARGET:-tests/acceptance/${SUITE}}"

"${PYTHON}" -m pytest "${TARGET}" -q -p no:cacheprovider ${ARGS[@]+"${ARGS[@]}"}
