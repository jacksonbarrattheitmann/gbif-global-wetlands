#!/usr/bin/env python
"""
Oceania diagnostic investigation (revision task T3).

Why does the legacy analysis report (almost) no wetland-associated species in the
RESOLVE "Oceania" realm? This script regenerates every table and figure under
``outputs/oceania_investigation/`` from:

  * legacy outputs in ``<repo>/outputs`` (species_wetland_counts_2000-2024.zip,
    species_wetland_sensitivity_counts.zip, wetland_pixel_count.csv)
  * ``<repo>/../resolve_ecoregion_areas.csv`` (ECO_ID, ECO_NAME, area_m2)
  * ``<data-root>/ecoregion_data/resolve_ecoregion_2017.tif`` (pipeline ecoregion raster)
  * ``<data-root>/wetlands_data/cog/wetlands_global_cog.tif`` (GWL_FCS30 2020 COG)
  * ``<data-root>/reference/resolve_ecoregions_2017/Ecoregions2017.shp`` (RESOLVE
    attribute table + polygons, public download; realm membership)
  * ``<data-root>/reference/gwl_fcs30d_index/items.parquet`` (GWL_FCS30D STAC index;
    tile footprints of the annual product)
  * ``outputs/oceania_investigation/tables/gwl_fcs30_2020_tiles.csv`` (the list of the
    GWL_FCS30 2020 source tiles that were mosaicked into the COG; regenerated from the
    project bucket with ``--refresh-tile-list`` if AWS credentials are available)
  * a modest sample of GBIF occurrences from the public occurrence-search API, cached
    under ``<data-root>/reference/gbif_api_samples/``.

Downloaded reference files are third-party data. Run this script with ``python -I``.

Usage (from the repo root):
    .venv/bin/python -I scripts/analysis/oceania_investigation.py \
        --repo-root . --data-root ../data [--steps all] [--download-missing]
"""
from __future__ import annotations

import argparse
import json
import math
import re
import tempfile
import time
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

# --------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------
WETLAND_CLASSES = [180, 181, 182, 183, 184, 185, 186, 187]
INLAND = [180, 181, 182, 183]
COASTAL = [184, 185, 186, 187]
EARTH_RADIUS_KM = 6371.0088
TILE_DEG = 5

RESOLVE_ZIP_URL = "https://storage.googleapis.com/teow2016/Ecoregions2017.zip"
FCS30D_INDEX_URL = "https://data.source.coop/portolan-mirrors/gwl-fcs30d/gwl-fcs30d/items.parquet"
GBIF_SEARCH_URL = "https://api.gbif.org/v1/occurrence/search"
GBIF_USER_AGENT = "gbif-global-wetlands-diagnostic/1.0 (research script)"
GBIF_BASIS_OF_RECORD = [  # all GBIF basisOfRecord values except LIVING_SPECIMEN, FOSSIL_SPECIMEN
    "HUMAN_OBSERVATION", "PRESERVED_SPECIMEN", "MACHINE_OBSERVATION", "OBSERVATION",
    "MATERIAL_SAMPLE", "OCCURRENCE", "MATERIAL_CITATION",
]

# Island groups. ``query`` = GBIF search parameters; ``windows`` = (name, bbox) read at full
# 30 m resolution for histograms; ``map_bbox`` = extent of the overview map (xmax may
# exceed 180 to cross the antimeridian).
ISLAND_GROUPS = {
    "hawaii": {
        "label": "Hawai'i (main islands)",
        "realm": "Oceania",
        "query": [("decimalLatitude", "18.5,22.5"), ("decimalLongitude", "-160.5,-154.5")],
        "windows": [
            ("Oahu", (-158.35, 21.2, -157.6, 21.75)),
            ("Kauai", (-159.8, 21.85, -159.25, 22.25)),
            ("Maui", (-156.7, 20.55, -155.95, 21.05)),
            ("Hawaii Island", (-156.1, 18.9, -154.75, 20.3)),
        ],
        "map_bbox": (-160.4, 18.8, -154.7, 22.35),
    },
    "fiji": {
        "label": "Fiji",
        "realm": "Oceania",
        "query": [("country", "FJ")],
        "windows": [
            ("Viti Levu", (177.2, -18.35, 178.75, -17.25)),
            ("Vanua Levu", (178.4, -17.1, 180.0, -16.1)),
            ("Taveuni + Lau (east of 180)", (-180.0, -19.5, -178.2, -16.5)),
        ],
        "map_bbox": (176.9, -19.3, 180.6, -15.9),
    },
    "samoa": {
        "label": "Samoa",
        "realm": "Oceania",
        "query": [("country", "WS")],
        "windows": [("Upolu + Savai'i", (-172.85, -14.1, -171.35, -13.4))],
        "map_bbox": (-172.85, -14.15, -171.3, -13.35),
    },
    "guam_marianas": {
        "label": "Guam + N. Mariana Is.",
        "realm": "Oceania",
        "query": [("country", "GU"), ("country", "MP")],
        "windows": [
            ("Guam", (144.6, 13.2, 145.0, 13.7)),
            ("Rota-Tinian-Saipan", (145.1, 14.05, 145.9, 15.3)),
        ],
        "map_bbox": (144.55, 13.15, 145.95, 15.35),
    },
    "french_polynesia": {
        "label": "French Polynesia (Society Is.)",
        "realm": "Oceania",
        "query": [("country", "PF")],
        "windows": [("Tahiti + Moorea", (-150.0, -17.9, -149.1, -17.45))],
        "map_bbox": (-152.0, -17.95, -149.1, -16.35),
    },
    "tonga": {
        "label": "Tonga (Tongatapu + 'Eua)",
        "realm": "Oceania",
        "query": [("country", "TO")],
        "windows": [("Tongatapu + 'Eua", (-175.45, -21.5, -174.8, -20.95))],
        "map_bbox": (-175.45, -21.5, -174.8, -20.95),
    },
    "puerto_rico": {
        "label": "Puerto Rico (control, Neotropic)",
        "realm": "Neotropic",
        "query": [("country", "PR")],
        "windows": [("Puerto Rico main island", (-67.3, 17.85, -65.55, 18.55))],
        "map_bbox": (-67.35, 17.8, -65.2, 18.6),
    },
}

# Zoom windows for the "points over the wetland raster" figure.
POINT_ZOOMS = [
    ("hawaii", "Oahu: Pearl Harbor to Kawainui Marsh", (-158.05, 21.30, -157.70, 21.45)),
    ("puerto_rico", "Control: San Juan, Puerto Rico", (-66.20, 18.36, -65.85, 18.51)),
]

# Chart tokens (dataviz reference palette: first three categorical slots, light mode).
C_BLUE = "#257de0"
C_ORANGE = "#f47230"
C_AQUA = "#00b894"
C_BLUE_LIGHT = "#84b9f3"
C_LAND = "#dcdcdc"
C_LAND_DARK = "#b8b8b8"
C_INK = "#191919"
C_INK2 = "#666666"
C_GRID = "#e7e7e7"


# --------------------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[oceania] {msg}", flush=True)


def tile_name(left: int, top: int) -> str:
    """GWL_FCS30 tile names use the upper-left corner, e.g. W160N25 = lon -160..-155, lat 20..25."""
    ew = f"E{left}" if left >= 0 else f"W{abs(left)}"
    ns = f"N{top}" if top >= 0 else f"S{abs(top)}"
    return ew + ns


