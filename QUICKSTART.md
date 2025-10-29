# Quickstart Guide - Running the Pipeline

This guide walks you through running the GBIF Global Wetlands pipeline on AWS EC2.

## Prerequisites

- EC2 instance launched and configured (see `helpers/aws_setup_guide.md`)
- Test wetland tiles uploaded to S3 in folder: `wetlands_data/GWL_FCS30_2020_E95_E120/`
- SSH access to your EC2 instance

---

## Step-by-Step: Running the Pipeline

### 1. SSH into Your EC2 Instance

From your **local machine** (in the project directory):

```bash
ssh -i helpers/gbif-wetlands-processing.pem ec2-user@<YOUR-EC2-PUBLIC-IP>
```

Replace `<YOUR-EC2-PUBLIC-IP>` with your instance's public IP address.

---

### 2. Set Up EC2 Instance (First Time Only)

If this is your first time on the instance, run the setup script:

```bash
# Download and run setup script
curl -O https://raw.githubusercontent.com/YOUR_REPO/main/setup_ec2.sh
chmod +x setup_ec2.sh
./setup_ec2.sh

# Log out and back in for Docker group changes
exit
ssh -i helpers/gbif-wetlands-processing.pem ec2-user@<YOUR-EC2-PUBLIC-IP>
```

**OR** run the setup commands manually (see `helpers/aws_setup_guide.md` Step 4).

---

### 3. Copy Project Files to EC2

**Option A - Using SCP (from your local machine):**

```bash
# From your local machine (in the project directory)
scp -i helpers/gbif-wetlands-processing.pem -r \
  ./* ec2-user@<YOUR-EC2-PUBLIC-IP>:~/gbif-global-wetlands/
```

**Option B - Using Git (on EC2 instance):**

```bash
# On EC2 instance
git clone https://github.com/YOUR_USERNAME/gbif-global-wetlands.git
cd gbif-global-wetlands
```

**Option C - Using AWS S3 (upload from local, download on EC2):**

```bash
# On local machine - upload project to S3
aws s3 sync . s3://csdr-gbif-global-wetlands/code/ --exclude ".git/*" --exclude "*.tif"

# On EC2 instance - download from S3
mkdir -p ~/gbif-global-wetlands
cd ~/gbif-global-wetlands
aws s3 sync s3://csdr-gbif-global-wetlands/code/ .
```

---

### 4. Update Configuration

On the EC2 instance, edit `config.yaml` to match your test setup:

```bash
cd ~/gbif-global-wetlands

# Edit config.yaml
nano config.yaml  # or vim config.yaml
```

Make sure these settings are correct:

```yaml
s3:
  bucket: "csdr-gbif-global-wetlands"

wetlands:
  process_all: false
  tile_folders:
    - "GWL_FCS30_2020_E95_E120"  # Your test folder name
```

Save and exit (Ctrl+X, then Y, then Enter in nano).

---

### 5. Build Docker Image

```bash
cd ~/gbif-global-wetlands

# Build the Docker image (this takes 5-10 minutes)
docker build -t gbif-wetlands .
```

**Expected output:** Should end with "Successfully tagged gbif-wetlands:latest"

**Note:** The Dockerfile uses Ubuntu 22.04 with system-installed Python and GDAL packages for maximum reliability. All geospatial dependencies are installed from Ubuntu's package repository.

---

### 6. Run the Pipeline

Now you're ready to run! You have several options:

#### Option A: Run Complete Pipeline (Recommended for Testing)

```bash
docker run \
  -v $(pwd)/config.yaml:/app/config.yaml \
  -v $(pwd)/pipeline.log:/app/pipeline.log \
  gbif-wetlands \
  python3 src/run_pipeline.py --config config.yaml
```

This runs all 3 steps:
1. Vectorize wetland tiles
2. Process GBIF data and spatial intersection
3. Generate output tables

#### Option B: Run Individual Steps

**Step 1 - Vectorize wetlands:**
```bash
docker run \
  -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/vectorize_wetlands.py --config config.yaml
```

