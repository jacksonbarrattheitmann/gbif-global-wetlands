# GBIF Global Wetlands Biodiversity Analysis

This project analyzes global biodiversity patterns in wetlands by intersecting GBIF occurrence data (2000-2022) with the Zhang et al. (2023) global wetlands dataset.

## Project Overview

**Goal**: Identify which species observations occur in wetland habitats and summarize species' wetland vs. non-wetland habitat use patterns globally.

**Data Sources**:
- **GBIF**: Global occurrence data from AWS public bucket (`s3://gbif-open-data-ap-southeast-2/occurrence/2023-01-01/`)
- **Wetlands**: Zhang et al. (2023) global wetlands dataset (961 GeoTIFF tiles, 30m resolution)

**Outputs**:
1. **Wetland Observations Table**: All GBIF observations that fall within wetlands (wetland_class 180-187)
2. **Species Summary Table**: Per-species counts of observations in wetland vs. non-wetland habitats

## Repository Structure

```
gbif-global-wetlands/
├── README.md                     # This file
├── config.yaml                   # Pipeline configuration
├── requirements.txt              # Python dependencies
├── Dockerfile                    # Docker container definition
├── QUICKSTART.md                 # Step-by-step execution guide
├── PRODUCTION_RUN.md             # Production deployment guide
├── PERFORMANCE_TUNING.md         # Worker configuration guide
├── src/                         # Python source code
│   ├── utils.py                 # Shared utility functions
│   ├── vectorize_wetlands.py    # Wetland tile vectorization
│   ├── process_gbif.py          # GBIF filtering and spatial join
│   ├── generate_outputs.py      # Output table generation
│   └── run_pipeline.py          # Main orchestration script
└── helpers/                     # Documentation and guides
    ├── help_prompts.md          # Project requirements
    ├── project_plan.md          # Detailed project plan
    └── aws_setup_guide.md       # AWS setup instructions
```

## Pipeline Status

✅ **OPERATIONAL** - All components tested and working

**Recent optimizations**:
- Spatial bounding box filtering (10-100x performance improvement)
- Dask distributed processing with LocalCluster
- GBIF lowercase column schema compatibility
- Folder-based tile organization for flexible testing
- Comprehensive error handling and checkpointing

## Quick Start

### Prerequisites

1. **AWS Account** with:
   - S3 bucket created: `csdr-gbif-global-wetlands`
   - IAM role with S3 access permissions
   - EC2 instance (r6i.2xlarge or larger, 64+ GB RAM)

2. **Wetland data** uploaded to S3:
   - Upload GeoTIFF tiles to `s3://csdr-gbif-global-wetlands/wetlands_data/`

### Setup

1. **Clone repository on EC2 instance**:
   ```bash
   git clone <repo-url>
   cd gbif-global-wetlands
   ```

2. **Build Docker image**:
   ```bash
   docker build -t gbif-wetlands .
   ```

   **Note**: The Dockerfile uses Ubuntu 22.04 with system-installed Python and GDAL packages (via apt) for maximum reliability and compatibility. This approach avoids common issues with PyPI GDAL bindings.

3. **Configure pipeline**:
   - Edit `config.yaml` to specify:
     - Wetland tiles to process (for testing: set `process_all: false` and list specific tiles)
     - Output formats and parameters
     - Processing resources (workers, memory limits)

### Running the Pipeline

#### Option 1: Run Complete Pipeline

```bash
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/run_pipeline.py --config config.yaml
```

#### Option 2: Run Individual Steps

```bash
# Step 1: Vectorize wetland tiles
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/vectorize_wetlands.py --config config.yaml

# Step 2: Process GBIF data and spatial intersection
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/process_gbif.py --config config.yaml

# Step 3: Generate output tables
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/generate_outputs.py --config config.yaml
```

#### Option 3: Run with Skip Flags

