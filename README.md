# GBIF Global Wetlands Biodiversity Analysis

This pipeline intersects GBIF species occurrences with global 30 m wetland maps and the
RESOLVE 2017 terrestrial ecoregions, and summarises wetland use per species, ecoregion and
year. This version is the December 2026 rebuild for the latest journal submission of the
manuscript.

- GBIF snapshot `2026-12-01` (public AWS bucket, read anonymously), years 2000-2026 for the
  main and sensitivity products (2026 is a partial year).
- Main wetland layer: GWL_FCS30 2020 (static), as in the first submission.
- Annual supplementary layer: GWL_FCS30D 2000-2022, records of year Y sampled against layer Y.
- Ecoregions: RESOLVE 2017 raster, with a 2 px coastal fill (see Methodological notes).

The design and every decision (D1-D16) are recorded in
[`helpers/revision_2026_architecture.md`](helpers/revision_2026_architecture.md), the spec
of record. The output catalog is [`outputs/README.md`](outputs/README.md). The step-by-step
workstation runbook is [`scripts/local/REMOTE_WORKFLOW.md`](scripts/local/REMOTE_WORKFLOW.md).

## Architecture

One GBIF pass, many products (D1). Each of the 10,139 GBIF parquet partitions (274.6 GB) is
read from S3 once, base-filtered once, sampled once against the ecoregion raster and the 2020
wetland COG, and then handed to every enabled product. Each product writes its own
per-partition intermediate (`data/intermediate/<product>/`) and its own final outputs.

| Product | Output folder (`outputs/`) | What it produces | Uncertainty cap |
|---|---|---|---|
| `main_2020` | `main_gwl_fcs30_2020/` | species x ecoregion x year x 2020 class counts, one file per year | yes (< 500 m) |
| `sensitivity_2020` | `main_gwl_fcs30_2020/` | wetland / non-wetland counts within 1 px and 3 px of a 2020 wetland pixel | yes |
| `annual_gwl_fcs30d` | `annual_gwl_fcs30d/` | as `main_2020`, but year Y against GWL_FCS30D layer Y (2000-2022) | yes |
| `ecoregion_point_export` | `ecoregion_subsets/` (+ `data/ecoregion_subsets/`) | every point in ECO_IDs 488, 9, 749, 396, 231 as GeoParquet | no |
| `uncertainty_bins` | `uncertainty_sensitivity/` | observations by ecoregion x uncertainty bin x 2020 class | no |

Base filters, applied by the pass to every row (D2): year in [2000, 2026], kingdom Plantae or
Animalia, basis of record not LIVING_SPECIMEN or FOSSIL_SPECIMEN, taxon rank SPECIES,
coordinates and species not null, coordinates inside the combined bounds of the 2020 wetland
COG and the ecoregion raster. The uncertainty cap
(`coordinateuncertaintyinmeters` not null, >= 0 and < 500) is applied by each product that
needs it.

Besides the pass, the pipeline builds raster inputs (2020 COG, proximity COG, coastal-filled
ecoregion raster, GWL_FCS30D download and per-year VRTs) and raster-only products (wetland
pixel counts by ecoregion; 2020 wetland layer clipped to each export ecoregion).

## Repository structure

```text
gbif-global-wetlands/
├── README.md                    # this file
├── config.yaml                  # pipeline configuration (all keys below)
├── Dockerfile, requirements.txt # GDAL 3.11.5 image with ZSTD, pinned Python deps
├── src/
│   ├── run_pipeline.py          # stage runner (--only / --skip-<stage>)
│   ├── utils.py                 # config loading (${HOME}, ${REPO_DIR}), logging, validation
│   ├── gbif_pass.py             # D1: single GBIF pass, base filter, shared sampling, dispatch
│   ├── products/                # main_2020, sensitivity_2020, annual_gwl_fcs30d,
│   │                            # ecoregion_point_export, uncertainty_bins (+ base.py, registry)
│   ├── prepare_wetlands_cog.py            # GWL_FCS30 2020 tiles -> global COG
│   ├── prepare_wetland_sensitivity_cog.py # proximity COG for the sensitivity product
│   ├── prepare_ecoregion_fill.py          # D15: coastal-filled ecoregion raster
│   ├── prepare_gwl_fcs30d.py              # GWL_FCS30D download, verification, per-year VRTs
│   ├── wetland_pixel_counts.py            # wetland pixels by ecoregion (2020 and GWL_FCS30D)
│   ├── export_ecoregion_wetlands.py       # 2020 layer clipped to each export ecoregion (COG)
│   ├── generate_outputs.py                # aggregate products, write run_manifest.json
│   └── resources/               # gwl_fcs30_2020_tile_footprints.csv (D14: 962 2020 tile footprints),
│                                # resolve_ecoregion_2017_names.csv (ECO_ID -> ECO_NAME, 847 rows)
├── scripts/
│   ├── local/                   # setup, smoke, detached runs, status, stop, publish (see below)
│   │   └── REMOTE_WORKFLOW.md   # workstation runbook
│   └── analysis/oceania_investigation.py
├── tests/                       # pytest suite (synthetic rasters, no network)
├── outputs/                     # tracked results, see outputs/README.md
└── helpers/                     # architecture spec, project plan, dataset notes, manuscript
```

