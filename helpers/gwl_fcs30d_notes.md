# GWL_FCS30D (T2) dataset notes and verification

Verified 2026-12-15 on the dev Mac (rasterio 1.5.2 with bundled GDAL 3.12.2; Homebrew GDAL
CLI 3.13.4). Decisions referenced: D3, D4, D7 (helpers/revision_2026_architecture.md).
Code: `src/prepare_gwl_fcs30d.py`, `src/products/annual_gwl_fcs30d.py`,
`src/wetland_pixel_counts.py`, tests in `tests/test_gwl_fcs30d.py`.

## 1. Index and file inventory

STAC-GeoParquet index `https://data.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/items.parquet`
(2,806,147 bytes; also at `s3://us-west-2.opendata.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/items.parquet`).

- 22,011 rows = 957 distinct tiles x 23 years (2000..2022), exactly 957 per year.
- Item id `<tile>_<year>`; the tile code names the UPPER-LEFT corner (`E150S30` covers
  lon 150..155, lat -35..-30). `datetime` is null: filter on `start_datetime` (or the id suffix).
- Asset href pattern (all 22,011 rows match):
  `https://data.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/<YYYY>/<20deg block e.g. E140-E160_S50-S30>/<tile>_<YYYY>/<tile>_<YYYY>.tif`.
  S3 key = href without `https://data.source.coop/`.
- `assets.data."file:size"` is present for every row and equals the S3 object size (checked:
  sum of the 957 2020 `.tif` sizes in `aws s3 ls` = 3,623,746,708 = index sum).
  `"file:checksum"` is a SHA-256 multihash (`1220` + hex) for every row
  (`prepare_gwl_fcs30d.py --checksum` verifies it).
- `proj:transform` origins are all exact multiples of 5 degrees; `proj:shape` is 18,554 x 18,554
  for every item. bbox includes the 0.75 px overlap, except E175 tiles whose xmax is clamped to 180.
- Embedded statistics flag class 188 in 2 tiles per year (3 in 2011): E55N65 (Russia), E55S20
  (Reunion), W55N75 (Greenland, 2011, 2 px). The spec's "3 tiles only" is over all years.

| Year | tiles | GB (tif) | | Year | tiles | GB (tif) |
|---|---|---|---|---|---|---|
| 2000 | 957 | 3.574 | | 2012 | 957 | 3.598 |
| 2001 | 957 | 3.569 | | 2013 | 957 | 3.597 |
| 2002 | 957 | 3.584 | | 2014 | 957 | 3.582 |
| 2003 | 957 | 3.592 | | 2015 | 957 | 3.593 |
| 2004 | 957 | 3.595 | | 2016 | 957 | 3.600 |
| 2005 | 957 | 3.587 | | 2017 | 957 | 3.612 |
| 2006 | 957 | 3.585 | | 2018 | 957 | 3.617 |
| 2007 | 957 | 3.579 | | 2019 | 957 | 3.628 |
| 2008 | 957 | 3.578 | | 2020 | 957 | 3.624 |
| 2009 | 957 | 3.581 | | 2021 | 957 | 3.617 |
| 2010 | 957 | 3.588 | | 2022 | 957 | 3.631 |
| 2011 | 957 | 3.604 | | **all** | **22,011** | **82.71 GB (77.0 GiB)** |

`aws s3 ls --recursive --summarize` for 2020: 2,208 objects, 3,629,191,713 bytes (957 tif +
1,055 json + 196 md). Per-tile size range 89,549 B .. 45.3 MB. The full download is 82.7 GB of
`.tif` only (no json needed). Smoke subset (bbox 140,-40,155,-25; 2020+2021) = 18 tiles, 45.3 MB,
downloaded in ~15 s on the Mac.

## 2. Raster properties (checked over /vsicurl on E150S30_2020, E145S25_2020, E150S30_2021, and locally)

- uint8, 1 band, EPSG:4326, `COMPRESSION=ZSTD`, `LAYOUT=COG`, 512 x 512 internal tiles,
  overviews 2,4,8,16,32,64 built with `MODE` (never use overviews for counts), nodata = 255,
  embedded colour table, `AREA_OR_POINT=Area`.
- Pixel size 0.00026949458523585647 deg (= 30 m / 111,319.49 m) in both axes.
- 18,554 px per side = 5.0002025 deg, origin exactly at the nominal corner. A nominal 5-degree
  cell is 18,553.248 px, so neighbouring tiles overlap by 0.752 px and their pixel grids are
  offset by a fraction of a pixel that differs per tile column/row (0.248 px x k mod 1).
- Both the rasterio wheel's GDAL 3.12.2 and Homebrew GDAL 3.13.4 read the ZSTD COGs.

## 3. Ocean / unmapped encoding in the EXISTING 2020 layer (D7)

**In GWL_FCS30 2020 ocean is stored as 0, the same code as non-wetland land.** There is no
255 and no nodata anywhere in that layer:

