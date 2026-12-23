# Outputs catalog

Everything under `outputs/` is written by the pipeline (`src/run_pipeline.py`) or by the
analysis scripts named below, and is tracked in git. Tables are gzip CSV (`.csv.gz`) or plain
CSV; each product folder has a `run_manifest.json`. Tables and manifests are written atomically
(temp file + rename). The gzip files carry no timestamp or file name in their header, so
re-running with identical data gives byte-identical `.csv.gz` files on the same platform. The
zlib library differs between platforms (macOS venv vs the Linux image), so byte identity is only
guaranteed per platform; the decompressed content is identical everywhere (compare content, not
checksums, across machines). Large files (GeoParquet points, clipped
COGs, GWL_FCS30D tiles, partition intermediates) are not tracked; they live under the data root
(`$HOME/gbif_global_wetlands/data/` on the workstation) and in `s3://csdr-gbif-global-wetlands/`.

Design decisions (D1-D16) are in `helpers/revision_2026_architecture.md`; how to run the
pipeline is in the top-level `README.md`.

Status (December 2026): `oceania_investigation/` and `legacy_snapshot_2024-12-01/` are
present. The folders `main_gwl_fcs30_2020/`, `annual_gwl_fcs30d/`, `ecoregion_subsets/` and
`uncertainty_sensitivity/` are written by the full workstation run and appear here once it has
finished and been committed.

```text
outputs/
├── README.md                          # this file
├── main_gwl_fcs30_2020/               # T1: main analysis + sensitivity + pixel counts (2020 layer)
├── annual_gwl_fcs30d/                 # T2: annual analysis against GWL_FCS30D 2000-2022
├── oceania_investigation/             # T3: diagnostic study (figures, tables)
├── ecoregion_subsets/                 # T4: catalog and summaries of the ecoregion exports
├── uncertainty_sensitivity/           # T5: observations by coordinate-uncertainty bin
└── legacy_snapshot_2024-12-01/        # previous run (first submission), kept for comparison
```

## Common provenance

| Item | Value |
|---|---|
| GBIF source | `s3://gbif-open-data-ap-southeast-2/occurrence/2026-12-01/occurrence.parquet/` (10,139 partitions) |
| Base filters (all products) | year 2000-2026; kingdom Plantae or Animalia; basis of record not LIVING_SPECIMEN / FOSSIL_SPECIMEN; taxon rank SPECIES; species and coordinates not null |
| Uncertainty cap | `coordinateuncertaintyinmeters` not null, >= 0 and < 500 m; applied by main, sensitivity and annual products only |
| Ecoregions | RESOLVE 2017 raster (~1 km) with 2 px coastal fill: `resolve_ecoregion_2017_filled_2px.tif` (D15). `ecoregion` 0 = ocean/off-mask or "Rock and Ice"; -1 = outside the raster (beyond +-80 degrees latitude) |
| Main wetland layer | GWL_FCS30 2020 global COG (uint8, classes 0 and 180-187, no nodata) |
| Coverage | "unmapped" = outside the 2020 COG extent (lon -175..180, lat -60..80.11), masked, or reading 0 outside every one of the 962 GWL_FCS30 2020 source tile footprints (D14) |
| 2026 | partial year (snapshot taken 2026-12-01) |
| Arctic band | lat 80.004..80.111 is inside the 2020 COG but beyond the ecoregion raster: records there get `ecoregion` -1, while the 2020 pixel counts put wetland pixels there in ecoregion 0 (tiny band; the two tables differ there) |

Wetland classes: 0 non-wetland; 180 permanent water; 181 swamp; 182 marsh; 183 flooded flat;
184 saline wetland; 185 mangrove forest; 186 salt marsh; 187 tidal flat. GWL_FCS30D also has
188 (undocumented, a few tiles only) and 255 (ocean / nodata).

Counts are numbers of GBIF records (observations), not unique individuals. Pixel counts are
numbers of 30 m pixels, not areas (pixel area shrinks with latitude).

## main_gwl_fcs30_2020/ (T1)

