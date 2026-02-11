"""
Raster-only wetland pixel count pipeline.

Counts wetland pixels (classes 180-187) by ecoregion and writes a local CSV.
"""

import argparse
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd
import rasterio
from rasterio.vrt import WarpedVRT
from rasterio.enums import Resampling
from loguru import logger

from utils import ensure_directory, load_config, setup_logging, validate_config


def get_target_wetland_classes(config: Dict[str, Any]) -> List[int]:
    """
    Return wetland classes to count.
    """
    classes = sorted(int(value) for value in config['wetlands']['wetland_classes'].keys())
    return [value for value in classes if value != 0]


def _apply_nodata_fallback(values: np.ndarray, nodata: float | int | None, fallback: int) -> np.ndarray:
    """
    Replace nodata/NaN values with fallback and return int64 values.
    """
    output = values
    if nodata is not None:
        if isinstance(nodata, float) and np.isnan(nodata):
            output = np.where(np.isnan(output), fallback, output)
        else:
            output = np.where(output == nodata, fallback, output)
    output = np.where(np.isnan(output), fallback, output)
    return output.astype(np.int64, copy=False)


def count_wetland_pixels_by_ecoregion(
    config: Dict[str, Any],
    max_windows: int | None = None,
) -> pd.DataFrame:
    """
    Count wetland pixels by ecoregion from local raster products.
    """
    wetlands_path = Path(config['local_storage']['wetlands_cog_path'])
    ecoregion_path = Path(config['local_storage']['ecoregion_cog_path'])
    eco_fallback = int(config['ecoregion'].get('fallback_value', -1))

    if not wetlands_path.exists():
        raise FileNotFoundError(
            f"Wetlands COG not found at {wetlands_path}. "
            "Run prepare_wetlands_cog.py or sync the data directory."
        )
    if not ecoregion_path.exists():
        raise FileNotFoundError(
            f"Ecoregion COG not found at {ecoregion_path}. "
            "Sync the data directory before running this script."
        )

    wetland_classes = get_target_wetland_classes(config)
    if not wetland_classes:
        raise ValueError("No wetland classes configured for pixel counting.")

    class_idx = {value: idx for idx, value in enumerate(wetland_classes)}
    class_values = np.array(wetland_classes, dtype=np.int32)
    counts_by_ecoregion: Dict[int, np.ndarray] = {}

    logger.info(
        f"Counting wetland classes {wetland_classes} using "
        f"{wetlands_path.name} and {ecoregion_path.name}"
    )
    if max_windows is not None:
        logger.info(f"Window processing limit enabled: first {max_windows} raster windows")

    with rasterio.open(wetlands_path) as wetland_ds, rasterio.open(ecoregion_path) as ecoregion_ds:
        with WarpedVRT(
            ecoregion_ds,
            crs=wetland_ds.crs,
            transform=wetland_ds.transform,
            width=wetland_ds.width,
            height=wetland_ds.height,
            resampling=Resampling.nearest,
        ) as ecoregion_vrt:
            for window_idx, (_, window) in enumerate(wetland_ds.block_windows(1), start=1):
                if max_windows is not None and window_idx > max_windows:
                    logger.info(f"Reached max_windows={max_windows}. Stopping early.")
                    break

                wetland_arr = wetland_ds.read(1, window=window)
                mask = np.isin(wetland_arr, class_values)
                if not np.any(mask):
                    continue

                ecoregion_arr = ecoregion_vrt.read(1, window=window)
                wetland_values = wetland_arr[mask].astype(np.int32, copy=False)
                ecoregion_values = _apply_nodata_fallback(
                    ecoregion_arr[mask],
                    ecoregion_vrt.nodata,
                    eco_fallback,
                )

                pairs = np.column_stack((ecoregion_values, wetland_values))
                unique_pairs, pair_counts = np.unique(pairs, axis=0, return_counts=True)

                for (ecoregion_value, wetland_class), count in zip(unique_pairs, pair_counts):
                    ecoregion_key = int(ecoregion_value)
                    if ecoregion_key not in counts_by_ecoregion:
                        counts_by_ecoregion[ecoregion_key] = np.zeros(len(wetland_classes), dtype=np.int64)
                    counts_by_ecoregion[ecoregion_key][class_idx[int(wetland_class)]] += int(count)

                if window_idx % 1000 == 0:
                    logger.info(f"Processed {window_idx:,} raster windows")

    rows = []
    for ecoregion_value in sorted(counts_by_ecoregion):
        class_counts = counts_by_ecoregion[ecoregion_value]
        row = {'ecoregion': int(ecoregion_value)}
        for idx, wetland_class in enumerate(wetland_classes):
            row[f'class_{wetland_class}'] = int(class_counts[idx])
        row['total_wetland_pixels'] = int(class_counts.sum())
        rows.append(row)

    columns = ['ecoregion'] + [f'class_{cls}' for cls in wetland_classes] + ['total_wetland_pixels']
    return pd.DataFrame(rows, columns=columns)


def save_counts(config: Dict[str, Any], counts_df: pd.DataFrame) -> Path:
    """
    Save wetland pixel counts to local outputs directory.
    """
    output_dir = ensure_directory(config['local_storage']['output_dir'])
    filename = config['outputs'].get('wetland_pixel_count_file', 'wetland_pixel_count.csv')
    output_path = output_dir / filename
    counts_df.to_csv(output_path, index=False)
    return output_path


def main(config_path: str = "config.yaml", max_windows: int | None = None) -> None:
    """
    Run raster-only wetland pixel count analysis.
    """
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)

    logger.info("=" * 80)
    logger.info("WETLAND PIXEL COUNTS BY ECOREGION")
    logger.info("=" * 80)

    if max_windows is not None and max_windows <= 0:
        raise ValueError("max_windows must be a positive integer when provided.")

    counts_df = count_wetland_pixels_by_ecoregion(config, max_windows=max_windows)
    output_path = save_counts(config, counts_df)

    logger.info(f"Wetland pixel counts saved locally at {output_path}")
    logger.info(f"Rows written: {len(counts_df):,}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Count wetland pixels (classes 180-187) by ecoregion."
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file (default: config.yaml)",
    )
    parser.add_argument(
        "--max-windows",
        type=int,
        default=None,
        help="Optional cap on number of raster windows to process (smoke-test helper).",
    )
    args = parser.parse_args()
    main(args.config, max_windows=args.max_windows)