- Original source tiles (`s3://csdr-gbif-global-wetlands/wetlands_data/GWL_FCS30_2020_E125_E150/GWL_FCS30_2020_E150S30.tif`
  etc.): uint8, LZW, 256 blocks, **nodata = None**, **18,553 x 18,553 px** (not 18,554; a
  0.25 px gap between tiles instead of an overlap), same pixel size and corner origin as
  GWL_FCS30D. Histogram of E150S30 (57.6 % ocean according to 2020D): only codes 0 and
  180..187. Where 2020D says 255 (ocean), the legacy tile holds 0 for 99.997 % of pixels
  (198,262,993 px) and a few thousand coastal wetland pixels.
- Global COG `wetlands_global_cog.tif`: **uint8, DEFLATE, nodata = None** (the spec/config
  say uint16 / nodata 0; the file does not), origin (-175.0, 80.1113), extent
  lon -175..180.0004, lat -60.0000..80.1113 (no coverage for lon -180..-175). Overview (x64)
  histogram: only 0 and 180..187. Open Tasman Sea windows (inside and outside source tiles)
  read as 0.
- Consequence: in the legacy 2020 outputs `class_0` = non-wetland land + ocean +
  out-of-coverage. Since D14 (integration, 2026-12-15) the 2020-based products separate
  records outside the COG extent or outside every 2020 source tile footprint
  (`src/resources/gwl_fcs30_2020_tile_footprints.csv`) as `class_unmapped` / `unmapped` /
  `wetland_class` -1, excluded from totals, like the annual product's `class_unmapped`.
  Ocean INSIDE a 2020 tile still reads 0 and stays in `class_0` (not separable in this layer).

## 4. GWL_FCS30D 2020 vs GWL_FCS30 2020 (eastern Australia)

The two "2020" layers are different product generations, not the same map. Same grid origin and
pixel size, so pixel (r, c) has the same footprint in both (comparison on the nominal 18,553 px cell):

| Tile | 2020D ocean | pixel agreement on 2020D land | wetland px legacy -> 2020D | wetland/non-wetland agreement | same class where either is wetland |
|---|---|---|---|---|---|
| E150S30 (Sydney/coast) | 57.6 % | 99.36 % | 3,021,737 -> 3,157,775 (+4.5 %) | 99.63 % | 72.0 % |
| E145S25 (inland QLD) | 0 % | 99.57 % | 437,027 -> 1,512,983 (+246 %) | 99.60 % | 11.5 % |
| E150S35 (coast, mostly sea) | 98.1 % | 98.42 % | 217,402 -> 275,459 (+26.7 %) | 98.96 % | 62.9 % |

Over the full smoke bbox (lon 140..155, lat -40..-25, 9 tiles), wetland pixels counted by
ecoregion (`wetland_pixel_counts.py` logic): legacy 44.67 M vs 2020D 64.23 M (**+43.8 %**),
driven by inland classes: 183 flooded flat +596 %, 184 saline +248 %, 187 tidal flat +66 %,
180 permanent water +19 %; 181 swamp -8.5 %, 186 salt marsh -28.6 %. Per-ecoregion totals
differ from +0.5 % (ECO 168) to +2,700 % (ECO 200).

Point sample (200k uniform random points in the bbox): 28.9 % fall on 2020D ocean (legacy
value 0 at all but 2 of them). On 2020D land: class agreement 98.35 %, wetland/non-wetland
agreement 98.61 %, wetland points 2,945 (legacy) vs 4,247 (2020D), same class for only 48.9 %
of points that are wetland in either layer. The legacy COG itself agrees with its own source
tiles for 99.82-99.99 % of points (its regular grid also nearest-neighbour-resamples the source
tiles; see section 6).

Implication for the manuscript: annual results are internally consistent across 2000..2022, but
their levels should not be compared directly with the main 2020 results; use the
`wetland_pixel_count_2020_vs_2020d.csv` table to describe the difference.

## 5. Ecoregion raster alignment

`resolve_ecoregion_2017.tif`: uint16, LZW, 256 blocks, **nodata = None**, pixel
0.008983152841195215 deg (= 1 km at the equator, exactly 33.333 GWL pixels), origin
(-180.0044, 80.0040), extent lon +-180.0044, lat +-80.0040. 847 distinct values (0..846).
**Value 0 covers ocean AND RESOLVE ECO_ID 0 "Rock and Ice"** (Tasman Sea, central Pacific,
Antarctic coast and the Greenland ice sheet all read 0; 74.5 % of the raster is 0). Because
there is no nodata, the pipeline fallback -1 only occurs outside +-80.004 lat (or outside
+-180.0044 lon). Points and pixels get the ecoregion of the 1 km cell containing them
(nearest; sampling at a point = cell containing the point; WarpedVRT nearest = cell containing
the 30 m pixel centre). Legacy `wetland_pixel_count.csv` ecoregion 0 holds 1.72 G wetland
pixels for this reason (coastal/ocean-adjacent wetlands). Since D15 the pipeline (pass, pixel
counts, ecoregion clips) uses `resolve_ecoregion_2017_filled_2px.tif` by default: 0 cells within
2 px of land take the nearest ECO_ID (2,604,825 cells filled; same grid, uint16, nodata unset).

## 6. VRT grid choice and sampling exactness (D4)