Products `main_2020` and `sensitivity_2020` plus the 2020 pixel counts. GBIF 2026-12-01, years
2000-2026, base filters and the < 500 m uncertainty cap, static GWL_FCS30 2020 layer.

| File | Content |
|---|---|
| `species_wetland_counts_<YYYY>.csv.gz` | one file per year 2000-2026; species x ecoregion x year x 2020 class |
| `species_wetland_sensitivity_counts.csv.gz` | all years in one file; wetland / non-wetland within 1 px and 3 px |
| `wetland_pixel_count.csv` | wetland pixels of the 2020 layer by ecoregion (no GBIF input) |
| `run_manifest.json` | one manifest with entries for `main_2020` and `sensitivity_2020` |
| `run_manifest_pixel_counts.json` | provenance of `wetland_pixel_count.csv` (layer `main2020`; see below) |

`species_wetland_counts_<YYYY>.csv.gz` (spec 5.1). The legacy columns and order are kept;
`class_unmapped` is appended last.

| Column | Type | Meaning |
|---|---|---|
| `species` | str | GBIF `species` |
| `ecoregion` | int | RESOLVE ECO_ID (filled raster) |
| `year` | int | GBIF `year` |
| `class_0` | int | records on non-wetland (includes ocean inside a 2020 tile) |
| `class_180` .. `class_187` | int | records on each wetland class |
| `wetland_observations` | int | sum of `class_180`..`class_187` |
| `total_observations` | int | `class_0` + `wetland_observations` (`class_unmapped` excluded) |
| `wetland_fraction` | float | `wetland_observations / total_observations`; 0 when the total is 0 |
| `class_unmapped` | int | records without 2020 map coverage (D14) |

`species_wetland_sensitivity_counts.csv.gz` (spec 5.1). A record counts as wetland for
buffer N when its distance to the nearest 2020 wetland pixel is <= N pixels (proximity COG).

| Column | Type | Meaning |
|---|---|---|
| `species`, `ecoregion`, `year` | str, int, int | as above |
| `wetland_buffer1`, `non_wetland_buffer1` | int | records within / beyond 1 px of a wetland pixel |
| `wetland_buffer3`, `non_wetland_buffer3` | int | records within / beyond 3 px |
| `unmapped` | int | records without 2020 coverage or outside the proximity raster; in neither buffer column |

Proximity value 255 / nodata inside the raster means no wetland within 3 px and counts as
non-wetland. Rows are sorted by year, species, ecoregion.

`wetland_pixel_count.csv`: `ecoregion, class_180, ..., class_187, total_wetland_pixels`
(total = sum of 180-187). Same schema as the legacy file; ecoregions now come from the filled
raster, so coastal wetland pixels move from ecoregion 0 to their neighbouring ecoregion.

## annual_gwl_fcs30d/ (T2)

Product `annual_gwl_fcs30d`: GBIF records of year Y (2000-2022) sampled against GWL_FCS30D
layer Y (exact per-tile lookup, D16). Same base filters and < 500 m cap as T1. Records from
2023-2026 are not in this product (GWL_FCS30D ends in 2022). Source: GWL_FCS30D mirror on
Source Cooperative, 957 tiles per year, downloaded to `data/wetlands_data/GWL_FCS30D/`.

| File | Content |
|---|---|
| `species_wetland_counts_annual_<YYYY>.csv.gz` | one file per year 2000-2022 |
| `wetland_pixel_count_annual.csv` | GWL_FCS30D wetland pixels by year and ecoregion |
| `wetland_pixel_count_2020_vs_2020d.csv` | GWL_FCS30 2020 vs GWL_FCS30D 2020 pixel counts by ecoregion |
| `run_manifest.json` | entry for `annual_gwl_fcs30d` |
| `run_manifest_pixel_counts.json` | provenance of the two pixel-count tables (layer `gwl_fcs30d`; see below) |

`species_wetland_counts_annual_<YYYY>.csv.gz` (spec 5.2). Note the column order differs from
the main file: `class_188` and `class_unmapped` come before the totals.

