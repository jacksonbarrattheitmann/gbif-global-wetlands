# Global Wetland Biodiversity Analysis - Project Plan

## Project status

**Status (December 2026): revision 2026 pipeline implemented and smoke-tested on the dev Mac;
full workstation run pending.**

Context: rebuild for the latest journal submission of the manuscript. The tasks T1-T5 and
the design decisions D1-D16 are specified in `helpers/revision_2026_architecture.md` (spec of
record). This plan summarises them; where the two differ, the spec wins.

Implemented:
- One GBIF pass feeding five products (main, sensitivity, annual, ecoregion export,
  uncertainty bins), with per-product intermediates, resumable runs and run manifests.
- GWL_FCS30D 2000-2022 download from the source.coop mirror with size/checksum verification
  and per-year VRTs; exact per-tile sampling.
- Wetland-map coverage test ("unmapped") for every product (D14) and the 2 px ecoregion
  coastal fill (D15).
- Wetland pixel counts by ecoregion for the 2020 COG and every GWL_FCS30D year.
- Ecoregion subsets: GeoParquet points and clipped 2020 COGs for five ECO_IDs.
- Oceania investigation (`outputs/oceania_investigation/`).
- Docker image on the GDAL 3.11.5 base (ZSTD), detached-run, status, stop, preflight and
  publish scripts; pytest suite.
- Review fixes (December 2026): partition window (`processing.gbif_pass.partition_start`,
  `make_smoke_config.py --partition-start`); worker recycling by re-creating the pool every
  `parallel_workers x max_tasks_per_worker` tasks (CPython gh-115634: `max_tasks_per_child`
  hangs); pass stats written at pass start (`running`) and end, so resumes validate snapshot,
  filters, cap and sampling signature even after a killed run; annual intermediates tagged
  with the layer years sampled and the sampling mode; atomic tables, stats and manifests;
  ECO_ID -> name table `src/resources/resolve_ecoregion_2017_names.csv` (names only in the
  ecoregion-subset catalog/summary); `run_manifest_pixel_counts.json` for the pixel counts;
  preflight checks of the proximity COG nodata and of free disk for the GWL_FCS30D download;
  smoke-root guard; timestamped publish backups.
- Legacy outputs moved to `outputs/legacy_snapshot_2024-12-01/`.

## Project overview

The project intersects GBIF species occurrences with global 30 m wetland maps and RESOLVE
2017 terrestrial ecoregions to:
- identify which observations fall in wetland classes,
- summarise species-level and species-by-ecoregion wetland use, split by year,
- quantify wetland pixel availability per class in each ecoregion,
- test the sensitivity of these results to wetland proximity, map year and coordinate
  uncertainty.

Review tasks (spec section 2):
- T1: re-run on GBIF 2026-12-01, years 2000-2026, static GWL_FCS30 2020, < 500 m uncertainty,
  plus 1 px / 3 px sensitivity and pixel counts.
- T2: annual analysis, year Y records against GWL_FCS30D layer Y (2000-2022), plus annual
  pixel counts and a 2020 vs 2020D comparison.
- T3: Oceania investigation.
- T4: point and wetland-layer exports for ECO_IDs 488, 9, 749, 396, 231.
- T5: coordinate-uncertainty sensitivity (uncertainty kept in T4; global bin table).

## Tech stack

Execution:
- Analysis workstation (Ubuntu, 32-core Threadripper, 256 GB RAM, 4 TB disk), reached over
  SSH; runs in Docker as detached containers.
- Dev machine (Apple Silicon Mac): code, tests and small smoke runs in a Python 3.12 venv.
- GitHub carries code from the dev machine to the workstation (push, then pull).

Software: Docker image `ghcr.io/osgeo/gdal:ubuntu-small-3.11.5` with rasterio compiled
against the image GDAL; pinned `requirements.txt` (numpy, pandas, pyarrow, duckdb, rasterio,
geopandas, shapely, pyproj, boto3, s3fs, pyyaml, loguru, psutil, pytest).

## Data sources

- **GBIF occurrences**: public bucket `s3://gbif-open-data-ap-southeast-2/`, snapshot
  `2026-12-01` (10,139 parquet partitions, 274.6 GB), anonymous access. 2026 is a partial year.
- **GWL_FCS30 2020** (main layer): global COG built from 962 5x5-degree source tiles; uint8,
  DEFLATE, classes 0 and 180-187, **no nodata value**; extent lon -175..180, lat -60..80.11.
  Ocean, non-wetland land and areas without a tile all read 0. No tiles over Oceania islands,
  Antarctica, New Caledonia, Vanuatu or the Chatham Islands. Tile footprints are in
  `src/resources/gwl_fcs30_2020_tile_footprints.csv`.
