"""
Export the GWL_FCS30 2020 wetland layer clipped to selected ecoregions (T4, D8).

For each configured RESOLVE ECO_ID:
1. find the bbox of the ecoregion's pixels in the (coarse) RESOLVE raster (the
   coastal-filled raster when ecoregion.coastal_fill_pixels > 0, D15: the clip masks use
   the same ecoregion raster as the GBIF pass),
2. read the 2020 wetland COG over that bbox (snapped outward to the wetland grid),
   block-wise, with the ecoregion raster aligned to the wetland grid through a
   nearest-neighbour WarpedVRT (same approach as the wetland pixel counts),
3. set pixels outside the ecoregion to 255 and keep the class values inside (incl. 0),
4. write a uint8 COG (nodata 255, DEFLATE/ZSTD, 512 px blocks, NEAREST overviews) to
   ``<ecoregion_subsets_dir>/wetlands/wetlands_gwl_fcs30_2020_eco_<ID>_cog.tif``.

Per-ecoregion pixel counts by class (inside the ecoregion) go into the wetland catalog
partial; ``catalog.csv/json`` are rebuilt via ``merge_catalog`` (shared with the point
export product). Memory use is bounded by one processing chunk (default 2048x2048 px).

Usage:
    python src/export_ecoregion_wetlands.py --config config.yaml [--ecoregions 9 231]
        [--max-pixels N] [--overwrite] [--estimate-only]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import rasterio
import rasterio.shutil
from loguru import logger
from rasterio.enums import Resampling
from rasterio.env import GDALVersion
from rasterio.vrt import WarpedVRT
from rasterio.transform import array_bounds
from rasterio.windows import Window

from products.ecoregion_point_export import (
    CATALOG_PART_WETLANDS,
    WETLAND_CLASSES,
    WETLAND_ONLY_CLASSES,
    _utc_now,
    eco_name,
    get_output_dir,
    get_subsets_dir,
    get_target_ecoregions,
    get_temp_dir,
    git_commit,
    load_eco_names,
    merge_catalog,
    relative_data_path,
    s3_uri,
    software_versions,
    WETLAND_MANIFEST,
    update_catalog_part,
    wetland_cog_filename,
    write_json,
)
from utils import ecoregion_raster_provenance, load_config, resolve_ecoregion_raster_path, setup_logging

OUT_NODATA = 255  # D8: outside the ecoregion
DEFAULT_CHUNK = 2048  # processing chunk (multiple of the 512 px output block)


@dataclass
class EcoregionExtent:
    """Extent of one ECO_ID in the native ecoregion raster grid."""

    eco_id: int
    n_pixels: int = 0
    row_min: int = -1
    row_max: int = -1
    col_min: int = -1
    col_max: int = -1
    bounds: Optional[Tuple[float, float, float, float]] = None  # left, bottom, right, top

    @property
    def present(self) -> bool:
        return self.n_pixels > 0


@dataclass
class ExportResult:
    """Outcome of one ecoregion export (one wetland catalog partial row)."""

    ecoregion: int
    eco_name: str
    present: bool
    bbox_minx: Optional[float] = None
    bbox_miny: Optional[float] = None
    bbox_maxx: Optional[float] = None
    bbox_maxy: Optional[float] = None
    width: int = 0
    height: int = 0
    n_pixels_window: int = 0
    n_pixels_ecoregion: int = 0
    pixel_counts: Dict[str, int] = field(default_factory=dict)
    wetland_cog_file: str = ""
    wetland_cog_bytes: Optional[int] = None
    s3_wetland_cog_uri: str = ""
    smoke_truncated: bool = False
    seconds: float = 0.0
    skipped_existing: bool = False


# ---------------------------------------------------------------------------------
# Extent discovery
# ---------------------------------------------------------------------------------


def _affine_apply(t: rasterio.Affine, x: float, y: float) -> Tuple[float, float]:
    """Apply an affine transform to one point (avoids the `*` vs `@` operator change
    between affine 2.x and 3.x)."""
    return t.a * x + t.b * y + t.c, t.d * x + t.e * y + t.f


def find_ecoregion_extents(
    ecoregion_path: Path | str,
    eco_ids: Sequence[int],
    strip_rows: int = 1024,
) -> Dict[int, EcoregionExtent]:
    """
    Scan the ecoregion raster in row strips and return each ECO_ID's pixel bbox/count.

    The RESOLVE raster is ~1 km, so the full scan takes seconds and little memory.
    """
    ids = np.array(sorted({int(e) for e in eco_ids}), dtype=np.int64)
    extents = {int(e): EcoregionExtent(int(e)) for e in ids}
    with rasterio.open(ecoregion_path) as src:
        for row_off in range(0, src.height, strip_rows):
            height = min(strip_rows, src.height - row_off)
            arr = src.read(1, window=Window(0, row_off, src.width, height))
            hit = np.isin(arr, ids)
            if not hit.any():
                continue
            present = np.unique(arr[hit])
            for value in present:
                rows, cols = np.nonzero(arr == value)
                ext = extents[int(value)]
                r0, r1 = int(rows.min()) + row_off, int(rows.max()) + row_off
                c0, c1 = int(cols.min()), int(cols.max())
                if ext.n_pixels == 0:
                    ext.row_min, ext.row_max, ext.col_min, ext.col_max = r0, r1, c0, c1
                else:
                    ext.row_min, ext.row_max = min(ext.row_min, r0), max(ext.row_max, r1)
                    ext.col_min, ext.col_max = min(ext.col_min, c0), max(ext.col_max, c1)
                ext.n_pixels += int(rows.size)
        for ext in extents.values():
            if ext.present:
                left, top = _affine_apply(src.transform, ext.col_min, ext.row_min)
                right, bottom = _affine_apply(src.transform, ext.col_max + 1, ext.row_max + 1)
                ext.bounds = (
                    float(min(left, right)), float(min(bottom, top)),
                    float(max(left, right)), float(max(bottom, top)),
                )
    return extents


def window_for_bounds(
    bounds: Tuple[float, float, float, float],
    transform: rasterio.Affine,
    width: int,
    height: int,
    eps: float = 1e-6,
) -> Optional[Window]:
    """
    Integer window of a north-up grid covering ``bounds`` (snapped outward) and clipped
    to the raster. Returns None when there is no overlap.
    """
    left, bottom, right, top = bounds
    inv = ~transform
    c0, r0 = _affine_apply(inv, left, top)
    c1, r1 = _affine_apply(inv, right, bottom)
    col0 = max(int(math.floor(min(c0, c1) + eps)), 0)
    row0 = max(int(math.floor(min(r0, r1) + eps)), 0)
    col1 = min(int(math.ceil(max(c0, c1) - eps)), width)
    row1 = min(int(math.ceil(max(r0, r1) - eps)), height)
    if col1 <= col0 or row1 <= row0:
        return None
    return Window(col0, row0, col1 - col0, row1 - row0)


def cap_window(window: Window, max_pixels: Optional[int]) -> Tuple[Window, bool]:
    """Smoke helper: keep the top rows of ``window`` so it has <= max_pixels pixels."""
    if not max_pixels or window.width * window.height <= max_pixels:
        return window, False
    rows = max(int(max_pixels // window.width), 1)
    return Window(window.col_off, window.row_off, window.width, rows), True


# ---------------------------------------------------------------------------------
# Clipping
# ---------------------------------------------------------------------------------


def clip_chunk(wetland: np.ndarray, ecoregion: np.ndarray, eco_id: int) -> np.ndarray:
    """D8: class values (incl. 0) inside the ecoregion, 255 outside; uint8."""
    inside = ecoregion == eco_id
    out = np.full(wetland.shape, OUT_NODATA, dtype=np.uint8)
    values = wetland[inside]
    if values.size and int(values.max()) >= OUT_NODATA:
        raise ValueError(
            f"Wetland value {int(values.max())} >= {OUT_NODATA} inside ecoregion {eco_id}; "
            "it would collide with the nodata value."
        )
    out[inside] = values.astype(np.uint8, copy=False)
    return out


def _cog_creation_options(compression: str, blocksize: int) -> Dict[str, str]:
    return {
        "COMPRESS": compression.upper(),
        "BLOCKSIZE": str(blocksize),
        "OVERVIEW_RESAMPLING": "NEAREST",
        "RESAMPLING": "NEAREST",
        "BIGTIFF": "IF_SAFER",
        "NUM_THREADS": "ALL_CPUS",
    }


def write_cog_from_tiff(tmp_tiff: Path, out_path: Path, compression: str, blocksize: int) -> None:
    """
    Convert a tiled GTiff to a COG (GDAL CreateCopy streams from disk, memory-safe).

    Uses the GDAL COG driver (GDAL >= 3.1); older GDAL falls back to building NEAREST
    overviews on the temp file and copying with COPY_SRC_OVERVIEWS=YES. The COG is
    staged next to ``tmp_tiff`` (local scratch; synced/network folders can time out on
    GDAL's random-access writes) and then moved into place.
    """
    staging = tmp_tiff.with_name(out_path.name + ".staging.tif")
    if GDALVersion.runtime().at_least("3.1"):
        rasterio.shutil.copy(str(tmp_tiff), str(staging), driver="COG",
                             **_cog_creation_options(compression, blocksize))
    else:  # pragma: no cover - legacy GDAL only
        with rasterio.open(tmp_tiff, "r+") as dst:
            factors = [2 ** i for i in range(1, 16) if max(dst.width, dst.height) / 2 ** i >= blocksize / 2]
            dst.build_overviews(factors, Resampling.nearest)
        rasterio.shutil.copy(str(tmp_tiff), str(staging), driver="GTiff", TILED="YES",
                             BLOCKXSIZE=str(blocksize), BLOCKYSIZE=str(blocksize),
                             COMPRESS=compression.upper(), COPY_SRC_OVERVIEWS="YES", BIGTIFF="IF_SAFER")
    partial = out_path.with_name(out_path.name + ".partial")
    shutil.move(str(staging), str(partial))  # copy across filesystems if needed
    os.replace(partial, out_path)


def export_ecoregion(
    eco_id: int,
    extent: EcoregionExtent,
    wetland_path: Path | str,
    ecoregion_path: Path | str,
    out_path: Path,
    temp_dir: Path,
    chunk: int = DEFAULT_CHUNK,
    compression: str = "DEFLATE",
    blocksize: int = 512,
    max_pixels: Optional[int] = None,
) -> ExportResult:
    """
    Clip the wetland layer to one ecoregion and write a COG; returns counts/metadata.
    """
    t0 = time.time()
    result = ExportResult(ecoregion=int(eco_id), eco_name="", present=extent.present)
    if not extent.present:
        logger.warning(f"ECO_ID {eco_id} not present in the ecoregion raster; skipping.")
        return result

    chunk = max(blocksize, (int(chunk) // blocksize) * blocksize)
    counts = np.zeros(256, dtype=np.int64)
    temp_dir.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_tiff = temp_dir / f"wetlands_eco_{eco_id}_{os.getpid()}.tmp.tif"

    with rasterio.open(wetland_path) as wet, rasterio.open(ecoregion_path) as eco_src:
        window = window_for_bounds(extent.bounds, wet.transform, wet.width, wet.height)
        if window is None:
            logger.warning(f"ECO_ID {eco_id} bbox does not overlap the wetland raster; skipping.")
            result.present = False
            return result
        window, truncated = cap_window(window, max_pixels)
        if truncated:
            logger.warning(f"--max-pixels: ECO_ID {eco_id} truncated to {window.width}x{window.height} (smoke only)")
        transform = wet.window_transform(window)
        width, height = int(window.width), int(window.height)
        logger.info(
            f"ECO_ID {eco_id}: window {width:,} x {height:,} px "
            f"({width * height / 1e6:,.1f} Mpx) at col {window.col_off}, row {window.row_off}"
        )
        profile = {
            "driver": "GTiff", "dtype": "uint8", "count": 1, "width": width, "height": height,
            "crs": wet.crs, "transform": transform, "nodata": OUT_NODATA,
            "tiled": True, "blockxsize": blocksize, "blockysize": blocksize,
            "compress": "LZW", "BIGTIFF": "IF_SAFER",
        }
        # Ecoregion raster resampled (nearest) onto the window's wetland grid (D8; same
        # alignment idea as the wetland pixel counts).
        with WarpedVRT(
            eco_src, crs=wet.crs, transform=transform, width=width, height=height,
            resampling=Resampling.nearest,
        ) as eco_vrt, rasterio.open(tmp_tiff, "w", **profile) as dst:
            n_chunks = math.ceil(width / chunk) * math.ceil(height / chunk)
            done = 0
            for row in range(0, height, chunk):
                for col in range(0, width, chunk):
                    win = Window(col, row, min(chunk, width - col), min(chunk, height - row))
                    eco_arr = eco_vrt.read(1, window=win)
                    if not (eco_arr == eco_id).any():
                        out = np.full((int(win.height), int(win.width)), OUT_NODATA, dtype=np.uint8)
                    else:
                        src_win = Window(window.col_off + col, window.row_off + row, win.width, win.height)
                        wet_arr = wet.read(1, window=src_win)
                        out = clip_chunk(wet_arr, eco_arr, eco_id)
                        counts += np.bincount(out[out != OUT_NODATA].ravel(), minlength=256)
                    dst.write(out, 1, window=win)
                    done += 1
                    if done % 200 == 0:
                        logger.info(f"ECO_ID {eco_id}: {done:,}/{n_chunks:,} chunks")
            dst.update_tags(
                ECO_ID=str(eco_id),
                SOURCE="GWL_FCS30 2020 (wetlands_global_cog.tif) clipped to RESOLVE 2017 ecoregion",
                NODATA_MEANING="255 = outside ecoregion; 0 = non-wetland (or unmapped, D7)",
                CLASSES="0,180,181,182,183,184,185,186,187",
            )
        bounds = array_bounds(height, width, transform)

    logger.info(f"ECO_ID {eco_id}: converting to COG ({compression}, {blocksize} px, NEAREST overviews)")
    try:
        write_cog_from_tiff(tmp_tiff, out_path, compression, blocksize)
    finally:
        tmp_tiff.unlink(missing_ok=True)

    pixel_counts = {f"pixels_class_{c}": int(counts[c]) for c in WETLAND_CLASSES}
    other = int(counts.sum() - sum(pixel_counts.values()))
    pixel_counts["pixels_class_other"] = other
    pixel_counts["pixels_wetland"] = int(sum(counts[c] for c in WETLAND_ONLY_CLASSES))
    if other:
        logger.warning(f"ECO_ID {eco_id}: {other:,} pixels with unexpected class values")
    result.bbox_minx, result.bbox_miny, result.bbox_maxx, result.bbox_maxy = (
        float(bounds[0]), float(bounds[1]), float(bounds[2]), float(bounds[3]))
    result.width, result.height = width, height
    result.n_pixels_window = width * height
    result.n_pixels_ecoregion = int(counts.sum())
    result.pixel_counts = pixel_counts
    result.wetland_cog_bytes = out_path.stat().st_size
    result.smoke_truncated = truncated
    result.seconds = round(time.time() - t0, 1)
    logger.info(
        f"ECO_ID {eco_id}: {result.n_pixels_ecoregion:,} px inside, "
        f"{pixel_counts['pixels_wetland']:,} wetland px, {result.wetland_cog_bytes / 1e6:.1f} MB, "
        f"{result.seconds:.1f} s"
    )
    return result


def result_to_catalog_row(result: ExportResult) -> Dict[str, Any]:
    """Flatten an ExportResult into a wetland catalog partial row."""
    row = asdict(result)
    row.pop("pixel_counts")
    row.pop("present")
    row.pop("skipped_existing")
    row.update(result.pixel_counts)
    return row


# ---------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------


def _wetland_export_config(config: Dict[str, Any]) -> Dict[str, Any]:
    return ((config.get("processing") or {}).get("ecoregion_wetlands") or {})


def run(
    config: Dict[str, Any],
    ecoregions: Optional[Sequence[int]] = None,
    max_pixels: Optional[int] = None,
    overwrite: Optional[bool] = None,
    estimate_only: bool = False,
) -> List[ExportResult]:
    """Export all requested ecoregions and refresh catalog partial/catalog/manifest."""
    started = _utc_now()
    storage = config.get("local_storage") or {}
    wetland_path = Path(storage["wetlands_cog_path"])
    ecoregion_path = resolve_ecoregion_raster_path(config)   # D15: same raster as the GBIF pass
    for path in (wetland_path, ecoregion_path):
        if not path.exists():
            raise FileNotFoundError(f"Required raster not found: {path}")

    opts = _wetland_export_config(config)
    compression = str(opts.get("compression", "DEFLATE"))
    blocksize = int(opts.get("blocksize", 512))
    chunk = int(opts.get("chunk_size", DEFAULT_CHUNK))
    if overwrite is None:
        behavior = opts.get("existing_output_behavior") or (config.get("outputs") or {}).get(
            "existing_output_behavior", "overwrite")
        overwrite = str(behavior).strip().lower() == "overwrite"

    eco_ids = get_target_ecoregions(config, ecoregions)
    names = load_eco_names(config)
    subsets_dir = get_subsets_dir(config)
    output_dir = get_output_dir(config)
    temp_dir = get_temp_dir(config)

    logger.info(f"Scanning {ecoregion_path.name} for ECO_IDs {eco_ids}")
    extents = find_ecoregion_extents(ecoregion_path, eco_ids)
    with rasterio.open(wetland_path) as wet, rasterio.open(ecoregion_path) as eco_src:
        scale = (eco_src.res[0] * eco_src.res[1]) / (wet.res[0] * wet.res[1])
        for eco in eco_ids:
            ext = extents[eco]
            if not ext.present:
                logger.warning(f"ECO_ID {eco} ({eco_name(names, eco)}): NOT present in ecoregion raster")
                continue
            win = window_for_bounds(ext.bounds, wet.transform, wet.width, wet.height)
            win_px = int(win.width * win.height) if win is not None else 0
            logger.info(
                f"ECO_ID {eco} ({eco_name(names, eco)}): {ext.n_pixels:,} eco px, bbox {ext.bounds}, "
                f"wetland window ~{win_px / 1e6:,.1f} Mpx, ~{ext.n_pixels * scale / 1e6:,.1f} Mpx inside"
            )
    if estimate_only:
        return []

    results: List[ExportResult] = []
    for eco in eco_ids:
        out_path = subsets_dir / "wetlands" / wetland_cog_filename(eco)
        rel = relative_data_path(subsets_dir, "wetlands", out_path.name)
        if out_path.exists() and not overwrite:
            logger.info(f"ECO_ID {eco}: {out_path.name} exists, skipping (existing_output_behavior=skip)")
            continue
        result = export_ecoregion(
            eco, extents[eco], wetland_path, ecoregion_path, out_path, temp_dir,
            chunk=chunk, compression=compression, blocksize=blocksize, max_pixels=max_pixels,
        )
        result.eco_name = eco_name(names, eco)
        if result.present:
            result.wetland_cog_file = rel
            result.s3_wetland_cog_uri = s3_uri(config, rel)
        results.append(result)

    rows = [result_to_catalog_row(r) for r in results if r.present]
    part_path = update_catalog_part(output_dir, CATALOG_PART_WETLANDS, rows)
    # Manifest lists every exported ecoregion (cumulative over runs), not just this run's.
    all_rows = (
        json.loads(pd.read_csv(part_path).to_json(orient="records")) if part_path.exists() else []
    )
    merge_catalog(output_dir, eco_ids)
    # Separate manifest file: run_manifest.json in the same folder is written by
    # generate_outputs from the point product's aggregate() details (D6).
    write_json(
        output_dir / WETLAND_MANIFEST,
        {
            "product": "ecoregion_subsets/wetland_cogs",
            "task": "T4 wetland layer clip",
            "decisions": ["D7", "D8"],
            "source_layer": wetland_path.name,
            "ecoregion_layer": ecoregion_path.name,
            "ecoregion_raster": ecoregion_raster_provenance(config),
            "ecoregions": eco_ids,
            "missing_ecoregions": [e for e in eco_ids if not extents[e].present],
            "nodata": OUT_NODATA,
            "compression": compression,
            "blocksize": blocksize,
            "overview_resampling": "NEAREST",
            "max_pixels_cap": max_pixels,
            "exported_this_run": [r["ecoregion"] for r in rows],
            "per_ecoregion": all_rows,
            "git_commit": git_commit(),
            "software": software_versions(),
            "started_utc": started,
            "finished_utc": _utc_now(),
        },
    )
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Clip the 2020 wetland COG to selected ecoregions (T4).")
    parser.add_argument("--config", default="config.yaml", help="Path to config YAML (default: config.yaml)")
    parser.add_argument("--ecoregions", type=int, nargs="+", default=None,
                        help="Override products.ecoregion_point_export.ecoregions")
    parser.add_argument("--max-pixels", type=int, default=None,
                        help="Smoke cap: truncate each output window to at most N pixels")
    parser.add_argument("--overwrite", action="store_true", default=None,
                        help="Overwrite existing COGs (default from processing.ecoregion_wetlands)")
    parser.add_argument("--estimate-only", action="store_true",
                        help="Only report extents and estimated pixel counts")
    args = parser.parse_args()

    config = load_config(args.config)
    setup_logging(config)
    cache_gb = (config.get("performance") or {}).get("raster_cache_max_gb")
    cache_mb = int(float(cache_gb) * 1024) if cache_gb else 1024
    with rasterio.Env(GDAL_CACHEMAX=min(cache_mb, 4096)):
        run(config, args.ecoregions, args.max_pixels, args.overwrite, args.estimate_only)


if __name__ == "__main__":
    main()
