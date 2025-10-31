# GBIF Global Wetlands Biodiversity Analysis

This project analyzes global biodiversity patterns in wetlands by intersecting GBIF occurrence data (2000-2022) with the Zhang et al. (2023) global wetlands dataset.

## Project Overview

**Goal**: Identify which species observations occur in wetland habitats and summarize species' wetland vs. non-wetland habitat use patterns globally.

**Data Sources**:
- **GBIF**: Global occurrence data from AWS public bucket (`s3://gbif-open-data-ap-southeast-2/occurrence/2023-01-01/`)
- **Wetlands**: Zhang et al. (2023) global wetlands dataset (961 GeoTIFF tiles, 30m resolution)
- **Ecoregions**: Resolve 2017 terrestrial ecoregions (single global COG at `ecoregion_data/resolve_ecoregion_2017.tif`, integer IDs 0-846)

**Outputs**:
1. **Partition Species Summaries**: Per-partition (≈2,000 files) counts of observations per species *and ecoregion* for each wetland raster class
2. **Global Species Summary**: Aggregated per-species, per-ecoregion counts for classes 0 and 180-187, plus wetland totals/fractions (CSV)

## Repository Structure

```
gbif-global-wetlands/
├── README.md                     # This file (all documentation)
├── config.yaml                   # Pipeline configuration
├── requirements.txt              # Python dependencies
├── Dockerfile                    # Docker container definition
├── src/                         # Python source code
│   ├── utils.py                 # Shared utility helpers
│   ├── prepare_wetlands_cog.py  # Wetland tile download + COG creation
│   ├── process_gbif.py          # GBIF filtering, raster sampling, partition summaries
│   ├── generate_outputs.py      # Global aggregation of partition summaries
│   └── run_pipeline.py          # Main orchestration script
└── helpers/                     # Project documentation
    ├── fresh_instructions.md    # Session context for AI assistants
    └── project_plan.md          # Detailed project plan and design
```

## Pipeline Status

✅ **OPERATIONAL** - All components tested and working

**Recent optimizations**:
- GDAL-based tile mosaicking into a single Cloud Optimized GeoTIFF
- Chunked raster sampling of GBIF partitions with configurable batch sizes
- Dual persistence of per-partition summaries (local cache + S3) for resumability
- Batched aggregation to keep global summary generation memory-safe
- Enhanced memory logging and config-driven tuning knobs throughout

## Pipeline Workflow

### Step 1: Wetland COG Preparation
- Lists wetland tiles under `wetlands_data/` in the project bucket
- Downloads tiles to local cache (configurable concurrency, skip-existing support)
- Uses `gdalbuildvrt` + `gdal_translate -of COG` to build a single Cloud Optimized GeoTIFF (control GDAL cache via `performance.wetlands_cog_translate_cache_gb`)
- Uploads the COG to `s3://csdr-gbif-global-wetlands/wetlands_data/cog/`

**Output**: `s3://csdr-gbif-global-wetlands/wetlands_data/cog/wetlands_global_cog.tif`

### Step 2: GBIF Partition Sampling
- Streams GBIF parquet partitions from the public bucket
- Applies filters (taxonomy, year, basis of record, taxon rank, coordinate validity)
- Samples the wetlands COG (classes 0, 180-187) and the ecoregion COG (IDs 0-846) at each point using chunked batches
- Aggregates counts per species, per ecoregion, per wetland class for that partition
- Executes partition processing concurrently using `processing.gbif_processing.parallel_workers`
- Saves each summary locally and to `intermediate/gbif_summaries/`

**Output Directory**: `s3://csdr-gbif-global-wetlands/intermediate/gbif_summaries/gbif_partition_summary_*.parquet`

### Step 3: Global Aggregation
- Reads partition summaries in configurable batches
- Sums per-species, per-ecoregion counts across all partitions and computes wetland totals/fractions
- Exports the final global species summary (CSV by default) to the outputs bucket

**Output**: `s3://csdr-gbif-global-wetlands/outputs/species_wetland_counts.csv`

---

## AWS Setup

### 1. Create S3 Bucket

```bash
aws s3 mb s3://csdr-gbif-global-wetlands --region ap-southeast-2
```

**Region**: `ap-southeast-2` (Sydney) - Same region as GBIF public bucket for minimal data transfer costs

### 2. Create Folder Structure

