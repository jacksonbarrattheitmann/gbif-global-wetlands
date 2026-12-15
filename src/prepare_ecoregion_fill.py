"""
Coastal fill of the RESOLVE 2017 ecoregion raster (decision D15).

The ecoregion raster (uint16, ~1 km, no nodata) uses 0 for both ocean/background and
the genuine ECO_ID 0 "Rock and Ice". Coastal GBIF records and coastal wetland pixels
that fall just off the ~1 km land mask are therefore assigned ecoregion 0 (Oceania
report N2: 13 % of all and 20 % of wetland observations in the legacy run).

This stage writes ``resolve_ecoregion_2017_filled_<N>px.tif``: every 0-valued cell whose
Euclidean distance (in pixels, cell centre to cell centre) to the nearest non-zero cell
is <= N takes the value of that nearest non-zero cell. Cells farther than N stay 0;
non-zero cells never change; values are copied, never interpolated (categorical).
Ties between equally near cells are broken deterministically (smaller row offset, then
smaller column offset, i.e. north before south and west before east).

Implementation: exact nearest search over the (2N+1)^2 offsets within radius N, applied
in row bands with an N-row halo (memory ~ a few hundred MB for N=2). The output is a
COG (uint16, DEFLATE, nearest overviews) with nodata UNSET, like the source raster, plus
a JSON sidecar ``<file>.json`` with statistics (read into run manifests). Temporary
files go to ``local_storage.temp_dir``; the finished file is copied into place.

Config:
    ecoregion.coastal_fill_pixels               N (default 2; 0 disables the stage and
                                                the pipeline uses the raw raster)
    local_storage.ecoregion_cog_path            source raster
    local_storage.ecoregion_filled_cog_path     output (``{pixels}`` placeholder allowed)
    processing.ecoregion_fill.rebuild           rebuild even if the output exists

Usage:
    python src/prepare_ecoregion_fill.py --config config.yaml [--rebuild] [--pixels 2]
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import rasterio
import rasterio.shutil
from loguru import logger
from rasterio.windows import Window

from utils import (
    ensure_directory,
    get_ecoregion_filled_path,
    get_ecoregion_fill_pixels,
    load_config,
    setup_logging,
)

DEFAULT_BAND_ROWS = 1024
FILL_METHOD = (
    "D15: value-0 cells within N pixels (Euclidean, cell centres) of a non-zero cell take the "
    "value of the nearest non-zero cell (ties: smaller row offset, then smaller column offset); "
    "cells farther than N stay 0; non-zero cells unchanged; nodata unset."
)


def fill_offsets(pixels: int) -> List[Tuple[int, int]]:
    """
    (dy, dx) offsets with 0 < dy^2 + dx^2 <= pixels^2, nearest first. Ties are broken by
    dy then dx (deterministic: north before south, west before east).
    """
    offsets = [
        (dy, dx)
        for dy in range(-pixels, pixels + 1)
        for dx in range(-pixels, pixels + 1)
        if 0 < dy * dy + dx * dx <= pixels * pixels
    ]
    return sorted(offsets, key=lambda o: (o[0] * o[0] + o[1] * o[1], o[0], o[1]))


def fill_padded(padded: np.ndarray, pixels: int, offsets: Optional[List[Tuple[int, int]]] = None) -> np.ndarray:
    """
    Fill the core of `padded` (which carries a `pixels`-wide border of context on every
    side; border cells are never written) and return the filled core.

    Each 0 core cell takes the value of the first non-zero cell among `offsets`
    (nearest first), so the result is the exact nearest non-zero value within radius N.
    """
    n = int(pixels)
    h, w = padded.shape[0] - 2 * n, padded.shape[1] - 2 * n
    core = padded[n:n + h, n:n + w].copy()
    if n == 0:
        return core
    todo = core == 0
    for dy, dx in offsets if offsets is not None else fill_offsets(n):
        if not todo.any():
            break
        candidate = padded[n + dy:n + dy + h, n + dx:n + dx + w]
        take = todo & (candidate != 0)
        core[take] = candidate[take]
        todo &= ~take
    return core


def fill_array(array: np.ndarray, pixels: int) -> np.ndarray:
    """Fill a whole 2-D array (outside the array counts as 0). Used by tests and small rasters."""
    padded = np.pad(array, int(pixels), mode='constant', constant_values=0)
    return fill_padded(padded, pixels)


def _read_padded(src: rasterio.io.DatasetReader, row0: int, row1: int, pixels: int) -> np.ndarray:
    """Rows [row0 - N, row1 + N) of band 1, zero-padded outside the raster (rows and columns)."""
    n = pixels
    top, bottom = max(0, row0 - n), min(src.height, row1 + n)
    data = src.read(1, window=Window(0, top, src.width, bottom - top))
    return np.pad(data, ((top - (row0 - n), (row1 + n) - bottom), (n, n)), mode='constant', constant_values=0)


def _peak_rss_gb() -> float:
    """Peak resident memory of this process in GB (ru_maxrss is bytes on macOS, KiB on Linux)."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 1024 ** 3 if sys.platform == 'darwin' else peak / 1024 ** 2


