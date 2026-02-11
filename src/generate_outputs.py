"""
Final Aggregation Script

Aggregates per-partition species summaries into yearly global summary files.
"""

import argparse
import gc
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
import psutil
from loguru import logger

from utils import (
    ensure_directory,
    load_config,
    setup_logging,
    validate_config,
)


NUMERIC_PREFIX = "class_"


def log_memory_usage(prefix: str = "") -> None:
    """Log current and system memory usage for diagnostics."""
    process = psutil.Process()
    mem_info = process.memory_info()
    mem_mb = mem_info.rss / 1024 / 1024
    mem_percent = process.memory_percent()

    vm = psutil.virtual_memory()
    system_used_gb = vm.used / 1024 / 1024 / 1024
    system_total_gb = vm.total / 1024 / 1024 / 1024
    system_percent = vm.percent

    msg = (
        f"Memory - Process: {mem_mb:.1f} MB ({mem_percent:.1f}%), "
        f"System: {system_used_gb:.1f}/{system_total_gb:.1f} GB ({system_percent:.1f}%)"
    )
    logger.info(f"{prefix} {msg}".strip())


def list_partition_summaries(config: Dict[str, Any]) -> List[str]:
    """List local partition summary files."""
    fmt = config['outputs']['partition_summary_format']
    summary_dir = Path(config['local_storage']['gbif_summary_dir'])
    files = [str(path) for path in sorted(summary_dir.glob(f"*.{fmt}"))]
    files.sort()
    logger.info(f"Discovered {len(files)} partition summary files.")
    return files


def load_partition_dataframe(
    config: Dict[str, Any],
    local_summary_path: str,
) -> pd.DataFrame:
    """Load a partition summary dataframe from local storage."""
    fmt = config['outputs']['partition_summary_format']
    local_path = Path(local_summary_path)
    if not local_path.exists():
        raise FileNotFoundError(f"Partition summary not found: {local_path}")

    logger.debug(f"Loading local summary {local_path}")
    if fmt == 'parquet':
        return pd.read_parquet(local_path)
    if fmt == 'csv':
        return pd.read_csv(local_path)
    raise ValueError(f"Unsupported partition summary format: {fmt}")


def aggregate_chunk(df: pd.DataFrame, group_cols: List[str], numeric_cols: List[str]) -> pd.DataFrame:
    """Aggregate a dataframe chunk by species and ecoregion."""
    aggregated = df.groupby(group_cols, as_index=False)[numeric_cols].sum()
    aggregated[numeric_cols] = aggregated[numeric_cols].fillna(0).astype(np.int64)
    return aggregated


def combine_aggregates(current: pd.DataFrame, new_chunk: pd.DataFrame, group_cols: List[str], numeric_cols: List[str]) -> pd.DataFrame:
    """Combine two aggregated dataframes safely."""
    if current is None:
        return new_chunk

    combined = pd.concat([current, new_chunk], ignore_index=True)
    return aggregate_chunk(combined, group_cols, numeric_cols)


def finalise_summary(summary: pd.DataFrame, numeric_cols: List[str]) -> pd.DataFrame:
    """Compute derived metrics for the final summary."""
    wetland_cols = [col for col in numeric_cols if col != f"{NUMERIC_PREFIX}0"]
    if wetland_cols:
        summary['wetland_observations'] = summary[wetland_cols].sum(axis=1).astype(np.int64)
    else:
        summary['wetland_observations'] = 0

    summary['total_observations'] = summary[numeric_cols].sum(axis=1).astype(np.int64)
    nonzero_mask = summary['total_observations'] > 0
    summary['wetland_fraction'] = 0.0
    summary.loc[nonzero_mask, 'wetland_fraction'] = (
        summary.loc[nonzero_mask, 'wetland_observations'] / summary.loc[nonzero_mask, 'total_observations']
    )

    return summary


def _yearly_filename(base_filename: str, year: int, fmt: str) -> str:
    """Build output filename with year suffix."""
    base_path = Path(base_filename)
    if base_path.suffix:
        return f"{base_path.stem}_{year}{base_path.suffix}"
    return f"{base_filename}_{year}.{fmt}"


