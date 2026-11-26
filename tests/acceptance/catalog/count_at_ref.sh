#!/usr/bin/env bash
# Produce the per-file acceptance counts for one ref of the memfw repository.
#
#   tests/acceptance/catalog/count_at_ref.sh <ref> [pytest args...]
#
# It creates one throwaway worktree for <ref>, copies the suite into it and
# runs pytest once per test file in that worktree, printing one line per file
# with the file's own counts.  The repository's working tree is never touched
# and no commit is made.
#
# The per-file split matters: the suite covers four milestones (M17-M20) whose
# implementations land on different branches, so a single total line cannot
# tell "the milestone is missing" apart from "the behaviour is wrong".
#
# Examples:
#   tests/acceptance/catalog/count_at_ref.sh main
#   tests/acceptance/catalog/count_at_ref.sh kimi/catalog-contract
set -euo pipefail

REF="${1:?usage: count_at_ref.sh <ref> [pytest args...]}"
shift || true

REPO_GIT_DIR="${MEMFW_GIT_DIR:-/Users/leo/Documents/Codex/memfw-core/.git}"
SUITE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="${MEMFW_VENV:-/Users/leo/conductor-wt/mw-minimax-catalog-acceptance/.venv311}"
PYTHON="${VENV}/bin/python"

WORKTREE="$(mktemp -d "${TMPDIR:-/tmp}/catalog-count.XXXXXX")"
cleanup() {
  git --git-dir "${REPO_GIT_DIR}" worktree remove --force "${WORKTREE}" >/dev/null 2>&1 || true
  rm -rf "${WORKTREE}" 2>/dev/null || true
}
trap cleanup EXIT

git --git-dir "${REPO_GIT_DIR}" worktree add --detach "${WORKTREE}" "${REF}" >/dev/null

mkdir -p "${WORKTREE}/tests/acceptance/catalog"
cp "${SUITE_DIR}"/*.py "${WORKTREE}/tests/acceptance/catalog/"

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

# pytest exits nonzero whenever a test fails, and this suite deliberately keeps
# a few red.  So the exit status is captured, not allowed to abort the script
# (set -e + pipefail would otherwise stop at the first failing file).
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
EXTRA_ARGS=(${ARGS[@]+"${ARGS[@]}"})
run_one() {
  local target="$1"
  local out
  # bash 3.2 (macOS) treats "${arr[@]}" of an empty array as unbound under
  # `set -u`, so the portable expansion is used here.
  out="$("${PYTHON}" -m pytest "${target}" -q -p no:cacheprovider ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} 2>&1 || true)"
  printf '%s\n' "${out}" | tail -1
}

# The whole-suite line first, for the total.
run_one tests/acceptance/catalog

for file in "${WORKTREE}"/tests/acceptance/catalog/test_*.py; do
  base="$(basename "${file}")"
  line="$(run_one "tests/acceptance/catalog/${base}")"
  printf '%-34s %s\n' "${base}" "${line}"
done