## Host layout

Every machine uses the same layout. On the workstation `<root>` is `$HOME/gbif_global_wetlands`.
The scripts derive `REPO_DIR` and `DATA_DIR` from their own location (override with env vars).

```text
<root>/
├── gbif-global-wetlands/            # this repository (REPO_DIR); outputs/ receives final results
└── data/                            # DATA_DIR, mirrors s3://csdr-gbif-global-wetlands/
    ├── wetlands_data/
    │   ├── cog/                     # wetlands_global_cog.tif, proximity COG
    │   └── GWL_FCS30D/<year>/*.tif, GWL_FCS30D/vrt/gwl_fcs30d_<year>.vrt
    ├── ecoregion_data/              # resolve_ecoregion_2017.tif, ..._filled_2px.tif (+ .json)
    ├── intermediate/<product>/      # per-partition parquet + _pass_stats.json
    ├── ecoregion_subsets/{points,wetlands}/   # large export files
    ├── outputs/                     # published copy of repo outputs/ (publish_outputs.sh)
    ├── logs/                        # pipeline.log, runs/<name>.txt, failed_partitions.txt
    ├── smoke/                       # workstation smoke runs
    └── tmp/
```

`config.yaml` uses `${HOME}/gbif_global_wetlands/data/...` and `${REPO_DIR}/outputs`; both
are expanded at load time (`REPO_DIR` defaults to the repository root). Run everything as
your normal user, not with `sudo`, so `$HOME` resolves correctly.

## Prerequisites

Workstation (full runs): Ubuntu LTS, Docker usable without sudo, git, rsync, AWS CLI,
>= 400 GB free disk (GWL_FCS30D is ~83 GB). AWS credentials are needed only for the project
bucket (`sync_data_from_s3.sh`, `publish_outputs.sh`); GBIF and GWL_FCS30D are read anonymously.

Dev machine (code, tests, small smoke runs): Python 3.12 venv at `<repo>/.venv`
(`pip install -r requirements.txt`; the rasterio wheel bundles a GDAL with ZSTD), optional
GDAL CLI, optional Docker Desktop.

## Setup

First-time workstation bootstrap (installs OS packages, adds you to the docker group,
creates the root, clones the repo):

```bash
REPO_URL=git@github.com:<org>/gbif-global-wetlands.git scripts/local/setup_env.sh
```

Routine update, input data, image and checks:

```bash
cd $HOME/gbif_global_wetlands/gbif-global-wetlands
scripts/local/update_repo.sh                 # git fetch + pull --ff-only (BRANCH=main by default)
scripts/local/sync_data_from_s3.sh           # inputs only; --with-outputs / --with-logs for history
docker build -t gbif-wetlands .              # only when Dockerfile or requirements.txt change
scripts/local/remote_preflight.sh            # read-only go/no-go report, non-zero exit on FAIL (checks below)
scripts/local/verify_setup.sh                # optional quick check incl. a container write test
```

The proximity COG (`wetlands_sensitivity_proximity_px3_cog.tif`) is not in S3; it exists on
the workstation and can be rebuilt by the `sensitivity-cog` stage with `rebuild: true`.

`remote_preflight.sh` checks, among others: the proximity COG exists (FAIL if missing) and its
declared nodata is none or `sensitivity.proximity_nodata_value` (255), because
`sensitivity_2020` refuses any other value (WARN otherwise; read with `gdalinfo` on the host or
in the image); free disk under `DATA_DIR` (WARN below `MIN_FREE_GB`, default 400 GB); and,
while the GWL_FCS30D download is incomplete, at least `GWL_MIN_FREE_GB` (default 150 GB) free
(FAIL otherwise). Both thresholds are environment variables.

