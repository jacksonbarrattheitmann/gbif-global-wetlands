#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${ROOT_DIR:-$HOME/gbif_global_wetlands}"
REPO_DIR="${REPO_DIR:-${ROOT_DIR}/gbif-global-wetlands}"
BRANCH="${BRANCH:-main}"

if [ ! -d "${REPO_DIR}/.git" ]; then
  echo "Repository not found at ${REPO_DIR}. Clone it first."
  exit 1
fi

cd "${REPO_DIR}"

git fetch --all --prune
git checkout "${BRANCH}"
git pull --ff-only origin "${BRANCH}"

echo "Repository updated at ${REPO_DIR} (branch: ${BRANCH})."
