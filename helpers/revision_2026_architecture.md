# Revision 2026 — pipeline architecture and work specification

Status: ACTIVE SPEC (December 2026). This is the single source of truth for the
manuscript-revision rebuild. Worker agents implement against this document. If a
decision here turns out to be wrong or impossible, STOP and report back to the
orchestrator with the problem and your recommended alternative; do not silently
change the design.

Manuscript context: rebuild for the latest journal submission of the manuscript. The
tasks are summarised in section 2.

---------------------------------------------------------------------------------

## 1. Facts established (verified 2026-12-15)

- GBIF public bucket: `s3://gbif-open-data-ap-southeast-2/occurrence/<snapshot>/occurrence.parquet/`
  Latest snapshot: `2026-12-01` (10,139 partition files, 274.6 GB total). Anonymous access.
- Main wetland layer (unchanged): GWL_FCS30 2020 global COG, uint8, DEFLATE, NO nodata value
  declared, classes 0,180..187; extent longitude -175..180, latitude -60..80.11 (the 180W..175W
  strip is not covered, so points there sample as out-of-extent). `config.yaml` `wetlands.cog`
  now matches the file (uint8, nodata null). Local path `${HOME}/gbif_global_wetlands/data/wetlands_data/cog/wetlands_global_cog.tif`
  (4.1 GiB). Also in `s3://csdr-gbif-global-wetlands/wetlands_data/cog/`.
  Class 255 never appears: ocean, non-wetland land AND areas without a source tile are all 0.
  The layer is built from 962 5x5-degree source tiles (no tile over any Oceania island,
  Antarctica, New Caledonia, Vanuatu, Chatham Is.); their footprints are tracked in
  `src/resources/gwl_fcs30_2020_tile_footprints.csv` and define coverage (D14).
- Ecoregion raster: RESOLVE 2017, `data/ecoregion_data/resolve_ecoregion_2017.tif` (17 MiB,
  uint16, ~1 km, 40076 x 17812). Values = ECO_ID; pipeline fallback = -1 outside +-80 lat. CAVEAT:
  no nodata value and value 0 means both ECO_ID 0 ("Rock and Ice") and ocean/background; in the
  legacy run 13 % of all and 20 % of wetland observations landed on 0, mostly coastal. D15 adds
  a 2 px coastal fill (`resolve_ecoregion_2017_filled_2px.tif`, 2,604,825 cells filled); the
  remaining "ecoregion 0" is still ocean/off-mask + Rock and Ice.
- Proximity (sensitivity) COG exists only on the workstation
  (`data/wetlands_data/cog/wetlands_sensitivity_proximity_px3_cog.tif`), not in S3.
- Annual product GWL_FCS30D (new): mirror at source.coop, anonymous S3 works:
  `s3://us-west-2.opendata.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/<year>/<20deg-block>/<tile>_<year>/<tile>_<year>.tif`
  (`--no-sign-request --region us-west-2`), HTTPS base `https://data.source.coop/portolan-mirrors/gwl-fcs30d/`.
  Years 2000..2022 (23). 957 tiles/year, 5x5 degree, 18,554 px square, EPSG:4326,
  uint8, ZSTD, 512 px internal tiles, nodata=255 (ocean), classes 0,180..188
  (188 = undocumented, 2 tiles per year (3 in 2011)). Tiles overlap ~0.75 px with offset grids.
  One year = ~3.6 GB on disk (2,208 objects incl. STAC json). All 23 years ~83 GB.
  STAC-GeoParquet index: `https://data.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/items.parquet`
  (2.8 MB; columns include id, bbox, start_datetime, assets.data.href). Do not walk the tree.
  Citation: Liu & Zhang 2023 Zenodo 10.5281/zenodo.10068479; Zhang et al. 2024 Sci Data 11:310.
- Workstation: `$HOME/gbif_global_wetlands/{gbif-global-wetlands,data}` (Ubuntu, 32-core
  Threadripper, 256 GB RAM, 4 TB disk, Docker). NEVER write its hostname, IPs, usernames
  or SSH commands into any tracked file; use `<workstation>` placeholders in docs.
