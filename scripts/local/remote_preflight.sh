#!/usr/bin/env bash
# Go/no-go report for a full run. Execute ON the workstation, from the repo checkout:
#   scripts/local/remote_preflight.sh
# Read-only (no builds, no downloads, no git changes). Prints PASS/WARN/FAIL per check and
# exits non-zero if any FAIL. Paths default to $HOME/gbif_global_wetlands/{gbif-global-wetlands,data}
# (derived from this script's location; override with REPO_DIR / DATA_DIR).
set -uo pipefail
# shellcheck source=scripts/local/_common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

MIN_FREE_GB="${MIN_FREE_GB:-400}"   # GWL_FCS30D ~83 GB + intermediates + exports + headroom
GWL_MIN_FREE_GB="${GWL_MIN_FREE_GB:-150}"   # still needed while the GWL_FCS30D download is incomplete
CONFIG="${CONFIG:-${REPO_DIR}/config.yaml}"
N_PASS=0; N_WARN=0; N_FAIL=0
pass() { printf '  PASS  %s\n' "$*"; N_PASS=$((N_PASS + 1)); }
warnc() { printf '  WARN  %s\n' "$*"; N_WARN=$((N_WARN + 1)); }
fail() { printf '  FAIL  %s\n' "$*"; N_FAIL=$((N_FAIL + 1)); }
head_() { printf '\n== %s\n' "$*"; }

# Print a config value (dotted key) with ${HOME}/${REPO_DIR} expanded as utils.load_config does;
# empty when the key is missing or no python with pyyaml is available.
config_value() {
  local py
  py="$(find_yaml_python)"
  [ -n "${py}" ] || return 0
  REPO_DIR="${REPO_DIR}" "${py}" - "${CONFIG}" "$1" <<'PYEOF' 2>/dev/null || true
import os, sys, yaml
node = yaml.safe_load(open(sys.argv[1]))
for key in sys.argv[2].split("."):
    node = node.get(key) if isinstance(node, dict) else None
if node is not None:
    print(os.path.expanduser(os.path.expandvars(str(node))))
PYEOF
}

# gdalinfo on the host, else inside the image (file's directory mounted read-only).
run_gdalinfo() {
  if command -v gdalinfo >/dev/null 2>&1; then
    gdalinfo "$1"
  elif docker image inspect "${IMAGE_TAG}" >/dev/null 2>&1; then
    # shellcheck disable=SC2046  # docker_net_args yields one token or nothing
    docker run --rm $(docker_net_args) -v "$(dirname "$1"):$(dirname "$1"):ro" "${IMAGE_TAG}" gdalinfo "$1"
  else
    return 127
  fi
}

head_ "Host"
echo "  repo: ${REPO_DIR}"
echo "  data: ${DATA_DIR}"
echo "  cpus: $(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null)  mem: $(free -g 2>/dev/null | awk '/Mem:/{print $2 " GB"}')"
for cmd in git docker aws python3 rsync curl; do
  if command -v "${cmd}" >/dev/null 2>&1; then pass "command ${cmd}"; else fail "command ${cmd} missing"; fi
done

head_ "Docker"
if docker info >/dev/null 2>&1; then
  pass "docker daemon reachable as $(id -un)"
else
  fail "docker daemon not reachable (sudo usermod -aG docker \$USER, then log out/in)"