| Column | Type | Meaning |
|---|---|---|
| `species`, `ecoregion`, `year` | str, int, int | as in T1 |
| `class_0`, `class_180` .. `class_187` | int | records per GWL_FCS30D class |
| `class_188` | int | undocumented class; excluded from wetland and total |
| `class_unmapped` | int | value 255 (ocean / nodata), masked, outside the raster, or no tile; excluded |
| `wetland_observations` | int | sum of `class_180`..`class_187` |
| `total_observations` | int | `class_0` + `wetland_observations` |
| `wetland_fraction` | float | wetland / total; 0 when the total is 0 |

`wetland_pixel_count_annual.csv` (long format): `year, ecoregion, class_180, ..., class_188,
class_unmapped, total_wetland_pixels` (total = sum of 180-187). Tiles are clipped to their
nominal 5-degree cell so overlapping edge pixels are counted once.

`wetland_pixel_count_2020_vs_2020d.csv`: `ecoregion`, then for each of `class_180`..`class_187`
and `total_wetland_pixels` four columns `<col>_2020`, `<col>_2020d`, `<col>_diff` (2020d minus
2020) and `<col>_rel_diff` (diff / 2020, empty when the 2020 count is 0), then
`class_188_2020d` and `class_unmapped_2020d`.

GWL_FCS30D 2020 is a different product generation from GWL_FCS30 2020. In the eastern
Australia test region (lon 140..155, lat -40..-25) it has 43.8 % more wetland pixels, mostly
inland flooded flats and saline wetlands (`helpers/gwl_fcs30d_notes.md` section 4). Annual
results are consistent across 2000-2022, but their levels should not be compared directly
with `main_gwl_fcs30_2020/`; use the comparison table to describe the difference.

## oceania_investigation/ (T3)

Diagnostic study of why the legacy run found almost no wetland-associated species in Oceania.
Answer: no GWL_FCS30 2020 source tile covers any Oceania island, so there are no wetland
pixels to hit; the non-zero Oceania values in the legacy sensitivity output were a bug (fixed
in this run, see D14). `README.md` holds the full write-up, `figures/` four PNG figures,
`tables/` the supporting CSV/JSON. Based on the legacy (2024-12-01) outputs and GBIF API
samples. Regenerated by `scripts/analysis/oceania_investigation.py`.

## ecoregion_subsets/ (T4, T5a)

Product `ecoregion_point_export` and stage `ecoregion-wetlands`, for ECO_IDs 488 (Orinoco
Delta swamp forests), 9 (Eastern Arc forests), 749 (Altai alpine meadow and tundra), 396
(Northern Shortgrass prairie) and 231 (Greater Negros-Panay rain forests). Points: every
base-filtered GBIF record (years 2000-2026) in the ecoregion, with NO uncertainty cap.

| File | Content |
|---|---|
| `catalog.csv`, `catalog.json` | one row per ecoregion: counts, bbox, file names, sizes, S3 URIs |
| `summary_by_ecoregion.csv` | point counts per 2020 class per ecoregion |
| `run_manifest.json` | entry for `ecoregion_point_export` |
| `run_manifest_wetland_cogs.json` | record of the clipped wetland COG export (`ecoregion-wetlands` stage; see below) |
| `catalog_part_points.csv`, `catalog_part_wetlands.csv` | partial catalogs merged into `catalog.csv` |

`catalog.csv` (spec 5.4) leads with `ecoregion, eco_name, n_points, n_points_wetland, bbox_minx,
bbox_miny, bbox_maxx, bbox_maxy, points_file, points_bytes, wetland_cog_file,
wetland_cog_bytes, s3_points_uri, s3_wetland_cog_uri`, followed by extra columns (e.g.
`n_species`, `n_uncertainty_unknown`, `n_points_unmapped`, `year_min`, `year_max`, pixel
counts). File paths are relative to the data root.

`summary_by_ecoregion.csv`: `ecoregion, eco_name, n_points, class_0, class_180, ...,
class_187, class_unmapped, class_other, n_points_wetland, n_uncertainty_unknown, n_species`.

