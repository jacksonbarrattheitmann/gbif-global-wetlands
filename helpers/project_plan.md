# Global Wetland Biodiversity Analysis - Project Plan

## Project Status

**Status**: ✅ **PIPELINE COMPLETE AND OPERATIONAL**

All phases (1-4) have been implemented and tested:
- ✅ Phase 1: AWS Infrastructure Setup
- ✅ Phase 2: Pipeline Development
- ✅ Phase 3: Testing with Subset
- ✅ Phase 4: Production Deployment (ready)
- 🔲 Phase 5: Additional Spatial Layers (future enhancement)

**Key Implementations**:
- GDAL-based wetland mosaic pipeline that produces a single Cloud-Optimized GeoTIFF (COG)
- Local caching strategy for wetland tiles with resumable downloads and rebuild toggles
- Chunked raster sampling of GBIF partitions with configurable batching to cap memory use
- Dual raster sampling (wetlands + Resolve ecoregions) to support species-by-ecoregion wetland summaries
- Per-partition species summaries persisted to both local storage and S3 for easy resume/skip logic
- Deterministic global aggregation that streams partition summaries in batches to limit RAM pressure
- Comprehensive logging of memory usage and runtime checkpoints across every stage
- Documentation-driven configuration (config.yaml, README, project_plan) kept in sync with implementation

## Project Overview
This project analyzes global biodiversity patterns in wetlands by intersecting GBIF occurrence data (2000-2022) with the Zhang et al. (2023) global wetlands dataset and Resolve terrestrial ecoregions. The goal is to identify which species observations occur in wetland habitats, contextualise them by ecoregion, and summarize species' wetland vs. non-wetland habitat use patterns.

## Tech Stack

### Cloud Infrastructure
- **AWS S3**: Data storage for input data and outputs
- **AWS EC2** or **AWS Batch**: Compute resources for data processing
  - Consider using Spot Instances for cost optimization
  - Memory-optimized instances (r6i or r7i family) for geospatial processing
- **AWS Athena** (optional): For querying processed Parquet files

### Programming & Environment
- **Python 3.10+**: Primary programming language
- **Docker**: For reproducible environment and AWS Batch compatibility
- **Git/GitHub**: Version control

## Python Libraries

### Geospatial Processing
- **rasterio**: Reading/sampling wetland rasters and producing the final COG
- **GDAL utilities** (`gdalbuildvrt`, `gdal_translate`): Mosaic construction and COG translation
- **numpy**: Efficient numerical operations during raster sampling
- **pyproj**: Coordinate reference system handling (validation only)
- **geopandas** *(optional)*: Only needed for diagnostic vector work; no longer in the core pipeline

### Data Processing
- **pandas**: Tabular data manipulation
- **pyarrow** / **fastparquet**: Parquet file handling (for GBIF data)
- **numpy**: Numerical operations

### AWS Integration
- **boto3**: AWS SDK for Python (S3 operations)
- **awswrangler** (aws-data-wrangler): Simplified AWS data operations
- **s3fs**: S3 filesystem interface

### Utilities
- **tqdm**: Progress bars
- **pyyaml**: Configuration file handling
- **loguru** or **logging**: Logging and monitoring

## Data Sources

### GBIF Occurrence Data
- **Source**: `s3://gbif-open-data-ap-southeast-2/occurrence/2023-01-01/`
- **Format**: Geoparquet (monthly snapshot)
- **Filters to Apply**:
  - Taxonomic kingdom: Plants (Plantae) and Animals (Animalia)
  - Year: 2000-2022
  - Basis of Record: Exclude LIVING_SPECIMEN and FOSSIL_SPECIMEN
  - Taxonomic Rank: species level only (taxonRank == 'SPECIES')
  - Spatial: Must have valid coordinates (decimalLatitude, decimalLongitude)

### Wetland Data
- **Source**: Zhang et al. (2023) - User will upload to S3
- **Format**: GeoTIFF, 961 tiles (5°×5° grid), 30m resolution
- **Classes**:
  - 0: Non-wetland
  - 180: Permanent water
  - 181: Swamp
  - 182: Marsh
  - 183: Flooded flat
  - 184: Saline wetland
  - 185: Mangrove forest
  - 186: Salt marsh
  - 187: Tidal flat

### Ecoregion Data
- **Source**: Resolve Ecoregions (2017 release) - hosted in project S3 bucket
- **Format**: Single Cloud-Optimized GeoTIFF (`ecoregion_data/resolve_ecoregion_2017.tif`)
- **Value range**: Integer IDs 0-846 representing unique terrestrial ecoregions
- **Notes**: Nodata values are mapped to configurable fallback (default -1) during sampling