```bash
# Skip vectorization (if already completed)
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/run_pipeline.py --skip-vectorization

# Run only output generation
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/run_pipeline.py --skip-vectorization --skip-gbif-processing
```

## Configuration

The `config.yaml` file controls all aspects of the pipeline. Key sections:

### S3 Configuration
```yaml
s3:
  bucket: "csdr-gbif-global-wetlands"
  region: "ap-southeast-2"
  wetland_tiles_raw: "wetlands_data/"
  outputs: "outputs/"
```

### Wetland Tiles
```yaml
wetlands:
  process_all: false    # Set to true for production
  tile_folders:         # Specific folder(s) for testing
    - "GWL_FCS30_2020_E95_E120"
```

**Note**: Tiles are organized in subfolders within `wetlands_data/`. Each folder contains multiple `.tif` files. For testing, specify one or more folders. For production, set `process_all: true`.

### GBIF Filters
```yaml
gbif:
  filters:
    year_min: 2000
    year_max: 2022
    kingdoms: ["Plantae", "Animalia"]
    taxon_rank: "SPECIES"
```

### Processing Parameters
```yaml
processing:
  parallel_workers: 8      # CPU cores for tile vectorization (Step 1)
  dask_workers: 4          # Dask workers for GBIF processing (Step 2)
  memory_limit: "8GB"      # Memory per Dask worker
  spatial_join:
    batch_size: 500000     # GBIF points per spatial join batch
```

**Worker Configuration**:
- `parallel_workers`: Used for parallel tile vectorization (Step 1 only). Set to number of CPU cores.
- `dask_workers`: Used for GBIF data processing (Step 2 only). Configure based on available RAM.
- Rule of thumb: `dask_workers × memory_limit ≤ 75%` of total RAM

See `PERFORMANCE_TUNING.md` for detailed configuration guidance.

## Pipeline Workflow

### Step 1: Wetland Vectorization
- Reads wetland GeoTIFF tiles from S3
- Vectorizes raster data (keeps only wetland classes 180-187)
- Merges into single global vector layer
- Saves to S3 as GeoParquet

**Output**: `s3://csdr-gbif-global-wetlands/wetlands_data/vectors/wetlands_merged.parquet`

### Step 2: GBIF Processing & Spatial Intersection
- Reads GBIF parquet data in chunks using Dask distributed
- **Spatial optimization**: Filters GBIF data by wetland bounding box (10-100x speedup)
- Applies filters (taxonomy, year, basis of record, etc.)
- Performs spatial join with wetland vectors in batches
- Assigns `wetland_class`:
  - 180-187: Specific wetland types
  - 0: Non-wetland
- Saves intermediate results with checkpointing to S3

**Performance**: Uses Dask LocalCluster with configurable workers and memory limits. Spatial filtering reduces global GBIF dataset to only relevant regions before processing.

**Output**: `s3://csdr-gbif-global-wetlands/intermediate/processed_observations.parquet`

### Step 3: Output Generation
- Reads processed observations
- Generates two output tables:

**Output 1 - Wetland Observations**:
```
Columns: gbifid, scientificname, species, kingdom, phylum, class, order,
         family, genus, decimallatitude, decimallongitude, year, month, day,
         wetland_class, wetland_type, basisofrecord, countrycode

Note: All column names use lowercase to match GBIF parquet schema
```

**Output 2 - Species Summary**:
```
Columns: species, kingdom, phylum, class, order, family, genus,
         n_wetland_obs, n_non_wetland_obs, total_obs, prop_wetland,
         n_permanent_water, n_swamp, n_marsh, ... (one per wetland type)
```

**Outputs**:
- `s3://csdr-gbif-global-wetlands/outputs/wetland_observations.parquet`
- `s3://csdr-gbif-global-wetlands/outputs/species_summary_by_habitat.parquet`

## Testing Strategy

### Phase 3: Testing with Subset

1. **Organize test tiles into a folder** locally (e.g., tiles from E95-E120 longitude range)