- Dev machine: Apple Silicon Mac, 18 cores, 64 GB RAM, repo lives inside OneDrive.
  Local data root for dev/smoke tests: `<repo>/../data` (same layout as workstation `data/`).
  Python venv at `<repo>/.venv` (uv, Python 3.12; rasterio/GDAL 3.x, pyarrow, pandas,
  duckdb, geopandas, matplotlib). GDAL CLI via Homebrew. Docker Desktop available.
- Project bucket: `s3://csdr-gbif-global-wetlands/` (prefixes: wetlands_data/, ecoregion_data/,
  outputs/, logs/, intermediate/). Local AWS SSO credentials are available on the Mac.

## 2. Tasks from the review (what the lead author needs)

T1. Re-run main analysis on GBIF snapshot 2026-12-01, years 2000..2026 inclusive, static
    GWL_FCS30 2020 layer, coordinate uncertainty < 500 m. Plus sensitivity (1 px / 3 px
    proximity) and wetland pixel counts, as before.
T2. Annual supplementary analysis: for each year 2000..2022, GBIF records of year Y sampled
    against GWL_FCS30D layer Y. Same filters as T1. Separate outputs. Also per-year wetland
    pixel counts by ecoregion from GWL_FCS30D (and a 2020-vs-2020D comparison).
T3. Oceania investigation: why almost no wetland-associated species in the Oceania realm.
    Small diagnostic study with figures/tables (no pipeline change unless a bug is found).
T4. Ecoregion subset export for ECO_IDs 488, 9, 749, 396, 231: every GBIF point (after base
    filters) inside each ecoregion, as GeoParquet with species, lon, lat, wetland class
    (2020 layer), coordinate uncertainty, year; plus the 2020 wetland layer clipped to each
    ecoregion as a COG. Cloud-native formats. Small catalog files in repo `outputs/`,
    big files in `data/ecoregion_subsets/`.
T5. Coordinate-uncertainty sensitivity: retain uncertainty so the lead author can test
    thresholds (<100, 200, 300 m ...). Delivered via (a) the uncertainty column in T4
    exports and (b) a global summary table of observations by uncertainty bin x wetland
    class x ecoregion (species-agnostic, small).

## 3. Decisions (D-numbers are referenced in code comments and reports)

D1. ONE GBIF pass, MANY PRODUCTS. Each partition is read from S3 once, base-filtered once,
    ecoregion + 2020 wetland class sampled once, then handed to every enabled "product".
    Products write their own per-partition intermediates and own their aggregation.
    Rationale: GBIF read is the dominant cost (275 GB); the legacy design read it twice.
D2. Filters are split into BASE filters (applied by the pass to every row: bounds, year in
    [year_min,year_max], kingdom in {Plantae, Animalia}, basis_of_record not in
    {LIVING_SPECIMEN, FOSSIL_SPECIMEN}, taxonrank == SPECIES, coordinates and species not
    null) and the UNCERTAINTY CAP (`coordinateuncertaintyinmeters` not null, >= 0 and
    < 500), which is applied per product: main_2020, sensitivity_2020 and annual apply it;
    ecoregion_point_export and uncertainty_bins do NOT (they keep the value, NaN allowed).
D3. Year range for main/sensitivity: 2000..2026 (2026 is a partial year; flagged in
    manifest and README). Annual product years: 2000..2022 only (GWL_FCS30D ends 2022).
D4. GWL_FCS30D is consumed as downloaded per-tile COGs + ONE VRT PER YEAR
    (`data/wetlands_data/GWL_FCS30D/<year>/*.tif` + `data/wetlands_data/GWL_FCS30D/vrt/gwl_fcs30d_<year>.vrt`).
    No global per-year COG is built unless the benchmark (section 6, gwl agent) shows VRT
    point-sampling is more than ~3x slower than sampling the single 2020 COG; in that case
    report back before building COGs.