def save_yearly_summaries(config: Dict[str, Any], summary: pd.DataFrame) -> List[Path]:
    """Save one final summary file per year locally."""
    local_base = ensure_directory(config['local_storage']['output_dir'])
    base_filename = config['outputs']['final_species_summary']
    fmt = config['outputs']['final_format']
    compression = config['outputs'].get('final_compression')

    saved_paths: List[Path] = []
    years = sorted(summary['year'].dropna().astype(np.int32).unique().tolist())
    for year in years:
        year_df = summary[summary['year'] == year].copy()
        year_df = year_df.sort_values(['species', 'ecoregion']).reset_index(drop=True)
        filename = _yearly_filename(base_filename, int(year), fmt)
        local_path = Path(local_base) / filename

        if fmt == 'csv':
            year_df.to_csv(local_path, index=False, compression=compression)
        elif fmt == 'parquet':
            year_df.to_parquet(local_path, index=False, compression=compression or 'snappy')
        else:
            raise ValueError(f"Unsupported final output format: {fmt}")

        saved_paths.append(local_path)

    return saved_paths


def aggregate_partitions(config: Dict[str, Any]) -> Tuple[pd.DataFrame, List[str]]:
    """Aggregate all partition summaries into a single dataframe."""
    partition_files = list_partition_summaries(config)
    if not partition_files:
        logger.error("No partition summary files found. Run process_gbif.py first.")
        raise SystemExit(1)

    # Infer taxonomy and numeric columns from the first file
    first_df = load_partition_dataframe(config, partition_files[0])
    group_cols = ['species', 'ecoregion', 'year']
    missing_group_cols = [col for col in group_cols if col not in first_df.columns]
    if missing_group_cols:
        raise ValueError(
            f"Partition summary is missing required columns: {', '.join(missing_group_cols)}"
        )

    numeric_cols = sorted([col for col in first_df.columns if col.startswith(NUMERIC_PREFIX)])
    if not numeric_cols:
        raise ValueError("No wetland class columns found in partition summary files.")

    aggregated: pd.DataFrame | None = None
    chunk_size = config['processing']['aggregation']['chunk_size']

    for start in range(0, len(partition_files), chunk_size):
        chunk_keys = partition_files[start:start + chunk_size]
        chunk_frames = []
        for key in chunk_keys:
            df = load_partition_dataframe(config, key)
            missing_numeric = [col for col in numeric_cols if col not in df.columns]
            for col in missing_numeric:
                df[col] = 0
            df = df[group_cols + numeric_cols].copy()
            df['ecoregion'] = df['ecoregion'].astype(np.int64)
            df['year'] = pd.to_numeric(df['year'], errors='coerce')
            df = df[df['year'].notna()].copy()
            df['year'] = df['year'].astype(np.int32)
            df[numeric_cols] = df[numeric_cols].fillna(0).astype(np.int64)
            chunk_frames.append(df)

        chunk_df = pd.concat(chunk_frames, ignore_index=True)
        chunk_agg = aggregate_chunk(chunk_df, group_cols, numeric_cols)

        aggregated = combine_aggregates(aggregated, chunk_agg, group_cols, numeric_cols)

        del chunk_frames
        del chunk_df
        del chunk_agg
        gc.collect()
        log_memory_usage(f"[Chunk {start // chunk_size + 1}]")

    if aggregated is None:
        logger.error("Aggregation produced no data.")
        raise SystemExit(1)

    aggregated['ecoregion'] = aggregated['ecoregion'].astype(np.int64)
    aggregated['year'] = aggregated['year'].astype(np.int32)
    aggregated = finalise_summary(aggregated, numeric_cols)
    aggregated = aggregated.sort_values(['year', 'species', 'ecoregion']).reset_index(drop=True)

    return aggregated, numeric_cols


def main(config_path: str = "config.yaml") -> None:
    """Aggregate per-partition species summaries into yearly global summaries."""
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)

    logger.info("=" * 80)
    logger.info("FINAL SPECIES SUMMARY AGGREGATION")
    logger.info("=" * 80)

    summary_df, numeric_cols = aggregate_partitions(config)
    local_paths = save_yearly_summaries(config, summary_df)

    logger.info(f"Saved {len(local_paths)} yearly summary files under {config['local_storage']['output_dir']}")
    logger.info(f"Summary rows: {len(summary_df)}, numeric columns: {numeric_cols}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Aggregate partition summaries into final output.")
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file (default: config.yaml)",
    )
    args = parser.parse_args()
    main(args.config)
