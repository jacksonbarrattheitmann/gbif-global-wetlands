"""
Wetland pixel counts by ecoregion (replaces generate_wetland_pixel_counts.py).

Layers:
- ``main2020``: GWL_FCS30 2020 global COG, wetland classes 180..187 counted per
  RESOLVE ecoregion (port of the legacy logic; legacy semantics, D7) ->
  ``<output_root>/<main_2020.output_subdir>/wetland_pixel_count.csv``.
- ``gwl_fcs30d``: GWL_FCS30D per year, per tile in parallel. Each tile is clipped
  to its nominal 5-degree cell (pixels whose CENTRE lies inside the cell), which
  removes the ~0.75 px overlap between neighbouring tiles so no pixel is counted
  twice. Ecoregions are read through a WarpedVRT onto the tile grid (nearest).
  Classes 180..188 plus ``class_unmapped`` (value 255, D7) ->
  ``<output_root>/<annual.output_subdir>/wetland_pixel_count_annual.csv`` (long:
  year, ecoregion, class_180..class_188, class_unmapped, total_wetland_pixels where
  total = sum(180..187), i.e. 188 and unmapped excluded, D7), and
  ``wetland_pixel_count_2020_vs_2020d.csv`` comparing the main 2020 counts with
  the 2020 GWL_FCS30D counts per ecoregion.

Ecoregions come from ``utils.resolve_ecoregion_raster_path`` (the coastal-filled raster
when ``ecoregion.coastal_fill_pixels`` > 0, D15), the same raster the GBIF pass uses.

Smoke caps: ``--max-tiles`` / ``--max-windows`` or ``processing.pixel_counts.max_tiles``
/ ``max_windows`` (the CLI wins), so a pipeline smoke run does not scan the globe.

Completed full years are cached in ``<intermediate_dir>/wetland_pixel_counts_gwl_fcs30d/``
so long runs are resumable; smoke runs (``--max-tiles``) and years with fewer than
957 tiles on disk are never cached.

Usage:
    python src/wetland_pixel_counts.py --config config.yaml                 # both layers
    python src/wetland_pixel_counts.py --layer main2020 --workers 16
    python src/wetland_pixel_counts.py --layer gwl_fcs30d --years 2020 2021 --max-tiles 4
"""

from __future__ import annotations

import argparse
import json
import math
import multiprocessing as mp
import os
import platform
import subprocess
import time
from datetime import datetime, timezone
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import rasterio
from loguru import logger
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
from rasterio.windows import Window

from products.base import write_table   # atomic CSV writes (temp + rename)
from utils import (
    REPO_ROOT,
    ecoregion_raster_provenance,
    ensure_directory,
    load_config,
    resolve_ecoregion_raster_path,
    setup_logging,
)

MAIN_WETLAND_CLASSES: List[int] = list(range(180, 188))          # legacy main 2020
GWL_CLASSES: List[int] = list(range(180, 189))                    # 180..188 (D7)
GWL_UNMAPPED = 255
GWL_YEARS: Tuple[int, int] = (2000, 2022)
TILES_PER_YEAR = 957
TILE_DEGREES = 5.0
CLASS_KEY_BASE = 256                                              # key = (eco + 1) * 256 + class

MANIFEST_FILENAME = "run_manifest_pixel_counts.json"   # products' run_manifest.json is untouched

_worker: Dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Generic counting helpers
# ---------------------------------------------------------------------------


def count_pairs(
    classes_arr: np.ndarray,
    eco_arr: np.ndarray,
    wanted_lut: np.ndarray,
    eco_nodata: Optional[float],
    eco_fallback: int,
    acc: Counter,
) -> None:
    """
    Add (ecoregion, class) pixel counts for pixels whose class is in ``wanted_lut``
    (a 256-entry boolean lookup) to ``acc``. Ecoregion nodata maps to ``eco_fallback``.
    """
    mask = wanted_lut[classes_arr]
    if not mask.any():
        return
    cls = classes_arr[mask].astype(np.int64)
    eco = eco_arr[mask].astype(np.int64)
    if eco_nodata is not None and not (isinstance(eco_nodata, float) and math.isnan(eco_nodata)):
        eco = np.where(eco == int(eco_nodata), eco_fallback, eco)
    keys = (eco + 1) * CLASS_KEY_BASE + cls
    uniq, counts = np.unique(keys, return_counts=True)
    for key, count in zip(uniq.tolist(), counts.tolist()):
        eco_val, cls_val = divmod(key, CLASS_KEY_BASE)
        acc[(eco_val - 1, cls_val)] += count