D5. Outputs are written by the pipeline directly into the REPO `outputs/` tree (section 4),
    never into `data/outputs`. A separate publish script copies repo `outputs/` to
    `data/outputs` (replacing old) and syncs to S3. Large data products go to `data/<product>/`.
D6. Final tabular outputs are gzip CSV (`.csv.gz`) so they are small enough to commit, plus
    a `run_manifest.json` per product (snapshot, filters, years, partition counts, git
    commit, start/end time, software versions). Intermediates stay parquet.
D7. Unmapped pixels. Annual product: value 255 (ocean/nodata) and out-of-extent samples
    are reported in their own column `class_unmapped` and EXCLUDED from
    `total_observations` and `wetland_fraction`; class 188 is reported as `class_188` and
    excluded from `wetland_observations` (undocumented class). For the 2020-based products
    see D14 (superseded the original "keep legacy class_0" choice). Sampling uses masked reads
    so out-of-extent is detectable.
D8. Ecoregion assignment and the ecoregion clip masks use the RESOLVE raster (no vector
    data in the project). Clipped wetland COGs: uint8, nodata 255 outside the ecoregion,
    class values (incl. 0) inside, window = bbox of the ecoregion's pixels.
D9. Point export is GeoParquet (geopandas `to_parquet`, WGS84), one file per ecoregion,
    columns: species (str), decimallongitude (f64), decimallatitude (f64),
    wetland_class (int16, 2020 layer), coordinateuncertaintyinmeters (f32, NaN allowed),
    year (int16). No gbifid (keeps files small; can be added later if needed).
D10. Legacy outputs are moved to `outputs/legacy_snapshot_2024-12-01/` with `git mv`;
    `outputs/analyse_output.R` and `output_quicklook.md` get their paths updated.
D11. Docker image moves to the `ghcr.io/osgeo/gdal:ubuntu-small-<3.10+>` base with pinned
    pip requirements (GDAL with ZSTD is required for GWL_FCS30D). Smoke-test the build.
D12. Detached execution on the workstation uses `docker run -d --name <run-name>` with
    logs to `data/logs/`, wrapped by `scripts/local/run_detached.sh` and
    `scripts/local/run_status.sh`. No tmux dependency.
D13. Agents never run git commands that change state (no commit, stash, checkout, reset,
    mv via git). The orchestrator commits. `git mv` for D10 is done by the orchestrator.
D14. Wetland-map COVERAGE / "unmapped" (supersedes the main-2020 part of D7). A record has
    no 2020 coverage when it is outside the 2020 COG extent, masked, or reads 0 outside every
    GWL_FCS30 2020 source tile footprint (962 tiles, `src/resources/gwl_fcs30_2020_tile_footprints.csv`,
    config `wetlands.tile_footprints_csv`; tested on an in-memory 0.1-degree grid, exact for the
    5-degree tiles). A non-zero class outside the footprints is kept (it was mapped). The pass
    sets `wetland_class_2020` = -1 for such records. Every product reports them separately and
    EXCLUDES them from totals/fractions: main_2020 and uncertainty_bins `class_unmapped`
    (appended last), sensitivity_2020 `unmapped` (appended last; also proximity samples outside
    the proximity raster; fixes Oceania report N1), ecoregion_point_export `wetland_class` -1
    (`class_unmapped` in the summary), annual `class_unmapped` (GWL_FCS30D 255, masked, outside
    the raster, or no tile). Rows whose only records are unmapped are kept with total 0.
    Ocean INSIDE a 2020 tile is still class 0 (the 2020 layer cannot separate it).
