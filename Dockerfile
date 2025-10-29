# Dockerfile for GBIF Global Wetlands Analysis Pipeline
# Uses standard Python image with GDAL installed from system packages

FROM python:3.11-slim-bullseye

# Set working directory
WORKDIR /app

# Install system dependencies including GDAL and build tools
RUN apt-get update && apt-get install -y \
    gdal-bin \
    libgdal-dev \
    libspatialindex-dev \
    gcc \
    g++ \
    git \
    && rm -rf /var/lib/apt/lists/*

# Set GDAL environment variables
ENV GDAL_CONFIG=/usr/bin/gdal-config
ENV CPLUS_INCLUDE_PATH=/usr/include/gdal
ENV C_INCLUDE_PATH=/usr/include/gdal

# Upgrade pip
RUN pip install --upgrade pip setuptools wheel

# Install numpy first (required for GDAL)
RUN pip install numpy>=1.24.0

# Install GDAL Python bindings matching system GDAL version
# Use --no-build-isolation to avoid setuptools issues
RUN pip install --no-build-isolation GDAL==$(gdal-config --version)

# Copy requirements file
COPY requirements.txt .

# Install Python dependencies
RUN pip install -r requirements.txt

# Copy application code
COPY src/ ./src/
COPY config.yaml .

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR
ENV CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff,.parquet"

# Default command
CMD ["python3", "src/run_pipeline.py", "--config", "config.yaml"]
