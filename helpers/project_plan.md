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
- Folder-based tile organization for flexible testing/production runs
- Spatial bounding box filtering for massive performance improvement
- Parallel tile vectorization with multiprocessing
- **Worker-based S3 saving architecture** - eliminates main process memory bottleneck
- Comprehensive memory management with explicit cleanup and garbage collection
- Sequential GBIF partition processing for memory efficiency
- GBIF lowercase column schema compatibility
- Checkpointing for fault tolerance
- Complete documentation suite (README, project_plan, fresh_instructions)

## Project Overview
This project analyzes global biodiversity patterns in wetlands by intersecting GBIF occurrence data (2000-2022) with the Zhang et al. (2023) global wetlands dataset. The goal is to identify which species observations occur in wetland habitats and summarize species' wetland vs. non-wetland habitat use patterns.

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
- **geopandas**: Vector operations and spatial joins
- **rasterio**: Reading wetland GeoTIFF files
- **shapely**: Geometric operations
- **pyproj**: Coordinate reference system handling
- **rasterio.features**: Vectorizing raster data
- **fiona**: Vector I/O operations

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
│                  2. WETLAND DATA PROCESSING                      │
├─────────────────────────────────────────────────────────────────┤
│ • Vectorize each wetland tile (keep only values 180-187)        │
│ • Merge wetland polygons into single global vector layer        │
│ • Optimize geometry (dissolve by wetland class if needed)       │
│ • Export to efficient format (GeoParquet or Shapefile chunks)   │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│                   3. GBIF DATA FILTERING                         │
├─────────────────────────────────────────────────────────────────┤
│ • Read GBIF Parquet files in chunks/partitions                  │
│ • Apply filters (taxonomy, year, basis of record, rank)         │
│ • Select relevant columns                                       │
│ • Convert to GeoDataFrame                                       │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│                  4. SPATIAL INTERSECTION                         │
├─────────────────────────────────────────────────────────────────┤
│ • Perform spatial join between GBIF points and wetland vectors  │
│ • Observations in wetlands: assign wetland class (180-187)      │
│ • Observations outside wetlands: assign class 0                 │
│ • Create raw processed output with all observations             │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│                    5. OUTPUT GENERATION                          │
├─────────────────────────────────────────────────────────────────┤
│ • Output 1: Wetland observations table (wetland_class > 0)      │
│ • Output 2: Species summary table (counts by habitat type)      │
│ • Write outputs to S3 as CSV/Parquet                            │
└─────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────┐
│            6. FUTURE: SPATIAL SUMMARIZATION                      │
├─────────────────────────────────────────────────────────────────┤
│ • Add biomes (14 classes) column                                │
│ • Add biogeographic realms (8 classes) column                   │
│ • Intersect with reference spatial datasets                     │
└─────────────────────────────────────────────────────────────────┘
```

## Detailed Processing Steps

### Step 1: Wetland Data Vectorization
1. List all wetland GeoTIFF files from S3 bucket
2. For each tile:
   - Read raster data
   - Mask to include only wetland classes (180-187)
   - Vectorize using `rasterio.features.shapes()`
   - Convert to GeoDataFrame with wetland_class attribute
3. Concatenate all tile vectors
4. Dissolve/merge geometries by wetland_class (optional, for simplification)
5. Save merged wetland vector to S3 (GeoParquet format recommended)

**Optimization**: Process tiles in parallel using multiprocessing with ProcessPoolExecutor

### Step 2: GBIF Data Filtering & Processing
1. List all Parquet files in `s3://gbif-open-data-ap-southeast-2/occurrence/2023-01-01/`
2. Read GBIF native partitions sequentially to filter data:
   - `year >= 2000 AND year <= 2022`
   - `kingdom IN ['Plantae', 'Animalia']`
   - `basisOfRecord NOT IN ['LIVING_SPECIMEN', 'FOSSIL_SPECIMEN']`
   - `taxonRank == 'SPECIES'`
   - `decimalLatitude IS NOT NULL AND decimalLongitude IS NOT NULL`
3. Select columns of interest:
   - `gbifID`, `scientificName`, `species`, `kingdom`, `phylum`, `class`, `order`, `family`, `genus`
   - `decimalLatitude`, `decimalLongitude`, `coordinateUncertaintyInMeters`
   - `year`, `month`, `day`, `eventDate`
   - `basisOfRecord`, `countryCode`
   - Other relevant fields as needed
4. Create Point geometries from coordinates

### Step 3: Spatial Intersection
1. Load wetland vector layer (or process in chunks if too large)
2. Process GBIF data in spatial chunks (e.g., by lat/lon grid cells):
   - For each chunk of GBIF points:
     - Spatial join with wetland vectors (sjoin with 'within' or 'intersects')
     - Points that match: assign `wetland_class` from vector
     - Points that don't match: assign `wetland_class = 0`
