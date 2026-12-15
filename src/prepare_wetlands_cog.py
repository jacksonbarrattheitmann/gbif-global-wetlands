"""
Wetland Tile Preparation Script

This script stages local wetland raster tiles, builds a mosaic VRT, and
converts the mosaic into a Cloud Optimized GeoTIFF (COG) that can be sampled
efficiently during GBIF processing.
"""

import argparse
import gc
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable
import xml.etree.ElementTree as ET

import psutil
from loguru import logger

from utils import (
    ensure_directory,
    ensure_parent_directory,
    get_wetland_tile_list,
    load_config,
    setup_logging,
    validate_config,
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
    compression = str(cog_config.get('compression', 'DEFLATE'))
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
        f"COMPRESS={compression}",
        "-co",
        f"NUM_THREADS={threads}",
    ]
    # No -a_nodata / -ot: the COG keeps the source tiles' uint8 type and has NO nodata value
    # (0 = non-wetland, ocean and no-tile areas), matching the existing wetlands_global_cog.tif.
    # Coverage (mapped vs unmapped) is decided from the tile footprints instead (D14).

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


def main(config_path: str = "config.yaml") -> None:
    """Orchestrate local wetland tile mosaic and COG generation."""
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)

    logger.info("=" * 80)
    logger.info("WETLAND TILE PREPARATION (COG BUILD)")
    logger.info("=" * 80)

    log_memory_usage("[Start]")

    local_cog_path = Path(config['local_storage']['wetlands_cog_path'])
    local_vrt_path = Path(config['local_storage']['wetlands_vrt_path'])
    temp_dir = ensure_directory(config['local_storage']['temp_dir'])
    file_list_path = temp_dir / "wetland_tile_list.txt"

    rebuild = config['processing']['wetlands_cog'].get('rebuild', False)
    local_cog_exists = local_cog_path.exists()

    logger.info(f"Existing local COG: {local_cog_exists}, rebuild flag: {rebuild}")

    if not rebuild and local_cog_exists:
        logger.info("Local wetlands COG already exists and rebuild=False; skipping COG generation.")
        file_size_mb = local_cog_path.stat().st_size / (1024 * 1024)
        logger.info(f"Local COG size: {file_size_mb:.2f} MB at {local_cog_path}")
        logger.info("=" * 80)
        logger.info("WETLAND TILE PREPARATION COMPLETE")
        logger.info("=" * 80)
        return

    tile_paths = get_wetland_tile_list(config)
    if not tile_paths:
        logger.error("No wetland tiles found in the configured local path.")
        raise SystemExit(1)

    logger.info(f"Identified {len(tile_paths)} wetland tiles for COG generation.")
    write_file_list(tile_paths, file_list_path)

    if rebuild or not local_vrt_path.exists():
        build_vrt(file_list_path, local_vrt_path)
    else:
        logger.info("VRT already exists locally and rebuild=False; skipping VRT rebuild.")

    if rebuild or not local_cog_exists:
        create_cog_from_vrt(config, local_vrt_path, local_cog_path)
    else:
        logger.info("Local COG already exists and rebuild=False; skipping COG generation.")

    log_memory_usage("[After COG]")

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