D15. Ecoregion COASTAL FILL, default ON (`ecoregion.coastal_fill_pixels: 2`, 0 disables).
    Stage `ecoregion-fill` (`src/prepare_ecoregion_fill.py`) writes
    `resolve_ecoregion_2017_filled_<N>px.tif`: value-0 cells within N pixels (Euclidean, cell
    centres) of a non-zero cell take the nearest non-zero ECO_ID (categorical copy; ties
    north-before-south, west-before-east); farther cells stay 0; nodata unset. The GBIF pass,
    pixel counts and ecoregion wetland clips all use `utils.resolve_ecoregion_raster_path`;
    manifests record the raster file and N. Verified against `gdal_fillnodata.py -md 2 -interp
    nearest`: identical cell set (2,604,825), values differ in 746 tie cells.
    D14/D15 guard: pass stats record `ecoregion_raster` and `wetland_coverage`; with
    `existing_partition_behavior: skip` the pass refuses intermediates written under a
    different signature (use overwrite), so old and new semantics are never mixed.
D16. Annual product `sampling_mode: tiles` is the default (exact per-tile pixel lookup, ~14x
    faster than the COG); `vrt` remains available (0.2 % of points can shift by one source
    pixel, see helpers/gwl_fcs30d_notes.md section 6).

## 4. Repository output layout (tracked)

```
outputs/
  README.md                                  # catalog + provenance of everything below
  legacy_snapshot_2024-12-01/                # D10: previous run artefacts (moved)
  main_gwl_fcs30_2020/                       # T1
    species_wetland_counts_<YYYY>.csv.gz     # 2000..2026, legacy schema (see 5.1)
    species_wetland_sensitivity_counts.csv.gz
    wetland_pixel_count.csv
    run_manifest.json                        # main_2020 + sensitivity_2020 entries
    run_manifest_pixel_counts.json           # wetland_pixel_counts (main2020 layer)
  annual_gwl_fcs30d/                         # T2
    species_wetland_counts_annual_<YYYY>.csv.gz   # 2000..2022, schema 5.2
    wetland_pixel_count_annual.csv           # long: year, ecoregion, class_*, total
    wetland_pixel_count_2020_vs_2020d.csv    # comparison by ecoregion
    run_manifest.json
    run_manifest_pixel_counts.json           # wetland_pixel_counts (gwl_fcs30d layer)
  oceania_investigation/                     # T3
    README.md  figures/  tables/
  ecoregion_subsets/                         # T4 (small files only)
    catalog.json  catalog.csv  summary_by_ecoregion.csv  run_manifest.json
    catalog_part_points.csv  catalog_part_wetlands.csv   # per-script catalog partials (merged into catalog.*)
    run_manifest_wetland_cogs.json           # export_ecoregion_wetlands (clipped COGs)
  uncertainty_sensitivity/                   # T5
    uncertainty_bins_by_ecoregion.csv        # ecoregion, bin, class_*, total
    uncertainty_bins_selected_ecoregions.csv
    run_manifest.json
```

Large data (untracked, workstation + S3):
```
data/ecoregion_subsets/points/gbif_points_eco_<ID>.parquet
data/ecoregion_subsets/wetlands/wetlands_gwl_fcs30_2020_eco_<ID>_cog.tif
data/wetlands_data/GWL_FCS30D/<year>/...tif ; data/wetlands_data/GWL_FCS30D/vrt/gwl_fcs30d_<year>.vrt
data/intermediate/<product_name>/<prefix>_<partition:05d>.parquet
```

## 5. Output schemas

5.1 main_2020 yearly file (legacy columns and order kept, so the lead author's R code works;
one column appended, D14):
`species,ecoregion,year,class_0,class_180,...,class_187,wetland_observations,total_observations,wetland_fraction,class_unmapped`
total_observations = class_0 + sum(class_180..187) (class_unmapped excluded); wetland_fraction =
wetland/total (0 when total is 0, incl. rows with only unmapped records).
Sensitivity file: `species,ecoregion,year,wetland_buffer1,non_wetland_buffer1,wetland_buffer3,non_wetland_buffer3,unmapped`
(`unmapped` = wetland_class_2020 -1 or proximity sample outside the proximity raster; excluded
from both buffer columns; proximity 255/nodata inside the raster = non-wetland).

5.2 annual yearly file:
`species,ecoregion,year,class_0,class_180,...,class_187,class_188,class_unmapped,wetland_observations,total_observations,wetland_fraction`
where wetland_observations = sum(class_180..187), total_observations = class_0 + wetland_observations
(class_188 and class_unmapped excluded), wetland_fraction = wetland/total (0 when total is 0).