`prepare_gwl_fcs30d.py` builds `vrt/gwl_fcs30d_<year>.vrt` with
`gdalbuildvrt -resolution highest -srcnodata 255 -vrtnodata 255` (all tiles share one pixel
size, so "highest" = native, no resolution change), **without `-tap`** (that would shift even
the anchor tile off its own grid), sources sorted by tile name, source paths rewritten relative
to the VRT (`../<year>/<tile>_<year>.tif`) so the data tree can be mounted elsewhere (Docker).
If the GDAL CLI is missing, an equivalent VRT is written in Python (same grid, ComplexSource with
fractional DstRect and NODATA 255). Both builders are tested. The VRT is rebuilt only when the
tile list changes (sidecar `gwl_fcs30d_<year>.tiles.txt`) or with `--rebuild-vrt`.

No single regular grid can match tiles whose grids are mutually offset. Sampling through the VRT
returns the source pixel that contains the centre of the VRT cell containing the point, which
for offset tiles can be the neighbouring source pixel (up to 0.5 px, about 15 m). Measured on
200k random points in the smoke bbox: VRT vs exact differ for **0.19 % (2020) / 0.17 % (2021)
of all points**, 0.23-0.27 % of mapped points. The legacy 2020 COG has the same artefact
(it is a regular-grid resampling of offset source tiles, with an origin offset of 0.15 px x /
0.49 px y relative to tile E150S30).

The annual product therefore defaults to `sampling_mode: tiles` (exact): a point is assigned
to the tile whose nominal cell contains it (west = floor(lon/5)*5, north = floor(lat/5)*5+5),
its pixel is floor((x - x0)/res), floor((y0 - y)/res) on that tile's own grid, and pixels are
read block-wise (each 512 x 512 block decoded once per call). Points in a missing tile (open
ocean has no tile) or on 255 are `class_unmapped`. `sampling_mode: vrt` remains available.

## 7. D4 benchmark (Mac, 200k uniform random points in lon 140..155, lat -40..-25)

Same chunked `dataset.sample` approach as the pass (chunks of 50k), OS file cache warm,
GDAL_CACHEMAX left at the default (see pitfall below). Best of 3 runs:

| Method | time | points/s |
|---|---|---|
| 2020 global COG, `sample(masked=True)` | 2.47 s | 81k |
| 2021 VRT, `sample(masked=True)` | 3.57 s | 56k |
| 2020 global COG, `sample()` unmasked | 1.49 s | 134k |
| 2021 VRT, `sample()` unmasked | 1.70 s | 117k |
| 2021 tiles, exact block-wise (product default) | 0.18 s | 1.1M |

VRT/COG = **1.44 (masked) / 1.14 (unmasked), 0.75 cold** -> well below the 3x threshold:
**no per-year COG is needed (D4 holds)**. The exact tiles mode is ~14x faster than the COG.

Pitfall found while benchmarking: setting `GDAL_CACHEMAX` through `rasterio.Env(...)` makes
`dataset.sample` ~3.5-9x slower (the option is re-applied on every read and the block cache is
flushed). Setting it via `os.environ` before opening datasets (as gbif_pass does) is fine.

## 8. Pixel counts by ecoregion (`wetland_pixel_counts.py`)

- `--layer main2020`: legacy logic (classes 180..187 on the 2020 COG, ecoregion via WarpedVRT
  nearest onto the COG grid), now parallel over row bands of blocks. Output unchanged in schema.
- `--layer gwl_fcs30d`: per tile in parallel; each tile clipped to the pixels whose centre lies
  inside its nominal 5-degree cell = rows/cols 0..18,552 (18,553 x 18,553 px), which removes
  the 0.75 px overlap (no double counting; the 0.25 px sliver per cell edge is assigned to the
  neighbouring tile). Ecoregion via WarpedVRT onto the tile grid (nearest). Counts classes
  180..188 and 255 (`class_unmapped`); `total_wetland_pixels` = sum(180..187) (D7).
  Smoke: 18 tile-years in 6.5 s with 9 workers (about 3 s per tile per core), i.e. roughly
  35-40 min for all 22,011 tile-years on 32 cores. Full years are cached per year under
  `<intermediate_dir>/wetland_pixel_counts_gwl_fcs30d/` (resumable).
- Counts are pixel counts, not areas (pixel area ~ cos(latitude)); same as the legacy file.

## 9. Operational notes

- Downloads use anonymous boto3 `get_object` streaming (botocore UNSIGNED) with a thread pool.
  boto3 `download_file` (s3transfer) failed with `ETIMEDOUT` on writes into the OneDrive-backed
  data folder on the Mac; streaming works.
- Re-running `prepare_gwl_fcs30d.py` is cheap: complete files (size = index size) are skipped
  without network calls, partial files are `*.part` and renamed atomically.
- Citation: Liu & Zhang 2023, Zenodo doi:10.5281/zenodo.10068479; Zhang et al. 2024, Sci Data
  11:310 (doi:10.1038/s41597-024-03143-0). CC-BY-4.0. The producers ask to be contacted before
  use in analysis papers (not a licence condition).
