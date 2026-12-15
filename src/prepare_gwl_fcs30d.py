"""
GWL_FCS30D (annual 30 m global wetland maps, 2000-2022) preparation.

Downloads the per-tile COGs of the source.coop mirror for the configured years,
verifies them, and builds one VRT per year (decision D4):

    <gwl_fcs30d_dir>/<year>/<tile>_<year>.tif
    <gwl_fcs30d_dir>/vrt/gwl_fcs30d_<year>.vrt
    <gwl_fcs30d_dir>/items.parquet              (cached STAC-GeoParquet index)

Tiles are selected from the STAC-GeoParquet index (never by walking the bucket
tree). Downloads are anonymous (botocore UNSIGNED), threaded, resumable (files
whose size matches the index are skipped; partial downloads go to ``*.part``
and are renamed atomically) and retried with exponential backoff. The script is
idempotent: re-running it only downloads missing/incomplete tiles and only
rebuilds a VRT when its tile list changed (or ``--rebuild-vrt`` is given).

VRT grid choice (documented in helpers/gwl_fcs30d_notes.md): every tile has the
same pixel size (0.000269494585235856 deg) but tiles are 18,554 px = 5.0002 deg
wide, so neighbouring tiles overlap by ~0.75 px and their pixel grids are offset
from each other by a fraction of a pixel. No single regular grid matches all
tiles. The VRT uses the native pixel size (``-resolution highest``; all tiles
share it) anchored at the north-west corner of the selected tiles, WITHOUT
``-tap`` (``-tap`` would shift even the anchor tile off its own grid). Point
sampling through the VRT therefore returns the source pixel containing the
centre of the VRT cell that contains the point, i.e. up to 0.5 px (~15 m) of
nearest-neighbour displacement for tiles whose grid is offset from the anchor.
The exact alternative (per-tile lookup) is implemented in
``products/annual_gwl_fcs30d.py`` (``sampling_mode: tiles``).

Usage:
    python src/prepare_gwl_fcs30d.py --config config.yaml
    python src/prepare_gwl_fcs30d.py --years 2020 2021 --bbox 140 -40 155 -25
    python src/prepare_gwl_fcs30d.py --verify-only
    python src/prepare_gwl_fcs30d.py --rebuild-vrt --skip-download
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import boto3
import pandas as pd
import pyarrow.parquet as pq
from botocore import UNSIGNED
from botocore.config import Config
from loguru import logger

from utils import ensure_directory, format_bytes, load_config, setup_logging

DEFAULT_BUCKET = "us-west-2.opendata.source.coop"
DEFAULT_PREFIX = "portolan-mirrors/gwl-fcs30d/gwl-fcs30d"
DEFAULT_REGION = "us-west-2"
HTTPS_BASE = "https://data.source.coop/"
ALL_YEARS = list(range(2000, 2023))
NODATA = 255
TILE_DEGREES = 5.0
GDALBUILDVRT_CANDIDATES = ("gdalbuildvrt", "/opt/homebrew/bin/gdalbuildvrt", "/usr/local/bin/gdalbuildvrt")


@dataclass(frozen=True)
class TileItem:
    """One GWL_FCS30D tile-year from the STAC index."""

    item_id: str
    tile: str
    year: int
    key: str
    size: Optional[int]
    checksum: Optional[str]

    def local_path(self, gwl_dir: Path) -> Path:
        """Local destination ``<gwl_dir>/<year>/<tile>_<year>.tif``."""
        return gwl_dir / str(self.year) / f"{self.tile}_{self.year}.tif"


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def get_gwl_settings(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Resolve GWL_FCS30D settings from config with defaults (config keys are read
    defensively because config.yaml is owned by the core agent; spec section 7).
    """
    gcfg = config.get("gwl_fcs30d", {}) or {}
    local = config.get("local_storage", {}) or {}
    base_dir = local.get("base_dir", str(Path.home() / "gbif_global_wetlands" / "data"))
    gwl_dir = local.get("gwl_fcs30d_dir") or str(Path(base_dir) / "wetlands_data" / "GWL_FCS30D")

    years = gcfg.get("years")
    if not years:
        y_min = int(gcfg.get("year_min", 2000))
        y_max = int(gcfg.get("year_max", 2022))
        years = list(range(y_min, y_max + 1))

    return {
        "gwl_dir": Path(gwl_dir),
        "bucket": gcfg.get("s3_bucket", DEFAULT_BUCKET),
        "prefix": str(gcfg.get("s3_prefix", DEFAULT_PREFIX)).strip("/"),
        "region": gcfg.get("s3_region", DEFAULT_REGION),
        "items_parquet_url": gcfg.get("items_parquet_url", f"{HTTPS_BASE}{DEFAULT_PREFIX}/items.parquet"),
        "years": sorted(int(y) for y in years),
        "bbox": gcfg.get("tile_filter_bbox"),
        "concurrency": int(gcfg.get("download_concurrency", 16)),
        "max_retries": int(gcfg.get("download_max_retries", 5)),
        "build_cog": bool(gcfg.get("build_cog", False)),
    }


