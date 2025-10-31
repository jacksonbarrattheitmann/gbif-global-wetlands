"""
Wetland Tile Preparation Script

This script downloads all wetland raster tiles, builds a mosaic VRT, and
converts the mosaic into a Cloud Optimized GeoTIFF (COG) that can be sampled
efficiently during GBIF processing.
"""

import argparse
import gc
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple
import xml.etree.ElementTree as ET

import psutil
from loguru import logger

from utils import (
    download_from_s3,
    ensure_directory,
    ensure_parent_directory,
    get_s3_client,
    get_wetland_tile_list,
    load_config,
    s3_object_exists,
    setup_logging,
    upload_to_s3,
    validate_config,
    build_s3_path,
)


def log_memory_usage(prefix: str = "") -> None:
    """Log current and system memory usage."""
    process = psutil.Process(os.getpid())
    mem_info = process.memory_info()
    mem_mb = mem_info.rss / 1024 / 1024
    mem_percent = process.memory_percent()

    vm = psutil.virtual_memory()
    system_used_gb = vm.used / 1024 / 1024 / 1024
    system_total_gb = vm.total / 1024 / 1024 / 1024
    system_percent = vm.percent

    message = (
        f"Memory - Process: {mem_mb:.1f} MB ({mem_percent:.1f}%), "
        f"System: {system_used_gb:.1f}/{system_total_gb:.1f} GB ({system_percent:.1f}%)"
    )
    logger.info(f"{prefix} {message}".strip())


def _relative_tile_path(tile_key: str, base_prefix: str) -> Path:
    """Return the relative path for a tile key under the wetlands prefix."""
    if tile_key.startswith(base_prefix):
        relative = tile_key[len(base_prefix) :]
    else:
        relative = tile_key
    return Path(relative)


def download_tile(
    bucket: str,
    tile_key: str,
    base_prefix: str,
    local_tile_dir: Path,
    s3_client,
    skip_existing: bool = True,
) -> Tuple[str, bool]:
    """
    Download a single wetland tile.

    Returns:
        Tuple[str, bool]: (local_path, skipped_flag)
    """
    relative_path = _relative_tile_path(tile_key, base_prefix)
    local_path = local_tile_dir / relative_path
    ensure_parent_directory(local_path)

    if skip_existing and local_path.exists():
        return str(local_path), True

    download_from_s3(bucket, tile_key, str(local_path), s3_client=s3_client, verbose=False)
    return str(local_path), False


def download_wetland_tiles(config: Dict[str, Any], tile_keys: List[str]) -> List[str]:
    """
    Download all wetland tiles locally (with optional skipping of existing files).

    Returns:
        List of local tile paths.
    """
    bucket = config['s3']['bucket']
    base_prefix = config['s3']['wetland_tiles_raw']
    local_tile_dir = ensure_directory(config['local_storage']['wetlands_tile_dir'])
    max_workers = config['wetlands']['download']['max_workers']
    skip_existing = config['wetlands']['download'].get('skip_existing', True)

    s3_client = get_s3_client(config['s3']['region'])

    logger.info(f"Downloading {len(tile_keys)} wetland tiles to {local_tile_dir}")
    logger.info(f"Using up to {max_workers} download workers (skip_existing={skip_existing})")

    futures = {}
    downloaded_paths: List[str] = []
    skipped = 0
    completed = 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for tile_key in tile_keys:
            future = executor.submit(
                download_tile,
                bucket,
                tile_key,
                base_prefix,
                local_tile_dir,
                s3_client,
                skip_existing,
            )
            futures[future] = tile_key

        for future in as_completed(futures):
            tile_key = futures[future]
            try:
                local_path, was_skipped = future.result()
                downloaded_paths.append(local_path)
                skipped += int(was_skipped)
            except Exception as exc:
                logger.error(f"Failed to download {tile_key}: {exc}")
                raise
            finally:
                completed += 1
                if completed % 25 == 0 or completed == len(tile_keys):
                    logger.info(
                        f"Download progress: {completed}/{len(tile_keys)} "
                        f"(skipped {skipped})"
                    )
                    log_memory_usage("[Download]")

    logger.info(f"Tile download complete. {len(downloaded_paths)} files available locally.")
    return downloaded_paths