def build_filled_raster(
    source: Path,
    destination: Path,
    pixels: int,
    temp_dir: Path,
    band_rows: int = DEFAULT_BAND_ROWS,
) -> Dict[str, Any]:
    """
    Build the coastal-filled ecoregion COG at `destination` (D15).

    Writes a tiled GeoTIFF in `temp_dir`, converts it to a COG there and copies the COG
    into place (sequential write; safe on synced folders). Returns statistics that are
    also written to the ``<destination>.json`` sidecar.
    """
    started = time.monotonic()
    started_utc = datetime.now(timezone.utc).isoformat(timespec='seconds')
    offsets = fill_offsets(pixels)
    work_dir = ensure_directory(str(Path(temp_dir) / f"ecoregion_fill_{os.getpid()}"))
    tmp_tif = work_dir / "filled_tiled.tif"
    tmp_cog = work_dir / destination.name

    zero_before = 0
    filled = 0
    gained: Dict[int, int] = {}
    try:
        with rasterio.open(source) as src:
            if src.count != 1:
                raise ValueError(f"{source} has {src.count} bands; expected 1")
            profile = src.profile.copy()
            profile.update(driver='GTiff', tiled=True, blockxsize=512, blockysize=512,
                           compress='DEFLATE', predictor=2, bigtiff='IF_SAFER')
            profile.pop('nodata', None)   # keep nodata unset, like the source
            logger.info(
                f"Filling {source.name} ({src.width:,} x {src.height:,} {src.dtypes[0]}) with N={pixels} "
                f"({len(offsets)} offsets), bands of {band_rows} rows"
            )
            with rasterio.open(tmp_tif, 'w', **profile) as dst:
                for row0 in range(0, src.height, band_rows):
                    row1 = min(src.height, row0 + band_rows)
                    padded = _read_padded(src, row0, row1, pixels)
                    original = padded[pixels:pixels + (row1 - row0), pixels:pixels + src.width]
                    out = fill_padded(padded, pixels, offsets)
                    changed = out != original
                    zero_before += int((original == 0).sum())
                    filled += int(changed.sum())
                    if changed.any():
                        values, counts = np.unique(out[changed], return_counts=True)
                        for value, count in zip(values.tolist(), counts.tolist()):
                            gained[value] = gained.get(value, 0) + int(count)
                    dst.write(out, 1, window=Window(0, row0, src.width, row1 - row0))
                    if (row0 // band_rows) % 5 == 0:
                        logger.info(f"  rows {row0:,}-{row1:,} / {src.height:,}: {filled:,} cells filled so far")
                dst.update_tags(COASTAL_FILL_PIXELS=str(pixels), SOURCE=source.name, FILL_METHOD=FILL_METHOD)
            width, height = src.width, src.height

        logger.info("Converting to COG (DEFLATE, nearest overviews)")
        rasterio.shutil.copy(
            str(tmp_tif), str(tmp_cog), driver='COG', COMPRESS='DEFLATE', PREDICTOR='YES',
            BLOCKSIZE='512', OVERVIEW_RESAMPLING='NEAREST', BIGTIFF='IF_SAFER',
        )
        verification = verify_filled_raster(source, tmp_cog, pixels, band_rows)
        ensure_directory(str(destination.parent))
        part = destination.with_name(destination.name + ".part")
        shutil.copyfile(tmp_cog, part)
        os.replace(part, destination)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    top_gains = sorted(gained.items(), key=lambda item: item[1], reverse=True)[:20]
    stats: Dict[str, Any] = {
        'file': destination.name,
        'source_file': source.name,
        'coastal_fill_pixels': pixels,
        'method': FILL_METHOD,
        'width': width,
        'height': height,
        'cells_total': width * height,
        'cells_zero_before': zero_before,
        'cells_filled': filled,
        'cells_zero_after': zero_before - filled,
        'ecoregions_gaining_cells': len(gained),
        'top_ecoregions_gained': [{'ecoregion': eco, 'cells': cells} for eco, cells in top_gains],
        'verification': verification,
        'bytes': destination.stat().st_size,
        'seconds': round(time.monotonic() - started, 1),
        'peak_rss_gb': round(_peak_rss_gb(), 2),
        'started_utc': started_utc,
        'finished_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    }
    sidecar = destination.with_name(destination.name + ".json")
    sidecar.write_text(json.dumps(stats, indent=2) + "\n")
    logger.info(
        f"Wrote {destination.name}: {filled:,} of {zero_before:,} zero cells filled "
        f"({100 * filled / max(zero_before, 1):.2f} %), {stats['bytes'] / 1e6:.1f} MB, "
        f"{stats['seconds']} s, peak RSS {stats['peak_rss_gb']} GB"
    )
    return stats


def verify_filled_raster(source: Path, filled: Path, pixels: int, band_rows: int = DEFAULT_BAND_ROWS) -> Dict[str, Any]:
    """
    Check D15 invariants band by band: non-zero cells unchanged, every changed cell was
    0, took a value present in the source, and has a cell of that value within N pixels.
    Raises AssertionError on violation; returns counts.
    """
    offsets = fill_offsets(pixels)
    changed_total = 0
    with rasterio.open(source) as src, rasterio.open(filled) as out_ds:
        if (src.width, src.height, src.transform) != (out_ds.width, out_ds.height, out_ds.transform):
            raise AssertionError("filled raster grid differs from the source grid")
        if out_ds.nodata is not None:
            raise AssertionError("filled raster declares nodata; expected unset")
        for row0 in range(0, src.height, band_rows):
            row1 = min(src.height, row0 + band_rows)
            padded = _read_padded(src, row0, row1, pixels)
            h = row1 - row0
            original = padded[pixels:pixels + h, pixels:pixels + src.width]
            result = out_ds.read(1, window=Window(0, row0, src.width, h))
            changed = result != original
            if (changed & (original != 0)).any():
                raise AssertionError(f"non-zero source cells changed in rows {row0}-{row1}")
            supported = np.zeros_like(changed)
            remaining = result == 0
            for dy, dx in offsets:
                neighbour = padded[pixels + dy:pixels + dy + h, pixels + dx:pixels + dx + src.width]
                supported |= changed & (neighbour == result)
                if (remaining & (neighbour != 0)).any():
                    raise AssertionError(f"zero cells left with a non-zero cell within {pixels} px "
                                         f"in rows {row0}-{row1}")
            if (changed & ~supported).any():
                raise AssertionError(f"filled cells without a same-valued source cell within {pixels} px "
                                     f"in rows {row0}-{row1}")
            changed_total += int(changed.sum())
    return {'checked': True, 'cells_changed': changed_total}


def run(config: Dict[str, Any], rebuild: Optional[bool] = None, pixels: Optional[int] = None,
        band_rows: int = DEFAULT_BAND_ROWS) -> Optional[Dict[str, Any]]:
    """Build the filled raster unless disabled (N = 0) or already present (and not rebuild)."""
    pixels = get_ecoregion_fill_pixels(config) if pixels is None else int(pixels)
    if pixels <= 0:
        logger.info("ecoregion.coastal_fill_pixels = 0: coastal fill disabled; the raw ecoregion raster is used (D15)")
        return None
    storage = config['local_storage']
    source = Path(storage['ecoregion_cog_path'])
    destination = get_ecoregion_filled_path(config, pixels)
    if rebuild is None:
        rebuild = bool(((config.get('processing') or {}).get('ecoregion_fill') or {}).get('rebuild', False))
    if destination.exists() and not rebuild:
        logger.info(f"{destination.name} exists and rebuild=false; skipping (D15)")
        return None
    if not source.exists():
        raise FileNotFoundError(f"Ecoregion raster not found at {source}")
    temp_dir = Path(storage.get('temp_dir') or destination.parent)
    return build_filled_raster(source, destination, pixels, temp_dir, band_rows)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point (run_pipeline calls ``main(['--config', path])``)."""
    parser = argparse.ArgumentParser(description="Coastal fill of the ecoregion raster (D15).")
    parser.add_argument("--config", default="config.yaml", help="Path to configuration file")
    parser.add_argument("--rebuild", action="store_true", default=None,
                        help="Rebuild even if the filled raster exists (default: processing.ecoregion_fill.rebuild)")
    parser.add_argument("--pixels", type=int, default=None,
                        help="Override ecoregion.coastal_fill_pixels (also changes the output file name)")
    parser.add_argument("--band-rows", type=int, default=DEFAULT_BAND_ROWS, help="Rows per processing band")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    setup_logging(config)
    logger.info("=" * 80)
    logger.info("ECOREGION COASTAL FILL (D15)")
    logger.info("=" * 80)
    run(config, rebuild=args.rebuild, pixels=args.pixels, band_rows=args.band_rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
