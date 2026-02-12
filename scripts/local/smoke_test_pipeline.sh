#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${ROOT_DIR:-$HOME/gbif_global_wetlands}"
REPO_DIR="${REPO_DIR:-${ROOT_DIR}/gbif-global-wetlands}"
DATA_DIR="${DATA_DIR:-${ROOT_DIR}/data}"
IMAGE_TAG="${IMAGE_TAG:-gbif-wetlands}"
SMOKE_PARTITIONS="${SMOKE_PARTITIONS:-2}"
SMOKE_WORKERS="${SMOKE_WORKERS:-4}"
SMOKE_EXISTING_PARTITION_BEHAVIOR="${SMOKE_EXISTING_PARTITION_BEHAVIOR:-overwrite}"
SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR="${SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR:-${SMOKE_EXISTING_PARTITION_BEHAVIOR}}"
SMOKE_WETLAND_PIXEL_MAX_WINDOWS="${SMOKE_WETLAND_PIXEL_MAX_WINDOWS:-6}"
SMOKE_BUILD_IMAGE="${SMOKE_BUILD_IMAGE:-true}"
TMP_CONFIG="${TMP_CONFIG:-${REPO_DIR}/config.smoke.yaml}"

cd "${REPO_DIR}"
cp config.yaml "${TMP_CONFIG}"

# Keep existing COG and limit GBIF scope for smoke test.
case "${SMOKE_EXISTING_PARTITION_BEHAVIOR}" in
  overwrite|skip) ;;
  *)
    echo "Invalid SMOKE_EXISTING_PARTITION_BEHAVIOR='${SMOKE_EXISTING_PARTITION_BEHAVIOR}'. Use 'overwrite' or 'skip'."
    exit 1
    ;;
esac

case "${SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR}" in
  overwrite|skip) ;;
  *)
    echo "Invalid SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR='${SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR}'. Use 'overwrite' or 'skip'."
    exit 1
    ;;
esac

if [ "${SMOKE_EXISTING_PARTITION_BEHAVIOR}" = "overwrite" ]; then
  LEGACY_SKIP_EXISTING="false"
else
  LEGACY_SKIP_EXISTING="true"
fi

if [ "${SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR}" = "overwrite" ]; then
  LEGACY_SENSITIVITY_SKIP_EXISTING="false"
else
  LEGACY_SENSITIVITY_SKIP_EXISTING="true"
fi

TMP_CONFIG_EDIT="${TMP_CONFIG}.tmp"
awk \
  -v smoke_partitions="${SMOKE_PARTITIONS}" \
  -v smoke_workers="${SMOKE_WORKERS}" \
  -v main_behavior="${SMOKE_EXISTING_PARTITION_BEHAVIOR}" \
  -v sensitivity_behavior="${SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR}" \
  -v legacy_main="${LEGACY_SKIP_EXISTING}" \
  -v legacy_sensitivity="${LEGACY_SENSITIVITY_SKIP_EXISTING}" '
BEGIN {
  section = "";
}
{
  if ($0 ~ /^  gbif_processing:/) {
    section = "main";
    print $0;
    next;
  }
  if ($0 ~ /^  gbif_sensitivity_processing:/) {
    section = "sensitivity";
    print $0;
    next;
  }
  if ($0 ~ /^  [^[:space:]]/) {
    section = "";
  }

  if (section != "" && $0 ~ /^    max_partitions:/) {
    print "    max_partitions: " smoke_partitions;
    next;
  }
  if (section != "" && $0 ~ /^    parallel_workers:/) {
    print "    parallel_workers: " smoke_workers;
    next;
  }
  if (section == "main" && $0 ~ /^    existing_partition_behavior:/) {
    print "    existing_partition_behavior: \"" main_behavior "\"";
    next;
  }
  if (section == "sensitivity" && $0 ~ /^    existing_partition_behavior:/) {
    print "    existing_partition_behavior: \"" sensitivity_behavior "\"";
    next;
  }
  if (section == "main" && $0 ~ /^    skip_existing:/) {
    print "    skip_existing: " legacy_main;
    next;
  }
  if (section == "sensitivity" && $0 ~ /^    skip_existing:/) {
    print "    skip_existing: " legacy_sensitivity;
    next;
  }

  print $0;
}
' "${TMP_CONFIG}" > "${TMP_CONFIG_EDIT}"
mv "${TMP_CONFIG_EDIT}" "${TMP_CONFIG}"

trap 'rm -f "${TMP_CONFIG}"' EXIT

echo "Smoke test partition behavior: ${SMOKE_EXISTING_PARTITION_BEHAVIOR}"
echo "Smoke test sensitivity partition behavior: ${SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR}"
echo "Smoke test wetland pixel max windows: ${SMOKE_WETLAND_PIXEL_MAX_WINDOWS}"
echo "Effective GBIF processing config in ${TMP_CONFIG}:"
grep -nE 'gbif_processing|gbif_sensitivity_processing|existing_partition_behavior|skip_existing|max_partitions|parallel_workers' "${TMP_CONFIG}"

if [ "${SMOKE_BUILD_IMAGE}" = "true" ]; then
  echo "Building Docker image: ${IMAGE_TAG}"
  docker build -t "${IMAGE_TAG}" .
fi

docker run --rm \
  -e "HOME=${HOME}" \
  -e "GBIF_EXISTING_PARTITION_BEHAVIOR=${SMOKE_EXISTING_PARTITION_BEHAVIOR}" \
  -e "GBIF_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR=${SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR}" \
  -v "${DATA_DIR}:${DATA_DIR}" \
  -v "${TMP_CONFIG}:/app/config.yaml" \
  "${IMAGE_TAG}" \
  python3 src/run_pipeline.py --config config.yaml

SUMMARY_OUTPUT_COUNT=$(find "${DATA_DIR}/intermediate/gbif_summaries" -maxdepth 1 -type f -name 'gbif_partition_summary_*' | wc -l | tr -d ' ')
if [ "${SUMMARY_OUTPUT_COUNT}" -eq 0 ]; then
  echo "Smoke test failed: no partition summary files found in ${DATA_DIR}/intermediate/gbif_summaries"
  exit 1
fi

YEARLY_OUTPUT_COUNT=$(find "${DATA_DIR}/outputs" -maxdepth 1 -type f -name 'species_wetland_counts_*.csv' | wc -l | tr -d ' ')
if [ "${YEARLY_OUTPUT_COUNT}" -eq 0 ]; then
  echo "Smoke test failed: no yearly output files found in ${DATA_DIR}/outputs"
  exit 1
fi

echo "Running raster-only wetland pixel count analysis"
docker run --rm \
  -e "HOME=${HOME}" \
  -e "GBIF_EXISTING_PARTITION_BEHAVIOR=${SMOKE_EXISTING_PARTITION_BEHAVIOR}" \
  -e "GBIF_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR=${SMOKE_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR}" \
  -v "${DATA_DIR}:${DATA_DIR}" \
  -v "${TMP_CONFIG}:/app/config.yaml" \
  "${IMAGE_TAG}" \
  python3 src/generate_wetland_pixel_counts.py --config config.yaml --max-windows "${SMOKE_WETLAND_PIXEL_MAX_WINDOWS}"

if [ ! -f "${DATA_DIR}/outputs/wetland_pixel_count.csv" ]; then
  echo "Smoke test failed: missing ${DATA_DIR}/outputs/wetland_pixel_count.csv"
  exit 1
fi

echo "Smoke test complete with max_partitions=${SMOKE_PARTITIONS}."
