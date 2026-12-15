#!/usr/bin/env bash
# Start the pipeline in a named, detached Docker container (decision D12).
# The run survives SSH disconnects; follow it with run_status.sh / docker logs.
#
# Mount layout (paths identical inside and outside the container, so ${HOME}- and
# ${REPO_DIR}-based config paths resolve the same way):
#   REPO_DIR            read-only   (code, config, .git for the manifest commit)
#   REPO_DIR/outputs    read-write  (D5: final outputs land in the repo tree)
#   DATA_DIR            read-write  (inputs, intermediates, logs, large products)
#   $HOME/.aws          read-only   (only if present; GBIF/GWL buckets are anonymous)
#   --mount DIR         read-write  (optional extra dirs, e.g. a smoke root outside DATA_DIR)
# The container runs as the calling user (uid:gid) so outputs are not root-owned.
set -euo pipefail
# shellcheck source=scripts/local/_common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

usage() {
  cat <<USAGE
Usage: $(basename "$0") [options] [--] [pipeline args...]

Options:
  --name NAME         Container name (default: ${RUN_PREFIX}-<YYYYmmdd-HHMMSS>)
  --config FILE       Config file, relative to the repo or absolute (default: config.yaml)
  --script FILE       Python entry point relative to the repo (default: src/run_pipeline.py)
  --image TAG         Docker image (default: ${IMAGE_TAG})
  --cpus N            Docker --cpus limit (default: none)
  --memory SIZE       Docker --memory limit, e.g. 220g (default: none)
  --shm-size SIZE     /dev/shm size (default: 8g)
  --network MODE      Docker --network (default: \$DOCKER_NETWORK, else Docker default);
                      use host if containers cannot resolve DNS on the bridge network
  --tmpfs-size SIZE   Size of the tmpfs mounted at /tmp in the container (default: 8g). The
                      container's TMPDIR is this tmpfs: multiprocessing needs a writable temp dir
                      that supports unix sockets, which neither the image layer (as a non-root
                      uid on some hosts) nor Docker Desktop bind mounts guarantee
  --tmpdir DIR        Use DIR (inside DATA_DIR, outputs/ or a --mount) as TMPDIR instead of the
                      tmpfs; Linux hosts only
  --env KEY=VALUE     Extra environment variable for the container (repeatable)
  --mount DIR         Also bind-mount DIR read-write at the same path (repeatable)
  --as-root           Run as root instead of the calling user's uid:gid
  --no-aws            Do not mount \$HOME/.aws
  --allow-concurrent  Start even if another ${RUN_PREFIX}-* container is running
  --dry-run           Print the docker command and exit
  -h, --help          Show this help

Everything after the options (or after --) is passed to the entry point, e.g.
  $(basename "$0") --name gbif-run-full -- --skip-wetland-cog --skip-sensitivity-cog
  $(basename "$0") --name gbif-run-gwl -- --only gwl-prepare

Forwarded automatically when set in the calling shell:
  GBIF_EXISTING_PARTITION_BEHAVIOR, GBIF_OUTPUT_BEHAVIOR,
  AWS_PROFILE, AWS_REGION, AWS_DEFAULT_REGION, GDAL_CACHEMAX, GDAL_NUM_THREADS

Environment: REPO_DIR=${REPO_DIR}
             DATA_DIR=${DATA_DIR}
USAGE
}

NAME=""
CONFIG="config.yaml"
ENTRY="src/run_pipeline.py"
CPUS=""
MEMORY=""
SHM_SIZE="8g"
AS_ROOT=false
MOUNT_AWS=true
ALLOW_CONCURRENT=false
DRY_RUN=false
EXTRA_ENV=()
CONTAINER_TMPDIR="${CONTAINER_TMPDIR:-}"
TMPFS_SIZE="${TMPFS_SIZE:-8g}"
EXTRA_MOUNTS=()
PIPELINE_ARGS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="${2:?--name needs a value}"; shift 2 ;;
    --config) CONFIG="${2:?--config needs a value}"; shift 2 ;;
    --script) ENTRY="${2:?--script needs a value}"; shift 2 ;;
    --image) IMAGE_TAG="${2:?--image needs a value}"; shift 2 ;;
    --cpus) CPUS="${2:?--cpus needs a value}"; shift 2 ;;
    --memory) MEMORY="${2:?--memory needs a value}"; shift 2 ;;
    --shm-size) SHM_SIZE="${2:?--shm-size needs a value}"; shift 2 ;;
    --network) DOCKER_NETWORK="${2:?--network needs a value}"; shift 2 ;;
    --tmpdir) CONTAINER_TMPDIR="${2:?--tmpdir needs a directory}"; shift 2 ;;
    --tmpfs-size) TMPFS_SIZE="${2:?--tmpfs-size needs a value}"; shift 2 ;;
    --env) EXTRA_ENV+=("${2:?--env needs KEY=VALUE}"); shift 2 ;;
    --mount) EXTRA_MOUNTS+=("${2:?--mount needs a directory}"); shift 2 ;;
    --as-root) AS_ROOT=true; shift ;;
    --no-aws) MOUNT_AWS=false; shift ;;
    --allow-concurrent) ALLOW_CONCURRENT=true; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; PIPELINE_ARGS+=("$@"); break ;;
    *) PIPELINE_ARGS+=("$1"); shift ;;
  esac