def make_lut(values: Iterable[int]) -> np.ndarray:
    """Boolean lookup table over uint8/uint16 class values."""
    lut = np.zeros(65536, dtype=bool)
    lut[list(values)] = True
    return lut


def counter_to_frame(
    acc: Counter, class_cols: Dict[int, str], total_classes: Sequence[int], extra_index: Optional[Dict[str, Any]] = None
) -> pd.DataFrame:
    """Convert {(eco, class): n} into a wide frame with a total of ``total_classes``."""
    columns = list(class_cols.values())
    rows: Dict[int, Dict[str, int]] = {}
    for (eco, cls), n in acc.items():
        row = rows.setdefault(int(eco), {c: 0 for c in columns})
        row[class_cols[int(cls)]] += int(n)
    frame = pd.DataFrame.from_dict(rows, orient="index", columns=columns).fillna(0).astype(np.int64)
    frame.index.name = "ecoregion"
    frame = frame.reset_index().sort_values("ecoregion").reset_index(drop=True)
    frame["total_wetland_pixels"] = frame[[class_cols[c] for c in total_classes]].sum(axis=1).astype(np.int64)
    if extra_index:
        for pos, (key, value) in enumerate(extra_index.items()):
            frame.insert(pos, key, value)
    return frame


def output_root(config: Dict[str, Any]) -> Path:
    """Root of the tracked outputs tree (D5)."""
    local = config.get("local_storage", {}) or {}
    root = local.get("output_root")
    if root:
        return Path(root)
    return Path(__file__).resolve().parents[1] / "outputs"


def product_output_dir(config: Dict[str, Any], product: str, default_subdir: str) -> Path:
    """<output_root>/<products.<product>.output_subdir>."""
    pcfg = (config.get("products") or {}).get(product) or {}
    return output_root(config) / pcfg.get("output_subdir", default_subdir)


def resolve_workers(config: Dict[str, Any], requested: Optional[int]) -> int:
    """Worker count: CLI > processing.pixel_counts.parallel_workers > min(32, cpu_count - 1)."""
    if requested:
        return max(1, int(requested))
    cfg = ((config.get("processing") or {}).get("pixel_counts") or {}).get("parallel_workers")
    if cfg:
        return max(1, int(cfg))
    return max(1, min(32, (os.cpu_count() or 2) - 1))


def _init_worker(ecoregion_path: str, eco_fallback: int, gdal_cache_mb: int) -> None:
    """Per-process initialiser: small GDAL cache, open the ecoregion raster once."""
    os.environ["GDAL_CACHEMAX"] = str(gdal_cache_mb)
    _worker["eco_ds"] = rasterio.open(ecoregion_path)
    _worker["eco_fallback"] = eco_fallback


def _pool(workers: int, init_args: Tuple[Any, ...]) -> Any:
    """Process pool using 'spawn' (safe with GDAL on macOS and Linux)."""
    return mp.get_context("spawn").Pool(processes=workers, initializer=_init_worker, initargs=init_args)


# ---------------------------------------------------------------------------
# main2020: GWL_FCS30 2020 global COG
# ---------------------------------------------------------------------------


def _count_main_band(args: Tuple[str, int, int, Optional[int]]) -> Counter:
    """Count wetland pixels in one row band of blocks of the 2020 COG (worker)."""
    wetlands_path, row_start, row_stop, max_windows = args
    eco_ds = _worker["eco_ds"]
    fallback = _worker["eco_fallback"]
    lut = make_lut(MAIN_WETLAND_CLASSES)
    acc: Counter = Counter()
    with rasterio.open(wetlands_path) as wet_ds:
        with WarpedVRT(
            eco_ds, crs=wet_ds.crs, transform=wet_ds.transform, width=wet_ds.width,
            height=wet_ds.height, resampling=Resampling.nearest,
        ) as eco_vrt:
            bh, bw = wet_ds.block_shapes[0]
            n_done = 0
            for row0 in range(row_start, row_stop, bh):
                h = min(bh, wet_ds.height - row0)
                for col0 in range(0, wet_ds.width, bw):
                    if max_windows is not None and n_done >= max_windows:
                        return acc
                    n_done += 1
                    window = Window(col0, row0, min(bw, wet_ds.width - col0), h)
                    wet = wet_ds.read(1, window=window)
                    if not lut[wet].any():
                        continue
                    eco = eco_vrt.read(1, window=window)
                    count_pairs(wet, eco, lut, eco_vrt.nodata, fallback, acc)
    return acc


