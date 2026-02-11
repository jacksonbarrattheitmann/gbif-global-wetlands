#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${ROOT_DIR:-$HOME/gbif_global_wetlands}"
REPO_DIR="${REPO_DIR:-${ROOT_DIR}/gbif-global-wetlands}"
DATA_DIR="${DATA_DIR:-${ROOT_DIR}/data}"
IMAGE_TAG="${IMAGE_TAG:-gbif-wetlands}"
SMOKE_PARTITIONS="${SMOKE_PARTITIONS:-2}"
SMOKE_WORKERS="${SMOKE_WORKERS:-4}"
TMP_CONFIG="${TMP_CONFIG:-${REPO_DIR}/config.smoke.yaml}"

cd "${REPO_DIR}"
cp config.yaml "${TMP_CONFIG}"

# Keep existing COG and limit GBIF scope for smoke test.
sed -i "s/^    max_partitions: .*/    max_partitions: ${SMOKE_PARTITIONS}/" "${TMP_CONFIG}"
sed -i "s/^    parallel_workers: .*/    parallel_workers: ${SMOKE_WORKERS}/" "${TMP_CONFIG}"

trap 'rm -f "${TMP_CONFIG}"' EXIT

docker run --rm \
  -e "HOME=${HOME}" \
  -v "${DATA_DIR}:${DATA_DIR}" \
  -v "${TMP_CONFIG}:/app/config.yaml" \
  "${IMAGE_TAG}" \
  python3 src/run_pipeline.py --config config.yaml

echo "Smoke test complete with max_partitions=${SMOKE_PARTITIONS}."
