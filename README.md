# GBIF Global Wetlands Biodiversity Analysis

This project analyzes global biodiversity patterns in wetlands by intersecting GBIF occurrence data (2000-2024) with the Zhang et al. (2023) global wetlands dataset and Resolve terrestrial ecoregions.

## Local-First Architecture

The pipeline now runs fully on a local workstation.

What stays online:
- Public GBIF bucket reads from `s3://gbif-open-data-ap-southeast-2/occurrence/2024-12-01/`

What runs locally:
- Wetlands tile storage
- Ecoregion COG storage
- Intermediate partition summaries
- Final outputs
- Logs and temp files

No project S3 bucket writes are required for analysis runs.

## Repository Structure

```text
gbif-global-wetlands/
├── README.md
├── config.yaml
├── Dockerfile
├── requirements.txt
├── src/
│   ├── utils.py
│   ├── prepare_wetlands_cog.py
│   ├── process_gbif.py
│   ├── generate_outputs.py
│   ├── generate_wetland_pixel_counts.py
│   └── run_pipeline.py
├── scripts/local/
│   ├── setup_env.sh
│   ├── update_repo.sh
│   ├── sync_data_from_s3.sh
│   ├── verify_setup.sh
│   └── smoke_test_pipeline.sh
└── helpers/
    ├── fresh_instructions.md
    └── project_plan.md
```

## Target Host Layout

Expected host paths:

```text
$HOME/gbif_global_wetlands/
├── gbif-global-wetlands/         # this repository
└── data/
    ├── wetlands_data/
    ├── ecoregion_data/
    ├── intermediate/
    │   └── gbif_summaries/       # created locally; do not copy from S3
    ├── outputs/
    ├── logs/
    └── tmp/
```

`config.yaml` is already set to this layout.

Set a shared shell variable in SSH sessions:

```bash
export ROOT_DIR=$HOME/gbif_global_wetlands
```

Path behavior:
- All `scripts/local/*.sh` default to `ROOT_DIR=$HOME/gbif_global_wetlands`.
- `config.yaml` uses `${HOME}/gbif_global_wetlands/...` paths.
- The pipeline expands `${HOME}` at runtime when loading config.
- Run setup/pipeline commands as your normal user (not `sudo`) so `$HOME` resolves correctly.

If your workstation uses a different root path, update `config.yaml` local paths to match.

Recommended SSH session start:

```bash
echo "$HOME"
export ROOT_DIR=$HOME/gbif_global_wetlands
cd ${ROOT_DIR}/gbif-global-wetlands
pwd
```

## Prerequisites

- Ubuntu LTS
- SSH terminal access (VS Code Remote SSH terminal is fine)
- Sudo/admin permissions
- Docker
- AWS credentials only for one-time private bucket sync
- GitHub auth for clone/pull/push

## Dev-to-Workstation Workflow

1. **On your local development machine** (where you edit in VS Code):
- make code/doc changes
- commit and push to GitHub

2. **On the processing workstation via SSH in VS Code terminal**:
- pull latest repo state
- run setup/sync/verify scripts
- run processing jobs

This means code changes are authored locally, pushed to GitHub, then pulled on the workstation before execution.

## Setup

### 1. First-time workstation bootstrap

Run on the SSH workstation:

```bash
sudo mkdir -p ${ROOT_DIR}
sudo chown -R $USER:$USER ${ROOT_DIR}
cd ${ROOT_DIR}
git clone git@github.com:<org>/gbif-global-wetlands.git
cd ${ROOT_DIR}/gbif-global-wetlands
scripts/local/setup_env.sh
```

### 2. Routine repo update on workstation

```bash
cd ${ROOT_DIR}/gbif-global-wetlands
scripts/local/update_repo.sh
# or specify a branch:
BRANCH=your-branch-name scripts/local/update_repo.sh
```

### 3. Sync data from project bucket to local disk

This copies wetlands/ecoregion (+ optional prior outputs/logs) and creates local `intermediate` directories.
It intentionally does not copy `intermediate/gbif_summaries` from S3.

```bash
scripts/local/sync_data_from_s3.sh
```

Optional overrides:

```bash
SOURCE_BUCKET=csdr-gbif-global-wetlands AWS_REGION=ap-southeast-2 scripts/local/sync_data_from_s3.sh
```