**Step 2 - Process GBIF data:**
```bash
docker run \
  -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/process_gbif.py --config config.yaml
```

**Step 3 - Generate outputs:**
```bash
docker run \
  -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/generate_outputs.py --config config.yaml
```

#### Option C: Run with Skip Flags

If a step is already completed:

```bash
# Skip vectorization (if already done)
docker run \
  -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/run_pipeline.py --skip-vectorization

# Skip first two steps, only generate outputs
docker run \
  -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/run_pipeline.py --skip-vectorization --skip-gbif-processing
```

#### Option D: Run in Background

For long-running jobs, run in detached mode:

```bash
docker run -d \
  --name gbif-pipeline \
  -v $(pwd)/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/run_pipeline.py --config config.yaml

# View logs
docker logs -f gbif-pipeline

# Check if still running
docker ps

# Stop if needed
docker stop gbif-pipeline
```

---

### 7. Monitor Progress

**Watch logs in real-time:**
```bash
# If running in foreground - logs appear automatically

# If running in background
docker logs -f gbif-pipeline
```

**Check S3 for outputs:**
```bash
# List intermediate files
aws s3 ls s3://csdr-gbif-global-wetlands/intermediate/

# List vectorized wetlands
aws s3 ls s3://csdr-gbif-global-wetlands/wetlands_data/vectors/

# List final outputs
aws s3 ls s3://csdr-gbif-global-wetlands/outputs/
```

---

### 8. Download Results

Once the pipeline completes:

```bash
# Download outputs to EC2
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/wetland_observations.parquet .
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/species_summary_by_habitat.parquet .

# Copy to your local machine (from local terminal)
scp -i helpers/gbif-wetlands-processing.pem \
  ec2-user@<YOUR-EC2-PUBLIC-IP>:~/gbif-global-wetlands/*.parquet \
  ./outputs/
```

**Or download directly to local machine:**
```bash
# From your local machine
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/ ./outputs/ --recursive
```

---

## Troubleshooting

### Docker Permission Denied
```bash
# If you get "permission denied" for Docker
sudo usermod -a -G docker $USER
exit
# SSH back in
```

### Out of Memory
```bash
# Edit config.yaml and reduce:
processing:
  parallel_workers: 2  # Reduce from 4
  spatial_join:
    batch_size: 250000  # Reduce from 500000
```

### Check S3 Permissions
```bash
# Test if you can write to S3
echo "test" > test.txt
aws s3 cp test.txt s3://csdr-gbif-global-wetlands/test.txt
aws s3 rm s3://csdr-gbif-global-wetlands/test.txt
```

### View Container Details
```bash
# List running containers
docker ps

# View all containers (including stopped)
docker ps -a

# Remove stopped containers
docker container prune
```

---

## Expected Timeline

For testing with one folder (~10-50 tiles):
- **Step 1 (Vectorization)**: 5-30 minutes
- **Step 2 (GBIF Processing)**: 2-8 hours (processing global GBIF dataset)
- **Step 3 (Output Generation)**: 5-15 minutes

For production with all 961 tiles:
- **Step 1 (Vectorization)**: 1-3 hours
- **Step 2 (GBIF Processing)**: 10-24 hours
- **Step 3 (Output Generation)**: 30-60 minutes

---

## Next Steps After Testing

1. **Validate outputs**: Check that wetland assignments look correct
2. **Review logs**: Look for any errors or warnings
3. **Scale to production**:
   - Upload all 961 tiles
   - Set `process_all: true` in config
   - Use larger EC2 instance (r6i.4xlarge)
   - Re-run pipeline

---

## Quick Reference Commands

```bash
# SSH into instance
ssh -i helpers/gbif-wetlands-processing.pem ec2-user@<IP>

# Build Docker image
docker build -t gbif-wetlands .

# Run pipeline
docker run -v $(pwd)/config.yaml:/app/config.yaml gbif-wetlands

# Check S3 outputs
aws s3 ls s3://csdr-gbif-global-wetlands/outputs/

# Download results
aws s3 cp s3://csdr-gbif-global-wetlands/outputs/ ./outputs/ --recursive
```
