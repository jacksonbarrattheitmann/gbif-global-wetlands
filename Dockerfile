# Dockerfile for GBIF Global Wetlands Analysis Pipeline
# Uses Ubuntu with system-installed Python and GDAL for maximum reliability

FROM ubuntu:22.04

# Prevent interactive prompts during build
ENV DEBIAN_FRONTEND=noninteractive

# Set working directory
WORKDIR /app

# Install Python and all geospatial dependencies from Ubuntu packages
RUN apt-get update && apt-get install -y \
    python3 \
    python3-pip \
    python3-numpy \
    python3-gdal \
    python3-rasterio \
    python3-fiona \
    python3-shapely \
    python3-geopandas \
    python3-dev \
    gdal-bin \
    libgdal-dev \
    libspatialindex-dev \
    gcc \
    g++ \
    git \
    && rm -rf /var/lib/apt/lists/*

# Upgrade pip
RUN pip3 install --upgrade pip

# Upgrade numexpr and bottleneck to fix version warnings
RUN pip3 install --upgrade numexpr>=2.8.4 bottleneck>=1.3.6

# Copy requirements file
COPY requirements.txt .

# Install Python dependencies
# Skip packages installed from apt (rasterio, fiona, shapely, geopandas, gdal)
# Also skip comment lines and empty lines
RUN grep -v "^#\|^rasterio\|^fiona\|^shapely\|^geopandas\|^GDAL\|^gdal\|^$" requirements.txt > requirements_filtered.txt && \
    pip3 install --no-cache-dir -r requirements_filtered.txt

# Copy application code
COPY src/ ./src/
COPY config.yaml .

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR
ENV CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff,.parquet"

# Default command
CMD ["python3", "src/run_pipeline.py", "--config", "config.yaml"]