def get_s3_client(region: str, max_pool: int) -> Any:
    """Anonymous S3 client sized for ``max_pool`` concurrent threads."""
    return boto3.client(
        "s3",
        region_name=region,
        config=Config(
            signature_version=UNSIGNED,
            max_pool_connections=max(10, max_pool + 4),
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


# ---------------------------------------------------------------------------
# Tile naming
# ---------------------------------------------------------------------------


def parse_tile_name(tile: str) -> Tuple[float, float]:
    """
    Return the (west, north) corner of a tile code such as ``E150S30``.

    The code names the UPPER-LEFT corner; the nominal cell is
    [west, west + 5] x [north - 5, north].
    """
    tile = tile.split("_")[0]
    ew = tile[0]
    rest = tile[1:]
    split_at = max(rest.find("N"), rest.find("S"))
    if ew not in "EW" or split_at <= 0:
        raise ValueError(f"Unrecognised tile code: {tile}")
    lon = float(rest[:split_at])
    ns = rest[split_at]
    lat = float(rest[split_at + 1:])
    west = lon if ew == "E" else -lon
    north = lat if ns == "N" else -lat
    return west, north


def tile_name_for(west: float, north: float) -> str:
    """Inverse of :func:`parse_tile_name` for integer-degree corners."""
    ew = "E" if west >= 0 else "W"
    ns = "N" if north >= 0 else "S"
    return f"{ew}{abs(int(round(west)))}{ns}{abs(int(round(north)))}"


def tile_intersects_bbox(tile: str, bbox: Optional[Sequence[float]]) -> bool:
    """True when the tile's nominal 5-degree cell overlaps ``bbox`` (minx, miny, maxx, maxy) with positive area."""
    if not bbox:
        return True
    minx, miny, maxx, maxy = (float(v) for v in bbox)
    west, north = parse_tile_name(tile)
    east, south = west + TILE_DEGREES, north - TILE_DEGREES
    return west < maxx and east > minx and south < maxy and north > miny


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------


def fetch_index(settings: Dict[str, Any], s3_client: Any, refresh: bool = False) -> Path:
    """Download (or reuse) the cached STAC-GeoParquet index ``items.parquet``."""
    gwl_dir = ensure_directory(str(settings["gwl_dir"]))
    index_path = gwl_dir / "items.parquet"
    if index_path.exists() and not refresh:
        logger.info(f"Using cached index {index_path}")
        return index_path
    key = f"{settings['prefix']}/items.parquet"
    tmp_path = index_path.with_suffix(".parquet.part")
    logger.info(f"Fetching STAC index s3://{settings['bucket']}/{key}")
    # Plain get_object streaming: s3transfer's download_file failed with ETIMEDOUT
    # on writes into OneDrive-backed folders on the dev Mac.
    _stream_object(s3_client, settings["bucket"], key, tmp_path)
    os.replace(tmp_path, index_path)
    return index_path


def _stream_object(s3_client: Any, bucket: str, key: str, dest: Path) -> int:
    """Stream an S3 object to ``dest`` in 8 MiB chunks; return bytes written (checked against ContentLength)."""
    response = s3_client.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    remote_size = int(response["ContentLength"])
    with open(dest, "wb") as fh:
        for chunk in iter(lambda: body.read(8 * 1024 * 1024), b""):
            fh.write(chunk)
    got = dest.stat().st_size
    if got != remote_size:
        raise IOError(f"short read for {key}: {got} != {remote_size}")
    return got


def href_to_key(href: str, bucket: str) -> str:
    """Convert an index href (https://data.source.coop/<key>) to an S3 key."""
    if href.startswith(HTTPS_BASE):
        return href[len(HTTPS_BASE):]
    if href.startswith(f"s3://{bucket}/"):
        return href[len(f"s3://{bucket}/"):]
    raise ValueError(f"Unexpected asset href: {href}")


def load_index(index_path: Path, bucket: str) -> List[TileItem]:
    """Read the STAC-GeoParquet index into a list of :class:`TileItem`."""
    table = pq.read_table(index_path, columns=["id", "start_datetime", "assets"])
    df = table.to_pandas()
    items: List[TileItem] = []
    for item_id, start, assets in zip(df["id"], df["start_datetime"], df["assets"]):
        data = assets["data"]
        tile, year_txt = item_id.rsplit("_", 1)
        year = int(year_txt)
        if pd.Timestamp(start).year != year:
            raise ValueError(f"Index year mismatch for {item_id}: {start}")
        size = data.get("file:size")
        items.append(
            TileItem(
                item_id=item_id,
                tile=tile,
                year=year,
                key=href_to_key(data["href"], bucket),
                size=int(size) if size is not None and not pd.isna(size) else None,
                checksum=data.get("file:checksum"),
            )
        )
    return items


def select_items(
    items: Iterable[TileItem], years: Sequence[int], bbox: Optional[Sequence[float]]
) -> List[TileItem]:
    """Filter index items by year list and nominal-cell bbox intersection."""
    year_set = set(int(y) for y in years)
    chosen = [it for it in items if it.year in year_set and tile_intersects_bbox(it.tile, bbox)]
    return sorted(chosen, key=lambda it: (it.year, it.tile))


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


def is_complete(item: TileItem, path: Path) -> bool:
    """A local file is complete when it exists and its size equals the index size."""
    if not path.exists():
        return False
    if item.size is None:
        return False  # unknown size -> verified against S3 HEAD by the caller
    return path.stat().st_size == item.size


def download_one(
    item: TileItem,
    gwl_dir: Path,
    s3_client: Any,
    bucket: str,
    max_retries: int,
) -> Tuple[str, int]:
    """
    Download a single tile if needed.

    Returns (status, bytes_downloaded) with status in {"skipped", "downloaded"}.
    Raises after ``max_retries`` failed attempts.
    """
    dest = item.local_path(gwl_dir)
    if is_complete(item, dest):
        return "skipped", 0

    expected = item.size
    if expected is None or dest.exists():
        # Size unknown in index, or a stale/partial file: confirm against S3 HEAD.
        head = s3_client.head_object(Bucket=bucket, Key=item.key)
        remote_size = int(head["ContentLength"])
        if expected is not None and remote_size != expected:
            logger.warning(f"{item.item_id}: index size {expected} != S3 size {remote_size}; trusting S3")
        expected = remote_size
        if dest.exists() and dest.stat().st_size == expected:
            return "skipped", 0

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    last_exc: Optional[BaseException] = None
    for attempt in range(1, max_retries + 1):
        try:
            got = _stream_object(s3_client, bucket, item.key, tmp)
            if expected is not None and got != expected:
                logger.warning(f"{item.item_id}: downloaded {got} bytes, index says {expected}")
            os.replace(tmp, dest)
            return "downloaded", got
        except Exception as exc:  # noqa: BLE001 - retried and re-raised below
            last_exc = exc
            wait = min(60.0, 2.0 ** attempt)
            logger.warning(f"{item.item_id}: attempt {attempt}/{max_retries} failed ({exc}); retry in {wait:.0f}s")
            time.sleep(wait)
    if tmp.exists():
        tmp.unlink()
    raise RuntimeError(f"{item.item_id}: download failed after {max_retries} attempts") from last_exc


def download_items(
    items: Sequence[TileItem],
    gwl_dir: Path,
    s3_client: Any,
    bucket: str,
    concurrency: int,
    max_retries: int,
) -> Dict[str, Any]:
    """Download tiles with a thread pool; log progress every ~5% or 60 s."""
    total = len(items)
    total_bytes = sum(it.size or 0 for it in items)
    logger.info(
        f"Download plan: {total} tiles, {format_bytes(total_bytes)} (index sizes), concurrency={concurrency}"
    )
    counts = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
    failures: List[str] = []
    lock = threading.Lock()
    start = time.time()
    last_log = start
    log_every = max(1, total // 20)

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futures = {
            pool.submit(download_one, it, gwl_dir, s3_client, bucket, max_retries): it for it in items
        }
        for done_idx, future in enumerate(as_completed(futures), start=1):
            item = futures[future]
            try:
                status, nbytes = future.result()
                with lock:
                    counts[status] += 1
                    counts["bytes"] += nbytes
            except Exception as exc:  # noqa: BLE001 - collected and reported
                counts["failed"] += 1
                failures.append(item.item_id)
                logger.error(f"{item.item_id}: {exc}")
            now = time.time()
            if done_idx % log_every == 0 or now - last_log > 60 or done_idx == total:
                elapsed = max(now - start, 1e-6)
                rate = counts["bytes"] / elapsed
                logger.info(
                    f"Progress {done_idx}/{total}: downloaded={counts['downloaded']} "
                    f"skipped={counts['skipped']} failed={counts['failed']} "
                    f"{format_bytes(counts['bytes'])} at {format_bytes(rate)}/s"
                )
                last_log = now
    counts["failures"] = failures
    return counts


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def sha256_multihash(path: Path) -> str:
    """SHA-256 of a file as a multihash hex string (``1220`` + digest), as in STAC file:checksum."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(16 * 1024 * 1024), b""):
            digest.update(chunk)
    return "1220" + digest.hexdigest()


def verify_items(
    items: Sequence[TileItem], gwl_dir: Path, checksum: bool = False
) -> Dict[int, Dict[str, Any]]:
    """
    Verify presence and size (optionally SHA-256) of every selected tile.

    Returns per-year dict with expected/present/bad counts and bad item ids.
    """
    report: Dict[int, Dict[str, Any]] = {}
    for it in items:
        rec = report.setdefault(it.year, {"expected": 0, "present": 0, "bytes": 0, "missing": [], "bad": []})
        rec["expected"] += 1
        path = it.local_path(gwl_dir)
        if not path.exists():
            rec["missing"].append(it.item_id)
            continue
        size = path.stat().st_size
        if it.size is not None and size != it.size:
            rec["bad"].append(it.item_id)
            continue
        if checksum and it.checksum and sha256_multihash(path) != it.checksum:
            rec["bad"].append(it.item_id)
            continue
        rec["present"] += 1
        rec["bytes"] += size
    for year in sorted(report):
        rec = report[year]
        msg = (
            f"Verify {year}: {rec['present']}/{rec['expected']} tiles OK, "
            f"{format_bytes(rec['bytes'])}, missing={len(rec['missing'])}, bad={len(rec['bad'])}"
        )
        if rec["missing"] or rec["bad"]:
            logger.warning(msg + f" (examples: {(rec['missing'] + rec['bad'])[:5]})")
        else:
            logger.info(msg)
    return report


# ---------------------------------------------------------------------------
# VRT building
# ---------------------------------------------------------------------------


def find_gdalbuildvrt() -> Optional[str]:
    """Locate the gdalbuildvrt executable, or None."""
    for candidate in GDALBUILDVRT_CANDIDATES:
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _relativise_vrt_sources(vrt_path: Path) -> None:
    """
    Rewrite absolute SourceFilename entries as paths relative to the VRT so the
    data tree can be mounted at a different path (e.g. inside Docker, D11/D12).
    """
    tree = ET.parse(vrt_path)
    changed = False
    for elem in tree.getroot().iter("SourceFilename"):
        if elem.get("relativeToVRT") == "1" or not elem.text:
            continue
        rel = os.path.relpath(elem.text, start=vrt_path.parent)
        elem.text = rel
        elem.set("relativeToVRT", "1")
        changed = True
    if changed:
        tree.write(vrt_path, encoding="UTF-8", xml_declaration=False)


def build_vrt_gdal(exe: str, tile_paths: Sequence[Path], vrt_path: Path) -> None:
    """Build a VRT with gdalbuildvrt (native resolution, no -tap, nodata 255)."""
    list_path = vrt_path.with_suffix(".inputs.txt")
    list_path.write_text("".join(f"{p}\n" for p in tile_paths))
    cmd = [
        exe,
        "-resolution", "highest",  # all tiles share one pixel size; no resampling of resolution
        "-srcnodata", str(NODATA),
        "-vrtnodata", str(NODATA),
        "-input_file_list", str(list_path),
        str(vrt_path),
    ]
    logger.debug("Running: " + " ".join(cmd))
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
    list_path.unlink(missing_ok=True)
    _relativise_vrt_sources(vrt_path)


def build_vrt_python(tile_paths: Sequence[Path], vrt_path: Path) -> None:
    """
    Write a mosaic VRT equivalent to ``gdalbuildvrt -resolution highest
    -srcnodata 255 -vrtnodata 255`` (fallback when the GDAL CLI is unavailable).

    Grid: anchored at the minimum west / maximum north of the sources, pixel
    size = smallest source pixel size; each tile is a ComplexSource with a
    (possibly fractional) DstRect. Later sources overwrite earlier ones where
    both are valid (same as gdalbuildvrt); 255 in a source is transparent.
    """
    import rasterio  # local import keeps the download path free of GDAL

    infos = []
    for path in tile_paths:
        with rasterio.open(path) as ds:
            t = ds.transform
            if t.b != 0 or t.d != 0:
                raise ValueError(f"Rotated geotransform not supported: {path}")
            infos.append(
                {
                    "path": Path(path),
                    "west": t.c,
                    "north": t.f,
                    "east": t.c + t.a * ds.width,
                    "south": t.f + t.e * ds.height,
                    "resx": t.a,
                    "resy": -t.e,
                    "width": ds.width,
                    "height": ds.height,
                    "block": ds.block_shapes[0],
                    "crs_wkt": ds.crs.to_wkt(),
                    "dtype": ds.dtypes[0],
                }
            )
    if not infos:
        raise ValueError("No tiles to build a VRT from")
    resx = min(i["resx"] for i in infos)
    resy = min(i["resy"] for i in infos)
    west = min(i["west"] for i in infos)
    north = max(i["north"] for i in infos)
    east = max(i["east"] for i in infos)
    south = min(i["south"] for i in infos)
    width = int(0.5 + (east - west) / resx)
    height = int(0.5 + (north - south) / resy)
    dtype_map = {"uint8": "Byte", "uint16": "UInt16", "int16": "Int16", "int32": "Int32"}
    gdal_dtype = dtype_map[infos[0]["dtype"]]

    root = ET.Element("VRTDataset", rasterXSize=str(width), rasterYSize=str(height))
    ET.SubElement(root, "SRS", dataAxisToSRSAxisMapping="2,1").text = infos[0]["crs_wkt"]
    ET.SubElement(root, "GeoTransform").text = f"{west!r}, {resx!r}, 0.0, {north!r}, 0.0, {-resy!r}"
    band = ET.SubElement(root, "VRTRasterBand", dataType=gdal_dtype, band="1")
    ET.SubElement(band, "NoDataValue").text = str(NODATA)
    ET.SubElement(band, "ColorInterp").text = "Gray"
    for info in infos:
        src = ET.SubElement(band, "ComplexSource")
        rel = os.path.relpath(info["path"], start=vrt_path.parent)
        ET.SubElement(src, "SourceFilename", relativeToVRT="1").text = rel
        ET.SubElement(src, "SourceBand").text = "1"
        ET.SubElement(
            src,
            "SourceProperties",
            RasterXSize=str(info["width"]),
            RasterYSize=str(info["height"]),
            DataType=gdal_dtype,
            BlockXSize=str(info["block"][1]),
            BlockYSize=str(info["block"][0]),
        )
        ET.SubElement(src, "SrcRect", xOff="0", yOff="0", xSize=str(info["width"]), ySize=str(info["height"]))
        x_off = (info["west"] - west) / resx
        y_off = (north - info["north"]) / resy
        x_size = (info["east"] - info["west"]) / resx
        y_size = (info["north"] - info["south"]) / resy
        ET.SubElement(src, "DstRect", xOff=repr(x_off), yOff=repr(y_off), xSize=repr(x_size), ySize=repr(y_size))
        ET.SubElement(src, "NODATA").text = str(NODATA)
    ET.indent(root, space="  ")
    vrt_path.write_text(ET.tostring(root, encoding="unicode") + "\n")


def build_vrt(tile_paths: Sequence[Path], vrt_path: Path, builder: str = "auto") -> str:
    """
    Build ``vrt_path`` from ``tile_paths`` (sorted for determinism).

    builder: "auto" (gdalbuildvrt if available else python), "gdal" or "python".
    Returns the builder actually used.
    """
    tile_paths = sorted(Path(p) for p in tile_paths)
    vrt_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_vrt = vrt_path.with_name(vrt_path.stem + ".tmp.vrt")
    exe = find_gdalbuildvrt() if builder in ("auto", "gdal") else None
    if builder == "gdal" and exe is None:
        raise RuntimeError("gdalbuildvrt not found on PATH")
    if exe:
        build_vrt_gdal(exe, tile_paths, tmp_vrt)
        used = "gdalbuildvrt"
    else:
        build_vrt_python(tile_paths, tmp_vrt)
        used = "python"
    # Relative paths were computed for tmp_vrt, which lives in the same directory.
    os.replace(tmp_vrt, vrt_path)
    return used


def vrt_path_for(gwl_dir: Path, year: int) -> Path:
    """Path of the per-year VRT (D4)."""
    return gwl_dir / "vrt" / f"gwl_fcs30d_{year}.vrt"


def build_year_vrts(
    gwl_dir: Path, years: Sequence[int], rebuild: bool = False, builder: str = "auto"
) -> Dict[int, str]:
    """
    Build/refresh one VRT per year from the tiles present in ``<gwl_dir>/<year>``.

    A VRT is rebuilt when ``rebuild`` is set, when it is missing, or when the
    sidecar tile list ``gwl_fcs30d_<year>.tiles.txt`` differs from the tiles on disk.
    """
    results: Dict[int, str] = {}
    for year in years:
        year_dir = gwl_dir / str(year)
        tiles = sorted(year_dir.glob(f"*_{year}.tif")) if year_dir.exists() else []
        vrt_path = vrt_path_for(gwl_dir, year)
        listing_path = vrt_path.with_suffix(".tiles.txt")
        listing = "".join(f"{p.name}\n" for p in tiles)
        if not tiles:
            logger.warning(f"{year}: no tiles on disk; VRT not built")
            results[year] = "no-tiles"
            continue
        if (
            not rebuild
            and vrt_path.exists()
            and listing_path.exists()
            and listing_path.read_text() == listing
        ):
            results[year] = "up-to-date"
            logger.info(f"{year}: VRT {vrt_path.name} up to date ({len(tiles)} tiles)")
            continue
        used = build_vrt(tiles, vrt_path, builder=builder)
        listing_path.write_text(listing)
        results[year] = f"built ({used}, {len(tiles)} tiles)"
        logger.info(f"{year}: VRT {vrt_path.name} {results[year]}")
    return results


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point. Returns a process exit code (non-zero if verification fails)."""
    parser = argparse.ArgumentParser(description="Download GWL_FCS30D tiles and build per-year VRTs (D4).")
    parser.add_argument("--config", default="config.yaml", help="Path to config file")
    parser.add_argument("--years", type=int, nargs="+", default=None, help="Years to process (default: config)")
    parser.add_argument(
        "--bbox", type=float, nargs=4, metavar=("MINX", "MINY", "MAXX", "MAXY"), default=None,
        help="Only tiles whose nominal 5-degree cell intersects this bbox (default: config tile_filter_bbox)",
    )
    parser.add_argument("--concurrency", type=int, default=None, help="Download threads (default: config or 16)")
    parser.add_argument("--refresh-index", action="store_true", help="Re-download items.parquet")
    parser.add_argument("--skip-download", action="store_true", help="Do not download; verify and build VRTs only")
    parser.add_argument("--verify-only", action="store_true", help="Only verify local tiles; no download, no VRT")
    parser.add_argument("--checksum", action="store_true", help="Also verify SHA-256 against the index (slow)")
    parser.add_argument("--rebuild-vrt", action="store_true", help="Force rebuilding the per-year VRTs")
    parser.add_argument("--vrt-builder", choices=["auto", "gdal", "python"], default="auto")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    setup_logging(config)
    settings = get_gwl_settings(config)
    years = sorted(args.years) if args.years else settings["years"]
    bbox = args.bbox if args.bbox is not None else settings["bbox"]
    concurrency = args.concurrency or settings["concurrency"]
    gwl_dir: Path = settings["gwl_dir"]

    bad_years = [y for y in years if y not in ALL_YEARS]
    if bad_years:
        raise SystemExit(f"GWL_FCS30D covers 2000-2022 only; invalid years: {bad_years}")

    logger.info("=" * 80)
    logger.info("GWL_FCS30D PREPARATION (download, verify, per-year VRT; D4)")
    logger.info("=" * 80)
    logger.info(f"Target dir: {gwl_dir}")
    logger.info(f"Years: {years[0]}..{years[-1]} ({len(years)})" + (f"; bbox={list(bbox)}" if bbox else ""))

    s3_client = get_s3_client(settings["region"], concurrency)
    index_path = fetch_index(settings, s3_client, refresh=args.refresh_index)
    items = load_index(index_path, settings["bucket"])
    selected = select_items(items, years, bbox)
    per_year = pd.Series([it.year for it in selected]).value_counts().sort_index()
    logger.info(f"Selected {len(selected)} tile-years from index ({per_year.to_dict()})")
    if not selected:
        logger.warning("Nothing selected; check --years / --bbox")
        return 1

    if not (args.verify_only or args.skip_download):
        result = download_items(
            selected, gwl_dir, s3_client, settings["bucket"], concurrency, settings["max_retries"]
        )
        logger.info(
            f"Download finished: downloaded={result['downloaded']} skipped={result['skipped']} "
            f"failed={result['failed']} ({format_bytes(result['bytes'])})"
        )

    report = verify_items(selected, gwl_dir, checksum=args.checksum)
    n_problems = sum(len(r["missing"]) + len(r["bad"]) for r in report.values())

    if not args.verify_only:
        build_year_vrts(gwl_dir, years, rebuild=args.rebuild_vrt, builder=args.vrt_builder)
        if settings["build_cog"]:
            # D4: COGs are only built after an orchestrator decision based on the benchmark.
            logger.warning("gwl_fcs30d.build_cog=true but per-year COG building is not implemented (D4).")

    if n_problems:
        logger.error(f"Verification found {n_problems} missing/bad tiles. Re-run to resume.")
        return 2
    logger.info("GWL_FCS30D preparation complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