2. **Upload folder to S3**:
   ```bash
   aws s3 sync /path/to/test/tiles/ \
     s3://csdr-gbif-global-wetlands/wetlands_data/GWL_FCS30_2020_E95_E120/ \
     --recursive
   ```

3. **Configure for testing** in `config.yaml`:
   ```yaml
   wetlands:
     process_all: false
     tile_folders:
       - "GWL_FCS30_2020_E95_E120"
   ```

4. **Run pipeline** - This will:
   - Vectorize only tiles in the specified folder(s)
   - Process the FULL global GBIF dataset
   - Most observations will get `wetland_class = 0` (as expected)
   - Validate spatial join logic before full production run

5. **Validate outputs**:
   - Download and inspect output tables
   - Check wetland assignments look reasonable
   - Verify schema matches expected format
   - Review processing logs for any errors

### Phase 4: Production Run

1. **Upload all 961 wetland tiles** to S3, organized in folders:
   ```bash
   aws s3 sync /path/to/all/wetland/tiles/ \
     s3://csdr-gbif-global-wetlands/wetlands_data/ \
     --recursive
   ```

2. **Update configuration**:
   ```yaml
   wetlands:
     process_all: true  # Processes all tiles in all folders
   ```

3. **Scale up EC2 instance** (e.g., r6i.4xlarge with 128 GB RAM)

4. **Run full pipeline**

5. **Monitor progress** via logs in S3 or container output

## Monitoring and Logs

Logs are written to:
- Console output (during Docker run)
- `s3://csdr-gbif-global-wetlands/logs/` (if configured)
- Local `pipeline.log` file (inside container)

To view logs during execution:
```bash
docker logs -f <container-id>
```

## Troubleshooting

### Out of Memory Errors
- Reduce `dask_workers` count
- Reduce `memory_limit` per worker
- Reduce `batch_size` in config
- Reduce `chunk_size` for GBIF processing
- Use larger EC2 instance with more RAM

### Slow Processing
- Increase `parallel_workers` (if you have more CPU cores)
- Increase `dask_workers` (if you have more RAM available)
- Use larger EC2 instance with more vCPUs
- Check S3 region matches GBIF bucket (ap-southeast-2)
- Verify spatial bounding box filtering is working (check logs)
- Enable spatial indexing in config

### Failed Spatial Join
- Check CRS consistency (should be EPSG:4326)
- Reduce batch size
- Check wetland vectors loaded successfully
- Review logs for geometry errors
- Verify spatial index was created

### GBIF Data Access Issues
- Ensure GBIF path has trailing slash: `occurrence/2023-01-01/occurrence.parquet/`
- Verify `parquet_file_extension: None` is set for partitioned parquet
- Check anonymous access with `storage_options={'anon': True}`
- Confirm using lowercase column names (gbifid, not gbifID)

### Docker Build Issues
- If GDAL errors occur, verify using Ubuntu 22.04 base with apt packages
- Don't use PyPI GDAL bindings - use system packages instead
- Ensure all geospatial dependencies installed via apt-get

## Cost Optimization

1. **Use Spot Instances**: 60-70% cost savings
2. **Process in batches**: Clean up intermediate data
3. **Optimize instance size**: Don't over-provision
4. **Set up billing alerts**: Monitor spending
5. **Delete intermediate files**: After validation

Estimated costs:
- Testing (5-10 tiles): $10-50
- Production (all tiles): $100-300

## Future Enhancements

Phase 5 (Flagged for future implementation):
- Add biomes classification (14 classes)
- Add biogeographic realms (8 classes)
- Intersect with additional spatial datasets
- Add columns to output tables

## References

- **Zhang et al. (2023)**: Global wetlands dataset
- **GBIF**: https://www.gbif.org/
- **GBIF on AWS**: https://github.com/gbif/occurrence/blob/master/aws-public-data.md

## License

[Add appropriate license]

## Contact

[Add contact information]
