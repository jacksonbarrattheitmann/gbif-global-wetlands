#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${ROOT_DIR:-$HOME/gbif_global_wetlands}"
DATA_DIR="${DATA_DIR:-${ROOT_DIR}/data}"
SOURCE_BUCKET="${SOURCE_BUCKET:-csdr-gbif-global-wetlands}"
AWS_REGION="${AWS_REGION:-ap-southeast-2}"

echo "Sync source: s3://${SOURCE_BUCKET}"
echo "Destination: ${DATA_DIR}"

mkdir -p \
  "${DATA_DIR}/wetlands_data" \
  "${DATA_DIR}/ecoregion_data" \
  "${DATA_DIR}/intermediate/gbif_summaries" \
  "${DATA_DIR}/outputs" \
  "${DATA_DIR}/logs" \
  "${DATA_DIR}/tmp"

echo "[1/4] Sync wetlands data"
aws s3 sync \
  "s3://${SOURCE_BUCKET}/wetlands_data/" \
  "${DATA_DIR}/wetlands_data/" \
  --region "${AWS_REGION}" \
  --no-progress

echo "[2/4] Sync ecoregion data"
aws s3 sync \
  "s3://${SOURCE_BUCKET}/ecoregion_data/" \
  "${DATA_DIR}/ecoregion_data/" \
  --region "${AWS_REGION}" \
  --no-progress

echo "[3/4] Sync prior outputs/logs (optional history)"
aws s3 sync \
  "s3://${SOURCE_BUCKET}/outputs/" \
  "${DATA_DIR}/outputs/" \
  --region "${AWS_REGION}" \
  --no-progress || true
aws s3 sync \
  "s3://${SOURCE_BUCKET}/logs/" \
  "${DATA_DIR}/logs/" \
  --region "${AWS_REGION}" \
  --no-progress || true

echo "[4/4] Validate key files"
if [ ! -f "${DATA_DIR}/wetlands_data/cog/wetlands_global_cog.tif" ]; then
  echo "Missing wetlands COG after sync: ${DATA_DIR}/wetlands_data/cog/wetlands_global_cog.tif"
  exit 1
fi
if [ ! -f "${DATA_DIR}/ecoregion_data/resolve_ecoregion_2017.tif" ]; then
  echo "Missing ecoregion COG after sync: ${DATA_DIR}/ecoregion_data/resolve_ecoregion_2017.tif"
  exit 1
fi

echo "Data sync complete."
