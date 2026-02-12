"""
Wetland Sensitivity Proximity COG Preparation

Builds a reusable pixel-distance proximity raster (as a COG) from the wetlands
COG, where values represent pixel distance to the nearest wetland class.
"""

import argparse
import gc
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import psutil
from loguru import logger

from utils import (
    ensure_directory,
    ensure_parent_directory,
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


def _get_buffer_pixels(config: Dict[str, Any]) -> List[int]:
    """Return sorted unique sensitivity buffer distances in pixels."""
    sensitivity_cfg = config.get('sensitivity', {})
    values = sensitivity_cfg.get('buffer_pixels', [1, 3])
    parsed = sorted({int(value) for value in values})
    if not parsed:
        raise ValueError("sensitivity.buffer_pixels must contain at least one positive integer")
    return parsed


def _ensure_wetlands_cog(config: Dict[str, Any]) -> Path:
    """Ensure the base wetlands COG exists locally."""
    cog_path = Path(config['local_storage']['wetlands_cog_path'])
    if cog_path.exists():
        return cog_path
    raise FileNotFoundError(
        f"Wetlands COG not found at {cog_path}. "
        "Run prepare_wetlands_cog.py or sync the data directory first."
    )


def build_distance_raster(
    config: Dict[str, Any],
    wetlands_cog_path: Path,
    proximity_tif_path: Path,
) -> None:
    """
    Build temporary GeoTIFF where values are pixel distance to nearest wetland class.
    """
    wetland_classes = sorted(
        int(value)
        for value in config['wetlands']['wetland_classes'].keys()
        if int(value) != 0
    )
    if not wetland_classes:
        raise ValueError("No wetland classes available for sensitivity proximity processing.")

    max_distance = max(_get_buffer_pixels(config))
    sensitivity_cfg = config.get('sensitivity', {})
    nodata = int(sensitivity_cfg.get('proximity_nodata_value', 255))
    class_values_arg = ",".join(str(value) for value in wetland_classes)

    ensure_parent_directory(proximity_tif_path)
    cmd = [
        "gdal_proximity.py",
        str(wetlands_cog_path),
        str(proximity_tif_path),
        "-values",
        class_values_arg,
        "-distunits",
        "PIXEL",
        "-maxdist",
        str(max_distance),
        "-nodata",
        str(nodata),
        "-ot",
        "Byte",
    ]

    logger.info(
        "Building wetland proximity raster "
        f"(max_distance={max_distance}px, wetland_classes={wetland_classes})"
    )
    logger.debug(f"Running command: {' '.join(cmd)}")

    try:
        subprocess.run(cmd, check=True)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "gdal_proximity.py command not found. Please ensure GDAL utilities are installed "
            "in the runtime environment."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"gdal_proximity.py failed with exit code {exc.returncode}") from exc


def create_proximity_cog(
    config: Dict[str, Any],
    proximity_tif_path: Path,
    proximity_cog_path: Path,
) -> None:
    """Convert temporary proximity GeoTIFF into a Cloud Optimized GeoTIFF."""
    blocksize = config['wetlands']['cog'].get('blocksize', 512)
    threads = max(1, (os.cpu_count() or 2) - 1)

    ensure_parent_directory(proximity_cog_path)
    cmd = [
        "gdal_translate",
        "-of",
        "COG",
        "-co",
        f"BLOCKSIZE={blocksize}",
        "-co",
        "BIGTIFF=IF_SAFER",
        "-co",
        "RESAMPLING=NEAREST",
        "-co",
        "COMPRESS=DEFLATE",
        "-co",
        f"NUM_THREADS={threads}",
        str(proximity_tif_path),
        str(proximity_cog_path),
    ]

    env = os.environ.copy()
    performance_cfg = config.get('performance', {})
    translate_cache_gb = performance_cfg.get('wetlands_cog_translate_cache_gb')
    if translate_cache_gb is not None:
        try:
            cache_mb = int(float(translate_cache_gb) * 1024)
            if cache_mb > 0:
                env['GDAL_CACHEMAX'] = str(cache_mb)
                logger.info(f"Setting GDAL_CACHEMAX={cache_mb} MB for sensitivity gdal_translate")
        except (TypeError, ValueError):
            logger.warning(
                "Invalid wetlands_cog_translate_cache_gb value provided. "
                "Leaving GDAL cache at default for sensitivity gdal_translate."
            )

    logger.info("Translating wetland proximity raster into Cloud Optimized GeoTIFF")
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
    """Prepare local wetland sensitivity proximity COG."""
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)

    logger.info("=" * 80)
    logger.info("WETLAND SENSITIVITY PROXIMITY COG PREPARATION")
    logger.info("=" * 80)

    sensitivity_cfg = config.get('sensitivity', {})
    if not sensitivity_cfg.get('enabled', True):
        logger.info("Sensitivity analysis disabled in config; skipping sensitivity COG preparation.")
        return

    log_memory_usage("[Start]")

    wetlands_cog_path = _ensure_wetlands_cog(config)
    proximity_cog_path = Path(config['local_storage']['wetland_sensitivity_proximity_cog_path'])
    tmp_dir = ensure_directory(config['local_storage']['temp_dir'])
    temp_proximity_path = tmp_dir / "wetlands_sensitivity_proximity_px_tmp.tif"

    rebuild = config.get('processing', {}).get('wetland_sensitivity_cog', {}).get('rebuild', False)
    if not rebuild and proximity_cog_path.exists():
        file_size_mb = proximity_cog_path.stat().st_size / (1024 * 1024)
        logger.info(
            "Sensitivity proximity COG already exists and rebuild=False; "
            f"skipping build ({file_size_mb:.2f} MB at {proximity_cog_path})."
        )
        return

    try:
        build_distance_raster(config, wetlands_cog_path, temp_proximity_path)
        create_proximity_cog(config, temp_proximity_path, proximity_cog_path)
    finally:
        if temp_proximity_path.exists():
            temp_proximity_path.unlink()

    gc.collect()
    log_memory_usage("[Complete]")

    file_size_mb = proximity_cog_path.stat().st_size / (1024 * 1024)
    logger.info(
        f"Sensitivity proximity COG ready: {proximity_cog_path} "
        f"({file_size_mb:.2f} MB)"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Prepare wetland sensitivity proximity Cloud Optimized GeoTIFF."
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file (default: config.yaml)",
    )
    args = parser.parse_args()
    main(args.config)