## Analysis Workflow Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                      1. DATA PREPARATION                         │
├─────────────────────────────────────────────────────────────────┤
│ • Download/access wetland GeoTIFF tiles from S3                 │
│ • Access GBIF Parquet data from public bucket                   │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│              1. WETLAND RASTER PREPARATION                       │
├─────────────────────────────────────────────────────────────────┤
│ • Enumerate tiles from S3 and cache locally                      │
│ • Build global VRT and translate to Cloud Optimized GeoTIFF      │
│ • Upload COG back to S3 for reuse                                │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│             2. GBIF PARTITION FILTERING                          │
├─────────────────────────────────────────────────────────────────┤
│ • Stream parquet partitions from GBIF public bucket              │
│ • Apply filters (taxonomy, year, basis, coordinates)             │
│ • Restrict to COG bounding box                                   │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│    3. RASTER SAMPLING & PARTITION SUMMARIES                      │
├─────────────────────────────────────────────────────────────────┤
│ • Sample wetlands + ecoregion COGs at GBIF coordinates (chunked) │
│ • Build per-species, per-ecoregion counts for each wetland class │
│ • Persist summaries locally and to s3://.../gbif_summaries/      │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│               4. GLOBAL AGGREGATION                              │
├─────────────────────────────────────────────────────────────────┤
│ • Stream partition summaries in batches                          │
│ • Sum class counts into global species+ecoregion statistics      │
│ • Export final CSV + analytics to outputs/                       │
└─────────────────────────────────────────────────────────────────┘
```

## Detailed Processing Steps

### Step 1: Wetland Raster Preparation
1. Enumerate all wetland GeoTIFF tiles from `s3://{bucket}/wetlands_data/`.
2. Download tiles concurrently to the configured local cache, skipping existing files unless `processing.wetlands_cog.rebuild` is true.
3. Write an input list for GDAL and execute `gdalbuildvrt` to stitch the rasters into a global VRT without loading all pixels into memory.
4. Execute `gdal_translate -of COG` with compression, block size, and overview parameters pulled from `config.yaml` to produce the reusable wetlands COG.
5. Upload the final COG to S3 and keep the local copy for GBIF sampling.

**Optimization**: GDAL streaming keeps peak memory under ~12 GB even for the full mosaic, assuming tiles are processed serially during translation.

### Step 2: GBIF Partition Filtering
1. Stream GBIF partitions directly from the public bucket using anonymous access.
2. Apply field-level filters (years, kingdoms, basis of record, taxon rank, coordinate validity) immediately after loading to shrink the working set.
3. Discard points outside the COG bounding box (with buffer) to avoid unnecessary raster sampling.
4. Retain only the columns required for downstream summaries (taxonomy + location).

### Step 3: Raster Sampling & Partition Summaries
1. Sample the wetlands and ecoregion COGs for each record in batches (`gbif.sampling.chunk_size`) to bind memory usage (~6 GB at default settings).
2. Replace nodata with the configured fallback values (wetland fallback class and ecoregion fallback value) so all observations receive deterministic assignments.
3. Generate per-species, per-ecoregion counts for each wetland raster class (`class_0`, `class_180`, ... `class_187`) plus totals.
4. Execute partition sampling concurrently using `processing.gbif_processing.parallel_workers` threads.
5. Persist each partition summary locally **and** to `s3://{bucket}/intermediate/gbif_summaries/`, enabling restart/skip semantics.

### Step 4: Global Aggregation
1. Stream partition summaries in batches (`processing.aggregation.chunk_size`) to keep RAM under ~8 GB.
2. Sum numeric columns by species and ecoregion to build global summaries.
3. Calculate helper metrics (`wetland_observations`, `wetland_fraction`) and export the final CSV/Parquet to the outputs directory.

## Implementation Strategy

**Approach**: Cloud-first development with all testing and processing on AWS from the start. The workflow will be built with configuration parameters to enable testing with subsets of data (e.g., a few wetland tiles) before scaling to full global processing.

**Key Benefit of Configurable Approach**: Testing with a subset of wetland tiles (e.g., 5-10 tiles) while processing the full global GBIF dataset will simulate the real-world scenario where most GBIF records will NOT intersect with wetlands. This ensures the workflow correctly handles:
- Records that fall within wetland tiles (assign wetland_class 180-187)
- Records that fall outside wetland coverage (assign wetland_class = 0)
- Proper spatial indexing and performance optimization for large-scale joins

This approach validates the entire pipeline logic before committing to the full production run.