Dev machine:

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest tests -q
```

## Running the pipeline

`src/run_pipeline.py --config config.yaml` runs the stages below in this order. Stages whose
inputs already exist are no-ops; a stage gated on a product is skipped when that product is
disabled.

| Stage | Module | Gate | Does |
|---|---|---|---|
| `wetland-cog` | `prepare_wetlands_cog` | | builds the 2020 COG only when missing or `rebuild: true` |
| `sensitivity-cog` | `prepare_wetland_sensitivity_cog` | `sensitivity_2020` | builds the proximity COG when missing or `rebuild: true` |
| `ecoregion-fill` | `prepare_ecoregion_fill` | | writes `resolve_ecoregion_2017_filled_<N>px.tif` (~20 s); no-op when it exists or N = 0 |
| `gwl-prepare` | `prepare_gwl_fcs30d` | `annual_gwl_fcs30d` | downloads GWL_FCS30D tiles (resumable), verifies sizes, builds per-year VRTs |
| `gbif-pass` | `gbif_pass` | | the single GBIF pass feeding all enabled products |
| `pixel-counts` | `wetland_pixel_counts` | | wetland pixels by ecoregion for the 2020 COG and each GWL_FCS30D year |
| `ecoregion-wetlands` | `export_ecoregion_wetlands` | `ecoregion_point_export` | clips the 2020 COG to each export ecoregion |
| `outputs` | `generate_outputs` | | aggregates every product, writes `run_manifest.json` |

Flags:

```bash
python src/run_pipeline.py --config config.yaml                    # all stages
python src/run_pipeline.py --skip-wetland-cog --skip-sensitivity-cog
python src/run_pipeline.py --only outputs                          # repeatable; overrides --skip-*
python src/run_pipeline.py --only ecoregion-fill --only gwl-prepare
```

There is one `--skip-<stage>` flag per stage name. Modules can also be run on their own, e.g.
`src/prepare_gwl_fcs30d.py --years 2020 2021 --bbox 140 -40 155 -25`,
`src/wetland_pixel_counts.py --layer gwl_fcs30d --years 2020 --max-tiles 4`,
`src/prepare_ecoregion_fill.py --rebuild`, `src/export_ecoregion_wetlands.py --estimate-only`,
`src/generate_outputs.py --product main_2020` (see each module's `--help`).

Environment overrides:

| Variable | Effect |
|---|---|
| `GBIF_EXISTING_PARTITION_BEHAVIOR` | `skip` or `overwrite`; overrides `processing.gbif_pass.existing_partition_behavior` |
| `GBIF_OUTPUT_BEHAVIOR` | `skip` or `overwrite`; overrides `outputs.existing_output_behavior` |
| `GDAL_CACHEMAX`, `GDAL_NUM_THREADS` | GDAL tuning (image default 2048 MB / 2 threads); pass workers replace `GDAL_CACHEMAX` with `performance.raster_cache_max_gb` and pixel-count workers set their own |
| `REPO_DIR`, `DATA_DIR` | repository and data roots used by the scripts (and `${REPO_DIR}` in config) |
| `IMAGE_TAG`, `RUN_PREFIX`, `S3_BUCKET` | script defaults `gbif-wetlands`, `gbif-run`, `csdr-gbif-global-wetlands` |

`run_detached.sh` forwards `GBIF_EXISTING_PARTITION_BEHAVIOR`, `GBIF_OUTPUT_BEHAVIOR`,
`AWS_PROFILE`, `AWS_REGION`, `AWS_DEFAULT_REGION`, `GDAL_CACHEMAX` and `GDAL_NUM_THREADS` into
the container when they are set in the calling shell. The legacy
`GBIF_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR` is gone: the single pass serves every product,
so `GBIF_EXISTING_PARTITION_BEHAVIOR` applies to all of them.

Resuming: with `existing_partition_behavior: skip` a partition is skipped only when every
enabled product already has its intermediate, so re-running the same command resumes.
Each product's `data/intermediate/<product>/_pass_stats.json` is written twice: at pass START
with `status: "running"` (snapshot, base filters, the product's uncertainty cap, ecoregion
raster and wetland-coverage signature, partition window, start time) and at the end with the
final run record. A resume therefore validates the config even after a killed first run: the
pass refuses to skip over intermediates written under another snapshot, other base filters or
cap (D2), or another ecoregion raster / coverage signature (D14/D15); use
`GBIF_EXISTING_PARTITION_BEHAVIOR=overwrite` in that case. If such an overwrite pass is itself
interrupted (stats still `running`, `mixed_settings_risk: true`), old and new intermediates may
sit side by side, so `skip` is refused until an overwrite pass finishes. A run that never wrote
its final record shows up as `interrupted` in the stats history. While the stats say `running`,
`generate_outputs` marks the product incomplete. The annual product also tags each
intermediate with the GWL_FCS30D layer years sampled and the sampling mode; when that changes
(e.g. a missing year was downloaded later) `skip` redoes exactly those partitions, and
aggregation refuses intermediates with a stale tag.

Partition window: `processing.gbif_pass.partition_start` (1-based, null = 1) and
`max_partitions` select a slice of the sorted partition listing. Intermediates keep the true
partition index (e.g. `..._05000.parquet`), and aggregation only uses intermediates inside the
latest pass window. A run with `max_partitions` set or `partition_start` > 1 is never
`complete` in the manifest.

## Smoke test

Smoke results go to a separate smoke root (outputs, intermediates, temp, log), never into the
repo `outputs/`. `smoke_test_pipeline.sh` regenerates the config overlay on every run with
`scripts/local/make_smoke_config.py` (from `config.yaml` + preset + the arguments after `--`);
nothing has to be written by hand. It goes to `<repo>/config.smoke.yaml` (gitignored) unless
`--config-out FILE`; an existing file without the generator's header is never overwritten
(`--force` to override). Because the script deletes `<smoke-root>/{outputs,intermediate,
ecoregion_subsets,tmp}` before each run, it refuses a smoke root that is, or contains, `$HOME`,
`REPO_DIR` or `DATA_DIR`.

Workstation (5 partitions, all products, pixel counts capped, Docker, detached):

```bash
scripts/local/smoke_test_pipeline.sh --detach
scripts/local/run_status.sh                      # wait until gbif-run-smoke-* has exited
scripts/local/smoke_test_pipeline.sh --check-only
```

Dev Mac (venv; 2 partitions, 4 workers, sensitivity disabled because the proximity COG is
not local, annual years 2020-2021 on an eastern Australia tile subset, lon 140..155, lat -40..-25):

```bash
scripts/local/smoke_test_pipeline.sh --runner venv --preset mac -- --ecoregions 186 187
# start at a populous partition so every product sees real points (partition 5000 holds
# ~146,000 base-filtered records in ECO_ID 664, European Atlantic mixed forests)
scripts/local/smoke_test_pipeline.sh --runner venv --preset mac -- \
    --partition-start 5000 --max-partitions 1 --workers 2 --ecoregions 664