### 4. Verify setup and smoke-check COG reuse

```bash
scripts/local/verify_setup.sh
```

This verifies:
- Required CLI tools present
- AWS auth works (for sync)
- Public GBIF bucket is reachable anonymously
- Local wetlands + ecoregion rasters are readable
- Docker image builds
- `prepare_wetlands_cog.py` skips rebuild when `rebuild: false` and COG exists

## Running the Pipeline (Docker)

From SSH session:

```bash
cd ${ROOT_DIR}/gbif-global-wetlands
```

Build image:

```bash
docker build -t gbif-wetlands .
```

If `docker run` fails with an error like:
- `... error mounting ".../config.yaml" ... not a directory ... Are you trying to mount a directory onto a file ...`

this usually means the host-side config path is wrong (often `ROOT_DIR` is unset/empty, so Docker tries to mount `/gbif-global-wetlands/config.yaml`).

Quick checks/fixes:

```bash
# Ensure ROOT_DIR is set for this shell
export ROOT_DIR=$HOME/gbif_global_wetlands

# Confirm host path exists and is a file
ls -l "${ROOT_DIR}/gbif-global-wetlands/config.yaml"

# Optional: inspect accidental root-level path from bad ROOT_DIR expansion
ls -ld /gbif-global-wetlands /gbif-global-wetlands/config.yaml 2>/dev/null || true

# Optional: use an absolute config file path from current repo dir
CONFIG_MOUNT="$(pwd)/config.yaml:/app/config.yaml:ro"
# then replace the config mount in docker run with:
#   -v "${CONFIG_MOUNT}"
```

Run full pipeline:

```bash
docker run --rm \
  -e HOME=${HOME} \
  -v ${ROOT_DIR}/data:${ROOT_DIR}/data \
  -v ${ROOT_DIR}/gbif-global-wetlands/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/run_pipeline.py --config config.yaml
```

Optional: run full pipeline in background (`-d`):

```bash
docker run -d --name gbif-wetlands-run \
  -e HOME=${HOME} \
  -v ${ROOT_DIR}/data:${ROOT_DIR}/data \
  -v ${ROOT_DIR}/gbif-global-wetlands/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/run_pipeline.py --config config.yaml

# Follow container logs
docker logs -f gbif-wetlands-run

# Stop if needed
docker stop gbif-wetlands-run

# Remove container record after exit/stop
docker rm gbif-wetlands-run
```

Run by stage:

```bash
# Step 1: Reuse or rebuild wetlands COG (based on rebuild flag)
docker run --rm \
  -e HOME=${HOME} \
  -v ${ROOT_DIR}/data:${ROOT_DIR}/data \
  -v ${ROOT_DIR}/gbif-global-wetlands/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/prepare_wetlands_cog.py --config config.yaml

# Step 2: GBIF processing (reads GBIF from public S3, writes summaries locally)
docker run --rm \
  -e HOME=${HOME} \
  -v ${ROOT_DIR}/data:${ROOT_DIR}/data \
  -v ${ROOT_DIR}/gbif-global-wetlands/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/process_gbif.py --config config.yaml

# Step 3: Aggregate local partition summaries into local final outputs
docker run --rm \
  -e HOME=${HOME} \
  -v ${ROOT_DIR}/data:${ROOT_DIR}/data \
  -v ${ROOT_DIR}/gbif-global-wetlands/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/generate_outputs.py --config config.yaml

# Separate raster-only analysis: wetland pixels by ecoregion
docker run --rm \
  -e HOME=${HOME} \
  -v ${ROOT_DIR}/data:${ROOT_DIR}/data \
  -v ${ROOT_DIR}/gbif-global-wetlands/config.yaml:/app/config.yaml \
  gbif-wetlands \
  python3 src/generate_wetland_pixel_counts.py --config config.yaml
```

## Smoke Test Workflow

Run a limited-partition smoke test (keeps COG rebuild disabled):

```bash
scripts/local/smoke_test_pipeline.sh
```

The smoke test runs a limited GBIF pass, validates yearly outputs, and runs the
raster-only wetland pixel count analysis.

Optional overrides:

