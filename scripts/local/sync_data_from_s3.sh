#!/usr/bin/env bash
# Pull input data from the project bucket into DATA_DIR and create the data layout.
# Outputs and logs are NOT synced by default (the repo outputs/ tree is the source of
# truth, D5); use --with-outputs / --with-logs to fetch history.
set -euo pipefail
# shellcheck source=scripts/local/_common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

SOURCE_BUCKET="${SOURCE_BUCKET:-${S3_BUCKET}}"
AWS_REGION="${AWS_REGION:-ap-southeast-2}"
WITH_OUTPUTS=false
WITH_LOGS=false
PRODUCTS=(main_2020 sensitivity_2020 annual_gwl_fcs30d ecoregion_point_export uncertainty_bins)

while [ $# -gt 0 ]; do
  case "$1" in
    --with-outputs) WITH_OUTPUTS=true; shift ;;
    --with-logs) WITH_LOGS=true; shift ;;
    -h|--help)
      echo "Usage: $(basename "$0") [--with-outputs] [--with-logs]   (DATA_DIR=${DATA_DIR})"
      exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

echo "Sync source: s3://${SOURCE_BUCKET}"
echo "Destination: ${DATA_DIR}"

mkdir -p \
  "${DATA_DIR}/wetlands_data/cog" \
  "${DATA_DIR}/wetlands_data/GWL_FCS30D/vrt" \
  "${DATA_DIR}/ecoregion_data" \
  "${DATA_DIR}/ecoregion_subsets/points" \
  "${DATA_DIR}/ecoregion_subsets/wetlands" \
  "${DATA_DIR}/outputs" \
  "${DATA_DIR}/logs/runs" \
  "${DATA_DIR}/tmp"
for p in "${PRODUCTS[@]}"; do
  mkdir -p "${DATA_DIR}/intermediate/${p}"
done

echo "[1/3] Sync wetlands data (GWL_FCS30D is downloaded by prepare_gwl_fcs30d.py, not synced)"
aws s3 sync \
  "s3://${SOURCE_BUCKET}/wetlands_data/" \
  "${DATA_DIR}/wetlands_data/" \
  --exclude "GWL_FCS30D/*" \
  --region "${AWS_REGION}" \
  --no-progress

echo "[2/3] Sync ecoregion data"
aws s3 sync \
  "s3://${SOURCE_BUCKET}/ecoregion_data/" \
  "${DATA_DIR}/ecoregion_data/" \
  --region "${AWS_REGION}" \
  --no-progress

if [ "${WITH_OUTPUTS}" = true ]; then
  echo "[opt] Sync published outputs -> ${DATA_DIR}/outputs"
  aws s3 sync "s3://${SOURCE_BUCKET}/outputs/" "${DATA_DIR}/outputs/" --region "${AWS_REGION}" --no-progress
fi
if [ "${WITH_LOGS}" = true ]; then
  echo "[opt] Sync logs -> ${DATA_DIR}/logs"
  aws s3 sync "s3://${SOURCE_BUCKET}/logs/" "${DATA_DIR}/logs/" --region "${AWS_REGION}" --no-progress
fi

echo "[3/3] Validate key files"
if [ ! -f "${DATA_DIR}/wetlands_data/cog/wetlands_global_cog.tif" ]; then
  die "missing wetlands COG after sync: ${DATA_DIR}/wetlands_data/cog/wetlands_global_cog.tif"
fi
if [ ! -f "${DATA_DIR}/ecoregion_data/resolve_ecoregion_2017.tif" ]; then
  die "missing ecoregion raster after sync: ${DATA_DIR}/ecoregion_data/resolve_ecoregion_2017.tif"
fi
if [ ! -f "${DATA_DIR}/wetlands_data/cog/wetlands_sensitivity_proximity_px3_cog.tif" ]; then
  warn "proximity COG not present (it is not in S3; it exists only on the workstation)"
fi

echo "Data sync complete."
