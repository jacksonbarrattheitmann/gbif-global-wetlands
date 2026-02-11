#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${ROOT_DIR:-$HOME/gbif_global_wetlands}"
REPO_DIR="${REPO_DIR:-${ROOT_DIR}/gbif-global-wetlands}"
DATA_DIR="${DATA_DIR:-${ROOT_DIR}/data}"
IMAGE_TAG="${IMAGE_TAG:-gbif-wetlands}"
SMOKE_PARTITIONS="${SMOKE_PARTITIONS:-2}"
SMOKE_WORKERS="${SMOKE_WORKERS:-4}"
SMOKE_EXISTING_PARTITION_BEHAVIOR="${SMOKE_EXISTING_PARTITION_BEHAVIOR:-overwrite}"
SMOKE_WETLAND_PIXEL_MAX_WINDOWS="${SMOKE_WETLAND_PIXEL_MAX_WINDOWS:-6}"
SMOKE_BUILD_IMAGE="${SMOKE_BUILD_IMAGE:-true}"
TMP_CONFIG="${TMP_CONFIG:-${REPO_DIR}/config.smoke.yaml}"

cd "${REPO_DIR}"
cp config.yaml "${TMP_CONFIG}"

# Keep existing COG and limit GBIF scope for smoke test.
sed -i "s/^    max_partitions: .*/    max_partitions: ${SMOKE_PARTITIONS}/" "${TMP_CONFIG}"
sed -i "s/^    parallel_workers: .*/    parallel_workers: ${SMOKE_WORKERS}/" "${TMP_CONFIG}"

case "${SMOKE_EXISTING_PARTITION_BEHAVIOR}" in
  overwrite|skip) ;;
  *)
    echo "Invalid SMOKE_EXISTING_PARTITION_BEHAVIOR='${SMOKE_EXISTING_PARTITION_BEHAVIOR}'. Use 'overwrite' or 'skip'."
    exit 1
    ;;
esac

if [ "${SMOKE_EXISTING_PARTITION_BEHAVIOR}" = "overwrite" ]; then
  LEGACY_SKIP_EXISTING="false"
else
  LEGACY_SKIP_EXISTING="true"
fi

# Keep behavior deterministic across both new and legacy code paths.
if grep -q '^    existing_partition_behavior:' "${TMP_CONFIG}"; then
  sed -i "s/^    existing_partition_behavior: .*/    existing_partition_behavior: \"${SMOKE_EXISTING_PARTITION_BEHAVIOR}\"/" "${TMP_CONFIG}"
else
  sed -i "/^    parallel_workers:/a\\    existing_partition_behavior: \"${SMOKE_EXISTING_PARTITION_BEHAVIOR}\"" "${TMP_CONFIG}"
fi

if grep -q '^    skip_existing:' "${TMP_CONFIG}"; then
  sed -i "s/^    skip_existing: .*/    skip_existing: ${LEGACY_SKIP_EXISTING}/" "${TMP_CONFIG}"
else
  sed -i "/^    existing_partition_behavior:/a\\    skip_existing: ${LEGACY_SKIP_EXISTING}" "${TMP_CONFIG}"
fi

trap 'rm -f "${TMP_CONFIG}"' EXIT

echo "Smoke test partition behavior: ${SMOKE_EXISTING_PARTITION_BEHAVIOR}"
echo "Smoke test wetland pixel max windows: ${SMOKE_WETLAND_PIXEL_MAX_WINDOWS}"
echo "Effective GBIF processing config in ${TMP_CONFIG}:"
grep -nE 'existing_partition_behavior|skip_existing|max_partitions|parallel_workers' "${TMP_CONFIG}"

if [ "${SMOKE_BUILD_IMAGE}" = "true" ]; then
  echo "Building Docker image: ${IMAGE_TAG}"
  docker build -t "${IMAGE_TAG}" .
fi

docker run --rm \
  -e "HOME=${HOME}" \
  -e "GBIF_EXISTING_PARTITION_BEHAVIOR=${SMOKE_EXISTING_PARTITION_BEHAVIOR}" \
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
  -v "${DATA_DIR}:${DATA_DIR}" \
  -v "${TMP_CONFIG}:/app/config.yaml" \
  "${IMAGE_TAG}" \
  python3 src/generate_wetland_pixel_counts.py --config config.yaml --max-windows "${SMOKE_WETLAND_PIXEL_MAX_WINDOWS}"

if [ ! -f "${DATA_DIR}/outputs/wetland_pixel_count.csv" ]; then
  echo "Smoke test failed: missing ${DATA_DIR}/outputs/wetland_pixel_count.csv"
  exit 1
fi

echo "Smoke test complete with max_partitions=${SMOKE_PARTITIONS}."