def tile_of_point(lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    left = (np.floor(lon / TILE_DEG) * TILE_DEG).astype(int)
    top = (np.floor(lat / TILE_DEG) * TILE_DEG + TILE_DEG).astype(int)
    return np.array([tile_name(int(a), int(b)) for a, b in zip(left, top)], dtype=object)


def parse_tile(name: str) -> tuple[int, int]:
    m = re.fullmatch(r"([EW])(\d+)([NS])(\d+)", name)
    if not m:
        raise ValueError(name)
    left = int(m.group(2)) * (1 if m.group(1) == "E" else -1)
    top = int(m.group(4)) * (1 if m.group(3) == "N" else -1)
    return left, top


def row_pixel_area_km2(transform, height: int) -> np.ndarray:
    res_x = abs(transform.a)
    res_y = abs(transform.e)
    lat_c = transform.f + transform.e * (np.arange(height) + 0.5)
    return (np.deg2rad(res_x) * EARTH_RADIUS_KM) * (np.deg2rad(res_y) * EARTH_RADIUS_KM) * np.cos(np.deg2rad(lat_c))


def download(url: str, dest: Path) -> None:
    import requests

    dest.parent.mkdir(parents=True, exist_ok=True)
    log(f"Downloading {url} -> {dest}")
    with requests.get(url, stream=True, timeout=120, headers={"User-Agent": GBIF_USER_AGENT}) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)


# --------------------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------------------
class Paths:
    def __init__(self, repo_root: Path, data_root: Path):
        self.repo = repo_root.resolve()
        self.data = data_root.resolve()
        self.legacy_counts_zip = self.repo / "outputs" / "species_wetland_counts_2000-2024.zip"
        self.legacy_sens_zip = self.repo / "outputs" / "species_wetland_sensitivity_counts.zip"
        self.legacy_pixels = self.repo / "outputs" / "wetland_pixel_count.csv"
        # Legacy outputs may be moved to outputs/legacy_snapshot_2024-12-01/ (decision D10).
        alt = self.repo / "outputs" / "legacy_snapshot_2024-12-01"
        for attr in ("legacy_counts_zip", "legacy_sens_zip", "legacy_pixels"):
            p = getattr(self, attr)
            if not p.exists() and (alt / p.name).exists():
                setattr(self, attr, alt / p.name)
        self.eco_areas_csv = self.repo.parent / "resolve_ecoregion_areas.csv"
        self.eco_raster = self.data / "ecoregion_data" / "resolve_ecoregion_2017.tif"
        self.wetland_cog = self.data / "wetlands_data" / "cog" / "wetlands_global_cog.tif"
        self.resolve_dir = self.data / "reference" / "resolve_ecoregions_2017"
        self.resolve_shp = self.resolve_dir / "Ecoregions2017.shp"
        self.fcs30d_index = self.data / "reference" / "gwl_fcs30d_index" / "items.parquet"
        self.gbif_cache = self.data / "reference" / "gbif_api_samples"
        self.out = self.repo / "outputs" / "oceania_investigation"
        self.tables = self.out / "tables"
        self.figures = self.out / "figures"
        self.tile_list = self.tables / "gwl_fcs30_2020_tiles.csv"


def ensure_reference(paths: Paths, download_missing: bool) -> None:
    if not paths.resolve_shp.exists():
        if not download_missing:
            raise SystemExit(f"Missing {paths.resolve_shp}; rerun with --download-missing")
        z = paths.resolve_dir / "Ecoregions2017.zip"
        download(RESOLVE_ZIP_URL, z)
        with zipfile.ZipFile(z) as zf:
            zf.extractall(paths.resolve_dir)
    if not paths.fcs30d_index.exists():
        if not download_missing:
            raise SystemExit(f"Missing {paths.fcs30d_index}; rerun with --download-missing")
        download(FCS30D_INDEX_URL, paths.fcs30d_index)


def load_resolve_attributes(paths: Paths) -> pd.DataFrame:
    import geopandas as gpd

    attrs = gpd.read_file(paths.resolve_shp, ignore_geometry=True)
    attrs = attrs[["ECO_ID", "ECO_NAME", "REALM", "BIOME_NAME"]].copy()
    attrs["ECO_ID"] = attrs["ECO_ID"].astype(int)
    attrs["REALM"] = attrs["REALM"].fillna("N/A")
    areas = pd.read_csv(paths.eco_areas_csv)[["ECO_ID", "area_m2"]]
    attrs = attrs.merge(areas, on="ECO_ID", how="left")
    attrs["area_km2"] = attrs["area_m2"] / 1e6
    return attrs.drop(columns="area_m2").drop_duplicates("ECO_ID")


def refresh_tile_list(paths: Paths) -> None:
    """List the GWL_FCS30 2020 source tiles in the project bucket (needs AWS credentials)."""
    import boto3

    s3 = boto3.client("s3")
    names = set()
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket="csdr-gbif-global-wetlands", Prefix="wetlands_data/GWL_FCS30_2020_"
    ):
        for obj in page.get("Contents", []):
            m = re.search(r"GWL_FCS30_2020_([EW]\d+[NS]\d+)\.tif$", obj["Key"])
            if m:
                names.add(m.group(1))
    write_tile_table(sorted(names), paths.tile_list)


def write_tile_table(names: list[str], dest: Path) -> None:
    rows = []
    for n in names:
        left, top = parse_tile(n)
        rows.append({"tile": n, "xmin": left, "ymin": top - TILE_DEG, "xmax": left + TILE_DEG, "ymax": top})
    dest.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(dest, index=False)
    log(f"Wrote {len(rows)} tiles to {dest}")


def load_tile_sets(paths: Paths) -> tuple[set[str], set[str]]:
    t2020 = set(pd.read_csv(paths.tile_list)["tile"])
    idx = pd.read_parquet(paths.fcs30d_index, columns=["id"])
    ids = idx["id"].str.split("_", expand=True)
    tfcs = set(ids.loc[ids[1] == "2020", 0])
    return t2020, tfcs


# --------------------------------------------------------------------------------------
# Step 1: ecoregion raster census (pixels, area, tile coverage per ECO_ID)
# --------------------------------------------------------------------------------------
def tile_mask_rows_cols(transform, width: int, height: int, tiles: set[str]):
    """Yield (row0,row1,col0,col1) slices of a geographic grid covered by each tile (pixel centres)."""
    res = abs(transform.a)
    x0, y0 = transform.c, transform.f
    for t in tiles:
        left, top = parse_tile(t)
        c0 = int(math.ceil((left - x0) / res - 0.5))
        c1 = int(math.ceil((left + TILE_DEG - x0) / res - 0.5))
        r0 = int(math.ceil((y0 - top) / res - 0.5))
        r1 = int(math.ceil((y0 - (top - TILE_DEG)) / res - 0.5))
        c0, c1 = max(c0, 0), min(c1, width)
        r0, r1 = max(r0, 0), min(r1, height)
        if c1 > c0 and r1 > r0:
            yield r0, r1, c0, c1


def ecoregion_census(paths: Paths, t2020: set[str], tfcs: set[str]) -> tuple[pd.DataFrame, dict]:
    import rasterio

    with rasterio.open(paths.eco_raster) as ds:
        eco = ds.read(1)
        transform, width, height = ds.transform, ds.width, ds.height
        meta = {"res_deg": abs(transform.a), "nodata": ds.nodata, "dtype": ds.dtypes[0],
                "bounds": tuple(ds.bounds), "width": width, "height": height}
    nbin = int(eco.max()) + 1
    row_area = row_pixel_area_km2(transform, height)
    counts = np.zeros(nbin, np.int64)
    area = np.zeros(nbin, np.float64)
    step = 512
    for r in range(0, height, step):
        blk = eco[r:r + step]
        counts += np.bincount(blk.ravel(), minlength=nbin)
        w = np.repeat(row_area[r:r + step], width)
        area += np.bincount(blk.ravel(), weights=w, minlength=nbin)
    out = pd.DataFrame({"ECO_ID": np.arange(nbin), "eco_raster_pixels": counts, "eco_raster_area_km2": area})
    for label, tiles in (("2020", t2020), ("fcs30d", tfcs)):
        mask = np.zeros((height, width), dtype=bool)
        for r0, r1, c0, c1 in tile_mask_rows_cols(transform, width, height, tiles):
            mask[r0:r1, c0:c1] = True
        out[f"eco_pixels_in_{label}_tiles"] = np.bincount(eco[mask], minlength=nbin)
        if label == "2020":
            meta["mask2020"] = mask
        else:
            del mask
    meta["eco"] = eco
    meta["transform"] = transform
    return out, meta


