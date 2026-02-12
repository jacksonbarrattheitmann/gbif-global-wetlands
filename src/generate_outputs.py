"""
Final Aggregation Script

Aggregates:
1. Main per-partition species wetland-class summaries into yearly output files.
2. Sensitivity per-partition summaries into one cross-year CSV.
"""

import argparse
import gc
import os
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


def _resolve_output_behavior(
    config: Dict[str, Any],
    config_key: str,
    env_var: str,
    default: str = "overwrite",
) -> str:
    """Resolve output behavior ('skip' or 'overwrite') from env/config/default."""
    env_value = os.getenv(env_var)
    if env_value is not None and str(env_value).strip():
        behavior = str(env_value).strip().lower()
        logger.info(f"Using output behavior override from {env_var}='{behavior}'")
    else:
        behavior = str(config['outputs'].get(config_key, default)).strip().lower()

    if behavior not in {'skip', 'overwrite'}:
        raise ValueError(f"outputs.{config_key} must be 'skip' or 'overwrite'")
    return behavior


def _load_dataframe(path: str, fmt: str) -> pd.DataFrame:
    """Load a summary dataframe from local storage."""
    local_path = Path(path)
    if not local_path.exists():
        raise FileNotFoundError(f"Partition summary not found: {local_path}")

    logger.debug(f"Loading local summary {local_path}")
    if fmt == 'parquet':
        return pd.read_parquet(local_path)
    if fmt == 'csv':
        return pd.read_csv(local_path)
    raise ValueError(f"Unsupported summary format: {fmt}")


def list_partition_summaries(config: Dict[str, Any]) -> List[str]:
    """List local main partition summary files."""
    fmt = config['outputs']['partition_summary_format']
    prefix = config['outputs']['partition_summary_prefix']
    summary_dir = Path(config['local_storage']['gbif_summary_dir'])
    files = [str(path) for path in sorted(summary_dir.glob(f"{prefix}*.{fmt}"))]
    logger.info(f"Discovered {len(files)} main partition summary files.")
    return files


def list_sensitivity_partition_summaries(config: Dict[str, Any]) -> List[str]:
    """List local sensitivity partition summary files."""
    fmt = config['outputs']['sensitivity_partition_summary_format']
    prefix = config['outputs']['sensitivity_partition_summary_prefix']
    summary_dir = Path(config['local_storage']['gbif_sensitivity_summary_dir'])
    files = [str(path) for path in sorted(summary_dir.glob(f"{prefix}*.{fmt}"))]
    logger.info(f"Discovered {len(files)} sensitivity partition summary files.")
    return files


def aggregate_chunk(df: pd.DataFrame, group_cols: List[str], numeric_cols: List[str]) -> pd.DataFrame:
    """Aggregate a dataframe chunk by grouping columns."""
    aggregated = df.groupby(group_cols, as_index=False)[numeric_cols].sum()
    aggregated[numeric_cols] = aggregated[numeric_cols].fillna(0).astype(np.int64)
    return aggregated


def combine_aggregates(
    current: pd.DataFrame | None,
    new_chunk: pd.DataFrame,
    group_cols: List[str],
    numeric_cols: List[str],
) -> pd.DataFrame:
    """Combine two aggregated dataframes safely."""
    if current is None:
        return new_chunk

    combined = pd.concat([current, new_chunk], ignore_index=True)
    return aggregate_chunk(combined, group_cols, numeric_cols)


def finalise_main_summary(summary: pd.DataFrame, numeric_cols: List[str]) -> pd.DataFrame:
    """Compute derived metrics for the main class-level summary."""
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


def _get_sensitivity_metric_columns(config: Dict[str, Any]) -> List[str]:
    """Return ordered sensitivity metric columns based on buffer distances."""
    buffer_pixels = sorted({int(value) for value in config.get('sensitivity', {}).get('buffer_pixels', [1, 3])})
    columns: List[str] = []
    for buffer in buffer_pixels:
        columns.append(f"wetland_buffer{buffer}")
        columns.append(f"non_wetland_buffer{buffer}")
    return columns