- **GWL_FCS30D** (annual layer, new): source.coop mirror
  `s3://us-west-2.opendata.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/` (anonymous,
  us-west-2), years 2000-2022, 957 tiles per year, uint8, ZSTD, nodata 255 (ocean), classes 0,
  180-188 (188 undocumented, a few tiles). Tiles overlap by ~0.75 px with offset pixel grids.
  ~3.6 GB per year, ~83 GB in total. STAC-GeoParquet index `items.parquet`. GWL_FCS30D 2020 is
  not the same map as GWL_FCS30 2020 (+43.8 % wetland pixels in the eastern Australia test
  region). Details: `helpers/gwl_fcs30d_notes.md`.
- **RESOLVE Ecoregions 2017**: `resolve_ecoregion_2017.tif`, uint16, ~1 km, ECO_ID values.
  Caveats: no nodata value; value 0 means both ocean/background and ECO_ID 0 "Rock and Ice";
  in the legacy run 13 % of all and 20 % of wetland observations landed on 0. The pipeline
  uses a 2 px coastal-filled copy (D15); -1 is the fallback outside +-80.004 degrees latitude.
  Arctic band caveat: lat 80.004..80.111 is inside the 2020 COG but beyond the ecoregion
  raster, so the pass gives those records ecoregion -1 while the 2020 pixel counts give their
  pixels ecoregion 0.
- **Proximity COG** (sensitivity): distance in pixels to the nearest 2020 wetland pixel, max
  3 px, nodata 255. Exists only on the workstation (not in S3).
- Project bucket `s3://csdr-gbif-global-wetlands/` holds input rasters, published outputs and
  ecoregion subsets.

## Analysis workflow

Stages of `src/run_pipeline.py`, in order (each can be skipped with `--skip-<stage>` or run
alone with `--only <stage>`):

1. `wetland-cog`: reuse or build the GWL_FCS30 2020 COG.
2. `sensitivity-cog`: reuse or build the proximity COG (if `sensitivity_2020` is enabled).
3. `ecoregion-fill`: build `resolve_ecoregion_2017_filled_2px.tif` (+ JSON stats sidecar).
4. `gwl-prepare`: download GWL_FCS30D tiles for the configured years, verify, build VRTs.
5. `gbif-pass`: list partitions, read each once from S3, apply base filters, sample the
   ecoregion raster and the 2020 COG (with the coverage test), dispatch to every enabled
   product. Each product applies the uncertainty cap if it needs it and writes a per-partition
   intermediate (empty partitions included).
6. `pixel-counts`: wetland pixels by ecoregion, 2020 COG and each GWL_FCS30D year (per tile,
   parallel, cached per year).
7. `ecoregion-wetlands`: clip the 2020 COG to each export ecoregion (COG, nodata 255 outside).
8. `outputs`: each product aggregates its intermediates into final tables in the repo
   `outputs/` tree and a `run_manifest.json` is written per folder.

Products:

| Product | Output | Cap | Notes |
|---|---|---|---|
| `main_2020` | `outputs/main_gwl_fcs30_2020/species_wetland_counts_<YYYY>.csv.gz` | < 500 m | legacy schema + `class_unmapped` |
| `sensitivity_2020` | `outputs/main_gwl_fcs30_2020/species_wetland_sensitivity_counts.csv.gz` | < 500 m | legacy schema + `unmapped` |
| `annual_gwl_fcs30d` | `outputs/annual_gwl_fcs30d/species_wetland_counts_annual_<YYYY>.csv.gz` | < 500 m | 2000-2022, `class_188`, `class_unmapped` |
| `ecoregion_point_export` | `data/ecoregion_subsets/points/*.parquet` + catalog in `outputs/ecoregion_subsets/` | none | uncertainty kept |
| `uncertainty_bins` | `outputs/uncertainty_sensitivity/*.csv` | none | ecoregion x bin x class |

Schemas: spec section 5 and `outputs/README.md`.

## Decisions summary

The full list with rationale is in `helpers/revision_2026_architecture.md` section 3.
- D1 one GBIF pass, many products; D2 base filters vs per-product uncertainty cap.
- D3 years: 2000-2026 main/sensitivity, 2000-2022 annual.
- D4 GWL_FCS30D as per-tile COGs + one VRT per year (no global per-year COG; benchmark
  VRT/COG = 1.44x, below the 3x threshold).
- D5/D6 outputs written into the repo `outputs/` as `.csv.gz` + `run_manifest.json`;
  publish script copies them to `data/outputs` and S3.
- D7/D14 unmapped records reported separately and excluded from totals in every product.
- D8/D9 ecoregion clips from the RESOLVE raster; GeoParquet point exports.
- D10 legacy outputs moved; D11 GDAL 3.11.5 image with ZSTD; D12 detached Docker runs.
- D13 agents never change git state; the orchestrator commits.
- D15 2 px ecoregion coastal fill (configurable, 0 disables).
- D16 exact per-tile sampling for the annual product (`vrt` mode kept).