# --------------------------------------------------------------------------------------
# Step 2: legacy outputs
# --------------------------------------------------------------------------------------
def legacy_summaries(paths: Paths, attrs: pd.DataFrame, workdir: Path) -> dict[str, pd.DataFrame]:
    import duckdb

    cdir = workdir / "counts"
    sdir = workdir / "sens"
    for z, d in ((paths.legacy_counts_zip, cdir), (paths.legacy_sens_zip, sdir)):
        d.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(z) as zf:
            for m in zf.namelist():
                if m.endswith(".csv") and not m.startswith("__MACOSX"):
                    zf.extract(m, d)
    con = duckdb.connect()
    con.register("attrs", attrs[["ECO_ID", "REALM"]])
    csv_opts = "header=true, quote='\"', escape='\"'"
    con.sql(f"""
        create table c as select species, ecoregion::INT AS ecoregion, year::INT AS year,
               class_180+class_181+class_182+class_183+class_184+class_185+class_186+class_187 AS wet,
               total_observations::BIGINT AS tot
        from read_csv('{cdir.as_posix()}/**/*.csv', {csv_opts},
             types={{'species':'VARCHAR','ecoregion':'INT'}})
    """)
    con.sql(f"""
        create table s as select species, ecoregion::INT AS ecoregion, year::INT AS year,
               wetland_buffer1::BIGINT AS w1, non_wetland_buffer1::BIGINT AS n1,
               wetland_buffer3::BIGINT AS w3, non_wetland_buffer3::BIGINT AS n3
        from read_csv('{sdir.as_posix()}/**/*.csv', {csv_opts},
             types={{'species':'VARCHAR','ecoregion':'INT'}})
    """)
    # realm label for each ecoregion (0 and -1 get their own pseudo-realms)
    con.sql("""
        create table realm_map as
        select e.ecoregion,
               case when e.ecoregion = -1 then 'Outside ecoregion raster (-1)'
                    when e.ecoregion = 0 then 'ECO_ID 0 (ocean/off-mask + Rock and Ice)'
                    else coalesce(a.REALM, 'Unknown') end as realm
        from (select distinct ecoregion from c union select distinct ecoregion from s) e
        left join attrs a on a.ECO_ID = e.ecoregion
    """)
    # per ecoregion, aggregated across years
    eco = con.sql("""
        with sp as (select ecoregion, species, sum(wet) wet, sum(tot) tot from c group by all)
        select ecoregion, sum(tot) total_observations, sum(wet) wetland_observations,
               count(*) n_species, count(*) filter (where wet > 0) n_species_wetland_assoc,
               count(*) filter (where wet::DOUBLE / tot > 0.5) n_species_wetland_frac_gt_0_5
        from sp group by 1
    """).df()
    eco_s = con.sql("""
        with sp as (select ecoregion, species, sum(w1) w1, sum(w3) w3, sum(w1+n1) tot from s group by all)
        select ecoregion, sum(tot) sens_total_observations, sum(w1) sens_wetland_obs_buffer1,
               sum(w3) sens_wetland_obs_buffer3,
               count(*) filter (where w1 > 0) sens_n_species_assoc_buffer1,
               count(*) filter (where w3 > 0) sens_n_species_assoc_buffer3
        from sp group by 1
    """).df()
    realm = con.sql("""
        with sp as (select r.realm, c.species, sum(wet) wet, sum(tot) tot
                    from c join realm_map r using (ecoregion) group by all)
        select realm, sum(tot) total_observations, sum(wet) wetland_observations,
               count(*) n_species, count(*) filter (where wet > 0) n_species_wetland_assoc,
               count(*) filter (where wet::DOUBLE / tot > 0.5) n_species_wetland_frac_gt_0_5
        from sp group by 1
    """).df()
    realm_s = con.sql("""
        with sp as (select r.realm, s.species, sum(w1) w1, sum(w3) w3, sum(w1+n1) tot
                    from s join realm_map r using (ecoregion) group by all)
        select realm, sum(tot) sens_total_observations, sum(w1) sens_wetland_obs_buffer1,
               sum(w3) sens_wetland_obs_buffer3,
               count(*) filter (where w1 > 0) sens_n_species_assoc_buffer1,
               count(*) filter (where w3 > 0) sens_n_species_assoc_buffer3
        from sp group by 1
    """).df()
    # ecoregions whose buffer-1 and buffer-3 "wetland" counts are identical and > 0 while
    # the strict (in-pixel) count is 0: signature of out-of-extent samples read as distance 0
    sig = con.sql("""
        with a as (select ecoregion, sum(w1) w1, sum(w3) w3, sum(w1+n1) tot from s group by 1),
             b as (select ecoregion, sum(wet) wet from c group by 1)
        select a.ecoregion, a.tot sens_total_observations, a.w1 sens_wetland_obs_buffer1,
               a.w3 sens_wetland_obs_buffer3, coalesce(b.wet, 0) strict_wetland_observations
        from a left join b using (ecoregion)
        where a.w1 = a.w3 and a.w1 > 0 and coalesce(b.wet, 0) = 0
        order by a.w1 desc
    """).df()
    totals = con.sql("select sum(tot) tot, sum(wet) wet, count(distinct species) sp from c").df()
    con.close()
    return {
        "eco": eco.merge(eco_s, on="ecoregion", how="outer"),
        "realm": realm.merge(realm_s, on="realm", how="outer"),
        "sens_signature": sig,
        "totals": totals,
    }


# --------------------------------------------------------------------------------------
# Step 3: island raster windows
# --------------------------------------------------------------------------------------
OUT_OF_EXTENT = 254  # sentinel fill value for boundless reads (not a class in the COG)


def read_wetland_window(ds, bbox, out_shape=None):
    from rasterio.enums import Resampling
    from rasterio.windows import from_bounds

    xmin, ymin, xmax, ymax = bbox
    win = from_bounds(xmin, ymin, xmax, ymax, transform=ds.transform)
    win = win.round_offsets().round_lengths()
    kw = {}
    if out_shape is not None:
        kw = {"out_shape": out_shape, "resampling": Resampling.nearest}
    arr = ds.read(1, window=win, boundless=True, fill_value=OUT_OF_EXTENT, **kw)
    return arr, win


def eco_lookup_grid(eco: np.ndarray, eco_transform, bbox, shape) -> np.ndarray:
    """Nearest-neighbour ecoregion raster values on an arbitrary lon/lat grid; -1 outside."""
    xmin, ymin, xmax, ymax = bbox
    h, w = shape
    lons = xmin + (np.arange(w) + 0.5) * (xmax - xmin) / w
    lats = ymax - (np.arange(h) + 0.5) * (ymax - ymin) / h
    lons = ((lons + 180) % 360) - 180
    res = abs(eco_transform.a)
    cols = np.floor((lons - eco_transform.c) / res).astype(int)
    rows = np.floor((eco_transform.f - lats) / res).astype(int)
    ok_c = (cols >= 0) & (cols < eco.shape[1])
    ok_r = (rows >= 0) & (rows < eco.shape[0])
    sub = eco[np.ix_(np.clip(rows, 0, eco.shape[0] - 1), np.clip(cols, 0, eco.shape[1] - 1))].astype(np.int32)
    sub[~ok_r, :] = -1
    sub[:, ~ok_c] = -1
    return sub