### Phase 1: AWS Infrastructure Setup
1. Create S3 bucket structure:
   - `s3://[project-bucket]/wetland-tiles/raw/` - Raw GeoTIFF files (961 tiles)
   - `s3://[project-bucket]/wetland-tiles/vectors/` - Vectorized wetland outputs
   - `s3://[project-bucket]/intermediate/` - Intermediate processing outputs
   - `s3://[project-bucket]/outputs/` - Final CSV/Parquet outputs
   - `s3://[project-bucket]/logs/` - Processing logs
2. Set up IAM roles and permissions:
   - Read access to GBIF public bucket
   - Read/write access to project bucket
3. Create Docker container with all dependencies
4. Set up EC2 instance or AWS Batch:
   - Memory-optimized instance (r6i/r7i family)
   - Start with r6i.2xlarge (64GB RAM, 8 vCPUs) for testing
   - Scale to r6i.4xlarge+ (128GB+ RAM) for production
   - Configure Spot Instance support for cost optimization
5. Upload initial subset of wetland tiles to S3 (e.g., 5-10 tiles for testing)

### Phase 2: Build Configurable Workflow
**Key Feature**: Single source of truth `config.yaml` controls local caches, S3 paths, rebuild toggles, sampling batch sizes, and aggregation behaviour. Example (abridged):
```yaml
s3:
  wetland_tiles_raw: "wetlands_data/"
  wetland_cog: "wetlands_data/cog/"
  ecoregion_cog: "ecoregion_data/resolve_ecoregion_2017.tif"
  gbif_summaries: "intermediate/gbif_summaries/"

local_storage:
  wetlands_tile_dir: "./local_data/wetlands_tiles"
  wetlands_cog_path: "./local_data/wetlands_global_cog.tif"
  ecoregion_cog_path: "./local_data/resolve_ecoregion_2017.tif"
  gbif_summary_dir: "./local_data/gbif_partition_summaries"

gbif:
  filters:
    year_min: 2000
    year_max: 2022
  sampling:
    chunk_size: 50000
    fallback_class: 0

processing:
  wetlands_cog:
    rebuild: false
  gbif_processing:
    skip_existing: true
  aggregation:
    chunk_size: 250

ecoregion:
  enabled: true
  fallback_value: -1
```

Build workflow scripts:
1. **Script 1**: Wetland COG preparation (`prepare_wetlands_cog.py`)
2. **Script 2**: GBIF raster sampling & per-partition summaries (`process_gbif.py`)
3. **Script 3**: Global aggregation (`generate_outputs.py`)
4. **Script 4**: Main orchestration (`run_pipeline.py`)

### Phase 3: Testing with Subset
1. Configure workflow for small test area:
   - Select 5-10 wetland tiles from a biodiverse region (e.g., Southeast US, Amazon)
   - Upload tiles to S3
   - Update config to process only these tiles
2. Run full pipeline on AWS:
   - Build the wetlands COG (fast with subset)
   - Process GBIF partitions, confirm runtime and memory budgets
   - Verify partition summaries saved locally and to S3
3. Review outputs:
   - Spot-check sampled values versus the COG
   - Validate class distributions (`class_0` dominance, wetland classes present where expected)
4. Refine and optimize based on test results

### Phase 4: Scale to Production
1. Upload all 961 wetland tiles to S3
2. Update configuration:
   - Set `process_all: true`
   - Adjust parallel workers and chunk sizes based on test performance
3. Scale up EC2 instance if needed
4. Run full production pipeline:
   - Build the full COG once (can be reused in reruns)
   - Process all GBIF partitions to generate per-partition summaries
   - Aggregate into the global species CSV
5. Monitor progress, handle any failures/restarts
6. Validate and QA/QC final outputs

### Phase 5: Future Enhancements (FLAGGED FOR FUTURE)
1. Obtain biomes and biogeographic realms spatial datasets
2. Modify workflow to add spatial intersection with these datasets
3. Update output generation to include additional columns
4. Re-run on final processed data

## Resource Considerations

### Storage Requirements
- **GBIF data**: Read-only from public bucket (~1-10+ TB globally, no local persistence)
- **Wetland tiles**: 961 GeoTIFF files (~50-200 GB total) cached locally as needed
- **Wetland COG**: Single compressed GeoTIFF (~80-150 GB depending on compression/overviews)
- **Partition summaries**: ~2000 Parquet/CSV files totalling 50-150 GB (class counts only)
- **Final outputs**: Single CSV/Parquet (<1 GB) + optional analytics

### Compute Requirements
- **Memory**:
  - Stage 1 (COG build): ~12 GB peak (GDAL streaming)
  - Stage 2 (partition sampling): ~6-8 GB per worker at default chunk size
  - Stage 3 (aggregation): ~8 GB when batching 250 partition files