def save_yearly_main_summaries(
    config: Dict[str, Any],
    summary: pd.DataFrame,
    behavior: str,
) -> Tuple[List[Path], List[Path]]:
    """Save one main summary file per year locally."""
    local_base = ensure_directory(config['local_storage']['output_dir'])
    base_filename = config['outputs']['final_species_summary']
    fmt = config['outputs']['final_format']
    compression = config['outputs'].get('final_compression')

    saved_paths: List[Path] = []
    skipped_paths: List[Path] = []

    years = sorted(summary['year'].dropna().astype(np.int32).unique().tolist())
    for year in years:
        year_df = summary[summary['year'] == year].copy()
        year_df = year_df.sort_values(['species', 'ecoregion']).reset_index(drop=True)
        filename = _yearly_filename(base_filename, int(year), fmt)
        local_path = Path(local_base) / filename

        if behavior == 'skip' and local_path.exists():
            skipped_paths.append(local_path)
            continue

        if fmt == 'csv':
            year_df.to_csv(local_path, index=False, compression=compression)
        elif fmt == 'parquet':
            year_df.to_parquet(local_path, index=False, compression=compression or 'snappy')
        else:
            raise ValueError(f"Unsupported final output format: {fmt}")

        saved_paths.append(local_path)

    return saved_paths, skipped_paths


def _all_main_yearly_outputs_exist(config: Dict[str, Any]) -> bool:
    """Return True when every configured year output file already exists."""
    output_dir = Path(config['local_storage']['output_dir'])
    base_filename = config['outputs']['final_species_summary']
    fmt = config['outputs']['final_format']
    year_min = int(config['gbif']['filters']['year_min'])
    year_max = int(config['gbif']['filters']['year_max'])

    expected_paths = [
        output_dir / _yearly_filename(base_filename, year, fmt)
        for year in range(year_min, year_max + 1)
    ]
    return all(path.exists() for path in expected_paths)


def _sensitivity_output_path(config: Dict[str, Any]) -> Path:
    """Build final sensitivity summary output path."""
    output_dir = Path(config['local_storage']['output_dir'])
    return output_dir / config['outputs']['sensitivity_final_summary']


def save_sensitivity_summary(
    config: Dict[str, Any],
    summary: pd.DataFrame,
    behavior: str,
    metric_columns: List[str],
) -> Tuple[Path | None, bool]:
    """Save combined sensitivity summary CSV locally."""
    output_dir = ensure_directory(config['local_storage']['output_dir'])
    output_path = Path(output_dir) / config['outputs']['sensitivity_final_summary']

    if behavior == 'skip' and output_path.exists():
        return None, True

    ordered_columns = ['species', 'ecoregion', 'year'] + metric_columns
    for column in ordered_columns:
        if column not in summary.columns:
            summary[column] = 0

    summary = summary[ordered_columns].copy()
    summary = summary.sort_values(['year', 'species', 'ecoregion']).reset_index(drop=True)
    summary.to_csv(output_path, index=False)
    return output_path, False