```

The first GBIF partitions are small and sparse; `--partition-start N` sets
`processing.gbif_pass.partition_start`. The second command took ~40 s end to end on the dev
Mac (GBIF pass ~11 s, clipping the 2020 layer to ECO_ID 664 ~25 s).

The generated config points at `DATA_DIR` (`<repo>/../data` on the Mac) and the
`gwl-prepare` stage downloads only the tiles in the bbox (~45 MB). With `--preset mac` the
smoke root defaults to `${TMPDIR:-/tmp}/gbif_wetlands_smoke`, outside OneDrive. The smoke run skips only `wetland-cog` and `sensitivity-cog` (override with
`SMOKE_PIPELINE_ARGS`). The check validates intermediates, manifests (incomplete is accepted
because `max_partitions` or `partition_start` is set) and the main yearly files.

## Detached runs and monitoring

Full runs on the workstation use a named, detached container (D12) that survives SSH
disconnects. The container runs as your uid:gid, mounts the repo read-only, the repo
`outputs/` and `DATA_DIR` read-write.

```bash
scripts/local/run_detached.sh --name gbif-run-prepare -- --only ecoregion-fill --only gwl-prepare
scripts/local/run_detached.sh --name gbif-run-full --memory 230g
scripts/local/run_detached.sh --dry-run          # print the docker command only
```

Arguments after `--` go to `run_pipeline.py`. Other options: `--config`, `--cpus`, `--env
KEY=VALUE`, `--mount DIR`, `--as-root`, `--no-aws`, `--allow-concurrent` (only one `gbif-run-*`
container may run otherwise). The run record (command, git commit, image id) is written to
`data/logs/runs/<name>.txt`.

```bash
scripts/local/run_status.sh                  # containers, CPU/mem, log tail, partitions per product, disk, manifests
docker logs -f --tail 100 gbif-run-full      # Ctrl-C detaches only
tail -f $HOME/gbif_global_wetlands/data/logs/pipeline.log
docker wait gbif-run-full                    # blocks, prints the exit code
scripts/local/stop_run.sh gbif-run-full      # SIGTERM, SIGKILL after 120 s (--timeout, --rm)
```

Failed partitions (with `continue_on_partition_error: true`) are listed in
`data/logs/failed_partitions.txt`. Re-run the same command to resume after a stop or crash;
`run_status.sh` shows each product's pass status from `_pass_stats.json` (`running` with its
start time while a pass is active or after it was killed, else the final status).

## Publish

After the full run is checked and the small outputs are committed:

```bash
scripts/local/publish_outputs.sh                           # dry run (default): manifest check + rsync preview, no AWS calls
scripts/local/publish_outputs.sh --yes                     # back up data/outputs, rsync, S3 sync
scripts/local/publish_outputs.sh --yes --s3-backup         # also copy S3 outputs/ to outputs_previous_<YYYYMMDD_HHMMSS>/ first
scripts/local/publish_outputs.sh --yes --allow-s3-delete   # accept S3 deletions shown in the preview
```

Steps: refuse unless every enabled product's `run_manifest.json` reports complete
(`check_manifests.py`); copy `data/outputs` to `data/outputs_previous_<YYYYMMDD_HHMMSS>/`
and then remove older `data/outputs_previous_*` folders, so only the most recent backup is
kept (`--no-backup` to skip); `rsync --delete` repo `outputs/` to `data/outputs/`; `aws s3 sync --delete` to
`s3://csdr-gbif-global-wetlands/outputs/`; `aws s3 sync` (no delete) of `data/ecoregion_subsets/`
to `s3://csdr-gbif-global-wetlands/ecoregion_subsets/`. With `--yes`, S3 deletions are previewed
and the script stops if there are any, unless `--allow-s3-delete`. It also refuses while a
`gbif-run-*` container is active. S3 backups (`--s3-backup`) use the same timestamp and are
never removed by the script. The manifest check reads only `run_manifest.json` files; the
pixel-count and wetland-COG manifests are not checked.