fi
if docker image inspect "${IMAGE_TAG}" >/dev/null 2>&1; then
  pass "image ${IMAGE_TAG} built $(docker image inspect -f '{{.Created}}' "${IMAGE_TAG}")"
  newer=""
  # Strip Docker's fractional seconds before parsing; GNU date is picky about them.
  img_created="$(docker image inspect -f '{{.Created}}' "${IMAGE_TAG}" | sed -E 's/\.[0-9]+Z$/Z/')"
  img_ts="$(date -u -d "${img_created}" +%s 2>/dev/null || echo 0)"
  now_ts="$(date +%s)"
  if [ "${img_ts}" -gt 0 ] && [ $(( img_ts - now_ts )) -gt 300 ]; then
    warnc "image created ${img_created} is in the future relative to this host's clock (clock skew?)"
  fi
  for f in Dockerfile requirements.txt; do
    # GNU date only (workstation); skipped when the image time cannot be parsed.
    if [ "${img_ts}" -gt 0 ] && \
       [ "$(git -C "${REPO_DIR}" log -1 --format=%ct -- "${f}" 2>/dev/null || echo 0)" -gt "${img_ts}" ]; then
      newer+="${f} "
    fi
  done
  if [ -n "${newer}" ]; then warnc "image older than last commit of: ${newer}(rebuild)"; fi
  # shellcheck disable=SC2046  # docker_net_args yields one token or nothing
  if docker run --rm $(docker_net_args) "${IMAGE_TAG}" python3 -c "import socket; socket.getaddrinfo('s3.amazonaws.com', 443)" >/dev/null 2>&1; then
    pass "container DNS works${DOCKER_NETWORK:+ (DOCKER_NETWORK=${DOCKER_NETWORK})}"
  else
    fail "container cannot resolve DNS${DOCKER_NETWORK:+ (DOCKER_NETWORK=${DOCKER_NETWORK})}: export DOCKER_NETWORK=host, or set dns in /etc/docker/daemon.json"
  fi
  # shellcheck disable=SC2046  # docker_net_args yields one token or nothing
  if out="$(docker run --rm $(docker_net_args) "${IMAGE_TAG}" bash -c '
        /usr/bin/python3 -c "from osgeo import gdal; assert \"ZSTD\" in gdal.GetDriverByName(\"GTiff\").GetMetadataItem(\"DMD_CREATIONOPTIONLIST\")" &&
        command -v gdalbuildvrt gdal_translate gdal_proximity.py >/dev/null &&
        python3 -c "import rasterio; print(rasterio.__gdal_version__)"' 2>&1)"; then
    pass "image GDAL ${out} with ZSTD; gdalbuildvrt/gdal_translate/gdal_proximity.py present"
  else
    fail "image GDAL/ZSTD check: ${out}"
  fi
else
  fail "image ${IMAGE_TAG} missing: (cd ${REPO_DIR} && docker build ${DOCKER_NETWORK:+--network=${DOCKER_NETWORK} }-t ${IMAGE_TAG} .)"
fi
running="$(docker ps --filter "name=^${RUN_PREFIX}-" --format '{{.Names}}' 2>/dev/null)"
if [ -n "${running}" ]; then warnc "run already active: ${running//$'\n'/, }"; else pass "no active ${RUN_PREFIX}-* container"; fi

head_ "Repository"
if git -C "${REPO_DIR}" rev-parse --git-dir >/dev/null 2>&1; then
  pass "commit $(git -C "${REPO_DIR}" log -1 --format='%h %cd %s' --date=short) on $(git -C "${REPO_DIR}" rev-parse --abbrev-ref HEAD)"
  upstream="$(git -C "${REPO_DIR}" rev-parse --short '@{u}' 2>/dev/null || echo none)"
  if [ "${upstream}" != none ] && [ "${upstream}" != "$(git -C "${REPO_DIR}" rev-parse --short HEAD)" ]; then
    warnc "HEAD differs from upstream ${upstream} as of the last fetch (git pull?)"
  fi
  dirty="$(git -C "${REPO_DIR}" status --porcelain --untracked-files=no | wc -l | tr -d ' ')"
  if [ "${dirty}" -gt 0 ]; then warnc "${dirty} modified tracked files (manifest commit will not match)"; else pass "working tree clean"; fi
else
  fail "not a git checkout: ${REPO_DIR}"