def island_histograms(paths: Paths, eco: np.ndarray, eco_transform, t2020: set[str]) -> pd.DataFrame:
    import rasterio

    rows = []
    with rasterio.open(paths.wetland_cog) as ds:
        for gkey, g in ISLAND_GROUPS.items():
            for wname, bbox in g["windows"]:
                arr, win = read_wetland_window(ds, bbox)
                ecog = eco_lookup_grid(eco, eco_transform, bbox, arr.shape)
                land = ecog > 0
                # 2020 tiles touched by the window corners (all windows are smaller than a tile)
                tiles_hit = sorted({tile_of_point(np.array([((x + 180) % 360) - 180]), np.array([y]))[0]
                                    for x in (bbox[0] + 1e-6, bbox[2] - 1e-6) for y in (bbox[1] + 1e-6, bbox[3] - 1e-6)})
                for zone, zmask in (("land (ecoregion raster > 0)", land), ("sea/off-mask (ecoregion raster = 0 or -1)", ~land)):
                    vals = arr[zmask]
                    u, c = np.unique(vals, return_counts=True)
                    d = dict(zip(u.tolist(), c.tolist()))
                    row = {
                        "group": gkey, "window": wname, "bbox": ",".join(f"{v:g}" for v in bbox),
                        "zone": zone, "n_pixels": int(zmask.sum()),
                        "n_out_of_cog_extent": int(d.get(OUT_OF_EXTENT, 0)),
                        "n_class_0": int(d.get(0, 0)),
                    }
                    for cls in WETLAND_CLASSES:
                        row[f"n_class_{cls}"] = int(d.get(cls, 0))
                    row["n_class_255"] = int(d.get(255, 0))
                    row["n_other_values"] = int(sum(v for k, v in d.items() if k not in [0, 255, OUT_OF_EXTENT] + WETLAND_CLASSES))
                    row["n_wetland"] = int(sum(row[f"n_class_{c}"] for c in WETLAND_CLASSES))
                    row["corner_tiles"] = ";".join(tiles_hit)
                    row["corner_tiles_in_2020_set"] = ";".join(t for t in tiles_hit if t in t2020) or "none"
                    rows.append(row)
                log(f"histogram {gkey}/{wname}: {arr.shape} px, wetland px = "
                    f"{int(np.isin(arr, WETLAND_CLASSES).sum())}")
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------------------
# Step 4: GBIF API sample
# --------------------------------------------------------------------------------------
def fetch_gbif_group(gkey: str, g: dict, cache_dir: Path, cap: int, sleep_s: float, year_min: int, year_max: int) -> pd.DataFrame:
    import requests

    cache = cache_dir / f"{gkey}.csv.gz"
    if cache.exists():
        return pd.read_csv(cache)
    cache_dir.mkdir(parents=True, exist_ok=True)
    years = list(range(year_min, year_max + 1))
    per_year = max(1, cap // len(years))
    base = [("hasCoordinate", "true"), ("kingdomKey", "1"), ("kingdomKey", "6"),
            ("coordinateUncertaintyInMeters", "0,499.999")]
    base += [("basisOfRecord", b) for b in GBIF_BASIS_OF_RECORD]
    base += list(g["query"])
    sess = requests.Session()
    sess.headers["User-Agent"] = GBIF_USER_AGENT
    keep = ["key", "species", "taxonRank", "kingdom", "decimalLongitude", "decimalLatitude",
            "coordinateUncertaintyInMeters", "year", "basisOfRecord", "countryCode", "datasetKey"]
    recs, n_req = [], 0
    for yr in years:
        got, offset = 0, 0
        while got < per_year:
            limit = min(300, per_year - got)
            params = base + [("year", str(yr)), ("limit", str(limit)), ("offset", str(offset))]
            for attempt in range(4):
                try:
                    r = sess.get(GBIF_SEARCH_URL, params=params, timeout=60)
                    r.raise_for_status()
                    break
                except Exception as exc:  # noqa: BLE001
                    log(f"GBIF retry {attempt + 1} ({exc})")
                    time.sleep(5 * (attempt + 1))
            else:
                raise RuntimeError("GBIF API failed repeatedly")
            n_req += 1
            js = r.json()
            res = js.get("results", [])
            recs.extend({k: x.get(k) for k in keep} for x in res)
            got += len(res)
            offset += len(res)
            time.sleep(sleep_s)
            if js.get("endOfRecords", True) or not res:
                break
    df = pd.DataFrame(recs, columns=keep)
    df.to_csv(cache, index=False, compression="gzip")
    log(f"GBIF {gkey}: {len(df)} records in {n_req} requests (cap {cap}, {per_year}/year)")
    return df


def apply_pipeline_filters(df: pd.DataFrame, year_min: int, year_max: int) -> pd.DataFrame:
    """Same row filters as src/process_gbif.py::filter_gbif_partition (2000..2024, <500 m)."""
    unc = pd.to_numeric(df["coordinateUncertaintyInMeters"], errors="coerce")
    yr = pd.to_numeric(df["year"], errors="coerce")
    m = (
        df["decimalLatitude"].notna() & df["decimalLongitude"].notna()
        & yr.between(year_min, year_max)
        & df["kingdom"].isin(["Plantae", "Animalia"])
        & ~df["basisOfRecord"].isin(["LIVING_SPECIMEN", "FOSSIL_SPECIMEN"])
        & (df["taxonRank"] == "SPECIES")
        & unc.notna() & (unc >= 0) & (unc < 500)
        & df["species"].notna()
    )
    return df[m].drop_duplicates("key").reset_index(drop=True)


def pipeline_sample_raster(dataset, lons: np.ndarray, lats: np.ndarray, fallback: int, chunk_size: int = 50000) -> np.ndarray:
    """Faithful copy of the legacy src/process_gbif.py::sample_raster logic."""
    values = np.empty(len(lons), dtype=np.int32)
    for start in range(0, len(lons), chunk_size):
        end = min(start + chunk_size, len(lons))
        samples = list(dataset.sample(list(zip(lons[start:end], lats[start:end]))))
        chunk = np.empty(len(samples), dtype=np.int32)
        for i, s in enumerate(samples):
            v = fallback
            if len(s):
                raw = s[0]
                if raw is not None and not (isinstance(raw, float) and np.isnan(raw)):
                    v = int(raw)
            chunk[i] = v
        if dataset.nodata is not None:
            chunk[chunk == dataset.nodata] = fallback
        values[start:end] = chunk
    return values


def masked_out_of_extent(dataset, lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
    out = np.zeros(len(lons), dtype=bool)
    for i, s in enumerate(dataset.sample(list(zip(lons, lats)), masked=True)):
        out[i] = bool(np.ma.getmaskarray(s)[0])
    return out


def sample_points(paths: Paths, pts: pd.DataFrame, t2020: set[str], tfcs: set[str], resolve_gdf, oceania_ids: set[int]) -> pd.DataFrame:
    import geopandas as gpd
    import rasterio

    lons = pts["decimalLongitude"].to_numpy(float)
    lats = pts["decimalLatitude"].to_numpy(float)
    with rasterio.open(paths.wetland_cog) as wds, rasterio.open(paths.eco_raster) as eds:
        pts["wetland_class"] = pipeline_sample_raster(wds, lons, lats, fallback=0)
        pts["ecoregion_raster"] = pipeline_sample_raster(eds, lons, lats, fallback=-1)
        pts["out_of_wetland_cog_extent"] = masked_out_of_extent(wds, lons, lats)
    tiles = tile_of_point(lons, lats)
    pts["tile"] = tiles
    pts["in_2020_tile"] = np.isin(tiles, list(t2020))
    pts["in_fcs30d_tile"] = np.isin(tiles, list(tfcs))
    g = gpd.GeoDataFrame(pts, geometry=gpd.points_from_xy(lons, lats), crs="EPSG:4326")
    j = gpd.sjoin(g, resolve_gdf[["ECO_ID", "geometry"]], how="left", predicate="within")
    j = j[~j.index.duplicated(keep="first")]
    pts["eco_vector"] = j["ECO_ID"].fillna(-1).astype(int).to_numpy()
    pts["eco_raster_oceania"] = pts["ecoregion_raster"].isin(oceania_ids)
    pts["eco_vector_oceania"] = pts["eco_vector"].isin(oceania_ids)
    return pts


def summarise_points(gkey: str, g: dict, n_fetched: int, pts: pd.DataFrame) -> dict:
    n = len(pts)
    pct = lambda m: round(100.0 * float(np.sum(m)) / n, 2) if n else float("nan")  # noqa: E731
    wet = pts["wetland_class"].isin(WETLAND_CLASSES)
    return {
        "group": gkey, "label": g["label"], "realm": g["realm"],
        "n_records_fetched": n_fetched, "n_points_after_pipeline_filters": n,
        "n_species": int(pts["species"].nunique()) if n else 0,
        "pct_on_wetland_class": pct(wet),
        "n_on_wetland_class": int(wet.sum()),
        "n_species_with_wetland_obs": int(pts.loc[wet, "species"].nunique()) if n else 0,
        "pct_class_0": pct(pts["wetland_class"] == 0),
        "pct_outside_wetland_cog_extent": pct(pts["out_of_wetland_cog_extent"]),
        "pct_outside_2020_tile_footprints": pct(~pts["in_2020_tile"]),
        "pct_outside_fcs30d_tile_footprints": pct(~pts["in_fcs30d_tile"]),
        "pct_ecoregion_minus1": pct(pts["ecoregion_raster"] == -1),
        "pct_ecoregion_0": pct(pts["ecoregion_raster"] == 0),
        "pct_ecoregion_raster_oceania": pct(pts["eco_raster_oceania"]),
        "pct_resolve_polygon_oceania": pct(pts["eco_vector_oceania"]),
        "pct_resolve_polygon_none": pct(pts["eco_vector"] == -1),
        "pct_raster0_but_polygon_land": pct((pts["ecoregion_raster"] == 0) & (pts["eco_vector"] > 0)),
        "pct_raster_eq_polygon": pct(pts["ecoregion_raster"] == pts["eco_vector"]),
    }


# --------------------------------------------------------------------------------------
# Figures
# --------------------------------------------------------------------------------------
def _style():
    import matplotlib as mpl

    mpl.rcParams.update({
        "font.family": "sans-serif",
        "font.sans-serif": ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"],
        "font.size": 9, "axes.edgecolor": C_LAND_DARK, "axes.labelcolor": C_INK2,
        "xtick.color": C_INK2, "ytick.color": C_INK2, "axes.titlecolor": C_INK,
        "axes.titlesize": 10, "axes.titleweight": "bold", "figure.facecolor": "white",
        "savefig.facecolor": "white",
    })


def fig_global_coverage(paths: Paths, meta: dict, oceania_ids: set[int], dest: Path) -> None:
    import matplotlib.pyplot as plt
    from matplotlib.colors import ListedColormap
    from matplotlib.patches import Patch

    _style()
    eco, mask = meta["eco"], meta["mask2020"]
    f = 8
    h, w = (eco.shape[0] // f) * f, (eco.shape[1] // f) * f
    cat = np.zeros((h, w), np.uint8)
    e = eco[:h, :w]
    m = mask[:h, :w]
    land = e > 0
    cat[land & m] = 1
    cat[land & ~m] = 2
    cat[np.isin(e, list(oceania_ids))] = 3
    small = cat.reshape(h // f, f, w // f, f).max(axis=(1, 3))
    tr = meta["transform"]
    res = abs(tr.a) * f
    x0, y0 = tr.c, tr.f
    cmap = ListedColormap(["white", C_BLUE_LIGHT, C_LAND, C_ORANGE])
    fig, axes = plt.subplots(2, 1, figsize=(10, 9.2), gridspec_kw={"height_ratios": [1, 1.05]})
    ax = axes[0]
    ax.imshow(small, cmap=cmap, vmin=0, vmax=3, interpolation="nearest",
              extent=(x0, x0 + small.shape[1] * res, y0 - small.shape[0] * res, y0))
    ax.set_xlim(-180, 180)
    ax.set_ylim(-60, 80)
    ax.set_title("A  Land covered by the GWL_FCS30 2020 source tiles (blue) vs not covered (grey)", loc="left")
    ax.set_xticks(range(-180, 181, 60))
    ax.tick_params(length=0)
    # Pacific-centred zoom: shift so lon 100E..290E is contiguous
    shift = int(round(180 / res))
    pac = np.roll(small, -shift, axis=1)  # column 0 -> lon 0
    ax2 = axes[1]
    ax2.imshow(pac, cmap=cmap, vmin=0, vmax=3, interpolation="nearest",
               extent=(x0 + 180, x0 + 180 + pac.shape[1] * res, y0 - pac.shape[0] * res, y0))
    ax2.set_xlim(110, 260)
    ax2.set_ylim(-35, 35)
    ax2.set_title("B  Pacific (RESOLVE Oceania realm in orange; no Oceania pixel lies in a 2020 tile)", loc="left")
    xt = list(range(120, 261, 20))
    ax2.set_xticks(xt)
    ax2.set_xticklabels([f"{x}°E" if x <= 180 else f"{360 - x}°W" for x in xt])
    ax2.tick_params(length=0)
    # draw tile footprints near the Pacific window
    tiles = pd.read_csv(paths.tile_list)
    for _, t in tiles.iterrows():
        xm = t.xmin if t.xmin >= 0 else t.xmin + 360
        if 100 <= xm <= 265 and -40 <= t.ymin <= 40:
            ax2.add_patch(plt.Rectangle((xm, t.ymin), 5, 5, fill=False, lw=0.4, ec=C_BLUE, alpha=0.6))
    labels = {"Hawai'i": (203, 21), "Fiji": (178, -17.5), "Samoa": (187.8, -13.8), "Guam": (144.8, 13.5),
              "Society Is.": (210.5, -17.3), "Marquesas": (220, -9.5), "Palau": (134.5, 7.5)}
    for name, (x, y) in labels.items():
        ax2.annotate(name, (x, y), xytext=(6, 6), textcoords="offset points", fontsize=8, color=C_INK)
    handles = [Patch(fc=C_BLUE_LIGHT, label="Land inside a 2020 source tile"),
               Patch(fc=C_LAND, label="Land outside every tile (other realms)"),
               Patch(fc=C_ORANGE, label="Oceania ecoregions"),
               Patch(fc="none", ec=C_BLUE, lw=0.6, label="2020 tile footprint (5°)")]
    fig.legend(handles=handles, loc="lower center", ncol=4, frameon=False, fontsize=8.5)
    for a in axes:
        for s in a.spines.values():
            s.set_visible(False)
    fig.suptitle("The 2020 wetland layer has no source tiles over the tropical Pacific islands", x=0.01, ha="left",
                 fontsize=12, fontweight="bold", color=C_INK)
    fig.tight_layout(rect=(0, 0.04, 1, 0.97))
    fig.savefig(dest, dpi=130)
    plt.close(fig)


def fig_realms(realm_tbl: pd.DataFrame, dest: Path) -> None:
    import matplotlib.pyplot as plt

    _style()
    t = realm_tbl[realm_tbl["realm"].isin(
        ["Afrotropic", "Antarctica", "Australasia", "Indomalayan", "Nearctic", "Neotropic", "Oceania", "Palearctic"])].copy()
    t = t.sort_values("pct_land_in_2020_tiles")
    panels = [
        ("pct_land_in_2020_tiles", "A  Ecoregion land inside 2020 tiles (%)"),
        ("pct_species_wetland_assoc", "B  Species with >=1 obs on a wetland pixel (%)"),
        ("pct_species_assoc_buffer3", "C  Same, within 3 px (sensitivity output, %)"),
    ]
    fig, axes = plt.subplots(1, 3, figsize=(11, 3.6), sharey=True)
    y = np.arange(len(t))
    for ax, (col, title) in zip(axes, panels):
        vals = t[col].to_numpy(float)
        colors = [C_ORANGE if r in ("Oceania", "Antarctica") else C_BLUE for r in t["realm"]]
        ax.barh(y, vals, color=colors, height=0.62)
        for yi, v in zip(y, vals):
            ax.text(v + 1.5, yi, f"{v:.1f}" if v < 10 else f"{v:.0f}", va="center", fontsize=8, color=C_INK)
        ax.set_xlim(0, 112)
        ax.set_title(title, loc="left", fontsize=9.5)
        ax.xaxis.grid(True, color=C_GRID, lw=0.6)
        ax.set_axisbelow(True)
        ax.tick_params(length=0)
        for s in ("top", "right", "left"):
            ax.spines[s].set_visible(False)
    axes[0].set_yticks(y)
    axes[0].set_yticklabels(t["realm"])
    fig.suptitle("Oceania and Antarctica (orange) have no 2020-layer coverage; their non-zero values in C are an artefact",
                 x=0.01, ha="left", fontsize=11, fontweight="bold", color=C_INK)
    fig.text(0.01, 0.01, "Legacy run, GBIF 2000-2024, coordinate uncertainty < 500 m. Realm = RESOLVE 2017 REALM of the "
             "sampled ECO_ID (ECO_ID 0 excluded).", fontsize=7.5, color=C_INK2)
    fig.tight_layout(rect=(0, 0.04, 1, 0.93))
    fig.savefig(dest, dpi=140)
    plt.close(fig)


def _plot_island(ax, ds, eco, eco_transform, resolve_gdf, g, pts, t2020):
    from matplotlib.colors import ListedColormap

    bbox = g["map_bbox"]
    xmin, ymin, xmax, ymax = bbox
    # ecoregion raster land at native ~1 km resolution
    res = abs(eco_transform.a)
    w = max(1, int(round((xmax - xmin) / res)))
    h = max(1, int(round((ymax - ymin) / res)))
    ecog = eco_lookup_grid(eco, eco_transform, bbox, (h, w))
    ax.imshow((ecog > 0).astype(np.uint8), cmap=ListedColormap(["white", C_LAND]), vmin=0, vmax=1,
              extent=(xmin, xmax, ymin, ymax), interpolation="nearest", zorder=0)
    # wetland pixels: block-max at display resolution so single pixels survive
    disp_w = 700
    disp_h = max(1, int(disp_w * (ymax - ymin) / (xmax - xmin)))
    xr = min(xmax, 180.0)
    arr, _ = read_wetland_window(ds, (xmin, ymin, xr, ymax))
    wet = np.isin(arr, WETLAND_CLASSES)
    n_wet = int(wet.sum())
    if n_wet:
        fy = max(1, arr.shape[0] // disp_h)
        fx = max(1, arr.shape[1] // disp_w)
        hh, ww = (arr.shape[0] // fy) * fy, (arr.shape[1] // fx) * fx
        blk = wet[:hh, :ww].reshape(hh // fy, fy, ww // fx, fx).any(axis=(1, 3))
        rgba = np.zeros(blk.shape + (4,))
        rgba[blk] = (0.145, 0.49, 0.878, 1.0)
        ax.imshow(rgba, extent=(xmin, xmin + ww * abs(ds.transform.a), ymax - hh * abs(ds.transform.a), ymax),
                  interpolation="nearest", zorder=2)
    # RESOLVE polygon outlines (shifted copy for antimeridian maps)
    sub = resolve_gdf.cx[max(-180, xmin):min(180, xmax), ymin:ymax]
    sub.boundary.plot(ax=ax, color=C_INK2, lw=0.35, zorder=3)
    if xmax > 180:
        from shapely.affinity import translate

        sub2 = resolve_gdf.cx[-180:xmax - 360, ymin:ymax].copy()
        sub2["geometry"] = sub2.geometry.apply(lambda geom: translate(geom, 360))
        sub2.boundary.plot(ax=ax, color=C_INK2, lw=0.35, zorder=3)
        ax.axvline(180, color=C_INK2, lw=0.6, zorder=1)
        ax.text(180.03, ymax - 0.12, "COG ends\nat 180°", fontsize=6.5, color=C_INK2, va="top")
    if xmin < -175 < xmax:
        ax.axvline(-175, color=C_INK2, lw=0.6, zorder=1)
        ax.text(-174.995, ymax - 0.02, "COG starts\nat 175°W", fontsize=6.5, color=C_INK2, va="top")
    if pts is not None and len(pts):
        x = pts["decimalLongitude"].to_numpy(float)
        if xmax > 180:
            x = np.where(x < 0, x + 360, x)
        y = pts["decimalLatitude"].to_numpy(float)
        on0 = pts["ecoregion_raster"].to_numpy() <= 0
        inb = (x >= xmin) & (x <= xmax) & (y >= ymin) & (y <= ymax)
        ax.scatter(x[inb & ~on0], y[inb & ~on0], s=5, c=C_ORANGE, lw=0, alpha=0.75, zorder=4)
        ax.scatter(x[inb & on0], y[inb & on0], s=9, marker="x", c=C_INK, lw=0.6, alpha=0.8, zorder=5)
    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)
    ax.set_aspect(1 / math.cos(math.radians((ymin + ymax) / 2)))
    ax.tick_params(length=0, labelsize=7)
    ax.set_xlabel("")
    ax.set_ylabel("")
    return n_wet


def fig_islands(paths: Paths, meta: dict, resolve_gdf, points: dict, summary: pd.DataFrame, t2020, dest: Path) -> None:
    import matplotlib.pyplot as plt
    import rasterio
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    _style()
    keys = list(ISLAND_GROUPS)
    fig, axes = plt.subplots(2, 4, figsize=(16, 8.2))
    with rasterio.open(paths.wetland_cog) as ds:
        for ax, k in zip(axes.ravel(), keys):
            g = ISLAND_GROUPS[k]
            n_wet = _plot_island(ax, ds, meta["eco"], meta["transform"], resolve_gdf, g, points.get(k), t2020)
            s = summary.set_index("group").loc[k] if k in set(summary["group"]) else None
            sub = f"wetland px in view: {n_wet:,}"
            if s is not None:
                sub += (f"\nGBIF n={int(s.n_points_after_pipeline_filters):,}; on wetland {s.pct_on_wetland_class:.1f}%;"
                        f" ECO_ID 0 {s.pct_ecoregion_0:.1f}%")
            ax.set_title(g["label"], loc="left", fontsize=9.5)
            ax.text(0.01, 0.01, sub, transform=ax.transAxes, fontsize=7.5, color=C_INK, va="bottom", zorder=10,
                    bbox={"fc": "white", "ec": "none", "alpha": 0.9, "pad": 1.5})
    for ax in axes.ravel()[len(keys):]:
        ax.axis("off")
    handles = [Patch(fc=C_LAND, label="Land in ecoregion raster (~1 km)"),
               Line2D([], [], color=C_INK2, lw=0.8, label="RESOLVE 2017 polygon outline"),
               Patch(fc=C_BLUE, label="Wetland pixel, classes 180-187 (30 m)"),
               Line2D([], [], ls="", marker="o", ms=4, mfc=C_ORANGE, mec="none", label="GBIF point, ECO_ID > 0"),
               Line2D([], [], ls="", marker="x", ms=4, mec=C_INK, label="GBIF point sampled as ECO_ID 0")]
    fig.legend(handles=handles, loc="lower center", ncol=5, frameon=False, fontsize=8.5)
    fig.suptitle("No wetland pixels exist on any Oceania island group; the same layer maps wetlands on Puerto Rico",
                 x=0.01, ha="left", fontsize=12, fontweight="bold", color=C_INK)
    fig.tight_layout(rect=(0, 0.04, 1, 0.96))
    fig.savefig(dest, dpi=120)
    plt.close(fig)


def fig_point_zooms(paths: Paths, points: dict, dest: Path) -> None:
    import matplotlib.pyplot as plt
    import rasterio
    from matplotlib.colors import ListedColormap
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    _style()
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.6))
    cmap = ListedColormap(["white", C_LAND, C_BLUE, C_AQUA])
    with rasterio.open(paths.wetland_cog) as ds:
        for ax, (k, title, bbox) in zip(axes, POINT_ZOOMS):
            arr, _ = read_wetland_window(ds, bbox)
            cat = np.zeros(arr.shape, np.uint8)
            cat[arr == 0] = 1
            cat[np.isin(arr, INLAND)] = 2
            cat[np.isin(arr, COASTAL)] = 3
            ax.imshow(cat, cmap=cmap, vmin=0, vmax=3, extent=(bbox[0], bbox[2], bbox[1], bbox[3]),
                      interpolation="nearest")
            p = points.get(k)
            n_in, n_wet = 0, 0
            if p is not None and len(p):
                x, y = p["decimalLongitude"].to_numpy(float), p["decimalLatitude"].to_numpy(float)
                inb = (x >= bbox[0]) & (x <= bbox[2]) & (y >= bbox[1]) & (y <= bbox[3])
                wet = p["wetland_class"].isin(WETLAND_CLASSES).to_numpy()
                n_in, n_wet = int(inb.sum()), int((inb & wet).sum())
                ax.scatter(x[inb & ~wet], y[inb & ~wet], s=7, c=C_ORANGE, lw=0.3, ec="white", zorder=3)
                ax.scatter(x[inb & wet], y[inb & wet], s=14, marker="D", c=C_INK, lw=0.4, ec="white", zorder=4)
            u = np.unique(arr)
            ax.set_title(title, loc="left", fontsize=9.5)
            ax.text(0.01, 0.01, f"raster values in view: {', '.join(str(int(v)) for v in u)}\n"
                    f"GBIF points in view: {n_in:,}; on wetland pixel: {n_wet:,}",
                    transform=ax.transAxes, fontsize=7.5, color=C_INK,
                    bbox={"fc": "white", "ec": "none", "alpha": 0.85, "pad": 1.5})
            ax.set_aspect(1 / math.cos(math.radians((bbox[1] + bbox[3]) / 2)))
            ax.tick_params(length=0, labelsize=7)
    handles = [Patch(fc=C_LAND, label="Value 0 (non-wetland, or no data: indistinguishable)"),
               Patch(fc=C_BLUE, label="Inland wetland 180-183"), Patch(fc=C_AQUA, label="Coastal wetland 184-187"),
               Line2D([], [], ls="", marker="o", ms=4, mfc=C_ORANGE, mec="none", label="GBIF point on class 0"),
               Line2D([], [], ls="", marker="D", ms=4, mfc=C_INK, mec="none", label="GBIF point on wetland")]
    fig.legend(handles=handles, loc="lower center", ncol=5, frameon=False, fontsize=8.5)
    fig.suptitle("At 30 m the 2020 COG is uniformly 0 over O'ahu, sea included; Puerto Rico shows mapped wetlands",
                 x=0.01, ha="left", fontsize=12, fontweight="bold", color=C_INK)
    fig.tight_layout(rect=(0, 0.06, 1, 0.94))
    fig.savefig(dest, dpi=130)
    plt.close(fig)


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------
def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    ap.add_argument("--data-root", type=Path, default=None, help="default: <repo-root>/../data")
    ap.add_argument("--download-missing", action="store_true", help="download RESOLVE and FCS30D index if missing")
    ap.add_argument("--refresh-tile-list", action="store_true", help="re-list 2020 tiles from the project bucket")
    ap.add_argument("--skip-gbif", action="store_true", help="skip GBIF API sampling and dependent figures")
    ap.add_argument("--gbif-cap", type=int, default=15000, help="max GBIF records per island group")
    ap.add_argument("--gbif-sleep", type=float, default=0.3)
    ap.add_argument("--year-min", type=int, default=2000)
    ap.add_argument("--year-max", type=int, default=2024)
    args = ap.parse_args(argv)

    paths = Paths(args.repo_root, args.data_root or (args.repo_root / ".." / "data"))
    paths.tables.mkdir(parents=True, exist_ok=True)
    paths.figures.mkdir(parents=True, exist_ok=True)
    ensure_reference(paths, args.download_missing)
    if args.refresh_tile_list or not paths.tile_list.exists():
        refresh_tile_list(paths)

    attrs = load_resolve_attributes(paths)
    oceania_ids = set(attrs.loc[attrs["REALM"] == "Oceania", "ECO_ID"].astype(int))
    t2020, tfcs = load_tile_sets(paths)
    log(f"Oceania ECO_IDs: {sorted(oceania_ids)}; 2020 tiles: {len(t2020)}; FCS30D 2020 tiles: {len(tfcs)}")

    # ---- ecoregion raster census
    census, meta = ecoregion_census(paths, t2020, tfcs)
    log(f"Ecoregion raster: res {meta['res_deg']:.6f} deg, nodata={meta['nodata']}, dtype={meta['dtype']}")

    # ---- legacy outputs
    pix = pd.read_csv(paths.legacy_pixels)
    pix = pix.rename(columns={"ecoregion": "ECO_ID"})
    with tempfile.TemporaryDirectory() as td:
        leg = legacy_summaries(paths, attrs, Path(td))
    eco_leg = leg["eco"].rename(columns={"ecoregion": "ECO_ID"})

    eco_tbl = (attrs.merge(census, on="ECO_ID", how="left")
               .merge(pix[["ECO_ID", "total_wetland_pixels"] + [f"class_{c}" for c in WETLAND_CLASSES]], on="ECO_ID", how="left")
               .merge(eco_leg, on="ECO_ID", how="left"))
    num_cols = [c for c in eco_tbl.columns if c not in ("ECO_NAME", "REALM", "BIOME_NAME", "area_km2", "eco_raster_area_km2")]
    eco_tbl[num_cols] = eco_tbl[num_cols].fillna(0)
    eco_tbl["raster_to_polygon_area_ratio"] = (eco_tbl["eco_raster_area_km2"] / eco_tbl["area_km2"]).round(3)

    oce = eco_tbl[eco_tbl["REALM"] == "Oceania"].sort_values("ECO_ID")
    oce_cols = ["ECO_ID", "ECO_NAME", "BIOME_NAME", "area_km2", "eco_raster_pixels", "eco_raster_area_km2",
                "raster_to_polygon_area_ratio", "eco_pixels_in_2020_tiles", "eco_pixels_in_fcs30d_tiles",
                "total_wetland_pixels", "total_observations", "wetland_observations", "n_species",
                "n_species_wetland_assoc", "n_species_wetland_frac_gt_0_5", "sens_total_observations",
                "sens_wetland_obs_buffer1", "sens_wetland_obs_buffer3", "sens_n_species_assoc_buffer1",
                "sens_n_species_assoc_buffer3"]
    oce_out = oce[oce_cols].copy()
    oce_out["area_km2"] = oce_out["area_km2"].round(1)
    oce_out["eco_raster_area_km2"] = oce_out["eco_raster_area_km2"].round(1)
    oce_out.to_csv(paths.tables / "oceania_ecoregion_summary.csv", index=False)
    log("Wrote oceania_ecoregion_summary.csv")

    # ---- realm table
    eco_tbl["realm"] = eco_tbl["REALM"]
    eco_tbl.loc[eco_tbl["ECO_ID"] == 0, "realm"] = "ECO_ID 0 (ocean/off-mask + Rock and Ice)"
    geo = eco_tbl.groupby("realm").agg(
        n_ecoregions=("ECO_ID", "nunique"), area_km2=("area_km2", "sum"),
        eco_raster_pixels=("eco_raster_pixels", "sum"), eco_raster_area_km2=("eco_raster_area_km2", "sum"),
        eco_pixels_in_2020_tiles=("eco_pixels_in_2020_tiles", "sum"),
        eco_pixels_in_fcs30d_tiles=("eco_pixels_in_fcs30d_tiles", "sum"),
        wetland_pixels=("total_wetland_pixels", "sum"),
    ).reset_index()
    realm_tbl = geo.merge(leg["realm"], on="realm", how="outer")
    realm_tbl["pct_land_in_2020_tiles"] = 100 * realm_tbl["eco_pixels_in_2020_tiles"] / realm_tbl["eco_raster_pixels"]
    realm_tbl["pct_land_in_fcs30d_tiles"] = 100 * realm_tbl["eco_pixels_in_fcs30d_tiles"] / realm_tbl["eco_raster_pixels"]
    realm_tbl["wetland_pixels_per_km2"] = realm_tbl["wetland_pixels"] / realm_tbl["area_km2"]
    realm_tbl["pct_obs_on_wetland"] = 100 * realm_tbl["wetland_observations"] / realm_tbl["total_observations"]
    realm_tbl["pct_species_wetland_assoc"] = 100 * realm_tbl["n_species_wetland_assoc"] / realm_tbl["n_species"]
    realm_tbl["pct_species_assoc_buffer1"] = 100 * realm_tbl["sens_n_species_assoc_buffer1"] / realm_tbl["n_species"]
    realm_tbl["pct_species_assoc_buffer3"] = 100 * realm_tbl["sens_n_species_assoc_buffer3"] / realm_tbl["n_species"]
    tot_obs = float(leg["totals"]["tot"].iloc[0])
    realm_tbl["pct_of_all_obs"] = 100 * realm_tbl["total_observations"] / tot_obs
    for c in realm_tbl.columns:
        if realm_tbl[c].dtype.kind == "f":
            realm_tbl[c] = realm_tbl[c].round(3)
    realm_tbl = realm_tbl.sort_values("total_observations", ascending=False)
    realm_tbl.to_csv(paths.tables / "realm_summary.csv", index=False)
    leg["sens_signature"].merge(attrs[["ECO_ID", "ECO_NAME", "REALM"]], left_on="ecoregion", right_on="ECO_ID", how="left") \
        .drop(columns="ECO_ID").to_csv(paths.tables / "sensitivity_out_of_extent_signature.csv", index=False)
    log("Wrote realm_summary.csv and sensitivity_out_of_extent_signature.csv")

    # ---- raster facts
    import rasterio

    with rasterio.open(paths.wetland_cog) as wds:
        facts = {
            "wetland_cog": {"dtype": wds.dtypes[0], "nodata": wds.nodata, "res_deg": abs(wds.transform.a),
                            "bounds": list(wds.bounds), "width": wds.width, "height": wds.height,
                            "mask_flags": [str(f) for f in wds.mask_flag_enums[0]]},
            "ecoregion_raster": {k: meta[k] for k in ("res_deg", "nodata", "dtype", "bounds", "width", "height")},
            "eco_raster_value0_pixels": int(census.loc[census.ECO_ID == 0, "eco_raster_pixels"].iloc[0]),
            "n_tiles_2020": len(t2020), "n_tiles_fcs30d_2020": len(tfcs),
            "legacy_total_observations": int(tot_obs),
            "legacy_wetland_observations": int(leg["totals"]["wet"].iloc[0]),
            "legacy_n_species": int(leg["totals"]["sp"].iloc[0]),
        }
    (paths.tables / "raster_facts.json").write_text(json.dumps(facts, indent=2))

    # ---- island raster histograms
    hist = island_histograms(paths, meta["eco"], meta["transform"], t2020)
    hist.to_csv(paths.tables / "island_wetland_histograms.csv", index=False)

    # ---- figures not needing GBIF
    fig_global_coverage(paths, meta, oceania_ids, paths.figures / "fig1_tile_coverage_pacific.png")
    fig_realms(realm_tbl, paths.figures / "fig2_realm_summary.png")
    log("Wrote fig1, fig2")

    # ---- GBIF sampling
    import geopandas as gpd

    points: dict[str, pd.DataFrame] = {}
    summary = pd.DataFrame(columns=["group"])
    if not args.skip_gbif:
        rows = []
        for k, g in ISLAND_GROUPS.items():
            raw = fetch_gbif_group(k, g, paths.gbif_cache, args.gbif_cap, args.gbif_sleep, args.year_min, args.year_max)
            pts = apply_pipeline_filters(raw, args.year_min, args.year_max)
            xs = pts["decimalLongitude"]
            ys = pts["decimalLatitude"]
            if len(pts):
                bb = (float(xs.min()) - 1, float(ys.min()) - 1, float(xs.max()) + 1, float(ys.max()) + 1)
                gdf = gpd.read_file(paths.resolve_shp, bbox=bb)[["ECO_ID", "geometry"]]
                gdf["ECO_ID"] = gdf["ECO_ID"].astype(int)
                pts = sample_points(paths, pts, t2020, tfcs, gdf, oceania_ids)
            points[k] = pts
            rows.append(summarise_points(k, g, len(raw), pts))
            log(f"sampled {k}: {rows[-1]}")
        summary = pd.DataFrame(rows)
        summary.to_csv(paths.tables / "island_gbif_sampling.csv", index=False)
        # per-group breakdown of sampled wetland classes / ecoregions
        brk = []
        for k, p in points.items():
            if not len(p):
                continue
            for col in ("wetland_class", "ecoregion_raster", "eco_vector"):
                vc = p[col].value_counts()
                for v, n in vc.items():
                    brk.append({"group": k, "variable": col, "value": int(v), "n_points": int(n)})
        pd.DataFrame(brk).to_csv(paths.tables / "island_gbif_value_counts.csv", index=False)

    # island maps need RESOLVE polygons in each map window
    frames = []
    for g in ISLAND_GROUPS.values():
        xmin, ymin, xmax, ymax = g["map_bbox"]
        frames.append(gpd.read_file(paths.resolve_shp, bbox=(max(xmin, -180), ymin, min(xmax, 180), ymax)))
        if xmax > 180:
            frames.append(gpd.read_file(paths.resolve_shp, bbox=(-180, ymin, xmax - 360, ymax)))
    resolve_gdf = pd.concat(frames).drop_duplicates("OBJECTID")[["ECO_ID", "geometry"]]
    resolve_gdf = gpd.GeoDataFrame(resolve_gdf, geometry="geometry", crs="EPSG:4326")
    fig_islands(paths, meta, resolve_gdf, points, summary, t2020, paths.figures / "fig3_island_maps.png")
    fig_point_zooms(paths, points, paths.figures / "fig4_points_oahu_vs_puerto_rico.png")
    log("Wrote fig3, fig4. Done.")


if __name__ == "__main__":
    main()