```bash
aws s3api put-object --bucket csdr-gbif-global-wetlands --key wetlands_data/
aws s3api put-object --bucket csdr-gbif-global-wetlands --key wetlands_data/cog/
aws s3api put-object --bucket csdr-gbif-global-wetlands --key ecoregion_data/
aws s3api put-object --bucket csdr-gbif-global-wetlands --key intermediate/
aws s3api put-object --bucket csdr-gbif-global-wetlands --key intermediate/gbif_summaries/
aws s3api put-object --bucket csdr-gbif-global-wetlands --key outputs/
aws s3api put-object --bucket csdr-gbif-global-wetlands --key logs/
```

**Final folder structure:**
```
s3://csdr-gbif-global-wetlands/
├── wetlands_data/                  # Raw GeoTIFF tiles + COG
│   ├── [folder]/                   # e.g., GWL_FCS30_2020_E95_E120
│   └── cog/                        # Global wetlands COG output
├── ecoregion_data/                 # Resolve ecoregion COG
├── intermediate/
│   └── gbif_summaries/             # Per-partition species summaries
├── outputs/                        # Final CSV/Parquet outputs
└── logs/                           # Processing logs
```

### 3. Create IAM Policy and Role

**Create IAM policy** (`gbif-wetlands-s3-policy.json`):
```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "GBIFPublicBucketRead",
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:ListBucket"],
      "Resource": [
        "arn:aws:s3:::gbif-open-data-ap-southeast-2",
        "arn:aws:s3:::gbif-open-data-ap-southeast-2/*"
      ]
    },
    {
      "Sid": "ProjectBucketFullAccess",
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"],
      "Resource": [
        "arn:aws:s3:::csdr-gbif-global-wetlands",
        "arn:aws:s3:::csdr-gbif-global-wetlands/*"
      ]
    }
  ]
}
```

```bash
aws iam create-policy \
  --policy-name GBIFWetlandsS3Access \
  --policy-document file://gbif-wetlands-s3-policy.json
```

**Create IAM role for EC2** (`ec2-trust-policy.json`):
```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {"Service": "ec2.amazonaws.com"},
      "Action": "sts:AssumeRole"
    }
  ]
}
```

```bash
# Create role
aws iam create-role \
  --role-name GBIFWetlandsEC2Role \
  --assume-role-policy-document file://ec2-trust-policy.json

# Attach policy (replace ACCOUNT_ID)
aws iam attach-role-policy \
  --role-name GBIFWetlandsEC2Role \
  --policy-arn arn:aws:iam::ACCOUNT_ID:policy/GBIFWetlandsS3Access

# Create instance profile
aws iam create-instance-profile \
  --instance-profile-name GBIFWetlandsEC2InstanceProfile

aws iam add-role-to-instance-profile \
  --instance-profile-name GBIFWetlandsEC2InstanceProfile \
  --role-name GBIFWetlandsEC2Role
```

### 4. Launch EC2 Instance

**Recommended instance types** (Graviton/ARM - best price/performance):
- **Testing**: `r7g.2xlarge` (64 GB RAM, 8 vCPUs) - ~35% cheaper than Intel
- **Production**: `r7g.4xlarge` (128 GB RAM, 16 vCPUs) or larger

**Alternative options** (if ARM compatibility issues, though unlikely):
- Intel: `r6i.2xlarge`, `r6i.4xlarge`
- AMD: `r6a.2xlarge`, `r6a.4xlarge` (~15% cheaper than Intel)

**Why Graviton?** ARM-based Graviton3 instances offer 20-40% cost savings with equal or better performance. All Python geospatial packages (GDAL, rasterio, geopandas) fully support ARM64.

**Via AWS Console**:
1. Launch Instance → Choose Amazon Linux 2023 or Ubuntu 22.04
2. Instance name should match your `.pem` file
3. Select instance type (r7g.2xlarge for testing)
4. Attach IAM instance profile: `GBIFWetlandsEC2InstanceProfile`
5. Storage: 500 GB gp3 EBS volume
6. Security group: Allow SSH (port 22) from your IP
7. Optional: Request Spot Instance for 60-70% cost savings