```bash
SMOKE_PARTITIONS=3 SMOKE_WORKERS=6 SMOKE_EXISTING_PARTITION_BEHAVIOR=overwrite scripts/local/smoke_test_pipeline.sh
# Skip image rebuild if unchanged:
SMOKE_BUILD_IMAGE=false scripts/local/smoke_test_pipeline.sh
# Change raster-only smoke depth (default is 6 windows):
SMOKE_WETLAND_PIXEL_MAX_WINDOWS=6 scripts/local/smoke_test_pipeline.sh
```

## Monitoring from Terminal (Background Runs)

Recommended in SSH sessions:

```bash
tmux new -s gbif
```

Use these checks while the detached container is running.

1. Container status and terminal output peek

```bash
# Confirm container is running
docker ps --filter name=gbif-wetlands-run

# Peek at recent terminal output
docker logs --tail 100 gbif-wetlands-run

# Stream terminal output continuously
docker logs -f gbif-wetlands-run
```

2. Pipeline log progress (written to local disk)

```bash
# Follow structured pipeline log
tail -n 100 -f ${ROOT_DIR}/data/logs/pipeline.log

# Quick status summary from recent log lines
grep -E "Found [0-9]+ GBIF partitions to process|Partitions processed|PIPELINE COMPLETED SUCCESSFULLY|PIPELINE FAILED" \
  ${ROOT_DIR}/data/logs/pipeline.log | tail -n 20
```

3. Progress by generated artifacts

```bash
# Count partition summaries written so far
find ${ROOT_DIR}/data/intermediate/gbif_summaries -maxdepth 1 -type f -name 'gbif_partition_summary_*' | wc -l

# Count yearly species outputs generated so far
find ${ROOT_DIR}/data/outputs -maxdepth 1 -type f -name 'species_wetland_counts_*.csv' | wc -l

# Check raster-only output file
ls -lh ${ROOT_DIR}/data/outputs/wetland_pixel_count.csv
```

4. System resource monitoring (whole machine + container)

```bash
# Whole-system CPU/RAM
htop
free -h
vmstat 1

# Container resource snapshot
docker stats --no-stream gbif-wetlands-run

# Disk capacity and growth
df -h ${ROOT_DIR}/data
du -sh ${ROOT_DIR}/data/intermediate/gbif_summaries
du -sh ${ROOT_DIR}/data/outputs
```

5. Completion / failure checks

```bash
# Exit code and completion status
docker inspect -f 'status={{.State.Status}} exit={{.State.ExitCode}} finished={{.State.FinishedAt}}' gbif-wetlands-run

# Confirm final success/failure message
docker logs --tail 200 gbif-wetlands-run | grep -E "PIPELINE COMPLETED SUCCESSFULLY|PIPELINE FAILED"
```

## Output Schema

Partition summary (`intermediate/gbif_summaries`):

```text
species, ecoregion, year,
class_0, class_180, class_181, class_182, class_183, class_184,
class_185, class_186, class_187, total_observations
```

Yearly global summaries (`outputs/species_wetland_counts_<year>.csv`):

```text
species, ecoregion, year,
class_0, class_180, class_181, class_182, class_183, class_184,
class_185, class_186, class_187,
wetland_observations, total_observations, wetland_fraction
```

Raster-only wetland pixel counts (`outputs/wetland_pixel_count.csv`):

```text
ecoregion,
class_180, class_181, class_182, class_183, class_184, class_185, class_186, class_187,
total_wetland_pixels
```

## Notes

- GPU is currently not used by this pipeline.
- Keep `processing.wetlands_cog.rebuild: false` to reuse existing COG unless tiles change.
- `processing.gbif_processing.existing_partition_behavior` controls existing partition handling:
- Use `"overwrite"` to refresh existing partition summaries in place.
- Use `"skip"` to resume and process only missing partition summaries.
- `scripts/local/smoke_test_pipeline.sh` defaults to `SMOKE_EXISTING_PARTITION_BEHAVIOR=overwrite` and passes that as a runtime override.
- GBIF filters include `year: 2000-2024` and `coordinateuncertaintyinmeters < 500`.

## References

- GBIF: https://www.gbif.org/
- GBIF on AWS public data: https://github.com/gbif/occurrence/blob/master/aws-public-data.md
- Zhang et al. (2023): Global wetlands dataset