`eco_name` comes from `src/resources/resolve_ecoregion_2017_names.csv` (RESOLVE 2017
`ECO_ID,ECO_NAME`, UTF-8, all 847 ecoregions; config
`products.ecoregion_point_export.eco_names_csv`). Names appear only in this folder (catalog,
summary, manifests); every count table elsewhere is keyed by ECO_ID only.

Large files (data root and, after publishing, S3):

| File | Content |
|---|---|
| `data/ecoregion_subsets/points/gbif_points_eco_<ID>.parquet` | GeoParquet, EPSG:4326, point geometry |
| `data/ecoregion_subsets/wetlands/wetlands_gwl_fcs30_2020_eco_<ID>_cog.tif` | 2020 layer clipped to the ecoregion (COG, uint8) |
| `s3://csdr-gbif-global-wetlands/ecoregion_subsets/points/...`, `.../wetlands/...` | published copies |

Point file columns (D9): `species` (str), `decimallongitude` (f64), `decimallatitude` (f64),
`wetland_class` (int16; 2020 class, -1 = unmapped), `coordinateuncertaintyinmeters` (f32,
NaN = unknown), `year` (int16), `geometry`. Rows sorted by species, latitude, longitude.
Clipped COGs: class values (including 0) inside the ecoregion, 255 outside it; window = bbox
of the ecoregion's pixels. Inside the COG, 0 is both non-wetland and unmapped.

The supplementary iNaturalist observations for ECO_ID 396 are written by
`scripts/R_analysis/global_wetland_biodiv/10_inaturalist_life_stage_ecoregion_396.R`
to `outputs/ecoregion_subsets/inaturalist/` (CSV and RDS).

## uncertainty_sensitivity/ (T5b)

Product `uncertainty_bins`: species-agnostic counts of every base-filtered record (years
2000-2026, NO uncertainty cap) by ecoregion, coordinate-uncertainty bin and 2020 class.

| File | Content |
|---|---|
| `uncertainty_bins_by_ecoregion.csv` | all ecoregions |
| `uncertainty_bins_selected_ecoregions.csv` | the five export ECO_IDs only |
| `run_manifest.json` | entry for `uncertainty_bins` |

Columns (spec 5.3): `ecoregion, uncertainty_bin, class_0, class_180, ..., class_187,
wetland_observations, total_observations, class_unmapped` (`class_unmapped` excluded from the
totals). `uncertainty_bin` labels, right-open in metres: `0-50`, `50-100`, `100-200`,
`200-300`, `300-500`, `500-1000`, `1000-5000`, `5000-10000`, `10000+`, `unknown` (missing or
negative). Rows exist only for observed combinations. Records with uncertainty < 500 m are the
bins up to `300-500`; a cumulative sum over bins gives any threshold on the bin edges.

## Reading the tables in R

```r
library(readr)
library(dplyr)

files <- sort(list.files("outputs/main_gwl_fcs30_2020",
                         pattern = "^species_wetland_counts_[0-9]{4}\\.csv\\.gz$",
                         full.names = TRUE))
main <- read_csv(files, show_col_types = FALSE)   # reads .gz directly, stacks all years

# Rows whose records were all unmapped have total_observations == 0 (class_unmapped > 0).
main %>% summarise(rows_zero_total = sum(total_observations == 0),
                   unmapped_records = sum(class_unmapped))
mapped <- main %>% filter(total_observations > 0)
```

With data.table: `rbindlist(lapply(files, fread))` (reading `.gz` needs the R.utils package).
The annual files work the same way with the pattern
`^species_wetland_counts_annual_[0-9]{4}\\.csv\\.gz$`. Point files can be read with
`arrow::read_parquet()` (or `sf::st_read()` with a GDAL that has the Parquet driver), clipped
COGs with `terra::rast()`.

Compared with the legacy files: add `class_unmapped` (or `unmapped`) to any schema check,
change file patterns from `.csv` to `.csv.gz`, and drop or report zero-total rows before
computing fractions.

## run_manifest.json

One per product folder (`main_2020` and `sensitivity_2020` share one). Manifests contain no
hostnames, usernames or absolute local paths (paths are shown as `<repo>`, `<data>`,
`<output_root>` or `~`).