## Configuration reference

All keys in `config.yaml`. Paths may use `${HOME}` and `${REPO_DIR}`.

`local_storage`
- `base_dir`: data root (`${HOME}/gbif_global_wetlands/data`).
- `wetlands_tile_dir`: GWL_FCS30 2020 source tiles (used only to build the COG).
- `wetlands_cog_path`, `wetlands_vrt_path`: 2020 global COG and its build VRT.
- `wetland_sensitivity_proximity_cog_path`: proximity COG for `sensitivity_2020`.
- `ecoregion_cog_path`: raw RESOLVE 2017 raster.
- `ecoregion_filled_cog_path`: coastal-filled raster; `{pixels}` = `ecoregion.coastal_fill_pixels`.
- `output_root`: final outputs (`${REPO_DIR}/outputs`, D5).
- `intermediate_dir`: per-product partition intermediates.
- `gwl_fcs30d_dir`: GWL_FCS30D tiles and VRTs.
- `ecoregion_subsets_dir`: large export files.
- `log_dir`, `temp_dir`: logs and scratch space.

`gbif`
- `bucket`, `snapshot_date`, `base_path`: GBIF source (`gbif-open-data-ap-southeast-2`, `2026-12-01`).
- `filters.year_min` / `year_max`: 2000 / 2026.
- `filters.coordinate_uncertainty_max_m`: 500; the per-product cap (D2).
- `filters.kingdoms`, `exclude_basis_of_record`, `taxon_rank`, `require_coordinates`: base filters.
- `columns`: GBIF columns read from every partition (products may add more).
- `sampling.chunk_size`: points per raster sampling call (50,000).

`ecoregion`
- `fallback_value`: -1, for points outside the ecoregion raster (beyond +-80 degrees latitude).
- `coastal_fill_pixels`: 2; 0 disables the coastal fill (D15).

`sensitivity`
- `buffer_pixels`: [1, 3]; the proximity COG max distance is the largest value.
- `proximity_nodata_value`: 255.