**Via AWS CLI**:
```bash
# Get latest Amazon Linux 2023 AMI for ARM64
AMI_ID=$(aws ec2 describe-images \
  --owners amazon \
  --filters "Name=name,Values=al2023-ami-*-arm64" \
  --query 'sort_by(Images, &CreationDate)[-1].ImageId' \
  --output text --region ap-southeast-2)

# Launch Graviton instance
aws ec2 run-instances \
  --image-id $AMI_ID \
  --instance-type r7g.2xlarge \
  --key-name YOUR_KEY_NAME \
  --iam-instance-profile Name=GBIFWetlandsEC2InstanceProfile \
  --block-device-mappings 'DeviceName=/dev/xvda,Ebs={VolumeSize=500,VolumeType=gp3}' \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=gbif-wetlands-processing}]' \
  --region ap-southeast-2

# For Intel/AMD (if needed), use:
# --filters "Name=name,Values=al2023-ami-*-x86_64"
# --instance-type r6i.2xlarge (or r6a.2xlarge)
```

### 5. Configure EC2 Instance

**SSH into instance**:
```bash
ssh -i /path/to/your-key.pem ec2-user@<instance-public-ip>
```

**Install Docker**:
```bash
# Amazon Linux 2023
sudo yum update -y
sudo yum install -y docker git
sudo systemctl start docker
sudo systemctl enable docker
sudo usermod -a -G docker ec2-user

# Ubuntu
sudo apt-get update
sudo apt-get install -y docker.io git
sudo systemctl start docker
sudo systemctl enable docker
sudo usermod -a -G docker ubuntu

# Log out and back in for group changes to take effect
exit
```

**Verify S3 access**:
```bash
# After logging back in
aws s3 ls s3://gbif-open-data-ap-southeast-2/occurrence/2023-01-01/ --no-sign-request | head
aws s3 ls s3://csdr-gbif-global-wetlands/
```

### 6. Upload Wetland Tiles to S3

Organize tiles into subfolders within `wetlands_data/`. For testing, create a folder with a subset of tiles:

```bash
# Upload test tiles to a specific folder
aws s3 sync /path/to/test/tiles/ \
  s3://csdr-gbif-global-wetlands/wetlands_data/GWL_FCS30_2020_E95_E120/ \
  --recursive

# For production: Upload all tiles to organized folders
aws s3 sync /path/to/all/tiles/ \
  s3://csdr-gbif-global-wetlands/wetlands_data/ \
  --recursive
```

---

## Configuration

Edit `config.yaml` to configure the pipeline:

### Key Configuration Sections

**S3 paths**:
```yaml
s3:
  bucket: "csdr-gbif-global-wetlands"
  region: "ap-southeast-2"
```

**Wetland tiles** (Testing vs Production):
```yaml
# For TESTING with specific folder(s):
wetlands:
  process_all: false
  tile_folders:
    - "GWL_FCS30_2020_E95_E120"  # Your test folder

# For PRODUCTION with all tiles:
wetlands:
  process_all: true
```

**GBIF filters**:
```yaml
gbif:
  filters:
    year_min: 2000
    year_max: 2022
    kingdoms: ["Plantae", "Animalia"]
    taxon_rank: "SPECIES"
```

**Processing controls**:
```yaml
processing:
  wetlands_cog:
    rebuild: false         # Set true to force COG rebuild

  gbif_processing:
    parallel_workers: 6    # Number of GBIF partitions processed in parallel
    skip_existing: true    # Skip partitions already summarised
    max_partitions: null   # Optional cap for test runs
    start_method: "fork"   # Multiprocessing start method (Linux: fork, macOS: spawn)
    max_tasks_per_worker: null  # Optional respawn cadence (maxtasksperchild)

  aggregation:
    chunk_size: 250        # Number of partition summaries to load per batch

gbif:
  sampling:
    chunk_size: 50000      # Raster samples per batch
    fallback_class: 0
```

### Performance Tuning Guide

The pipeline uses **three processing stages**:

**1. Wetland COG Preparation**
- CPU + disk bound (GDAL handles streaming)
- Peak memory ~12 GB during translation
- Benefit from higher network throughput for downloads; rerun only when tiles change

**2. GBIF Partition Sampling**
- Memory bound (~6-8 GB using default 50k sampling chunks)
- Increase/decrease `gbif.sampling.chunk_size` to trade RAM vs throughput
- Uses a multiprocessing pool controlled by `processing.gbif_processing.parallel_workers`; pick a value that fits aggregate RAM (≈ partition_ram × workers)
- The pool start method defaults to `spawn` for portability—set `processing.gbif_processing.start_method` to `fork` on Linux for faster worker start-up

**3. Global Aggregation**
- Memory bound (~8 GB per 250-partition batch)
- Adjust `processing.aggregation.chunk_size` if hardware is smaller

**Recommended instance sizes**:

| Instance Type | RAM | vCPUs | Notes | Approx. Spot Cost/hr |
|---------------|-----|-------|-------|----------------------|
| r7g.2xlarge    | 64 GB | 8  | Excellent for subset testing and development | $0.25-0.35 |
| r7g.4xlarge    | 128 GB| 16 | Recommended production baseline | $0.50-0.70 |
| r7g.8xlarge    | 256 GB| 32 | Faster GBIF sampling + aggregation | $1.00-1.40 |
| r6i.2xlarge    | 64 GB | 8  | Intel alternative (testing) | $0.40-0.60 |
| r6i.4xlarge    | 128 GB| 16 | Intel alternative (production) | $0.80-1.20 |

**Performance tips**:
- Stage 1 benefits from fast disk/network I/O; rebuild only when needed
- Stage 2 speed primarily tied to sampling chunk size and CPU; monitor memory via logs
- Stage 3 chunk size should reflect available RAM (250 summaries ≈ 6-8 GB)
- Clean up local cache directories between runs if disk space becomes constrained

---

## Running the Pipeline

### 1. Copy Project to EC2

**Option A - SCP from local**:
```bash
# From local machine
scp -i /path/to/key.pem -r ./* ec2-user@<instance-ip>:~/gbif-global-wetlands/
```

**Option B - Git clone**:
```bash
# On EC2 instance
git clone https://github.com/YOUR_USERNAME/gbif-global-wetlands.git
cd gbif-global-wetlands
```

### 2. Build Docker Image

```bash
cd ~/gbif-global-wetlands
docker build -t gbif-wetlands .
```

**Note**: The Dockerfile uses Ubuntu 22.04 with system-installed Python and GDAL packages for maximum reliability.

### 3. Update Configuration

Edit `config.yaml` with your settings:

```bash
nano config.yaml
```

**For testing**:
- Set `process_all: false`
- Specify test folder in `tile_folders`

**For production**:
- Set `process_all: true`
- Adjust workers/memory based on instance size

### 4. Run the Pipeline

**Complete pipeline**:
```bash
docker run \
  -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/run_pipeline.py --config config.yaml
```

**Run in background** (recommended for long jobs):
```bash
docker run -d \
  --name gbif-pipeline \
  -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/run_pipeline.py --config config.yaml

# View logs
docker logs -f gbif-pipeline

# Check status
docker ps
```

**Run individual steps**:
```bash
# Step 1: Prepare wetlands COG
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/prepare_wetlands_cog.py --config config.yaml

# Step 2: Process GBIF partitions
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/process_gbif.py --config config.yaml

# Step 3: Generate final summary
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/generate_outputs.py --config config.yaml
```

**Skip completed steps**:
```bash
# Skip wetlands COG build (if already available)
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/run_pipeline.py --skip-wetland-processing

# Run only global aggregation
docker run -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands python3 src/run_pipeline.py --skip-wetland-processing --skip-gbif-processing
```

---

## Testing vs Production

### Testing Run

**Purpose**: Validate pipeline with subset of tiles before full production run

**Steps**:
1. Upload 5-10 test tiles to a folder (e.g., `GWL_FCS30_2020_E95_E120`)
2. Configure `config.yaml`:
   ```yaml
   wetlands:
     process_all: false
     tile_folders:
       - "GWL_FCS30_2020_E95_E120"
   ```
3. Run pipeline
4. Validate outputs:
   - Partition summaries should be created locally and on S3 (`intermediate/gbif_summaries/`)
   - `class_0` column should dominate counts; wetland classes (180-187) present where tiles overlap
   - Final CSV should contain taxonomy columns plus `class_*` counts, `wetland_observations`, `wetland_fraction`

**Expected timeline** (one folder, ~10-50 tiles):
- Step 1 (COG build): 10-40 minutes
- Step 2 (Partition sampling): 1-4 hours
- Step 3 (Aggregation): <10 minutes

### Production Run

**Steps**:
1. Upload all 961 tiles to S3 (organized in folders)
2. Verify upload:
   ```bash
   aws s3 ls s3://csdr-gbif-global-wetlands/wetlands_data/ --recursive | grep ".tif$" | wc -l
   # Should show 961 (or close to it)
   ```
3. Update `config.yaml`:
   ```yaml
   wetlands:
     process_all: true
   ```
4. (Optional) Scale up EC2 instance to r7g.4xlarge or larger
5. Rebuild Docker image: `docker build -t gbif-wetlands .`
6. Run pipeline in background
7. Monitor progress via logs and S3 (COG, partition summaries, final CSV)