| Field | Meaning |
|---|---|
| `status` | `complete` when every product entry is complete, else `incomplete` |
| `generated_at`, `config_file`, `git_commit`, `git_dirty` | when, with which config and code |
| `gbif` | `bucket`, `snapshot_date`, `base_path` |
| `ecoregion_raster` | `file`, `source_file`, `coastal_fill_pixels`, `fill_method`, `cells_filled`, `built_utc` |
| `wetland_coverage_2020` | `wetland_layer`, `tile_footprints_file`, `n_tile_footprints`, `unmapped_code` (-1), `definition` |
| `software` | python, numpy, pandas, pyarrow, rasterio, gdal versions |
| `products.<name>` | `aggregation_started_at` / `_finished_at`, product details (status, years, schema, notes, files written, totals), `complete` |
| `products.<name>.gbif_pass` | `status` of the pass (`running`, `complete`, `completed_with_failures`, `failed`), `snapshot_date`, `base_filters`, `uncertainty_cap_m`, `partitions_available`, `max_partitions`, `partition_start` / `partition_end` (1-based window), `total_partitions`, `coverage` (`expected`, `present`, `missing_count`, `missing_examples`), `mixed_settings_risk`, `runs` (per-run record: start/finish time, status incl. `interrupted` for a run killed before its final write, existing-partition behavior, partitions processed / skipped / empty / failed / dispatched, rows read, rows base-filtered, masked / out-of-extent / outside-footprint / unmapped rows) |

`gbif_pass` is copied from the pass stats file `data/intermediate/<product>/_pass_stats.json`,
which the GBIF pass writes at its start (`status: "running"`) and again at its end. A product
entry is `complete` only when the pass status is not `running`, `mixed_settings_risk` is false
(no interrupted overwrite under changed settings), all partitions of the window have an
intermediate, none failed, `max_partitions` was not set and the window starts at partition 1.
`scripts/local/publish_outputs.sh` refuses to publish otherwise.

## run_manifest_pixel_counts.json

Written by the `pixel-counts` stage (`src/wetland_pixel_counts.py`) next to its tables:
`main_gwl_fcs30_2020/` (layer `main2020`) and `annual_gwl_fcs30d/` (layer `gwl_fcs30d`). Entries
per layer are merged, file names only (no local paths). `publish_outputs.sh` does not check it.

| Field | Meaning |
|---|---|
| `product` | `wetland_pixel_counts` |
| `generated_at`, `git_commit` | when and with which code |
| `ecoregion_raster` | as in `run_manifest.json` (filled raster, D15) |
| `status` | `complete` when every layer entry is complete, else `partial` |
| `software` | python, numpy, pandas, rasterio, gdal versions |
| `layers.main2020` | `layer`, `source` (2020 COG file), `classes` (180-187), `files`, `max_windows` (smoke cap; null = whole COG), `status`, `started_at`, `finished_at`, `seconds` |
| `layers.gwl_fcs30d` | `layer`, `years` ([first, last]), `tiles_on_disk` (per year), `tiles_expected_per_year` (957), `max_tiles` (smoke cap), `classes` (180-188, 255), `total_definition`, `files`, `status` (`complete` only with no cap and 957 tiles for every year), `started_at`, `finished_at`, `seconds` |

## ecoregion_subsets/run_manifest_wetland_cogs.json

Written by the `ecoregion-wetlands` stage (`src/export_ecoregion_wetlands.py`); separate from
`run_manifest.json`, which the point product owns. `publish_outputs.sh` does not check it.