fi
if [ -d "${REPO_DIR}/src/products" ]; then pass "new pipeline layout (src/products)"; else fail "src/products missing (old checkout?)"; fi
if grep -q 'output_root' "${REPO_DIR}/config.yaml" 2>/dev/null; then pass "config.yaml has local_storage.output_root"; else fail "config.yaml lacks output_root (old config?)"; fi
if grep -q "${GBIF_SNAPSHOT}" "${REPO_DIR}/config.yaml" 2>/dev/null; then pass "config.yaml uses snapshot ${GBIF_SNAPSHOT}"; else warnc "config.yaml does not mention snapshot ${GBIF_SNAPSHOT}"; fi
if [ -w "${REPO_DIR}/outputs" ]; then pass "repo outputs/ writable"; else fail "repo outputs/ not writable"; fi

head_ "AWS"
if arn="$(aws sts get-caller-identity --query Arn --output text 2>/dev/null)"; then
  pass "credentials valid (${arn##*/})"
  if aws s3 ls "s3://${S3_BUCKET}/" >/dev/null 2>&1; then pass "list s3://${S3_BUCKET}/"; else fail "cannot list s3://${S3_BUCKET}/"; fi
else
  warnc "no valid AWS credentials (needed for sync_data_from_s3.sh and publish_outputs.sh only)"
fi
if aws s3 ls "s3://gbif-open-data-ap-southeast-2/occurrence/${GBIF_SNAPSHOT}/occurrence.parquet/000001" \
     --no-sign-request --region ap-southeast-2 >/dev/null 2>&1; then
  pass "GBIF snapshot ${GBIF_SNAPSHOT} reachable (anonymous)"
else
  fail "GBIF snapshot ${GBIF_SNAPSHOT} not reachable"
fi
if curl -sfI "https://data.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/items.parquet" >/dev/null; then
  pass "GWL_FCS30D items.parquet reachable"
else
  fail "GWL_FCS30D items.parquet not reachable"
fi

head_ "Disk and data (${DATA_DIR})"
if [ -d "${DATA_DIR}" ]; then
  free_gb="$(df -Pk "${DATA_DIR}" | awk 'NR==2{print int($4/1048576)}')"
  if [ "${free_gb}" -ge "${MIN_FREE_GB}" ]; then pass "${free_gb} GB free"; else warnc "${free_gb} GB free (< ${MIN_FREE_GB} GB recommended)"; fi
else
  fail "DATA_DIR missing"
fi
for f in wetlands_data/cog/wetlands_global_cog.tif ecoregion_data/resolve_ecoregion_2017.tif; do
  if [ -s "${DATA_DIR}/${f}" ]; then pass "${f} ($(du -h "${DATA_DIR}/${f}" | cut -f1))"; else fail "${f} missing"; fi
done
# Proximity COG for sensitivity_2020 (workstation only, not in S3). Its declared nodata must be
# none or 255 (sensitivity.proximity_nodata_value); the product refuses anything else.
prox="$(config_value local_storage.wetland_sensitivity_proximity_cog_path)"
prox="${prox:-${DATA_DIR}/wetlands_data/cog/wetlands_sensitivity_proximity_px3_cog.tif}"
prox_nodata_expected="$(config_value sensitivity.proximity_nodata_value)"
prox_nodata_expected="${prox_nodata_expected:-255}"
if [ -s "${prox}" ]; then
  pass "proximity COG $(basename "${prox}") ($(du -h "${prox}" | cut -f1))"
  if info="$(run_gdalinfo "${prox}" 2>&1)"; then
    nodata="$(printf '%s\n' "${info}" | sed -n 's/.*NoData Value=\([^ ]*\).*/\1/p' | head -n 1)"
    case "${nodata:-None}" in
      None|"${prox_nodata_expected}"|"${prox_nodata_expected}.0"|"${prox_nodata_expected}.0e+00")
        pass "proximity COG nodata=${nodata:-None} (expected None or ${prox_nodata_expected})" ;;
      *) warnc "proximity COG declares nodata=${nodata}; sensitivity_2020 expects None or ${prox_nodata_expected} and will refuse it (rebuild with prepare_wetland_sensitivity_cog.py)" ;;
    esac
  else
    warnc "could not run gdalinfo on ${prox} (no host gdalinfo and no ${IMAGE_TAG} image): nodata unchecked"
  fi