`wetlands`
- `process_all`, `tile_folders`: which 2020 source tile folders build the COG.
- `tile_footprints_csv`: 2020 tile footprints for the coverage test (D14); null disables it.
- `wetland_classes`: 0 and 180..187 with labels.
- `cog.filename`, `compression`, `blocksize`, `dtype`, `nodata`: describe the 2020 COG (uint8, no nodata).

`products.<name>` (each has `enabled` and `output_subdir`)
- `sensitivity_2020.buffer_pixels`: same list as `sensitivity.buffer_pixels`.
- `annual_gwl_fcs30d.year_min` / `year_max`: 2000 / 2022 (clipped to the GWL_FCS30D range).
- `annual_gwl_fcs30d.sampling_mode`: `tiles` (exact, default, D16) or `vrt`.
- `ecoregion_point_export.ecoregions`: [488, 9, 749, 396, 231].
- `ecoregion_point_export.uncertainty_max_m`: null (no cap).
- `ecoregion_point_export.write_covering_bbox`: false (no GeoParquet per-row bbox column).
- `ecoregion_point_export.eco_names_csv`: `${REPO_DIR}/src/resources/resolve_ecoregion_2017_names.csv`
  (UTF-8, `ECO_ID,ECO_NAME`, all 847 RESOLVE 2017 ecoregions). Names appear only in
  `outputs/ecoregion_subsets/` (`catalog.csv`/`catalog.json`, `summary_by_ecoregion.csv` and
  its two manifests); every count table stays keyed by ECO_ID. A missing file falls back to built-in names for the five
  default ECO_IDs (with a warning).
- `uncertainty_bins.bin_edges_m`: [0, 50, 100, 200, 300, 500, 1000, 5000, 10000]; last bin is 10000+.

`processing`
- `wetlands_cog.rebuild`, `wetland_sensitivity_cog.rebuild`, `ecoregion_fill.rebuild`: false = reuse existing files.
- `pixel_counts.parallel_workers`: null = min(32, cpu_count - 1).
- `pixel_counts.max_tiles` / `max_windows`: smoke caps (null = all; CLI flags win).
- `gbif_pass.parallel_workers`: 16.
- `gbif_pass.existing_partition_behavior`: `skip` (resume) or `overwrite`.
- `gbif_pass.max_partitions`: null, or N for smoke runs.
- `gbif_pass.partition_start`: null (= 1), or the 1-based first partition of the window
  (`make_smoke_config.py --partition-start`).
- `gbif_pass.start_method`: `forkserver`.
- `gbif_pass.max_tasks_per_worker`: 200 (worker recycling). The pass does NOT use
  `ProcessPoolExecutor(max_tasks_per_child=...)`: in CPython 3.12 (gh-115634) an exiting
  worker is not replaced and the pool hangs. Instead the tasks run in batches of
  `parallel_workers x max_tasks_per_worker` on a fresh pool per batch (workers exit between
  batches and run their close hooks). null = one pool for all tasks.
- `gbif_pass.continue_on_partition_error`: false; true logs failures and continues.
- `aggregation.chunk_size`: intermediates combined per aggregation chunk (250).

`outputs`
- `existing_output_behavior`: `overwrite` or `skip`.
- `wetland_pixel_count_file`: `wetland_pixel_count.csv`.

`gwl_fcs30d`
- `s3_bucket`, `s3_region`, `s3_prefix`: source.coop mirror (anonymous, us-west-2).
- `items_parquet_url`: STAC-GeoParquet index of all tiles.
- `year_min` / `year_max`: 2000 / 2022 (or a `years` list).
- `tile_filter_bbox`: null, or [minx, miny, maxx, maxy] for smoke subsets.
- `build_cog`: false (per-year VRT, no global COG, D4).

`publish.s3_bucket`: `csdr-gbif-global-wetlands`.

`logging`: `level`, `format`, `log_to_file`, `log_file`.

`performance`
- `raster_cache_max_gb`: GDAL block cache per pass worker (6; 16 workers = 96 GB worst case).
- `wetlands_cog_translate_cache_gb`: cache for the COG builds.
- `notes.*`: informational peak-memory figures.

Optional keys read with defaults (not in `config.yaml`): `products.annual_gwl_fcs30d.max_open_tiles`,
`products.ecoregion_point_export.{row_group_size, compression}`,
`processing.ecoregion_wetlands.{compression, blocksize, chunk_size, existing_output_behavior}`,
`gwl_fcs30d.{download_concurrency, download_max_retries}`.