| Field | Meaning |
|---|---|
| `product`, `task`, `decisions` | `ecoregion_subsets/wetland_cogs`, T4, D7/D8 |
| `source_layer`, `ecoregion_layer`, `ecoregion_raster` | 2020 COG file, ecoregion raster file and its provenance (D15) |
| `ecoregions`, `missing_ecoregions`, `exported_this_run` | requested ECO_IDs, those absent from the raster, those written in this run |
| `nodata`, `compression`, `blocksize`, `overview_resampling`, `max_pixels_cap` | COG settings (255, DEFLATE, 512, NEAREST; cap null outside smoke runs) |
| `per_ecoregion` | per ECO_ID (cumulative over runs): `eco_name`, bbox, window `width` / `height`, `n_pixels_window`, `n_pixels_ecoregion`, `wetland_cog_file` (relative to the data root), `wetland_cog_bytes`, `s3_wetland_cog_uri`, `smoke_truncated`, `seconds`, `pixels_class_0` .. `pixels_class_187`, `pixels_class_other`, `pixels_wetland` |
| `git_commit`, `software`, `started_utc`, `finished_utc` | provenance |

## Where the published copies live

`scripts/local/publish_outputs.sh --yes` copies this tree to `data/outputs/` (the previous
copy is kept as `data/outputs_previous_<YYYYMMDD_HHMMSS>/`; only the most recent backup is
kept) and syncs it to
`s3://csdr-gbif-global-wetlands/outputs/`; `data/ecoregion_subsets/` is synced to
`s3://csdr-gbif-global-wetlands/ecoregion_subsets/`.

## RDS exports for publication analyses

Run `Rscript scripts/R_cleaning/data_cleaning_and_merging.R` from any working directory to
convert the main-analysis CSV.GZ files and annual-layer CSV.GZ files into compressed RDS
objects under `outputs/rds_exports/`. The script uses `dplyr`, `readr`, and `purrr`.

| Output | Contents |
|---|---|
| `main_gwl_fcs30_2020/main_species_summary.RDS` | One row per species, summed across years and ecoregions except ecoregion 0. Keeps all class and observation count columns, drops `ecoregion` and `year`, and recomputes `wetland_fraction`. |
| `main_gwl_fcs30_2020/main_species_ecoregion_year.RDS` | All main-analysis species × ecoregion × year rows (2000–2026). |
| `annual_gwl_fcs30d/annual_species_ecoregion_year.RDS` | All annual-layer species × ecoregion × year rows (2000–2022). |
| `annual_gwl_fcs30d/species_wetland_counts_annual_<year>.RDS` | One full species/ecoregion table per annual layer year. |

These derived files are not included in the pipeline run manifests; rerun the exporter after
regenerating the source CSV.GZ products.

## legacy_snapshot_2024-12-01/

Outputs of the first-submission run: GBIF snapshot 2024-12-01, years 2000-2024, < 500 m cap,
GWL_FCS30 2020, raw RESOLVE raster. Kept for comparison only.

| File | Content |
|---|---|
| `species_wetland_counts_2000-2024.zip` | yearly `species_wetland_counts_<YYYY>.csv` (schema 5.1 without `class_unmapped`) |
| `species_wetland_sensitivity_counts.zip` | `species_wetland_sensitivity_counts.csv` (no `unmapped` column) |
| `species_wetland_counts_2020-2022.csv.zip` | earlier pooled 2020-2022 summary without a `year` column |
| `wetland_pixel_count.csv` | 2020 wetland pixels by ecoregion (raw raster) |
| `analyse_output.R`, `output_quicklook.md` | R checks of the yearly files; they expect the zip extracted to `species_wetland_counts_2000-2024/` in this folder (`unzip species_wetland_counts_2000-2024.zip -d species_wetland_counts_2000-2024`) |
| `README.md` | note on the sensitivity bug below |

Known issues, both addressed in the 2026 run (D14, D15):

- Sensitivity bug: records outside the wetland raster extent were counted as wetland at every
  buffer (the proximity raster had no nodata value, so out-of-extent samples read as distance
  0). This inflated buffer counts for Oceania, Antarctica and other uncovered islands and
  produced the non-zero Oceania values in S4 Fig. See `oceania_investigation/README.md`.
- `class_0` mixed non-wetland land, ocean and areas without a 2020 tile (now split off as
  `class_unmapped`, except ocean inside a tile), and ecoregion 0 held 13 % of all and 20 % of
  wetland observations, mostly coastal (now reduced by the 2 px coastal fill).
