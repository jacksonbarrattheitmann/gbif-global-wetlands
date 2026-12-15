#!/usr/bin/env bash
# Stop a detached pipeline run gracefully: SIGTERM (forwarded to python by --init/tini),
# then SIGKILL after the timeout. Finished partitions are kept; re-run with
# existing_partition_behavior "skip" to resume. The container is kept for inspection.
set -euo pipefail
# shellcheck source=scripts/local/_common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

TIMEOUT=120
NAME=""
REMOVE=false

usage() {
  cat <<USAGE
Usage: $(basename "$0") [NAME] [--timeout SECONDS] [--rm]

NAME defaults to the single running ${RUN_PREFIX}-* container.
  --timeout S   seconds to wait after SIGTERM before SIGKILL (default ${TIMEOUT})
  --rm          remove the container after it stopped (its docker logs are lost)
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --timeout) TIMEOUT="${2:?}"; shift 2 ;;
    --rm) REMOVE=true; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) die "unknown option: $1" ;;
    *) NAME="$1"; shift ;;
  esac
done

if [ -z "${NAME}" ]; then
  RUNNING="$(docker ps --filter "name=^${RUN_PREFIX}-" --format '{{.Names}}')"
  COUNT="$(printf '%s' "${RUNNING}" | grep -c . || true)"
  [ "${COUNT}" -eq 1 ] || die "expected exactly one running ${RUN_PREFIX}-* container, found ${COUNT}: ${RUNNING//$'\n'/ }. Pass NAME."
  NAME="${RUNNING}"
fi

docker container inspect "${NAME}" >/dev/null 2>&1 || die "no such container: ${NAME}"
log "Stopping ${NAME} (SIGTERM, then SIGKILL after ${TIMEOUT}s)"
docker stop -t "${TIMEOUT}" "${NAME}" >/dev/null
log "Stopped: exit code $(docker inspect -f '{{.State.ExitCode}}' "${NAME}")"
echo "Last log lines:"
docker logs --tail 20 "${NAME}" 2>&1 || true
if [ "${REMOVE}" = true ]; then
  docker rm "${NAME}" >/dev/null
  log "Removed ${NAME}"
fi