def write_file_list(file_paths: Iterable[str], destination: Path) -> None:
    """Write a list of paths to a file for gdalbuildvrt."""
    ensure_parent_directory(destination)
    with destination.open('w') as fh:
        for path in file_paths:
            fh.write(f"{path}\n")


def _enable_skip_non_contributing_sources(vrt_path: Path) -> None:
    """Ensure SkipNonContributingSources=true for every band in the VRT."""
    try:
        tree = ET.parse(vrt_path)
        root = tree.getroot()
        modified = False

        for band in root.findall("VRTRasterBand"):
            skip_elem = band.find("SkipNonContributingSources")
            if skip_elem is None:
                skip_elem = ET.SubElement(band, "SkipNonContributingSources")
                skip_elem.text = "true"
                modified = True
            elif skip_elem.text != "true":
                skip_elem.text = "true"
                modified = True

        if modified:
            tree.write(vrt_path, encoding="UTF-8", xml_declaration=True)
    except Exception as exc:
        logger.warning(f"Could not update SkipNonContributingSources in {vrt_path}: {exc}")


def build_vrt(file_list_path: Path, vrt_path: Path) -> None:
    """Build a VRT mosaic from a list of wetland tiles."""
    cmd = [
        "gdalbuildvrt",
        "-input_file_list",
        str(file_list_path),
        str(vrt_path),
    ]
    logger.info("Building VRT mosaic with gdalbuildvrt")
    logger.debug(f"Running command: {' '.join(cmd)}")

    try:
        subprocess.run(cmd, check=True)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "gdalbuildvrt command not found. Please ensure GDAL utilities are installed "
            "in the runtime environment."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"gdalbuildvrt failed with exit code {exc.returncode}") from exc

    _enable_skip_non_contributing_sources(vrt_path)


def create_cog_from_vrt(config: Dict[str, Any], vrt_path: Path, cog_path: Path) -> None:
    """Convert the VRT mosaic into a Cloud Optimized GeoTIFF."""
    cog_config = config['wetlands']['cog']
    blocksize = cog_config.get('blocksize', 512)
    threads = max(1, (os.cpu_count() or 2) - 1)

    ensure_parent_directory(cog_path)

    cmd = [
        "gdal_translate",
        "-of",
        "COG",
        "-co",
        f"BLOCKSIZE={blocksize}",
        "-co",
        "BIGTIFF=YES",
        "-co",
        "RESAMPLING=NEAREST",
        "-co",
        "COMPRESS=DEFLATE",
        "-co",
        f"NUM_THREADS={threads}",
    ]

    cmd.extend([str(vrt_path), str(cog_path)])

    env = os.environ.copy()
    performance_cfg = config.get('performance', {})
    translate_cache_gb = performance_cfg.get('wetlands_cog_translate_cache_gb')
    if translate_cache_gb is not None:
        try:
            cache_mb = int(float(translate_cache_gb) * 1024)
            if cache_mb > 0:
                env['GDAL_CACHEMAX'] = str(cache_mb)
                logger.info(
                    f"Setting GDAL_CACHEMAX={cache_mb} MB for gdal_translate"
                )
            else:
                logger.warning(
                    "Configured wetlands_cog_translate_cache_gb is non-positive. "
                    "Leaving GDAL cache at default for gdal_translate."
                )
        except (TypeError, ValueError):
            logger.warning(
                "Invalid wetlands_cog_translate_cache_gb value provided. "
                "Leaving GDAL cache at default for gdal_translate."
            )

    logger.info("Translating VRT into Cloud Optimized GeoTIFF")
    logger.debug(f"Running command: {' '.join(cmd)}")

    try:
        subprocess.run(cmd, check=True, env=env)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "gdal_translate command not found. Please ensure GDAL utilities are installed "
            "in the runtime environment."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"gdal_translate failed with exit code {exc.returncode}") from exc


