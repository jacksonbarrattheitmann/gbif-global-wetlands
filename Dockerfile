# GBIF Global Wetlands analysis pipeline (revision 2026, decision D11)
#
# Base: official GDAL image (Ubuntu 24.04, Python 3.12). GDAL is built with ZSTD, which the
# GWL_FCS30D annual tiles require. The GDAL CLI tools (gdalinfo, gdal_translate,
# gdalbuildvrt, gdal_proximity.py) come from the base image; gdal_proximity.py runs on the
# system python3 (/usr/bin/python3 + system osgeo bindings), untouched by the app venv.
#
# The application Python environment lives in /opt/venv. rasterio is compiled from source
# against the image's libgdal (--no-binary rasterio), so rasterio and the CLI tools use the
# same GDAL build. Everything else installs from wheels. A two-stage build keeps compilers
# out of the runtime image.
#
# Code: the image contains a snapshot of src/ and config.yaml under /app, but the run
# scripts (scripts/local/run_detached.sh, smoke_test_pipeline.sh) bind-mount the repository
# checkout at its host path and run the code from there, so config, git commit and outputs/
# all come from the checkout. Rebuild only when Dockerfile or requirements.txt change.

ARG GDAL_IMAGE=ghcr.io/osgeo/gdal:ubuntu-small-3.11.5

# ---------------------------------------------------------------------------------------
FROM ${GDAL_IMAGE} AS builder

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# apt runs downloads as the unprivileged _apt user; Docker >= 29 mounts /etc/resolv.conf as
# mode 0640 (+ACL for the container user only), so _apt cannot resolve hosts and apt reports
# "Temporary failure resolving". Run apt's sandbox as root inside the build.
ARG APT_OPTS="-o APT::Sandbox::User=root"
RUN apt-get ${APT_OPTS} update \
    && apt-get ${APT_OPTS} install -y --no-install-recommends \
        python3-venv \
        python3-dev \
        build-essential \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --upgrade pip setuptools wheel

COPY requirements.txt /tmp/requirements.txt
RUN GDAL_CONFIG=/usr/bin/gdal-config \
    /opt/venv/bin/pip install --no-binary rasterio -r /tmp/requirements.txt

# Fail the build early if rasterio is not linked to the image GDAL or ZSTD is missing.
RUN /opt/venv/bin/python -c "import rasterio, subprocess; v = rasterio.__gdal_version__; cli = subprocess.check_output(['gdal-config', '--version'], text=True).strip(); print('rasterio GDAL', v, 'CLI GDAL', cli); assert v == cli, (v, cli)" \
    && gdalinfo --formats >/dev/null \
    && gdal-config --formats >/dev/null \
    && /usr/bin/python3 -c "from osgeo import gdal; d = gdal.GetDriverByName('GTiff'); assert 'ZSTD' in d.GetMetadataItem('DMD_CREATIONOPTIONLIST'), 'GTiff without ZSTD'; print('GTiff ZSTD ok')"

# ---------------------------------------------------------------------------------------
FROM ${GDAL_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive

# git: lets the pipeline record the commit of the mounted checkout in run manifests.
ARG APT_OPTS="-o APT::Sandbox::User=root"
RUN apt-get ${APT_OPTS} update \
    && apt-get ${APT_OPTS} install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'

COPY --from=builder /opt/venv /opt/venv

# GDAL_NUM_THREADS=2: the pipeline already runs many worker processes; ALL_CPUS per
# process oversubscribes the CPUs (override per run with -e GDAL_NUM_THREADS=...).
ENV PATH="/opt/venv/bin:${PATH}" \
    VIRTUAL_ENV=/opt/venv \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR \
    CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff,.parquet,.vrt" \
    GDAL_CACHEMAX=2048 \
    GDAL_NUM_THREADS=2 \
    XDG_CACHE_HOME=/tmp/.cache \
    MPLCONFIGDIR=/tmp/.matplotlib

WORKDIR /app
COPY src/ ./src/
COPY config.yaml .

CMD ["python3", "src/run_pipeline.py", "--config", "config.yaml"]