## Outputs

Final tables land in the repo `outputs/` tree as `.csv.gz` / `.csv` plus one
`run_manifest.json` per folder (snapshot, filters, years, partition coverage, git commit,
software versions, ecoregion raster and coverage definition). The `pixel-counts` stage writes
its own `run_manifest_pixel_counts.json` and the `ecoregion-wetlands` stage
`ecoregion_subsets/run_manifest_wetland_cogs.json`. All tables and manifests are written
atomically (temp file + rename). Re-running with identical data gives byte-identical `.csv.gz`
files on the same platform. The zlib library differs between platforms (macOS venv vs the
Linux image), so byte identity is only guaranteed per platform; the decompressed content is
identical everywhere. Large files (GeoParquet points,
clipped COGs, GWL_FCS30D tiles, intermediates) stay under `data/` and in S3.
[`outputs/README.md`](outputs/README.md) documents every folder, column and provenance, and
shows how to read the files in R. Previous results are in
`outputs/legacy_snapshot_2024-12-01/`.

## Methodological notes (changes from the legacy run)

1. **Records without wetland-map coverage are reported as unmapped (D14).** The 2020 COG is
   uint8 with no nodata value and covers lon -175..180, lat -60..80.11. Ocean, non-wetland land
   and areas without a source tile all read 0, so the legacy `class_0` mixed all three. There
   are no 2020 tiles over Oceania islands, Antarctica, New Caledonia, Vanuatu or the Chatham
   Islands. A record is now unmapped when it is outside the COG extent, masked, or reads 0
   outside every one of the 962 source tile footprints. It is counted in `class_unmapped`
   (main, uncertainty bins, export summary), `unmapped` (sensitivity) or `wetland_class` -1
   (point export) and excluded from totals and fractions. This also fixes a legacy sensitivity
   bug: out-of-extent points read as proximity distance 0 and were counted as wetland at every
   buffer. Ocean inside a 2020 tile is still class 0; the 2020 layer cannot separate it.
2. **Ecoregion coastal fill (D15).** The RESOLVE raster has no nodata value and 0 means both
   ocean and ECO_ID 0 "Rock and Ice". In the legacy run 13 % of all observations and 20 % of
   wetland observations landed on 0, mostly on coasts. Cells with value 0 within 2 px (~2 km)
   of an ecoregion now take the nearest ECO_ID (2,604,825 cells). The pass, pixel counts and
   clips all use the filled raster. `ecoregion.coastal_fill_pixels: 0` restores the raw raster.
   Remaining ecoregion 0 is still ocean/off-mask plus Rock and Ice.
3. **Uncertainty cap per product (D2).** The < 500 m cap applies to `main_2020`,
   `sensitivity_2020` and `annual_gwl_fcs30d`. The point export and uncertainty bins keep every
   base-filtered record with its uncertainty (NaN allowed) so thresholds can be tested.
4. **Empty partitions write empty intermediates.** A partition with no rows after filtering
   now gets an empty intermediate per product, so a resumed run does not re-read it and the
   manifest coverage check can confirm all 10,139 partitions were processed.
5. **Annual product columns and comparability (D7).** The annual files add `class_188`
   (undocumented GWL_FCS30D class) and `class_unmapped` (value 255, no tile, outside the
   raster); both are excluded from the totals. GWL_FCS30D 2020 is a different product
   generation from GWL_FCS30 2020: in the eastern Australia test region it has 43.8 % more
   wetland pixels. Annual levels are internally consistent across 2000-2022 but should not be
   compared directly with the main product; see `wetland_pixel_count_2020_vs_2020d.csv`.
6. **Rows with zero totals.** A species x ecoregion x year row can have
   `total_observations` = 0 and `class_unmapped` > 0 (all its records were unmapped).
   `wetland_fraction` is 0 there; filter on `total_observations > 0` before computing fractions.
7. **Arctic band (lat 80.004..80.111).** The 2020 COG reaches lat 80.111 but the ecoregion
   raster stops at lat 80.004. Records in that band get `ecoregion` -1 in the pass (outside the
   ecoregion raster, fallback), while the 2020 pixel counts assign wetland pixels there to
   ecoregion 0 (the ecoregion raster has no nodata value, so pixels beyond its edge read 0).
   The band is tiny, but the -1 / 0 rows do not match between the two tables.

## Troubleshooting