def aggregate_main_partitions(config: Dict[str, Any]) -> Tuple[pd.DataFrame, List[str]]:
    """Aggregate all main partition summaries into a single dataframe."""
    partition_files = list_partition_summaries(config)
    if not partition_files:
        logger.error("No main partition summary files found. Run process_gbif.py first.")
        raise SystemExit(1)

    first_df = _load_dataframe(partition_files[0], config['outputs']['partition_summary_format'])
    group_cols = ['species', 'ecoregion', 'year']
    missing_group_cols = [col for col in group_cols if col not in first_df.columns]
    if missing_group_cols:
        raise ValueError(
            f"Main partition summary is missing required columns: {', '.join(missing_group_cols)}"
        )

    numeric_cols = sorted([col for col in first_df.columns if col.startswith(NUMERIC_PREFIX)])
    if not numeric_cols:
        raise ValueError("No wetland class columns found in main partition summary files.")

    aggregated: pd.DataFrame | None = None
    chunk_size = int(config['processing']['aggregation']['chunk_size'])

    for start in range(0, len(partition_files), chunk_size):
        chunk_keys = partition_files[start:start + chunk_size]
        chunk_frames = []
        for key in chunk_keys:
            df = _load_dataframe(key, config['outputs']['partition_summary_format'])
            missing_numeric = [col for col in numeric_cols if col not in df.columns]
            for col in missing_numeric:
                df[col] = 0
            df = df[group_cols + numeric_cols].copy()
            df['ecoregion'] = pd.to_numeric(df['ecoregion'], errors='coerce')
            df['year'] = pd.to_numeric(df['year'], errors='coerce')
            df = df[df['ecoregion'].notna() & df['year'].notna()].copy()
            df['ecoregion'] = df['ecoregion'].astype(np.int64)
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
        log_memory_usage(f"[Main chunk {start // chunk_size + 1}]")

    if aggregated is None:
        logger.error("Main aggregation produced no data.")
        raise SystemExit(1)

    aggregated['ecoregion'] = aggregated['ecoregion'].astype(np.int64)
    aggregated['year'] = aggregated['year'].astype(np.int32)
    aggregated = finalise_main_summary(aggregated, numeric_cols)
    aggregated = aggregated.sort_values(['year', 'species', 'ecoregion']).reset_index(drop=True)
    return aggregated, numeric_cols


def aggregate_sensitivity_partitions(config: Dict[str, Any]) -> Tuple[pd.DataFrame | None, List[str]]:
    """Aggregate all sensitivity partition summaries into a single dataframe."""
    sensitivity_files = list_sensitivity_partition_summaries(config)
    metric_columns = _get_sensitivity_metric_columns(config)
    if not sensitivity_files:
        logger.warning(
            "No sensitivity partition summary files found. "
            "Run process_gbif_sensitivity.py before sensitivity output aggregation."
        )
        return None, metric_columns

    group_cols = ['species', 'ecoregion', 'year']
    aggregated: pd.DataFrame | None = None
    chunk_size = int(config['processing']['aggregation']['chunk_size'])
    fmt = config['outputs']['sensitivity_partition_summary_format']

    for start in range(0, len(sensitivity_files), chunk_size):
        chunk_keys = sensitivity_files[start:start + chunk_size]
        chunk_frames = []
        for key in chunk_keys:
            df = _load_dataframe(key, fmt)
            missing_group_cols = [col for col in group_cols if col not in df.columns]
            if missing_group_cols:
                raise ValueError(
                    f"Sensitivity partition summary is missing required columns: "
                    f"{', '.join(missing_group_cols)}"
                )

            for col in metric_columns:
                if col not in df.columns:
                    df[col] = 0

            df = df[group_cols + metric_columns].copy()
            df['ecoregion'] = pd.to_numeric(df['ecoregion'], errors='coerce')
            df['year'] = pd.to_numeric(df['year'], errors='coerce')
            df = df[df['ecoregion'].notna() & df['year'].notna()].copy()
            df['ecoregion'] = df['ecoregion'].astype(np.int64)
            df['year'] = df['year'].astype(np.int32)
            df[metric_columns] = df[metric_columns].fillna(0).astype(np.int64)
            chunk_frames.append(df)

        chunk_df = pd.concat(chunk_frames, ignore_index=True)
        chunk_agg = aggregate_chunk(chunk_df, group_cols, metric_columns)
        aggregated = combine_aggregates(aggregated, chunk_agg, group_cols, metric_columns)

        del chunk_frames
        del chunk_df
        del chunk_agg
        gc.collect()
        log_memory_usage(f"[Sensitivity chunk {start // chunk_size + 1}]")

    if aggregated is None:
        return None, metric_columns

    aggregated['ecoregion'] = aggregated['ecoregion'].astype(np.int64)
    aggregated['year'] = aggregated['year'].astype(np.int32)
    aggregated = aggregated.sort_values(['year', 'species', 'ecoregion']).reset_index(drop=True)
    return aggregated, metric_columns