5.3 uncertainty bins: bins (metres) edges `[0,50,100,200,300,500,1000,5000,10000,inf]` plus
`unknown` (NaN). Columns: `ecoregion,uncertainty_bin,class_0,...,class_187,wetland_observations,total_observations,class_unmapped`
(class_unmapped excluded from the totals, D14). Rows exist only for observed combinations.

5.4 catalog.csv (ecoregion subsets): `ecoregion,eco_name,n_points,n_points_wetland,bbox_minx,bbox_miny,bbox_maxx,bbox_maxy,points_file,points_bytes,wetland_cog_file,wetland_cog_bytes,s3_points_uri,s3_wetland_cog_uri`
followed by extra columns (n_species, n_uncertainty_unknown, n_points_unmapped, year_min/max,
pixel counts, ...). Point files: `wetland_class` -1 = unmapped (D14); no covering `bbox`
column by default (`write_covering_bbox: false`). summary_by_ecoregion.csv:
`ecoregion,eco_name,n_points,class_0,class_180..class_187,class_unmapped,class_other,n_points_wetland,n_uncertainty_unknown,n_species`.

5.5 Ecoregion raster sidecar `resolve_ecoregion_2017_filled_<N>px.tif.json` (D15): fill
statistics (cells_zero_before, cells_filled, top ecoregions gained, verification, timing).
Every run_manifest.json carries `ecoregion_raster` (file, source_file, coastal_fill_pixels,
cells_filled) and `wetland_coverage_2020` (footprint file, tile count, definition).

## 6. Code layout and product interface

```
src/
  utils.py                 # config loading (adds ${REPO_DIR} expansion), logging, validation
  gbif_pass.py             # D1: partition listing, worker pool, base filter, shared sampling, dispatch
  products/__init__.py     # registry: name -> class
  products/base.py         # Product base class + PartitionContext
  products/main_2020.py    # T1 class-level summary (port of process_gbif.summarise_species)
  products/sensitivity_2020.py  # T1 proximity buffers (port of process_gbif_sensitivity)
  products/annual_gwl_fcs30d.py # T2
  products/ecoregion_point_export.py # T4 (+ uncertainty column, T5a)
  products/uncertainty_bins.py  # T5b
  prepare_wetlands_cog.py  # unchanged (no -a_nodata: COG stays uint8 without nodata)
  prepare_wetland_sensitivity_cog.py # unchanged
  prepare_ecoregion_fill.py # D15: coastal-filled ecoregion raster (+ .json stats sidecar)
  resources/gwl_fcs30_2020_tile_footprints.csv # D14: 962 2020 tile footprints (tile,minx,miny,maxx,maxy)
  prepare_gwl_fcs30d.py    # T2: download tiles for configured years, verify, build per-year VRTs
  wetland_pixel_counts.py  # generalised: 2020 COG by ecoregion AND per-year GWL_FCS30D (per-tile parallel)
  export_ecoregion_wetlands.py # T4: clip 2020 COG to each ecoregion -> COG, write catalog
  generate_outputs.py      # calls aggregate() of every enabled product, writes manifests
  run_pipeline.py          # stages: wetland-cog, sensitivity-cog, ecoregion-fill, gwl-prepare, gbif-pass,
                           #         pixel-counts, ecoregion-wetlands, outputs
```

Product interface (`src/products/base.py`):

```python
@dataclass
class PartitionContext:
    partition_idx: int          # 1-based
    partition_key: str          # S3 key
    total_partitions: int

class Product:
    name: str = "abstract"            # config key under products:, intermediate subdir name
    def __init__(self, config: dict): ...
    def enabled(self) -> bool: ...
    def requires_uncertainty_cap(self) -> bool: ...   # D2
    def extra_columns(self) -> set[str]: ...          # GBIF columns beyond the pass default set
    def worker_init(self) -> None: ...                # per worker process (open rasters etc.)
    def worker_close(self) -> None: ...
    def partition_done(self, ctx) -> bool: ...        # for existing_partition_behavior == skip
    def process_partition(self, df: pd.DataFrame, ctx: PartitionContext) -> None: ...
    def aggregate(self, behavior: str) -> None: ...   # writes final outputs + run_manifest.json
```

