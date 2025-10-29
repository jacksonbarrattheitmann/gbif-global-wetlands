# Use official Python image with geospatial libraries
FROM ghcr.io/osgeo/gdal:ubuntu-small-latest

# Set working directory
WORKDIR /app

# Install Python and pip
RUN apt-get update && apt-get install -y \
    python3-pip \
    python3-dev \
    git \
    && rm -rf /var/lib/apt/lists/*

# Upgrade pip
RUN pip3 install --upgrade pip setuptools wheel

# Copy requirements file
COPY requirements.txt .

# Install Python dependencies
RUN pip3 install -r requirements.txt

# Copy application code
COPY src/ ./src/
COPY config.yaml .

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR
ENV CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff,.parquet"

# Default command
CMD ["python3", "src/run_pipeline.py", "--config", "config.yaml"]