def upload_cog_to_s3(config: Dict[str, Any], cog_path: Path) -> str:
    """Upload the local COG to the configured S3 bucket."""
    bucket = config['s3']['bucket']
    s3_prefix = config['s3']['wetland_cog']
    filename = config['wetlands']['cog']['filename']

    if not s3_prefix.endswith('/'):
        s3_prefix = f"{s3_prefix}/"

    s3_key = f"{s3_prefix}{filename}"
    s3_client = get_s3_client(config['s3']['region'])

    upload_to_s3(str(cog_path), bucket, s3_key, s3_client=s3_client)
    return build_s3_path(bucket, s3_key)


def main(config_path: str = "config.yaml") -> None:
    """Orchestrate wetland tile download and COG generation."""
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)

    logger.info("=" * 80)
    logger.info("WETLAND TILE PREPARATION (COG BUILD)")
    logger.info("=" * 80)

    log_memory_usage("[Start]")

    tile_keys = get_wetland_tile_list(config)
    if not tile_keys:
        logger.error("No wetland tiles found in the configured S3 path.")
        raise SystemExit(1)

    logger.info(f"Identified {len(tile_keys)} wetland tiles to stage locally.")

    local_cog_path = Path(config['local_storage']['wetlands_cog_path'])
    local_vrt_path = Path(config['local_storage']['wetlands_vrt_path'])
    temp_dir = ensure_directory(config['local_storage']['temp_dir'])
    file_list_path = temp_dir / "wetland_tile_list.txt"

    rebuild = config['processing']['wetlands_cog'].get('rebuild', False)
    s3_client = get_s3_client(config['s3']['region'])
    bucket = config['s3']['bucket']
    s3_prefix = config['s3']['wetland_cog']
    if not s3_prefix.endswith('/'):
        s3_prefix = f"{s3_prefix}/"
    cog_s3_key = f"{s3_prefix}{config['wetlands']['cog']['filename']}"

    s3_cog_exists = s3_object_exists(bucket, cog_s3_key, s3_client=s3_client)
    local_cog_exists = local_cog_path.exists()

    logger.info(
        f"Existing artefacts - local: {local_cog_exists}, s3: {s3_cog_exists}, rebuild flag: {rebuild}"
    )

    # Download tiles regardless; they are needed for rebuilds and future updates.
    local_tile_paths = download_wetland_tiles(config, tile_keys)
    write_file_list(local_tile_paths, file_list_path)

    if rebuild or not local_vrt_path.exists():
        build_vrt(file_list_path, local_vrt_path)
    else:
        logger.info("VRT already exists locally and rebuild=False; skipping VRT rebuild.")

    if rebuild or not local_cog_exists:
        create_cog_from_vrt(config, local_vrt_path, local_cog_path)
    else:
        logger.info("Local COG already exists and rebuild=False; skipping COG generation.")

    log_memory_usage("[After COG]")

    if rebuild or not s3_cog_exists:
        s3_path = upload_cog_to_s3(config, local_cog_path)
        logger.info(f"Uploaded wetlands COG to {s3_path}")
    else:
        logger.info("S3 COG already exists and rebuild=False; skipping upload.")

    file_size_mb = local_cog_path.stat().st_size / (1024 * 1024)
    logger.info(f"Local COG size: {file_size_mb:.2f} MB at {local_cog_path}")

    gc.collect()
    log_memory_usage("[Complete]")

    logger.info("=" * 80)
    logger.info("WETLAND TILE PREPARATION COMPLETE")
    logger.info("=" * 80)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prepare wetlands Cloud Optimized GeoTIFF.")
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file (default: config.yaml)",
    )
    args = parser.parse_args()
    main(args.config)