def count_main2020(config: Dict[str, Any], workers: int, max_windows: Optional[int] = None) -> pd.DataFrame:
    """
    Count GWL_FCS30 2020 wetland classes 180..187 by ecoregion (legacy semantics).

    The COG is split into row bands of one block height, processed in parallel.
    ``max_windows`` (smoke) restricts the run to the first N block windows in a
    single process, like the legacy ``--max-windows``.
    """
    local = config["local_storage"]
    wetlands_path = Path(local["wetlands_cog_path"])
    ecoregion_path = resolve_ecoregion_raster_path(config)   # D15
    fallback = int((config.get("ecoregion") or {}).get("fallback_value", -1))
    for path, what in ((wetlands_path, "Wetlands COG"), (ecoregion_path, "Ecoregion raster")):
        if not path.exists():
            raise FileNotFoundError(f"{what} not found at {path}")

    with rasterio.open(wetlands_path) as ds:
        height, bh = ds.height, ds.block_shapes[0][0]
    bands = [(str(wetlands_path), r, min(r + bh, height), None) for r in range(0, height, bh)]
    if max_windows is None:
        logger.info(f"main2020: {len(bands):,} row bands, {workers} workers ({wetlands_path.name})")
    else:
        logger.info(f"main2020: smoke run, first {max_windows:,} block windows in one process")
    init_args = (str(ecoregion_path), fallback, 256)
    acc: Counter = Counter()
    start = time.time()
    if max_windows is not None:
        _init_worker(*init_args)
        acc.update(_count_main_band((str(wetlands_path), 0, height, max_windows)))
    else:
        with _pool(workers, init_args) as pool:
            for idx, part in enumerate(pool.imap_unordered(_count_main_band, bands, chunksize=4), start=1):
                acc.update(part)
                if idx % max(1, len(bands) // 20) == 0:
                    logger.info(f"main2020: {idx}/{len(bands)} bands ({time.time() - start:.0f}s)")
    class_cols = {c: f"class_{c}" for c in MAIN_WETLAND_CLASSES}
    return counter_to_frame(acc, class_cols, MAIN_WETLAND_CLASSES)


def run_main2020(config: Dict[str, Any], workers: int, max_windows: Optional[int] = None) -> Path:
    """Run the main 2020 counts and write wetland_pixel_count.csv."""
    frame = count_main2020(config, workers, max_windows)
    out_dir = ensure_directory(str(product_output_dir(config, "main_2020", "main_gwl_fcs30_2020")))
    name = (config.get("outputs") or {}).get("wetland_pixel_count_file", "wetland_pixel_count.csv")
    path = out_dir / name
    write_table(frame, path)
    logger.info(f"main2020: wrote {path} ({len(frame):,} ecoregions)")
    return path


# ---------------------------------------------------------------------------
# gwl_fcs30d: per tile, clipped to the nominal 5-degree cell
# ---------------------------------------------------------------------------


def parse_tile_name(tile: str) -> Tuple[float, float]:
    """(west, north) of a tile code naming the UPPER-LEFT corner, e.g. 'E150S30' -> (150, -30)."""
    tile = tile.split("_")[0]
    ew, rest = tile[0], tile[1:]
    split_at = max(rest.find("N"), rest.find("S"))
    if ew not in "EW" or split_at <= 0:
        raise ValueError(f"Unrecognised tile code: {tile}")
    lon, ns, lat = float(rest[:split_at]), rest[split_at], float(rest[split_at + 1:])
    return (lon if ew == "E" else -lon), (lat if ns == "N" else -lat)


def nominal_cell_window(transform: rasterio.Affine, width: int, height: int, west: float, north: float) -> Window:
    """
    Pixel window of the tile whose pixel CENTRES fall inside the nominal cell
    [west, west + 5) x (north - 5, north]. For GWL_FCS30D tiles (18,554 px of
    5/18553.25 deg starting at the corner) this is the first 18,553 rows/cols.
    """
    res_x, res_y = transform.a, -transform.e
    col_start = max(0, math.ceil(round((west - transform.c) / res_x - 0.5, 9)))
    col_stop = min(width, math.ceil(round((west + TILE_DEGREES - transform.c) / res_x - 0.5, 9)))
    row_start = max(0, math.ceil(round((transform.f - north) / res_y - 0.5, 9)))
    row_stop = min(height, math.ceil(round((transform.f - (north - TILE_DEGREES)) / res_y - 0.5, 9)))
    return Window(col_start, row_start, col_stop - col_start, row_stop - row_start)


def count_gwl_tile(path: str, eco_ds: rasterio.io.DatasetReader, eco_fallback: int) -> Tuple[Counter, int]:
    """
    Count classes 180..188 and 255 by ecoregion within the tile's nominal cell.

    Returns (counter {(eco, class): n}, pixels in the clipped window).
    """
    west, north = parse_tile_name(Path(path).stem)
    lut = make_lut(GWL_CLASSES + [GWL_UNMAPPED])
    acc: Counter = Counter()
    with rasterio.open(path) as ds:
        t = ds.transform
        if abs(t.c - west) > 1e-6 or abs(t.f - north) > 1e-6:
            logger.warning(f"{Path(path).name}: origin ({t.c}, {t.f}) differs from tile name ({west}, {north})")
        clip = nominal_cell_window(t, ds.width, ds.height, west, north)
        c0, r0 = int(clip.col_off), int(clip.row_off)
        c1, r1 = c0 + int(clip.width), r0 + int(clip.height)
        bh, bw = ds.block_shapes[0]
        with WarpedVRT(
            eco_ds, crs=ds.crs, transform=t, width=ds.width, height=ds.height, resampling=Resampling.nearest,
        ) as eco_vrt:
            # Iterate the tile's own block grid (aligned reads), clipped to the nominal cell.
            for row0 in range((r0 // bh) * bh, r1, bh):
                ra, rb = max(row0, r0), min(row0 + bh, r1)
                for col0 in range((c0 // bw) * bw, c1, bw):
                    ca, cb = max(col0, c0), min(col0 + bw, c1)
                    window = Window(ca, ra, cb - ca, rb - ra)
                    wet = ds.read(1, window=window)
                    if not lut[wet].any():
                        continue
                    eco = eco_vrt.read(1, window=window)
                    count_pairs(wet, eco, lut, eco_vrt.nodata, eco_fallback, acc)
    return acc, int(clip.width) * int(clip.height)


def _count_gwl_task(args: Tuple[int, str]) -> Tuple[int, str, Counter, int]:
    """Pool task wrapper: (year, path) -> (year, path, counter, clipped pixels)."""
    year, path = args
    acc, n_px = count_gwl_tile(path, _worker["eco_ds"], _worker["eco_fallback"])
    return year, path, acc, n_px


def gwl_tiles_for_year(gwl_dir: Path, year: int) -> List[Path]:
    """Tiles on disk for a year (``<gwl_dir>/<year>/<tile>_<year>.tif``)."""
    year_dir = gwl_dir / str(year)
    return sorted(year_dir.glob(f"*_{year}.tif")) if year_dir.exists() else []


def gwl_frame_columns() -> List[str]:
    """Columns of the long annual pixel count table."""
    return ["year", "ecoregion"] + [f"class_{c}" for c in GWL_CLASSES] + ["class_unmapped", "total_wetland_pixels"]


def count_gwl_years(
    config: Dict[str, Any],
    years: Sequence[int],
    workers: int,
    max_tiles: Optional[int] = None,
    overwrite: bool = False,
) -> pd.DataFrame:
    """
    Per-year GWL_FCS30D counts (all tiles of all requested years in one pool).
    Complete years (957 tiles, no ``max_tiles``) are cached as per-year CSVs.
    """
    local = config["local_storage"]
    gwl_dir = Path(local.get("gwl_fcs30d_dir") or Path(local["base_dir"]) / "wetlands_data" / "GWL_FCS30D")
    ecoregion_path = resolve_ecoregion_raster_path(config)   # D15
    if not ecoregion_path.exists():
        raise FileNotFoundError(f"Ecoregion raster not found at {ecoregion_path} (run the ecoregion-fill stage)")
    fallback = int((config.get("ecoregion") or {}).get("fallback_value", -1))
    cache_dir = ensure_directory(str(Path(local["intermediate_dir"]) / "wetland_pixel_counts_gwl_fcs30d"))

    frames: List[pd.DataFrame] = []
    tasks: List[Tuple[int, str]] = []
    cacheable: Dict[int, bool] = {}
    for year in years:
        cache_path = cache_dir / f"pixel_counts_{year}_{ecoregion_path.stem}.csv"   # D15: per ecoregion raster
        if cache_path.exists() and not overwrite and max_tiles is None:
            logger.info(f"gwl_fcs30d {year}: using cached {cache_path.name}")
            frames.append(pd.read_csv(cache_path))
            continue
        tiles = gwl_tiles_for_year(gwl_dir, year)
        if max_tiles is not None:
            tiles = tiles[:max_tiles]
        if not tiles:
            logger.warning(f"gwl_fcs30d {year}: no tiles in {gwl_dir / str(year)}; skipped")
            continue
        if len(tiles) < TILES_PER_YEAR:
            logger.warning(f"gwl_fcs30d {year}: {len(tiles)}/{TILES_PER_YEAR} tiles (partial coverage; not cached)")
        cacheable[year] = max_tiles is None and len(tiles) >= TILES_PER_YEAR
        tasks.extend((year, str(p)) for p in tiles)

    if tasks:
        logger.info(f"gwl_fcs30d: counting {len(tasks):,} tile-years with {workers} workers")
        per_year: Dict[int, Counter] = {}
        pixels: Counter = Counter()
        start = time.time()
        log_every = max(1, len(tasks) // 50)
        with _pool(min(workers, len(tasks)), (str(ecoregion_path), fallback, 256)) as pool:
            for idx, (year, _, acc, n_px) in enumerate(pool.imap_unordered(_count_gwl_task, tasks), start=1):
                per_year.setdefault(year, Counter()).update(acc)
                pixels[year] += n_px
                if idx % log_every == 0 or idx == len(tasks):
                    logger.info(f"gwl_fcs30d: {idx}/{len(tasks)} tiles ({time.time() - start:.0f}s)")
        class_cols = {c: f"class_{c}" for c in GWL_CLASSES}
        class_cols[GWL_UNMAPPED] = "class_unmapped"
        for year in sorted(per_year):
            frame = counter_to_frame(per_year[year], class_cols, MAIN_WETLAND_CLASSES, {"year": year})
            frame = frame[gwl_frame_columns()]
            logger.info(f"gwl_fcs30d {year}: {pixels[year]:,} clipped pixels, {len(frame):,} ecoregions")
            if cacheable.get(year):
                write_table(frame, cache_dir / f"pixel_counts_{year}_{ecoregion_path.stem}.csv")
            frames.append(frame)

    if not frames:
        return pd.DataFrame(columns=gwl_frame_columns())
    out = pd.concat(frames, ignore_index=True)[gwl_frame_columns()]
    return out.sort_values(["year", "ecoregion"]).reset_index(drop=True)


def compare_2020_vs_2020d(main_df: pd.DataFrame, annual_df: pd.DataFrame) -> pd.DataFrame:
    """
    Per-ecoregion comparison of GWL_FCS30 2020 (main) and GWL_FCS30D 2020 pixel counts.

    For each class 180..187 and the total: ``<col>_2020``, ``<col>_2020d``,
    ``<col>_diff`` (2020d - 2020) and ``<col>_rel_diff`` (diff / 2020; NaN when the
    2020 count is 0). class_188 and class_unmapped exist only in 2020D and are
    reported as ``class_188_2020d`` / ``class_unmapped_2020d``.
    """
    cols = [f"class_{c}" for c in MAIN_WETLAND_CLASSES] + ["total_wetland_pixels"]
    d = annual_df[annual_df["year"] == 2020].drop(columns=["year"])
    # Integer inputs: a header-only CSV (e.g. a smoke run with no wetland pixels) reads as
    # object columns, and fillna on object columns triggers pandas' downcasting FutureWarning.
    main_part = main_df[["ecoregion"] + cols].astype(np.int64)
    d_part = d[["ecoregion"] + cols + ["class_188", "class_unmapped"]].astype(np.int64)
    merged = main_part.merge(d_part, on="ecoregion", how="outer", suffixes=("_2020", "_2020d"))
    merged = merged.fillna(0)
    out = pd.DataFrame({"ecoregion": merged["ecoregion"].astype(np.int64)})
    for col in cols:
        a = merged[f"{col}_2020"].astype(np.int64)
        b = merged[f"{col}_2020d"].astype(np.int64)
        out[f"{col}_2020"] = a
        out[f"{col}_2020d"] = b
        out[f"{col}_diff"] = b - a
        out[f"{col}_rel_diff"] = np.where(a > 0, (b - a) / a.where(a > 0, 1), np.nan)
    out["class_188_2020d"] = merged["class_188"].astype(np.int64)
    out["class_unmapped_2020d"] = merged["class_unmapped"].astype(np.int64)
    return out.sort_values("ecoregion").reset_index(drop=True)


def run_gwl_fcs30d(
    config: Dict[str, Any],
    years: Sequence[int],
    workers: int,
    max_tiles: Optional[int] = None,
    overwrite: bool = False,
) -> List[Path]:
    """Run GWL_FCS30D counts and write the annual table (+ 2020 comparison when possible)."""
    out_dir = ensure_directory(str(product_output_dir(config, "annual_gwl_fcs30d", "annual_gwl_fcs30d")))
    annual = count_gwl_years(config, years, workers, max_tiles=max_tiles, overwrite=overwrite)
    written: List[Path] = []
    annual_path = out_dir / "wetland_pixel_count_annual.csv"
    write_table(annual, annual_path)
    written.append(annual_path)
    logger.info(f"gwl_fcs30d: wrote {annual_path} ({len(annual):,} rows)")

    main_dir = product_output_dir(config, "main_2020", "main_gwl_fcs30_2020")
    main_name = (config.get("outputs") or {}).get("wetland_pixel_count_file", "wetland_pixel_count.csv")
    main_path = main_dir / main_name
    if 2020 in set(annual["year"].tolist()) and main_path.exists():
        comparison = compare_2020_vs_2020d(pd.read_csv(main_path), annual)
        comp_path = out_dir / "wetland_pixel_count_2020_vs_2020d.csv"
        write_table(comparison, comp_path)
        written.append(comp_path)
        logger.info(f"gwl_fcs30d: wrote {comp_path}")
    else:
        logger.warning(
            "gwl_fcs30d: 2020-vs-2020D comparison skipped (needs year 2020 counts and "
            f"{main_path}; run --layer main2020 first)"
        )
    return written


# ---------------------------------------------------------------------------
# Manifest (D6)
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _git_commit() -> Optional[str]:
    """Commit of the repo checkout (GIT_COMMIT env fallback, as generate_outputs)."""
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True,
                             text=True, check=True, timeout=30).stdout.strip()
        return out or os.environ.get("GIT_COMMIT")
    except (OSError, subprocess.SubprocessError):
        return os.environ.get("GIT_COMMIT")


def write_pixel_count_manifest(out_dir: Path, config: Dict[str, Any], entry: Dict[str, Any]) -> Path:
    """
    Write ``<out_dir>/run_manifest_pixel_counts.json`` (D6 provenance for the pixel counts;
    file names only, no local paths). Entries per layer are merged so the main2020 and
    gwl_fcs30d runs can share a folder; written atomically.
    """
    path = Path(out_dir) / MANIFEST_FILENAME
    layers: Dict[str, Any] = {}
    if path.exists():
        try:
            layers = json.loads(path.read_text()).get("layers", {})
        except (OSError, ValueError):
            layers = {}
    layers[entry["layer"]] = entry
    payload = {
        "product": "wetland_pixel_counts",
        "generated_at": _utc_now(),
        "git_commit": _git_commit(),
        "ecoregion_raster": ecoregion_raster_provenance(config),   # D15
        "status": "complete" if all(v.get("status") == "complete" for v in layers.values()) else "partial",
        "software": {"python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__,
                     "rasterio": rasterio.__version__, "gdal": rasterio.__gdal_version__},
        "layers": layers,
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str) + "\n")
    os.replace(tmp, path)
    return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def default_gwl_years(config: Dict[str, Any]) -> List[int]:
    """Years of the annual product (products.annual_gwl_fcs30d.year_min..year_max within 2000..2022)."""
    pcfg = (config.get("products") or {}).get("annual_gwl_fcs30d") or {}
    y0 = max(int(pcfg.get("year_min", GWL_YEARS[0])), GWL_YEARS[0])
    y1 = min(int(pcfg.get("year_max", GWL_YEARS[1])), GWL_YEARS[1])
    return list(range(y0, y1 + 1))


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point (run_pipeline calls ``main(['--config', path])`` -> both layers)."""
    parser = argparse.ArgumentParser(description="Wetland pixel counts by ecoregion (2020 COG and GWL_FCS30D).")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--layer", choices=["main2020", "gwl_fcs30d", "all"], default="all",
                        help="all = main2020, then gwl_fcs30d if products.annual_gwl_fcs30d is enabled")
    parser.add_argument("--years", type=int, nargs="+", default=None, help="GWL_FCS30D years (default: product range)")
    parser.add_argument("--max-tiles", type=int, default=None, help="Smoke cap: first N tiles per year")
    parser.add_argument("--max-windows", type=int, default=None, help="Smoke cap for main2020: first N block windows")
    parser.add_argument("--workers", type=int, default=None, help="Worker processes")
    parser.add_argument("--overwrite", action="store_true", help="Ignore cached per-year GWL_FCS30D counts")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    setup_logging(config)
    workers = resolve_workers(config, args.workers)
    limits = (config.get("processing") or {}).get("pixel_counts") or {}
    max_tiles = args.max_tiles if args.max_tiles is not None else limits.get("max_tiles")
    max_windows = args.max_windows if args.max_windows is not None else limits.get("max_windows")
    max_tiles = None if max_tiles is None else int(max_tiles)
    max_windows = None if max_windows is None else int(max_windows)
    if max_tiles is not None or max_windows is not None:
        logger.warning(f"Smoke caps active: max_tiles={max_tiles}, max_windows={max_windows} (partial counts)")
    logger.info(f"Ecoregion raster: {resolve_ecoregion_raster_path(config).name} (D15)")
    logger.info("=" * 80)
    logger.info(f"WETLAND PIXEL COUNTS BY ECOREGION (layer={args.layer})")
    logger.info("=" * 80)

    if args.layer in ("main2020", "all"):
        started, t0 = _utc_now(), time.time()
        path = run_main2020(config, workers, max_windows)
        write_pixel_count_manifest(path.parent, config, {
            "layer": "main2020",
            "source": Path(config["local_storage"]["wetlands_cog_path"]).name,
            "classes": MAIN_WETLAND_CLASSES,
            "files": [path.name],
            "max_windows": max_windows,
            "status": "complete" if max_windows is None else "partial",
            "started_at": started, "finished_at": _utc_now(), "seconds": round(time.time() - t0, 1),
        })
    annual_enabled = bool(((config.get("products") or {}).get("annual_gwl_fcs30d") or {}).get("enabled", False))
    if args.layer == "gwl_fcs30d" or (args.layer == "all" and annual_enabled):
        years = sorted(args.years) if args.years else default_gwl_years(config)
        bad = [y for y in years if not GWL_YEARS[0] <= y <= GWL_YEARS[1]]
        if bad:
            raise SystemExit(f"GWL_FCS30D covers 2000-2022 only; invalid years: {bad}")
        started, t0 = _utc_now(), time.time()
        written = run_gwl_fcs30d(config, years, workers, max_tiles=max_tiles, overwrite=args.overwrite)
        gwl_dir = Path(config["local_storage"].get("gwl_fcs30d_dir")
                       or Path(config["local_storage"]["base_dir"]) / "wetlands_data" / "GWL_FCS30D")
        tiles = {str(y): len(gwl_tiles_for_year(gwl_dir, y)) for y in years}
        complete = max_tiles is None and all(n >= TILES_PER_YEAR for n in tiles.values())
        write_pixel_count_manifest(written[0].parent, config, {
            "layer": "gwl_fcs30d",
            "years": [years[0], years[-1]],
            "tiles_on_disk": tiles,
            "tiles_expected_per_year": TILES_PER_YEAR,
            "max_tiles": max_tiles,
            "classes": GWL_CLASSES + [GWL_UNMAPPED],
            "total_definition": "total_wetland_pixels = sum(class_180..class_187); 188 and unmapped (255) excluded (D7)",
            "files": [p.name for p in written],
            "status": "complete" if complete else "partial",
            "started_at": started, "finished_at": _utc_now(), "seconds": round(time.time() - t0, 1),
        })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