The pass guarantees `df` passed to `process_partition` is base-filtered and contains the
GBIF columns (config `gbif.columns` union of `extra_columns()`), plus:
`year` (int32), `coordinateuncertaintyinmeters` (float64, NaN allowed),
`ecoregion` (int32, -1 fallback; from the D15 raster choice), `wetland_class_2020` (int32;
-1 = unmapped per D14). Products that need the uncertainty cap call
`gbif_pass.apply_uncertainty_cap(df, max_m)` themselves (helper provided).
Skip logic: a partition is skipped only if EVERY enabled product reports `partition_done`.
Otherwise the partition is read once and dispatched only to products that are not done.

## 7. Config (config.yaml) — new/changed keys

```yaml
local_storage:
  output_root: "${REPO_DIR}/outputs"            # D5 (REPO_DIR auto-set by load_config)
  ecoregion_filled_cog_path: ".../ecoregion_data/resolve_ecoregion_2017_filled_{pixels}px.tif"  # D15
  intermediate_dir: "${HOME}/gbif_global_wetlands/data/intermediate"
  gwl_fcs30d_dir: "${HOME}/gbif_global_wetlands/data/wetlands_data/GWL_FCS30D"
  ecoregion_subsets_dir: "${HOME}/gbif_global_wetlands/data/ecoregion_subsets"
gbif:
  snapshot_date: "2026-12-01"
  base_path: "occurrence/2026-12-01/occurrence.parquet"
  filters: { year_min: 2000, year_max: 2026, coordinate_uncertainty_max_m: 500, ... }
ecoregion: { fallback_value: -1, coastal_fill_pixels: 2 }      # D15 (0 disables)
wetlands:
  tile_footprints_csv: "${REPO_DIR}/src/resources/gwl_fcs30_2020_tile_footprints.csv"   # D14 (null = off)
  cog: { dtype: "uint8", nodata: null, ... }    # describes the existing COG
products:
  main_2020:               { enabled: true, output_subdir: "main_gwl_fcs30_2020" }
  sensitivity_2020:        { enabled: true, output_subdir: "main_gwl_fcs30_2020", buffer_pixels: [1,3] }
  annual_gwl_fcs30d:       { enabled: true, output_subdir: "annual_gwl_fcs30d", year_min: 2000, year_max: 2022, sampling_mode: "tiles" }  # D16
  ecoregion_point_export:  { enabled: true, output_subdir: "ecoregion_subsets", ecoregions: [488, 9, 749, 396, 231], uncertainty_max_m: null, write_covering_bbox: false }
  uncertainty_bins:        { enabled: true, output_subdir: "uncertainty_sensitivity", bin_edges_m: [0,50,100,200,300,500,1000,5000,10000] }
processing:
  gbif_pass: { parallel_workers: 16, existing_partition_behavior: "skip", max_partitions: null, partition_start: null, start_method: "forkserver", max_tasks_per_worker: 200 }
  ecoregion_fill: { rebuild: false }                                          # D15
  pixel_counts: { parallel_workers: null, max_tiles: null, max_windows: null } # smoke caps (CLI flags win)
gwl_fcs30d:
  s3_bucket: "us-west-2.opendata.source.coop"
  s3_prefix: "portolan-mirrors/gwl-fcs30d/gwl-fcs30d"
  items_parquet_url: "https://data.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/items.parquet"
  year_min: 2000                   # year_min/year_max; an explicit `years: [...]` list overrides them
  year_max: 2022
  tile_filter_bbox: null           # [minx,miny,maxx,maxy] for smoke subsets
  build_cog: false                 # D4
publish:
  s3_bucket: "csdr-gbif-global-wetlands"
```
`${REPO_DIR}` expands to the repository root (parent of `src/`), set in `load_config` when the
environment does not define it. Docker runs mount the repo `outputs/` dir so writes land in the repo.