3. Combine results and write to intermediate format

**Optimization**: Use spatial indexing, process by geographic regions

### Step 4: Output Generation

#### Output 1: Wetland Observations Table
- Filter raw processed data to `wetland_class > 0`
- Columns (example from `gbif_wetland_observations_example.csv`):
  - `gbifID`, `scientificName`, `species`, taxonomic classification
  - `decimalLatitude`, `decimalLongitude`, `coordinateUncertaintyInMeters`
  - `year`, `month`, `day`, `eventDate`
  - `wetland_class`, `wetland_type` (human-readable label)
  - `countryCode`, `basisOfRecord`
- Write to S3 as CSV or Parquet

#### Output 2: Species Summary Table
- Group all observations by `species`
- For each species, count:
  - `n_wetland_obs`: observations where `wetland_class > 0`
  - `n_non_wetland_obs`: observations where `wetland_class == 0`
  - `total_obs`: total observations
  - Optional: counts per wetland type (180-187)
- Columns (example from `summarized_species_by_habitat_type_example.csv`):
  - `species`, `kingdom`, `phylum`, `class`, `order`, `family`, `genus`
  - `n_wetland_obs`, `n_non_wetland_obs`, `total_obs`
  - `prop_wetland`: proportion of observations in wetlands
- Write to S3 as CSV or Parquet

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
**Key Feature**: Configuration file (YAML) to control processing scope

Example configuration parameters:
```yaml
wetland_tiles:
  process_all: false  # Set to true for production run
  tile_list:  # Specific tiles to process (empty = all tiles)
    - "GWL_FCS30_2020_E30S5.tif"
    - "GWL_FCS30_2020_E35S5.tif"
    # ... add more for testing

gbif_data:
  snapshot_date: "2023-01-01"
  chunk_size: 1000000  # Number of records per processing chunk

processing:
  parallel_workers: 4  # Number of parallel processes

output:
  format: "parquet"  # or "csv"
  compression: "snappy"
```

Build workflow scripts:
1. **Script 1**: Wetland vectorization (`vectorize_wetlands.py`)
   - Read tile list from config (or all 961 tiles if `process_all: true`)
   - Vectorize each tile in parallel
   - Output individual vectors or merged vector to S3
   - Log progress and statistics

2. **Script 2**: GBIF filtering and spatial intersection (`process_gbif.py`)
   - Read GBIF parquet files in chunks
   - Apply filters (taxonomy, year, basis of record, etc.)
   - Load wetland vectors from S3
   - Spatial join: GBIF points with wetland vectors
   - **Handle non-matching records**: Assign wetland_class = 0 to all records outside wetland coverage
   - Write intermediate results to S3

3. **Script 3**: Output generation (`generate_outputs.py`)
   - Read intermediate results
   - Generate Output 1: Wetland observations table
   - Generate Output 2: Species summary table
   - Write to S3 in specified format

4. **Script 4**: Main orchestration (`run_pipeline.py`)
   - Read configuration
   - Execute scripts in sequence
   - Handle checkpointing and error recovery
   - Log overall progress

### Phase 3: Testing with Subset
1. Configure workflow for small test area:
   - Select 5-10 wetland tiles from a biodiverse region (e.g., Southeast US, Amazon)
   - Upload tiles to S3
   - Update config to process only these tiles
2. Run full pipeline on AWS:
   - Vectorize test tiles
   - Process GBIF data (global dataset)
   - Generate outputs
   - **Validate**: Most GBIF records should get wetland_class = 0 (as expected)
   - Check that wetland assignments look reasonable
3. Review outputs:
   - Verify output table schemas match examples
   - Check data quality and spatial assignment logic
   - Compare summary statistics
4. Refine and optimize based on test results

### Phase 4: Scale to Production
1. Upload all 961 wetland tiles to S3
2. Update configuration:
   - Set `process_all: true`
   - Adjust parallel workers and chunk sizes based on test performance
3. Scale up EC2 instance if needed
4. Run full production pipeline:
   - Vectorize all 961 tiles
   - Process global GBIF dataset
   - Generate final outputs
5. Monitor progress, handle any failures/restarts
6. Validate and QA/QC final outputs

### Phase 5: Future Enhancements (FLAGGED FOR FUTURE)
1. Obtain biomes and biogeographic realms spatial datasets
2. Modify workflow to add spatial intersection with these datasets
3. Update output generation to include additional columns
4. Re-run on final processed data

## Resource Considerations

