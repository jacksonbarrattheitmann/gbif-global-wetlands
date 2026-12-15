#!/usr/bin/env bash
# Quick environment check for the Docker workflow (workstation or dev Mac).
# Builds the image if missing (or with --build). For a full go/no-go report on the
# workstation use remote_preflight.sh.
set -euo pipefail
# shellcheck source=scripts/local/_common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

BUILD=false
[ "${1:-}" = "--build" ] && BUILD=true

in_image() {
  # shellcheck disable=SC2046  # docker_net_args yields one token or nothing
  docker run --rm $(docker_net_args) --user "$(id -u):$(id -g)" -e "HOME=${HOME}" \
    -v "${DATA_DIR}:${DATA_DIR}:ro" \
    -v "${REPO_DIR}:${REPO_DIR}:ro" \
    -v "${REPO_DIR}/outputs:${REPO_DIR}/outputs" \
    -w "${REPO_DIR}" "${IMAGE_TAG}" "$@"
}

echo "[1/7] Required host commands"
for cmd in git docker aws python3 rsync; do
  command -v "${cmd}" >/dev/null || die "missing command: ${cmd}"
done
for cmd in gdalinfo gdalbuildvrt; do
  command -v "${cmd}" >/dev/null || echo "  note: host ${cmd} not found (fine: GDAL runs inside the image)"
done
docker info >/dev/null 2>&1 || die "docker daemon not reachable (docker group? re-login after usermod)"

echo "[2/7] Docker image ${IMAGE_TAG}"
if [ "${BUILD}" = true ] || ! docker image inspect "${IMAGE_TAG}" >/dev/null 2>&1; then
  (cd "${REPO_DIR}" && docker build -t "${IMAGE_TAG}" .)
fi
docker image inspect -f '  {{.Id}} created {{.Created}}' "${IMAGE_TAG}"

echo "[3/7] AWS identity (needed only for the private project bucket: sync/publish)"
if aws sts get-caller-identity --query Arn --output text >/dev/null 2>&1; then
  echo "  OK"
else
  echo "  WARNING: no valid AWS credentials (aws sso login / aws configure)"
fi

echo "[4/7] Public GBIF snapshot ${GBIF_SNAPSHOT} (anonymous)"
aws s3 ls "s3://gbif-open-data-ap-southeast-2/occurrence/${GBIF_SNAPSHOT}/occurrence.parquet/" \
  --no-sign-request --region ap-southeast-2 | head -n 3
echo "      GWL_FCS30D index (anonymous HTTPS)"
curl -sfI "https://data.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/items.parquet" | head -n 1

echo "[5/7] GDAL tools, ZSTD and rasterio inside the image"
in_image bash -c '
  set -e
  gdalinfo --version
  gdalbuildvrt --help >/dev/null 2>&1 || gdalbuildvrt --help-general >/dev/null
  command -v gdal_translate gdal_proximity.py >/dev/null
  gdal_proximity.py --help >/dev/null
  /usr/bin/python3 -c "from osgeo import gdal; assert \"ZSTD\" in gdal.GetDriverByName(\"GTiff\").GetMetadataItem(\"DMD_CREATIONOPTIONLIST\"); print(\"GTiff ZSTD: yes\")"
  python3 -c "import rasterio, pyarrow, pandas, geopandas; print(\"rasterio\", rasterio.__version__, \"GDAL\", rasterio.__gdal_version__, \"pandas\", pandas.__version__, \"pyarrow\", pyarrow.__version__)"
'

echo "[6/7] Local raster data under ${DATA_DIR}"
for f in wetlands_data/cog/wetlands_global_cog.tif ecoregion_data/resolve_ecoregion_2017.tif; do
  in_image gdalinfo "${DATA_DIR}/${f}" >/dev/null || die "cannot read ${DATA_DIR}/${f}"
  echo "  OK ${f}"
done
if [ -f "${DATA_DIR}/wetlands_data/cog/wetlands_sensitivity_proximity_px3_cog.tif" ]; then
  echo "  OK wetlands_data/cog/wetlands_sensitivity_proximity_px3_cog.tif"
else
  echo "  WARNING: proximity COG missing (needed by sensitivity_2020; built by --only sensitivity-cog stage)"
fi

echo "[7/7] Write access to repo outputs/ (host and container user)"
mkdir -p "${REPO_DIR}/outputs"
probe=".write_probe_$$"
touch "${REPO_DIR}/outputs/${probe}" || die "host cannot write ${REPO_DIR}/outputs"
rm -f "${REPO_DIR}/outputs/${probe}"
in_image bash -c "touch '${REPO_DIR}/outputs/${probe}' && rm -f '${REPO_DIR}/outputs/${probe}'" \
  || die "container user cannot write ${REPO_DIR}/outputs"
echo "  OK"

echo "Setup verification complete."