def run_main_output_generation(config: Dict[str, Any]) -> None:
    """Generate main yearly class-level output files."""
    behavior = _resolve_output_behavior(
        config=config,
        config_key='existing_output_behavior_main',
        env_var='GBIF_MAIN_OUTPUT_BEHAVIOR',
        default='overwrite',
    )
    logger.info(f"Main output behavior: {behavior}")

    if behavior == 'skip' and _all_main_yearly_outputs_exist(config):
        logger.info(
            "All main yearly output files already exist and behavior=skip; "
            "skipping main aggregation."
        )
        return

    summary_df, numeric_cols = aggregate_main_partitions(config)
    saved_paths, skipped_paths = save_yearly_main_summaries(config, summary_df, behavior)

    logger.info(f"Main summary rows: {len(summary_df)}, numeric columns: {numeric_cols}")
    logger.info(f"Main yearly output files saved: {len(saved_paths)}")
    if skipped_paths:
        logger.info(f"Main yearly output files skipped (already existed): {len(skipped_paths)}")


def run_sensitivity_output_generation(config: Dict[str, Any]) -> None:
    """Generate combined sensitivity output CSV."""
    sensitivity_cfg = config.get('sensitivity', {})
    if not sensitivity_cfg.get('enabled', True):
        logger.info("Sensitivity analysis disabled in config; skipping sensitivity output generation.")
        return

    behavior = _resolve_output_behavior(
        config=config,
        config_key='existing_output_behavior_sensitivity',
        env_var='GBIF_SENSITIVITY_OUTPUT_BEHAVIOR',
        default='overwrite',
    )
    logger.info(f"Sensitivity output behavior: {behavior}")

    output_path = _sensitivity_output_path(config)
    if behavior == 'skip' and output_path.exists():
        logger.info(
            "Sensitivity output file already exists and behavior=skip; "
            "skipping sensitivity aggregation."
        )
        return

    summary_df, metric_columns = aggregate_sensitivity_partitions(config)
    if summary_df is None:
        return

    output_path, skipped = save_sensitivity_summary(config, summary_df, behavior, metric_columns)
    logger.info(f"Sensitivity summary rows: {len(summary_df)}, metric columns: {metric_columns}")
    if skipped:
        logger.info("Sensitivity summary output skipped (already existed).")
    else:
        logger.info(f"Sensitivity summary written to {output_path}")


def main(
    config_path: str = "config.yaml",
    skip_main: bool = False,
    skip_sensitivity: bool = False,
) -> None:
    """Aggregate partition summaries into final output products."""
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)

    logger.info("=" * 80)
    logger.info("FINAL SUMMARY AGGREGATION")
    logger.info("=" * 80)

    if skip_main:
        logger.info("Main output aggregation skipped by flag.")
    else:
        run_main_output_generation(config)

    if skip_sensitivity:
        logger.info("Sensitivity output aggregation skipped by flag.")
    else:
        run_sensitivity_output_generation(config)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Aggregate main and sensitivity partition summaries into final outputs."
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file (default: config.yaml)",
    )
    parser.add_argument(
        "--skip-main",
        action="store_true",
        help="Skip main class-level output aggregation.",
    )
    parser.add_argument(
        "--skip-sensitivity",
        action="store_true",
        help="Skip sensitivity output aggregation.",
    )
    args = parser.parse_args()
    main(args.config, skip_main=args.skip_main, skip_sensitivity=args.skip_sensitivity)