**Expected timeline** (all 961 tiles):
- **r7g.2xlarge / r6i.2xlarge**: ~18-32 hours total
- **r7g.4xlarge / r6i.4xlarge**: ~12-20 hours total
- **r7g.8xlarge / r6i.8xlarge**: ~7-14 hours total

---

## Monitoring and Troubleshooting

### Monitor Progress

```bash
# View logs
docker logs -f gbif-pipeline

# Check S3 outputs
aws s3 ls s3://csdr-gbif-global-wetlands/wetlands_data/cog/
aws s3 ls s3://csdr-gbif-global-wetlands/intermediate/gbif_summaries/
aws s3 ls s3://csdr-gbif-global-wetlands/outputs/

# Check Docker stats
docker stats gbif-pipeline
```

### Common Issues

**Out of Memory Errors**:
- Expect a baseline memory footprint of ~5% of total system RAM for each worker because GDAL allocates its per-process cache (GDAL_CACHEMAX) to 5% of physical memory by default when the rasters are opened.
- Reduce `gbif.sampling.chunk_size` (e.g. 25000) or `processing.aggregation.chunk_size`
- Scale up to a larger memory instance if chunk tuning is insufficient
- Logs include memory snapshots per stage; check which partition/step triggered the issue

**Slow Processing**:
- Stage 1 depends on download throughput + GDAL; ensure tiles reside in the same region and instance has good network
- Stage 2 speed improves with higher `gbif.sampling.chunk_size` and more CPU; ensure RAM headroom before increasing
- Stage 3 responds to larger instances or smaller aggregation batch sizes

**GBIF Data Access Issues**:
- Ensure path has trailing slash: `occurrence/2023-01-01/occurrence.parquet/`
- Verify `parquet_file_extension: None` in read_parquet call
- Check anonymous access: `storage_options={'anon': True}`
- Confirm lowercase column names (gbifid not gbifID)

**Docker Build Issues**:
- Ensure using Ubuntu 22.04 base with apt packages
- Don't use PyPI GDAL bindings - system packages only
- Verify all geospatial dependencies via apt-get

### Resuming After Interruption

The pipeline has checkpointing enabled in Step 2 (GBIF processing).

To resume:
1. Check what completed:
   ```bash
   aws s3 ls s3://csdr-gbif-global-wetlands/wetlands_data/cog/
   aws s3 ls s3://csdr-gbif-global-wetlands/intermediate/gbif_summaries/
   ```
2. Use skip flags for completed steps:
   ```bash
   # If wetlands COG already built
   docker run ... python3 src/run_pipeline.py --skip-wetland-processing

   # If both COG build and GBIF partition sampling done
   docker run ... python3 src/run_pipeline.py --skip-wetland-processing --skip-gbif-processing
   ```

---

## Download Results

**From EC2**:
```bash
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/species_wetland_counts.csv .
```

**Directly to local machine**:
```bash
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/ ./outputs/ --recursive
```

---

## Cost Optimization

1. **Use Spot Instances**: 60-70% cost savings (enable during EC2 launch)
2. **Stop instance when not in use**
3. **Clean up intermediate files** after validation:
   ```bash
   aws s3 rm s3://csdr-gbif-global-wetlands/intermediate/ --recursive
   ```
4. **Set up billing alerts**: AWS Console → Budgets → Create budget

**Estimated costs**:
- **Testing** (5-10 tiles on r7g.2xlarge Spot): $5-15
- **Production** (all 961 tiles on r7g.4xlarge Spot): $6-15 one-time
- Using Intel instances (r6i.4xlarge): $10-25 (35-40% more expensive)

---

## Output Schema

**Partition Species Summary**:
```
species, ecoregion,
class_0, class_180, class_181, class_182, class_183, class_184,
class_185, class_186, class_187, total_observations
```

**Global Species-Ecoregion Summary**:
```
species, ecoregion,
class_0, class_180, class_181, class_182, class_183, class_184,
class_185, class_186, class_187,
wetland_observations, total_observations, wetland_fraction
```

*Note: All column names use lowercase to match GBIF parquet schema*

---

## References

- **Zhang et al. (2023)**: Global wetlands dataset
- **GBIF**: https://www.gbif.org/
- **GBIF on AWS**: https://github.com/gbif/occurrence/blob/master/aws-public-data.md
- **Project Plan**: See `helpers/project_plan.md` for detailed design and background
