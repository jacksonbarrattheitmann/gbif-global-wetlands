# Production Run Guide

This guide covers running the full pipeline with all 961 wetland tiles.

## Prerequisites

- ✅ Test run completed successfully
- ✅ All 961 wetland tiles uploaded to S3 in `wetlands_data/` folders
- ✅ Output validation from test run looks good

---

## Steps for Production Run

### 1. Verify All Tiles Are Uploaded

```bash
# On EC2 or local machine
# Check total number of tiles in S3
aws s3 ls s3://csdr-gbif-global-wetlands/wetlands_data/ --recursive | grep ".tif$" | wc -l

# Should show 961 (or close to it)
```

### 2. (Optional but Recommended) Scale Up EC2 Instance

For production, use a larger instance for better performance:

**Recommended:** `r6i.4xlarge` or `r6i.8xlarge`
- r6i.4xlarge: 128 GB RAM, 16 vCPUs (~$0.40-0.80/hr spot)
- r6i.8xlarge: 256 GB RAM, 32 vCPUs (~$0.80-1.60/hr spot)

**To change instance type:**
1. Stop your current EC2 instance (AWS Console → EC2 → Instances → Stop)
2. Right-click → Instance Settings → Change Instance Type
3. Select `r6i.4xlarge` or larger
4. Start the instance
5. SSH back in and navigate to project directory

**Or** keep your current instance if test run performed well.

### 3. Update Configuration

On EC2 instance:

```bash
cd ~/gbif-global-wetlands
nano config.yaml
```

**Change this:**
```yaml
wetlands:
  process_all: false
  tile_folders:
    - "GWL_FCS30_2020_E95_E120"
```

**To this:**
```yaml
wetlands:
  process_all: true
  # tile_folders not needed when process_all is true
```

**Also consider increasing these for production:**
```yaml
processing:
  parallel_workers: 8  # Increase if you have more vCPUs
  dask_workers: 8
  memory_limit: "16GB"  # Increase based on your instance RAM
  spatial_join:
    batch_size: 1000000  # Can increase for better performance
```

Save and exit (Ctrl+X, then Y, then Enter).

### 4. Rebuild Docker Image

**Important:** Rebuild to pick up any code changes:

```bash
cd ~/gbif-global-wetlands
docker build -t gbif-wetlands .
```

### 5. Run Production Pipeline

**Option A - Full Pipeline Run (Recommended):**

```bash
# Run in background (recommended for long-running job)
./run.sh --background

# Monitor logs
docker logs -f gbif-pipeline
```

**Option B - If Vectorization Already Complete:**

If you already ran vectorization and want to skip it:

```bash
# Check if vectorized output exists
aws s3 ls s3://csdr-gbif-global-wetlands/wetlands_data/vectors/

# If wetlands_merged.parquet exists, skip vectorization
./run.sh --skip-vectorization --background

# Monitor logs
docker logs -f gbif-pipeline
```

**Option C - Manual Docker Command:**

```bash
docker run -d \
  --name gbif-pipeline-prod \
  -v $(pwd)/config.yaml:/app/config.yaml \
  -v $(pwd)/pipeline.log:/app/pipeline.log \
  gbif-wetlands \
  python3 src/run_pipeline.py --config config.yaml

# View logs
docker logs -f gbif-pipeline-prod
```

---

## Monitoring Production Run

### Check Progress

```bash
# View logs
docker logs -f gbif-pipeline-prod

# Check if container is still running
docker ps

# Check S3 for intermediate outputs
aws s3 ls s3://csdr-gbif-global-wetlands/intermediate/

# Check S3 for final outputs
aws s3 ls s3://csdr-gbif-global-wetlands/outputs/
```

### Expected Timeline (Full 961 Tiles)

Based on instance size:

**r6i.2xlarge (64GB RAM, 8 vCPUs):**
- Step 1 (Vectorization): 2-4 hours
- Step 2 (GBIF Processing): 12-24 hours
- Step 3 (Output Generation): 30-60 minutes
- **Total: ~15-28 hours**

**r6i.4xlarge (128GB RAM, 16 vCPUs):**
- Step 1 (Vectorization): 1-2 hours
- Step 2 (GBIF Processing): 8-16 hours
- Step 3 (Output Generation): 20-40 minutes
- **Total: ~10-18 hours**

**r6i.8xlarge (256GB RAM, 32 vCPUs):**
- Step 1 (Vectorization): 0.5-1 hours
- Step 2 (GBIF Processing): 4-10 hours
- Step 3 (Output Generation): 15-30 minutes
- **Total: ~5-12 hours**

---

## Handling Interruptions

### If Pipeline Fails or Gets Interrupted

The pipeline has **checkpointing enabled** in the GBIF processing step.

**To resume:**

1. Check what completed:
```bash
# Check for vectorized wetlands
aws s3 ls s3://csdr-gbif-global-wetlands/wetlands_data/vectors/

# Check for intermediate GBIF processing
aws s3 ls s3://csdr-gbif-global-wetlands/intermediate/

# Check for checkpoints
aws s3 ls s3://csdr-gbif-global-wetlands/intermediate/ | grep checkpoint
```