## Resource estimates

| Step | Estimate | Basis |
|---|---|---|
| GBIF pass | ~75-150 min for 10,139 partitions on 16 workers | core benchmark |
| GWL_FCS30D download | ~83 GB (22,011 tiles), one-off, resumable | index file sizes |
| Pixel counts (GWL_FCS30D) | ~35-40 min for 22,011 tile-years on 32 cores | ~3 s per tile per core (smoke) |
| Ecoregion fill | ~20 s, ~4 GB RAM | workstation runbook |
| Disk | >= 400 GB free recommended | preflight default |
| Memory | 16 workers x 6 GB GDAL cache = 96 GB worst case; container capped with `--memory 230g` | `performance.raster_cache_max_gb` |

## Data layout

```text
$HOME/gbif_global_wetlands/
├── gbif-global-wetlands/          # repo; outputs/ holds final tables (tracked)
└── data/
    ├── wetlands_data/{cog, GWL_FCS30D/<year>, GWL_FCS30D/vrt}
    ├── ecoregion_data/
    ├── intermediate/<product>/
    ├── ecoregion_subsets/{points, wetlands}/
    ├── outputs/                   # published copy
    ├── logs/ (pipeline.log, runs/, failed_partitions.txt)
    ├── smoke/
    └── tmp/
```

## Configuration principles

- `config.yaml` paths use `${HOME}` and `${REPO_DIR}`, expanded at load time; run as the
  normal user so `$HOME` resolves.
- `rebuild: false` reuses existing raster inputs; `existing_partition_behavior: skip`
  resumes; the pass refuses to mix intermediates written under another snapshot, other base
  filters or uncertainty cap, or a different ecoregion raster or coverage definition. The
  per-product `_pass_stats.json` is written at pass start (`status: running`) and at the end,
  so this also holds after a killed first run; a `running` pass is never `complete` in the
  manifests.
- `processing.gbif_pass.partition_start` + `max_partitions` select a window of partitions;
  intermediates keep the true partition index.
- Products are switched on and off under `products:`; disabled products are not run or
  validated.
- Smoke configs are generated by `smoke_test_pipeline.sh` on every run (`config.smoke.yaml`,
  gitignored), never edited by hand. The script refuses a smoke root that is, or contains,
  `$HOME`, the repo or the data root, because it clears `outputs/`, `intermediate/`,
  `ecoregion_subsets/` and `tmp/` under it.
- The legacy `GBIF_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR` is removed;
  `GBIF_EXISTING_PARTITION_BEHAVIOR` covers every product of the single pass.

## Operational guardrails

- Run on the workstation only through `scripts/local/run_detached.sh` (named container,
  survives SSH disconnects, runs as the calling uid:gid, one `gbif-run-*` at a time).
  Monitor with `run_status.sh`, stop with `stop_run.sh`.
- Run `scripts/local/remote_preflight.sh` before a full run (it also fails while the
  GWL_FCS30D download is incomplete and less than `GWL_MIN_FREE_GB`, default 150 GB, is free,
  and warns if the proximity COG declares a nodata other than none/255) and a 5-partition
  smoke run before the full run.
- Never write workstation hostnames, IPs, usernames or SSH commands into tracked files; use
  `<workstation>` placeholders. Manifests redact local paths.
- Publishing is a separate, deliberate step: `publish_outputs.sh` is a dry run by default,
  refuses unless every enabled product's manifest is complete, refuses while a run is
  active, backs up `data/outputs` to `data/outputs_previous_<YYYYMMDD_HHMMSS>/` first (only
  the most recent backup is kept), and stops before any S3 deletion unless
  `--allow-s3-delete`; `--s3-backup` keeps a server-side copy of the previous S3 outputs.
- On the Mac keep smoke roots and temp files outside OneDrive.
- Avoid raster rebuilds unless the source data change.

## Next steps

1. Workstation: pull, rebuild the image, run `remote_preflight.sh`, then
   `run_detached.sh -- --only ecoregion-fill --only gwl-prepare`.
2. Workstation smoke run (`smoke_test_pipeline.sh --detach -- --partition-start 5000
   --max-partitions 5`, then `--check-only`).
3. Full run (`run_detached.sh --name gbif-run-full --memory 230g`); check every
   `run_manifest.json` reports `complete`.
4. Commit the small outputs, then `publish_outputs.sh` (dry run, then `--yes`).
5. Manuscript updates with the lead author: new snapshot and years, unmapped records and
   coastal fill in Methods, regenerated S4 Fig (Oceania and Antarctica now zero or excluded),
   annual supplementary results with the 2020 vs 2020D caveat, ecoregion subsets and
   uncertainty sensitivity, GWL_FCS30D citations.
