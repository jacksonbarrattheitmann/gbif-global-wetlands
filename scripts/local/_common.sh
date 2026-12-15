# shellcheck shell=bash
# Shared defaults and helpers for scripts/local/*.sh (sourced, not executed).
#
# Layout assumed on every machine (workstation and dev Mac alike):
#   <root>/gbif-global-wetlands   (REPO_DIR, this repository)
#   <root>/data                   (DATA_DIR, same layout as the project S3 bucket)
# On the workstation <root> is $HOME/gbif_global_wetlands. Override with env vars if needed.

COMMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="${REPO_DIR:-$(cd "${COMMON_DIR}/../.." && pwd)}"
DATA_DIR="${DATA_DIR:-$(cd "${REPO_DIR}/.." && pwd)/data}"
IMAGE_TAG="${IMAGE_TAG:-gbif-wetlands}"
# Docker network mode for every container these scripts start (build, preflight, runs).
# Empty = Docker default (bridge). Set DOCKER_NETWORK=host when containers cannot resolve
# DNS on the bridge network (typical with Tailscale MagicDNS / systemd-resolved on the host).
DOCKER_NETWORK="${DOCKER_NETWORK:-}"
docker_net_args() { if [ -n "${DOCKER_NETWORK}" ]; then printf -- "--network=%s" "${DOCKER_NETWORK}"; fi; }
RUN_PREFIX="${RUN_PREFIX:-gbif-run}"
S3_BUCKET="${S3_BUCKET:-csdr-gbif-global-wetlands}"
GBIF_SNAPSHOT="${GBIF_SNAPSHOT:-2026-12-01}"

log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Print a command array in copy-pasteable form.
print_cmd() {
  local arg out=""
  for arg in "$@"; do
    out+="$(printf '%q' "${arg}") "
  done
  printf '%s\n' "${out% }"
}

# Echo a python interpreter that can `import yaml`, or nothing.
# Order: repo venv, host python3. Callers fall back to the Docker image when empty.
find_yaml_python() {
  local py
  for py in "${REPO_DIR}/.venv/bin/python" python3; do
    if command -v "${py}" >/dev/null 2>&1 && "${py}" -c 'import yaml' >/dev/null 2>&1; then
      echo "${py}"
      return 0
    fi
  done
  return 0
}

# Run a python script file with an interpreter that has pyyaml: host first, Docker image second.
# Usage: run_yaml_python <script.py> [args...]   (paths must be under REPO_DIR or DATA_DIR)
run_yaml_python() {
  local py
  py="$(find_yaml_python)"
  if [ -n "${py}" ]; then
    "${py}" "$@"
  else
    # shellcheck disable=SC2046  # docker_net_args yields one token or nothing
    docker run --rm \
      -v "${REPO_DIR}:${REPO_DIR}:ro" \
      -v "${DATA_DIR}:${DATA_DIR}:ro" \
      -w "${REPO_DIR}" \
      $(docker_net_args) "${IMAGE_TAG}" python3 "$@"
  fi
}