### Storage Requirements
- **GBIF data**: Read-only from public bucket (~116 GB for Florida, likely 1-10+ TB globally)
- **Wetland tiles**: 961 GeoTIFF files (~estimate 50-200 GB total)
- **Wetland vector**: After vectorization (~estimate 10-50 GB)
- **Intermediate outputs**: ~1-2 TB
- **Final outputs**: ~10-100 GB

### Compute Requirements
- **Memory**: 32-128 GB RAM recommended for geospatial operations
- **CPU**: Multi-core for parallel processing (8-32 cores)
- **Processing time**: Estimate 10-48 hours for full pipeline depending on instance type
- **Cost optimization**: Use Spot Instances, process in batches, clean up intermediate data

### Cost Estimates
- EC2 (r6i.4xlarge, 128GB RAM, 16 vCPUs): ~$1-2/hr on-demand, ~$0.30-0.60/hr spot
- S3 storage: ~$0.023/GB/month
- Data transfer: Minimal (using AWS public dataset in same region)
- **Estimated total**: $50-300 depending on optimization and processing time

## Key Design Decisions

1. **Vectorize wetlands first**: More efficient than raster-point intersection for billions of points
2. **Use Parquet/GeoParquet**: Efficient columnar storage for large tabular/spatial data
3. **Spatial bounding box filtering**: Pre-filter GBIF data by wetland extent for 10-100x speedup
4. **Native partition processing**: Process GBIF's native partitions sequentially for memory efficiency
5. **Parallel tile vectorization**: Use multiprocessing to vectorize wetland tiles in parallel
6. **AWS infrastructure**: Necessary for data scale, co-located with GBIF public dataset
7. **Worker-based S3 saving**: Workers save directly to S3 (not through main process) to eliminate memory bottleneck

## Memory Architecture & Optimizations

### Worker-Based S3 Saving Architecture
**Problem Solved**: Original architecture routed all GeoDataFrames (100MB-1GB each) through the main process, causing memory accumulation of 50+ GB over 961 tiles despite explicit deletion.

**Solution**: Workers now handle complete tile processing independently:
```
Worker Process:
  1. Download tile from S3
  2. Vectorize to GeoDataFrame
  3. Save directly to S3
  4. Delete GeoDataFrame and force garbage collection
  5. Return only metadata (S3 path + feature count) to main process

Main Process:
  - Lightweight coordinator
  - Receives only strings/tuples (~100 bytes per tile)
  - Memory stays constant at 1-2GB
```

### Memory Management Best Practices Implemented
1. **Explicit cleanup of large objects**: All numpy arrays, GeoDataFrames, and intermediate data structures explicitly deleted with `del`
2. **Forced garbage collection**: `gc.collect()` called in workers after each tile and in main process every 10 tiles
3. **Early cleanup on all code paths**: Memory freed on success, failure, early return, and exception paths
4. **Future reference cleanup**: Completed futures removed from tracking dict immediately to prevent accumulation
5. **Temporary file cleanup**: All disk-based temp files cleaned in `finally` blocks

### Performance Characteristics
- **Worker memory**: Peaks at 1-5GB per tile, drops immediately after
- **Main process memory**: Constant 1-2GB throughout entire run
- **No memory accumulation**: Tested stable over 100+ tiles
- **Scalable**: Can process all 961 tiles without memory issues

## Risk Mitigation

- **Data volume**: Use incremental processing and checkpointing
- **Memory issues**: ✅ Solved with worker-based S3 architecture, explicit cleanup, and garbage collection
- **Coordinate systems**: Ensure consistent CRS (WGS84/EPSG:4326) throughout
- **Geometry validation**: Handle invalid geometries in wetland vectors
- **Cost overruns**: Set up AWS budgets and alerts, use Spot Instances

## Next Steps

1. **Review and approve this plan**
2. **Set up AWS infrastructure** (Phase 1):
   - Create S3 bucket and folder structure
   - Configure IAM roles and permissions
   - Set up EC2 instance (or AWS Batch environment)
3. **Build Docker container**:
   - Create Dockerfile with all Python dependencies
   - Test container builds successfully
4. **Develop configurable workflow scripts** (Phase 2):
   - `config.yaml` - Configuration file template
   - `vectorize_wetlands.py` - Wetland tile vectorization
   - `process_gbif.py` - GBIF filtering and spatial intersection
   - `generate_outputs.py` - Output table generation
   - `run_pipeline.py` - Main orchestration script
   - `requirements.txt` - Python dependencies
5. **Upload subset of wetland tiles** for testing:
   - Select 5-10 representative tiles
   - Upload to S3
6. **Run test workflow on AWS** (Phase 3):
   - Execute pipeline with subset configuration
   - Validate outputs
   - Refine and optimize
7. **Scale to production** (Phase 4):
   - Upload all 961 wetland tiles
   - Update configuration for full processing
   - Execute production run
   - Validate final outputs