else
  fail "proximity COG missing: ${prox} (local_storage.wetland_sensitivity_proximity_cog_path)"
fi
# D15: coastal-filled ecoregion raster (built by the ecoregion-fill stage; default 2 px).
filled="ecoregion_data/resolve_ecoregion_2017_filled_2px.tif"
if [ -s "${DATA_DIR}/${filled}" ]; then
  pass "${filled} ($(du -h "${DATA_DIR}/${filled}" | cut -f1))"
else
  warnc "${filled} not built yet (run_detached.sh -- --only ecoregion-fill)"
fi
gwl="${DATA_DIR}/wetlands_data/GWL_FCS30D"
if [ -d "${gwl}" ]; then
  years=0; tifs=0
  for y in $(seq 2000 2022); do
    n="$(find "${gwl}/${y}" -name '*.tif' 2>/dev/null | wc -l | tr -d ' ')"
    [ "${n}" -gt 0 ] && years=$((years + 1)) && tifs=$((tifs + n))
  done
  vrts="$(find "${gwl}/vrt" -name 'gwl_fcs30d_*.vrt' 2>/dev/null | wc -l | tr -d ' ')"
  msg="GWL_FCS30D: ${years}/23 years with tiles (${tifs} tifs, expect 957/year), ${vrts} VRTs, $(du -sh "${gwl}" 2>/dev/null | cut -f1)"
  if [ "${years}" -eq 23 ] && [ "${vrts}" -eq 23 ] && [ "${tifs}" -ge $((23 * 957)) ]; then
    pass "${msg}"; gwl_complete=true
  else
    warnc "${msg} (run_detached.sh -- --only gwl-prepare)"; gwl_complete=false
  fi
else
  warnc "GWL_FCS30D not downloaded yet (${gwl})"; gwl_complete=false
fi
if [ "${gwl_complete}" = false ] && [ -d "${DATA_DIR}" ]; then
  # ~83 GB for 2000-2022 plus the GBIF pass intermediates while the download is incomplete.
  if [ "${free_gb}" -ge "${GWL_MIN_FREE_GB}" ]; then
    pass "${free_gb} GB free >= ${GWL_MIN_FREE_GB} GB for the GWL_FCS30D download"
  else
    fail "${free_gb} GB free < ${GWL_MIN_FREE_GB} GB needed to finish the GWL_FCS30D download (~83 GB)"
  fi
fi
# Runs use the calling user's uid; files left by earlier root-run containers would block writes.
root_owned="$(find "${DATA_DIR}/logs" "${DATA_DIR}/intermediate" "${DATA_DIR}/ecoregion_subsets" \
               "${DATA_DIR}/wetlands_data/GWL_FCS30D" "${REPO_DIR}/outputs" \
               -maxdepth 2 ! -user "$(id -u)" 2>/dev/null | head -n 5)"
if [ -n "${root_owned}" ]; then
  warnc "paths not owned by $(id -un) (fix: sudo chown -R \$(id -u):\$(id -g) <path>): ${root_owned//$'\n'/ }"
else
  pass "data/output dirs owned by $(id -un)"
fi
if [ -f "${DATA_DIR}/logs/pipeline.log" ] && [ ! -w "${DATA_DIR}/logs/pipeline.log" ]; then
  fail "${DATA_DIR}/logs/pipeline.log not writable"
fi

printf '\nSummary: %d PASS, %d WARN, %d FAIL\n' "${N_PASS}" "${N_WARN}" "${N_FAIL}"
[ "${N_FAIL}" -eq 0 ]
