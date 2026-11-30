#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <repo-dir> <agent-name> [agent-name ...]" >&2
  exit 1
fi

REPO_DIR="$(cd "$1" && pwd)"
shift
WORKTREE_ROOT="${REPO_DIR}-worktrees"
mkdir -p "${WORKTREE_ROOT}"

for AGENT in "$@"; do
  BRANCH="agent/${AGENT}"
  TARGET="${WORKTREE_ROOT}/${AGENT}"
  if [ -d "${TARGET}" ]; then
    echo "[skip] worktree already exists: ${TARGET}"
    continue
  fi
  if git -C "${REPO_DIR}" show-ref --verify --quiet "refs/heads/${BRANCH}"; then
    git -C "${REPO_DIR}" worktree add "${TARGET}" "${BRANCH}"
  else
    git -C "${REPO_DIR}" worktree add -b "${BRANCH}" "${TARGET}"
  fi
  echo "[ok] created worktree ${TARGET} on branch ${BRANCH}"
done
