# Global Wetland Biodiversity Analysis - Project Plan

## Project Status

**Status**: ✅ **LOCAL-FIRST PIPELINE IMPLEMENTED**

Current implementation supports:
- Local wetlands tile staging and COG reuse/rebuild
- Local ecoregion raster usage
- Direct GBIF reads from public AWS bucket (`occurrence/2024-12-01/`)
- GBIF quality filters including coordinate uncertainty `< 500m`
- Local partition summary persistence with explicit existing-partition behavior (`overwrite` or `skip`)
- Local yearly aggregation outputs and logs
- Separate raster-only wetland pixel count output by ecoregion

## Project Overview

This project analyzes global biodiversity patterns in wetlands by intersecting GBIF occurrence data (2000-2024) with the Zhang et al. (2023) global wetlands dataset and Resolve terrestrial ecoregions.

Goal:
- Identify which observations occur in wetland classes
- Summarize species-level and species-by-ecoregion wetland use globally, split by year
- Quantify wetland pixel availability by wetland class in each ecoregion

## Tech Stack

### Execution Platform
- Local Linux workstation (Ubuntu LTS) via SSH terminal
- Docker for reproducible runtime
- VS Code terminal for setup, execution, and monitoring
- GitHub as transfer path from local development machine to processing workstation (`push` then `pull`)

### Data Sources
- GBIF occurrence partitions from public S3 (`gbif-open-data-ap-southeast-2`)
- Wetlands GeoTIFF tiles synced locally from project data bucket
- Resolve ecoregion COG synced locally from project data bucket

### Python Libraries
- `pandas`, `numpy`, `pyarrow`
- `rasterio`
- `boto3` + unsigned S3 access for GBIF partition discovery
- `loguru`, `psutil`, `pyyaml`

## Data Layout (Local)

Root directory:
- `$HOME/gbif_global_wetlands`

Expected structure:
- `$HOME/gbif_global_wetlands/gbif-global-wetlands`
- `$HOME/gbif_global_wetlands/data/wetlands_data`
- `$HOME/gbif_global_wetlands/data/ecoregion_data`
- `$HOME/gbif_global_wetlands/data/intermediate/gbif_summaries`
- `$HOME/gbif_global_wetlands/data/outputs`
- `$HOME/gbif_global_wetlands/data/logs`
- `$HOME/gbif_global_wetlands/data/tmp`

## Analysis Workflow

1. **Wetlands COG Stage** (`src/prepare_wetlands_cog.py`)
- Reads local wetland tiles
- Builds VRT + COG only when needed
- Reuses existing COG when `processing.wetlands_cog.rebuild: false`

2. **GBIF Processing Stage** (`src/process_gbif.py`)
- Lists GBIF partitions from public bucket with unsigned S3 access
- Reads GBIF parquet partitions directly from public S3
- Applies configured filters (year range, taxonomy constraints, coordinate uncertainty `< 500m`)
- Samples local wetlands and ecoregion rasters
- Saves partition summaries locally only, grouped by species + ecoregion + year

3. **Aggregation Stage** (`src/generate_outputs.py`)
- Reads local partition summary files
- Aggregates by species + ecoregion + year
- Writes one final output file per year locally

4. **Raster Pixel Count Stage** (`src/generate_wetland_pixel_counts.py`)
- Reads local wetlands and ecoregion rasters only (no GBIF dependency)
- Counts wetland-class pixels (classes 180-187) by ecoregion
- Writes `wetland_pixel_count.csv` locally

## Configuration Principles

- `config.yaml` paths point to local storage under `$HOME/gbif_global_wetlands/data`
- Path values in `config.yaml` may use environment variables (e.g., `${HOME}`), and are expanded at runtime
- Pipeline and setup commands should run as the target user account so `$HOME` resolves to the correct workstation path
- `rebuild: false` preserves existing COG unless explicit rebuild is needed
- `existing_partition_behavior: overwrite|skip` controls whether existing partition summaries are replaced or resumed
- GBIF source remains public S3; no project S3 writes

## Migration/Verification Workflow

1. Install tools + runtime dependencies
2. Clone repo into `$HOME/gbif_global_wetlands/gbif-global-wetlands`
3. Sync `wetlands_data` and `ecoregion_data` from project bucket to local data dir
4. Create empty local `intermediate/gbif_summaries`
5. Build Docker image
6. Verify setup with smoke checks:
- command/tool availability
- AWS auth (for sync only)
- GBIF anonymous access
- local raster readability
- COG stage skip behavior

## Operational Guardrails

- Keep all intermediate/output/log writes local
- Avoid COG rebuild unless source wetlands tiles change
- Adjust `parallel_workers` and sampling/aggregation chunk sizes based on observed RAM and IO behavior
- Use `tmux` + local logs for long-running monitoring

## Next Steps

1. Run environment + data verification scripts on target workstation
2. Execute limited-partition smoke run
3. After verification passes, proceed with planned feature additions and performance tuning