done

NAME="${NAME:-${RUN_PREFIX}-$(date '+%Y%m%d-%H%M%S')}"
case "${NAME}" in
  "${RUN_PREFIX}"-*) ;;
  *) warn "container name '${NAME}' does not start with '${RUN_PREFIX}-'; run_status.sh will not list it" ;;
esac

# Resolve the config path to an absolute path inside the repo/data mounts.
case "${CONFIG}" in
  /*) CONFIG_ABS="${CONFIG}" ;;
  *) CONFIG_ABS="${REPO_DIR}/${CONFIG}" ;;
esac
case "${ENTRY}" in
  /*) ENTRY_ABS="${ENTRY}" ;;
  *) ENTRY_ABS="${REPO_DIR}/${ENTRY}" ;;
esac

[ -f "${CONFIG_ABS}" ] || die "config not found: ${CONFIG_ABS}"
[ -f "${ENTRY_ABS}" ] || die "entry point not found: ${ENTRY_ABS}"
CONFIG_VISIBLE=false
for root in "${REPO_DIR}" "${DATA_DIR}" ${EXTRA_MOUNTS[@]+"${EXTRA_MOUNTS[@]}"}; do
  case "${CONFIG_ABS}" in "${root}"/*) CONFIG_VISIBLE=true ;; esac
done
[ "${CONFIG_VISIBLE}" = true ] \
  || die "config must live under REPO_DIR, DATA_DIR or a --mount dir so the container can see it: ${CONFIG_ABS}"

# shellcheck disable=SC2016  # literal ${HOME} wanted
if grep -q '\${HOME}/gbif_global_wetlands/data' "${CONFIG_ABS}" \
   && [ "${DATA_DIR}" != "${HOME}/gbif_global_wetlands/data" ]; then
  warn "config uses \${HOME}/gbif_global_wetlands/data but DATA_DIR=${DATA_DIR}; only DATA_DIR is mounted."
fi

LOG_DIR="${DATA_DIR}/logs"
RUNS_DIR="${LOG_DIR}/runs"

CMD=(docker run -d
  --name "${NAME}"
  --init
  --log-driver json-file --log-opt max-size=200m --log-opt max-file=5
  --shm-size "${SHM_SIZE}"
  --label "gbif.run=1"
  --label "gbif.repo_dir=${REPO_DIR}"
  -e "HOME=${HOME}"
  -e "REPO_DIR=${REPO_DIR}"
  -w "${REPO_DIR}"
  -v "${REPO_DIR}:${REPO_DIR}:ro"
  -v "${REPO_DIR}/outputs:${REPO_DIR}/outputs"
  -v "${DATA_DIR}:${DATA_DIR}"
)
[ -n "${DOCKER_NETWORK}" ] && CMD+=(--network "${DOCKER_NETWORK}")
# Writable temp dir: Python's multiprocessing (forkserver unix sockets) and GDAL need one.
# Default: a tmpfs at /tmp (mode 1777, any uid, any host). --tmpdir uses a bind-mounted path
# instead (Linux only: Docker Desktop's shared filesystem rejects chmod on sockets).
CMD+=(--tmpfs "/tmp:rw,exec,mode=1777,size=${TMPFS_SIZE}")
TMPDIR_IN="${CONTAINER_TMPDIR:-/tmp}"
if [ "${TMPDIR_IN}" != /tmp ]; then
  case "${TMPDIR_IN}" in /*) ;; *) die "--tmpdir needs an absolute path: ${TMPDIR_IN}" ;; esac
  tmp_ok=false
  for base in "${DATA_DIR}" "${REPO_DIR}/outputs" ${EXTRA_MOUNTS[@]+"${EXTRA_MOUNTS[@]}"}; do
    case "${TMPDIR_IN}/" in "${base}/"*) tmp_ok=true ;; esac
  done
  [ "${tmp_ok}" = true ] || die "--tmpdir ${TMPDIR_IN} is not inside a mounted directory (DATA_DIR, outputs/ or --mount)"
fi
CMD+=(-e "TMPDIR=${TMPDIR_IN}" -e "TMP=${TMPDIR_IN}" -e "TEMP=${TMPDIR_IN}" -e "CPL_TMPDIR=${TMPDIR_IN}"
      -e "XDG_CACHE_HOME=${TMPDIR_IN}/.cache" -e "MPLCONFIGDIR=${TMPDIR_IN}/.matplotlib")
if [ "${AS_ROOT}" = false ]; then
  CMD+=(--user "$(id -u):$(id -g)")
fi
for dir in ${EXTRA_MOUNTS[@]+"${EXTRA_MOUNTS[@]}"}; do
  case "${dir}" in /*) ;; *) die "--mount needs an absolute path: ${dir}" ;; esac
  mkdir -p "${dir}"
  CMD+=(-v "${dir}:${dir}")
done
if [ "${MOUNT_AWS}" = true ] && [ -d "${HOME}/.aws" ]; then
  CMD+=(-v "${HOME}/.aws:${HOME}/.aws:ro")
fi
[ -n "${CPUS}" ] && CMD+=(--cpus "${CPUS}")
[ -n "${MEMORY}" ] && CMD+=(--memory "${MEMORY}")
for var in GBIF_EXISTING_PARTITION_BEHAVIOR \
           GBIF_OUTPUT_BEHAVIOR AWS_PROFILE AWS_REGION AWS_DEFAULT_REGION GDAL_CACHEMAX GDAL_NUM_THREADS; do
  if [ -n "${!var:-}" ]; then
    CMD+=(-e "${var}=${!var}")
  fi
done
for kv in ${EXTRA_ENV[@]+"${EXTRA_ENV[@]}"}; do
  case "${kv}" in
    *=*) CMD+=(-e "${kv}") ;;
    *) die "--env expects KEY=VALUE, got '${kv}'" ;;
  esac
done
CMD+=("${IMAGE_TAG}" python3 "${ENTRY_ABS}" --config "${CONFIG_ABS}")
CMD+=(${PIPELINE_ARGS[@]+"${PIPELINE_ARGS[@]}"})

if [ "${DRY_RUN}" = true ]; then
  echo "# dry run: docker command that would be executed"
  print_cmd "${CMD[@]}"
  exit 0
fi

command -v docker >/dev/null || die "docker not found"
docker info >/dev/null 2>&1 || die "docker daemon not reachable (is your user in the docker group?)"
docker image inspect "${IMAGE_TAG}" >/dev/null 2>&1 \
  || die "image '${IMAGE_TAG}' not found; build it: (cd ${REPO_DIR} && docker build -t ${IMAGE_TAG} .)"
if docker container inspect "${NAME}" >/dev/null 2>&1; then
  die "a container named '${NAME}' already exists (docker rm ${NAME} to remove it)"
fi
RUNNING="$(docker ps --filter "name=^${RUN_PREFIX}-" --format '{{.Names}}')"
if [ -n "${RUNNING}" ] && [ "${ALLOW_CONCURRENT}" = false ]; then
  die "another run is active: ${RUNNING//$'\n'/, } (use --allow-concurrent to override)"
fi
[ -d "${DATA_DIR}" ] || die "DATA_DIR not found: ${DATA_DIR}"
mkdir -p "${REPO_DIR}/outputs" "${LOG_DIR}" "${RUNS_DIR}"
if [ "${TMPDIR_IN}" != /tmp ]; then
  mkdir -p "${TMPDIR_IN}"
  [ -w "${TMPDIR_IN}" ] || die "container tmpdir not writable: ${TMPDIR_IN}"
fi
[ -w "${REPO_DIR}/outputs" ] || die "repo outputs/ not writable: ${REPO_DIR}/outputs"
[ -w "${DATA_DIR}" ] || die "DATA_DIR not writable: ${DATA_DIR}"

CONTAINER_ID="$("${CMD[@]}")"

COMMIT="$(git -C "${REPO_DIR}" rev-parse --short HEAD 2>/dev/null || echo unknown)"
{
  echo "name=${NAME}"
  echo "container_id=${CONTAINER_ID}"
  echo "started=$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  echo "git_commit=${COMMIT}"
  echo "image=${IMAGE_TAG} ($(docker image inspect -f '{{.Id}}' "${IMAGE_TAG}"))"
  echo "config=${CONFIG_ABS}"
  printf 'command='; print_cmd "${CMD[@]}"
} > "${RUNS_DIR}/${NAME}.txt"

cat <<INFO
Started container: ${NAME} (${CONTAINER_ID:0:12})
Run record:        ${RUNS_DIR}/${NAME}.txt

Follow-up commands:
  docker logs -f --tail 100 ${NAME}          # live output (Ctrl-C detaches, run continues)
  tail -f ${LOG_DIR}/pipeline.log
  ${REPO_DIR}/scripts/local/run_status.sh    # containers, progress, disk, manifests
  ${REPO_DIR}/scripts/local/stop_run.sh ${NAME}
  docker wait ${NAME}                        # block until finished, prints exit code
  docker rm ${NAME}                          # remove the exited container (logs are lost)
INFO