## 8. File ownership for parallel agents (phase 1)

- core agent: `config.yaml`, `src/utils.py`, `src/gbif_pass.py`, `src/products/{__init__,base,main_2020,sensitivity_2020,uncertainty_bins}.py`,
  `src/generate_outputs.py`, `src/run_pipeline.py`, deletion of `src/process_gbif.py` and
  `src/process_gbif_sensitivity.py` once ported, `tests/`.
- gwl agent: `src/prepare_gwl_fcs30d.py`, `src/products/annual_gwl_fcs30d.py`, `src/wetland_pixel_counts.py`
  (replaces `generate_wetland_pixel_counts.py`), `helpers/gwl_fcs30d_notes.md`.
- export agent: `src/products/ecoregion_point_export.py`, `src/export_ecoregion_wetlands.py`.
- oceania agent: `outputs/oceania_investigation/**`, `scripts/analysis/oceania_*.py`.
- ops agent: `Dockerfile`, `requirements.txt`, `scripts/local/*`, `.gitignore`, `.dockerignore`.
- docs agent (phase 2): `README.md`, `helpers/project_plan.md`, `helpers/fresh_instructions.md`, `outputs/README.md`.
Anyone needing a change in a file they do not own writes the exact requested change in their
final report instead of editing it.

## 9. Smoke test strategy

- Mac: venv, `max_partitions: 2`, `parallel_workers: 4`, sensitivity disabled (no proximity COG
  locally), pixel counts capped (2 tiles/year, 200 windows), smoke root and temp_dir outside
  OneDrive (default `${TMPDIR}/gbif_wetlands_smoke`), annual restricted to 2020-2021 and a tile bbox over eastern Australia
  (lon 140..155, lat -40..-25) downloaded by `prepare_gwl_fcs30d.py --bbox`, export ecoregions
  limited to those present in that bbox. Config overlay file: `config.smoke.yaml` (gitignored),
  produced by `scripts/local/make_smoke_config.py` from `config.yaml` + overrides.
- Workstation: full data, `max_partitions: 5`, all products, via Docker (`scripts/local/smoke_test_pipeline.sh`).

## 10. Publish workflow (after the full run is checked)

`scripts/local/publish_outputs.sh [--dry-run]`:
1. rsync `<repo>/outputs/` -> `data/outputs/` with `--delete` (old outputs replaced).
2. `aws s3 sync data/outputs/ s3://csdr-gbif-global-wetlands/outputs/ --delete`.
3. `aws s3 sync data/ecoregion_subsets/ s3://csdr-gbif-global-wetlands/ecoregion_subsets/`.
Option `--s3-backup`: before step 2, `aws s3 sync s3://<bucket>/outputs/ s3://<bucket>/outputs_previous_<date>/` (no delete).
4. Print a summary; refuse to run if the last pipeline run manifest is missing or reports failure.

## 11. Resume safety (added after review)

- `_pass_stats.json` is written at pass START (status `running`) and replaced at the end
  (`complete`/`interrupted` history). Skip-resume refuses intermediates whose snapshot, base
  filters, uncertainty cap, ecoregion raster or coverage signature differ from the current config.
- `mixed_settings_risk` is set when an overwrite pass starts over intermediates written under
  other settings and is cleared only when a pass completes over every partition present. While
  set, skip-resume is refused and manifests report `complete=false`.
- Worker recycling re-creates the process pool every `workers x max_tasks_per_worker` tasks
  (CPython gh-115634 workaround: a Python 3.12 ProcessPoolExecutor does not replace workers that
  exit after `max_tasks_per_child`, which would have stalled the full run near partition 3,200).
- `processing.gbif_pass.partition_start` (with `max_partitions`) selects a window for smoke runs;
  intermediates always carry the true partition index and windowed runs are never `complete`.