- **OneDrive (dev Mac).** The repo and data folder live in OneDrive, where random-access and
  incremental writes are unreliable (boto3 `download_file` timed out; Docker Desktop log writes
  fail with `Errno 35 Resource deadlock avoided`). Keep smoke roots and temp dirs outside
  OneDrive (`--preset mac` does this). Not an issue on the Linux workstation.
- **uid/gid and root-owned files.** Containers run as your uid:gid. Files left by older root
  containers block writes; fix once with
  `sudo chown -R $(id -u):$(id -g) $HOME/gbif_global_wetlands/data/logs $HOME/gbif_global_wetlands/data/intermediate`.
  `remote_preflight.sh` reports such paths. If `docker info` fails, add yourself to the docker group.
- **Config not visible in the container.** `run_detached.sh` requires the config under
  `REPO_DIR`, `DATA_DIR` or a `--mount` dir.
- **ZSTD.** GWL_FCS30D tiles are ZSTD-compressed. The image (GDAL 3.11.5) fails the build if
  rasterio is not linked to the image GDAL or GTiff lacks ZSTD; `remote_preflight.sh` checks it.
  Rebuild the image after `Dockerfile`/`requirements.txt` changes.
- **Missing GWL_FCS30D years.** The annual product fails if no year is present and skips
  records of missing years with a warning. Re-run `--only gwl-prepare` (it resumes).
- **Proximity COG nodata.** In the proximity COG, 255/nodata inside the raster means no
  wetland within the max distance (non-wetland). Points outside the raster are `unmapped`.
  The declared nodata must be none or 255; `sensitivity_2020` refuses any other value
  (`remote_preflight.sh` warns about it).
  The COG is not in S3 and is not available on the Mac (the mac preset disables
  `sensitivity_2020`).
- **CPU and memory oversubscription.** The pass runs 16 worker processes; the image sets
  `GDAL_NUM_THREADS=2` so GDAL does not start a thread per CPU in each worker.
  `performance.raster_cache_max_gb` is the GDAL cache per pass worker. In code, set
  `GDAL_CACHEMAX` through `os.environ`, not `rasterio.Env` (that slowed sampling 3.5-9x). Use
  `--memory` on `run_detached.sh` to cap the container.
- **Pass refuses to skip.** Intermediates written under another snapshot, other base filters
  or uncertainty cap, or another ecoregion raster / coverage signature are not reused, nor are
  intermediates left by an interrupted overwrite pass that changed those settings; run with
  `GBIF_EXISTING_PARTITION_BEHAVIOR=overwrite` (over every partition present) or clear
  `data/intermediate/<product>/`.
- **Disk for GWL_FCS30D.** While the download is incomplete, `remote_preflight.sh` fails below
  `GWL_MIN_FREE_GB` (150 GB) free; free space or set the variable deliberately.

## Data sources and citations

- GBIF occurrence data, snapshot 2026-12-01, AWS open data
  (https://github.com/gbif/occurrence/blob/master/aws-public-data.md).
- GWL_FCS30 2020: Zhang, X., Liu, L., Zhao, T., Chen, X., Lin, S., Wang, J., Mi, J. & Liu, W.
  (2023). GWL_FCS30: a global 30 m wetland map with a fine classification system using
  multi-sourced and time-series remote sensing imagery in 2020. *Earth System Science Data*
  15, 265-293. doi:10.5194/essd-15-265-2023.
- GWL_FCS30D: Liu, L. & Zhang, X. (2023). GWL_FCS30D dataset. Zenodo,
  doi:10.5281/zenodo.10068479. Zhang, X., Liu, L., Zhao, T., Wang, J., Liu, W. & Chen, X.
  (2024). Global annual wetland dataset at 30 m with a fine classification system from 2000 to
  2022. *Scientific Data* 11, 310. doi:10.1038/s41597-024-03143-0. Licence CC-BY-4.0; the
  producers ask to be contacted before use in analysis papers.
- GWL_FCS30D is read from the cloud-optimised mirror on Source Cooperative
  (`portolan-mirrors/gwl-fcs30d`, https://source.coop/portolan-mirrors/gwl-fcs30d); thanks to
  the mirror maintainers.
- RESOLVE Ecoregions 2017: Dinerstein, E. et al. (2017). An ecoregion-based approach to
  protecting half the terrestrial realm. *BioScience* 67, 534-545. doi:10.1093/biosci/bix014.