- **CPU**: Multi-core recommended (8-16 vCPUs) – more cores reduce GBIF partition time
- **Processing time**: Estimate 8-30 hours for full pipeline depending on instance type and concurrency
- **Cost optimization**: Use Spot Instances, tune chunk sizes to hardware, clean up intermediary S3 data after validation

### Cost Estimates
- EC2 (r6i.4xlarge, 128 GB RAM, 16 vCPUs): ~$1-2/hr on-demand, ~$0.30-0.60/hr Spot
- Smaller test runs succeed on r6i.2xlarge (64 GB, 8 vCPUs) at ~$0.15-0.30/hr Spot
- S3 storage: ~$0.023/GB/month (COG + summaries dominate ongoing storage)
- Data transfer: Minimal (processing within ap-southeast-2)
- **Estimated total**: $40-200 depending on runtime, concurrency, and Spot availability

## Key Design Decisions

1. **Single wetlands COG**: Sampling a raster is faster and more memory efficient than handling massive vector geometries.
2. **Per-partition species summaries**: Writing compact summaries per GBIF partition keeps memory flat and enables resumability.
3. **Chunked raster sampling**: Configurable batch sizes cap RAM usage while exploiting sequential read performance.
4. **Dual persistence (local + S3)**: Partition outputs are stored both locally and in S3 to guard against instance failures.
5. **Config-driven execution**: All knobs (chunk sizes, rebuild flags, formats) live in YAML, supporting seamless test → prod promotion.
6. **GDAL-based mosaicking**: Using `gdalbuildvrt`/`gdal_translate` avoids Python-level memory blowups during COG creation.

## Memory Architecture & Optimizations

### Stage 1 – Wetlands COG
- **Peak RAM**: ~12 GB while GDAL streams tiles into the output dataset.
- **Key tactics**: Stream tiles via `gdalbuildvrt`, translate with tiling/compression, remove temp lists once finished.
- **Local I/O**: Tiles cached on disk; VRT + COG reused between runs. Rebuild toggle prevents redundant work.

### Stage 2 – GBIF Partition Sampling
- **Peak RAM**: ~6-8 GB per worker using the default 50k sampling batch.
- **Key tactics**:
  - Immediately drop unused columns post-filter.
  - Replace nodata values during sampling to avoid mixed dtypes.
  - Force `gc.collect()` after every partition to release pandas/numpy buffers.
  - Optional `max_partitions` cap for smoke testing on small subsets.

### Stage 3 – Global Aggregation
- **Peak RAM**: ~8 GB when loading 250 partition summaries at a time.
- **Key tactics**:
  - Batch partition files according to `aggregation.chunk_size`.
  - Clean up intermediate DataFrames promptly.
  - Persist final CSV and keep local copy for validation.

## Risk Mitigation

- **Wetlands COG size**: Use compression + overviews; rebuild only when tile inputs change.
- **Partition reprocessing**: Skip logic avoids re-sampling completed partitions; keep local + S3 copies.
- **Memory pressure**: Tune sampling/aggregation chunk sizes to available RAM; monitor loguru memory output.
- **GDAL availability**: Docker image pre-installs GDAL CLI utilities; scripts emit actionable errors if missing.
- **Cost overruns**: Prefer Spot instances, tear down once final CSV validated, clean intermediate S3 data.

## Next Steps

1. **Review and approve this plan**
2. **Set up AWS infrastructure** (Phase 1):
   - Create S3 bucket and folder structure
   - Configure IAM roles and permissions
   - Set up EC2 instance (or AWS Batch environment)
3. **Build Docker container**:
   - Create Dockerfile with all Python dependencies
   - Test container builds successfully
4. **Finalize configurable workflow scripts** (Phase 2):
   - `prepare_wetlands_cog.py` - Wetland mosaic + COG publication
   - `process_gbif.py` - GBIF filtering, raster sampling, per-partition summaries
   - `generate_outputs.py` - Global aggregation from partition summaries
   - `run_pipeline.py` - Orchestration with step skipping/logging
   - `config.yaml` / `requirements.txt` - Updated to reflect new pipeline
5. **Upload subset of wetland tiles** for testing and cache locally
6. **Run test workflow on AWS** (Phase 3):
   - Execute pipeline with subset configuration
   - Validate partition summaries and final CSV
   - Tune chunk sizes / concurrency for target hardware
7. **Scale to production** (Phase 4):
   - Upload all 961 wetland tiles
   - Rebuild global COG (once)
   - Process all GBIF partitions + aggregate final output
   - Validate and archive intermediate outputs as needed
