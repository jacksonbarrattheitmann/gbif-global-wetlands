#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${ROOT_DIR:-$HOME/gbif_global_wetlands}"
REPO_DIR="${REPO_DIR:-${ROOT_DIR}/gbif-global-wetlands}"
DATA_DIR="${DATA_DIR:-${ROOT_DIR}/data}"
IMAGE_TAG="${IMAGE_TAG:-gbif-wetlands}"

echo "[1/6] Check required commands"
for cmd in git docker aws python3 gdalinfo gdalbuildvrt gdal_translate gdal_proximity.py tmux; do
  command -v "$cmd" >/dev/null || { echo "Missing command: $cmd"; exit 1; }
done
docker info >/dev/null

echo "[2/6] Verify AWS auth (for private bucket sync only)"
aws sts get-caller-identity >/dev/null

echo "[3/6] Verify public GBIF bucket access"
aws s3 ls s3://gbif-open-data-ap-southeast-2/occurrence/2024-12-01/ --no-sign-request | head -n 5

echo "[4/6] Verify local raster data"
gdalinfo "${DATA_DIR}/wetlands_data/cog/wetlands_global_cog.tif" >/dev/null
gdalinfo "${DATA_DIR}/ecoregion_data/resolve_ecoregion_2017.tif" >/dev/null

echo "[5/6] Build Docker image"
cd "${REPO_DIR}"
docker build -t "${IMAGE_TAG}" .

echo "[6/6] Smoke-check wetlands stage should skip COG rebuild (rebuild=false)"
docker run --rm \
  -e "HOME=${HOME}" \
  -v "${DATA_DIR}:${DATA_DIR}" \
  -v "${REPO_DIR}/config.yaml:/app/config.yaml" \
  "${IMAGE_TAG}" \
  python3 src/prepare_wetlands_cog.py --config config.yaml

echo "Setup verification complete."