2. Resume with skip flags:
```bash
# If vectorization completed
./run.sh --skip-vectorization --background

# If both vectorization and GBIF processing completed
./run.sh --skip-vectorization --skip-gbif-processing --background
```

### Checkpoints

GBIF processing saves checkpoints every N chunks (default: 10). If interrupted, you can manually resume from checkpoints or simply re-run - the code will process from scratch but it's designed to handle this.

---

## Important Notes

### Skipping Already-Processed Tiles

**Currently, the pipeline does NOT automatically skip individual tiles or folders that are already vectorized.**

The vectorization step will:
- Process ALL tiles specified (or all tiles if `process_all: true`)
- Merge them into a single `wetlands_merged.parquet` file
- Overwrite any existing merged file

**To avoid reprocessing:**
- Use `--skip-vectorization` flag if `wetlands_merged.parquet` already exists
- Or manually manage which folders to process by keeping `process_all: false` and specifying folders

**Future Enhancement:** We could add logic to skip individual tiles if their vectors already exist, but for now, it's all-or-nothing per pipeline run.

### Cost Optimization

1. **Use Spot Instances** for 60-70% savings
2. **Stop instance when not in use**
3. **Clean up intermediate files** after validation:
   ```bash
   aws s3 rm s3://csdr-gbif-global-wetlands/intermediate/ --recursive
   ```
4. **Use appropriate instance size** - don't over-provision

### Estimated Production Costs

**r6i.4xlarge Spot Instance:**
- Runtime: ~12-18 hours
- Cost: ~$5-15
- S3 storage: ~$5-10/month
- **Total one-time run: ~$10-25**

---

## Validation After Production Run

### 1. Check Output Files Exist

```bash
aws s3 ls s3://csdr-gbif-global-wetlands/outputs/
```

Should see:
- `wetland_observations.parquet` (or `.csv`)
- `species_summary_by_habitat.parquet` (or `.csv`)

### 2. Download and Inspect Outputs

```bash
# Download to EC2
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/ ./outputs/ --recursive

# Or download directly to local machine
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/ ./outputs/ --recursive
```

### 3. Basic Validation Checks

Open in Python/R and check:

```python
import pandas as pd

# Load outputs
wetland_obs = pd.read_parquet('outputs/wetland_observations.parquet')
species_summary = pd.read_parquet('outputs/species_summary_by_habitat.parquet')

# Basic checks
print(f"Wetland observations: {len(wetland_obs):,}")
print(f"Unique species in wetlands: {wetland_obs['species'].nunique():,}")
print(f"Total species in summary: {len(species_summary):,}")

# Wetland class distribution
print("\nWetland class distribution:")
print(wetland_obs['wetland_class'].value_counts().sort_index())

# Top species by wetland observations
print("\nTop 10 species by wetland observations:")
print(species_summary.nlargest(10, 'n_wetland_obs')[['species', 'n_wetland_obs', 'n_non_wetland_obs']])
```

### 4. Compare to Test Run

- Are the schemas consistent?
- Do wetland assignments look reasonable?
- Are there any unexpected patterns?

---

## Troubleshooting

### Out of Memory Errors

If you get OOM errors during production:

1. Reduce batch sizes in config.yaml:
   ```yaml
   processing:
     spatial_join:
       batch_size: 250000  # Reduce from 500000
   gbif:
     chunk_size: 500000  # Reduce from 1000000
   ```

2. Or scale up to a larger instance

### Slow Processing

- Increase `parallel_workers` in config
- Use larger EC2 instance
- Check CloudWatch metrics for CPU/memory utilization

### Pipeline Stops Unexpectedly

- Check Docker logs: `docker logs gbif-pipeline-prod`
- Check if instance stopped (Spot interruption)
- Look for error messages in logs

---

## After Production Run

### Clean Up (Optional)

```bash
# Remove intermediate files to save storage costs
aws s3 rm s3://csdr-gbif-global-wetlands/intermediate/ --recursive

# Keep checkpoints if you might need to re-run
# aws s3 rm s3://csdr-gbif-global-wetlands/intermediate/ --recursive --exclude "*checkpoint*"

# Stop EC2 instance if not needed
# (AWS Console → EC2 → Instances → Stop)
```

### Archive Results

Consider downloading and backing up final outputs:

```bash
# Download final outputs
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/ ./outputs_backup/ --recursive

# Download vectorized wetlands for future use
aws s3 cp s3://csdr-gbif-global-wetlands/wetlands_data/vectors/ ./vectors_backup/ --recursive
```

---

## Quick Reference Commands

```bash
# Update config for production
nano config.yaml  # Set process_all: true

# Rebuild Docker image
docker build -t gbif-wetlands .

# Run production pipeline
./run.sh --background

# Monitor
docker logs -f gbif-pipeline

# Check outputs
aws s3 ls s3://csdr-gbif-global-wetlands/outputs/

# Download results
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/ ./outputs/ --recursive
```
