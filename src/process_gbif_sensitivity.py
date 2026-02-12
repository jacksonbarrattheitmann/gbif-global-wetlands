"""
GBIF Processing with Wetland Sensitivity Sampling

This script mirrors GBIF partition processing but samples a proximity COG to
derive wetland-vs-non-wetland counts at configured pixel buffer distances.
"""

import argparse
import atexit
import gc
import os
import re
import sys
import multiprocessing as mp
from pathlib import Path
from typing import Any, Dict, List, Tuple

import boto3
import numpy as np
import pandas as pd
import psutil
import rasterio
from botocore import UNSIGNED
from botocore.config import Config
from loguru import logger

from process_gbif import filter_gbif_partition, sample_raster
from utils import (
    ensure_directory,
    load_config,
    setup_logging,
    validate_config,
)


def log_memory_usage(prefix: str = "") -> None:
    """Log current and system memory usage for debugging."""
    process = psutil.Process(os.getpid())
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


def _get_buffer_pixels(config: Dict[str, Any]) -> List[int]:
    """Return sorted unique sensitivity buffer distances in pixels."""
    sensitivity_cfg = config.get('sensitivity', {})
    values = sensitivity_cfg.get('buffer_pixels', [1, 3])
    parsed = sorted({int(value) for value in values})
    if not parsed:
        raise ValueError("sensitivity.buffer_pixels must contain at least one positive integer")
    return parsed


def ensure_local_proximity_cog(config: Dict[str, Any]) -> Path:
    """Ensure the wetland sensitivity proximity COG is available locally."""
    sensitivity_cfg = config.get('sensitivity', {})
    if not sensitivity_cfg.get('enabled', True):
        raise RuntimeError("Sensitivity analysis has been disabled in configuration.")

    cog_path = Path(config['local_storage']['wetland_sensitivity_proximity_cog_path'])
    if cog_path.exists():
        return cog_path

    raise FileNotFoundError(
        f"Wetland sensitivity proximity COG not found at {cog_path}. "
        "Run prepare_wetland_sensitivity_cog.py first."
    )


def ensure_local_ecoregion_cog(config: Dict[str, Any]) -> Path:
    """Ensure the ecoregion COG is available locally."""
    eco_config = config.get('ecoregion', {})
    if not eco_config.get('enabled', True):
        raise RuntimeError("Ecoregion sampling has been disabled in configuration.")

    cog_path = Path(config['local_storage']['ecoregion_cog_path'])
    if cog_path.exists():
        return cog_path

    raise FileNotFoundError(
        f"Ecoregion COG not found at {cog_path}. "
        "Sync the data directory before running the pipeline."
    )


def get_gbif_partition_files(config: Dict[str, Any]) -> List[str]:
    """List GBIF parquet partition files to process."""
    gbif_bucket = config['gbif']['bucket']
    gbif_path = config['gbif']['base_path']

    if not gbif_path.endswith('/'):
        gbif_path += '/'

    logger.info(f"Listing GBIF partitions from s3://{gbif_bucket}/{gbif_path}")

    s3_client = boto3.client('s3', config=Config(signature_version=UNSIGNED))
    paginator = s3_client.get_paginator('list_objects_v2')
    pages = paginator.paginate(Bucket=gbif_bucket, Prefix=gbif_path)

    partition_files: List[str] = []
    for page in pages:
        for obj in page.get('Contents', []):
            key = obj['Key']
            if key.endswith('/') or '_metadata' in key or '_common_metadata' in key:
                continue
            if obj['Size'] > 0:
                partition_files.append(key)

    partition_files.sort()

    max_partitions = config['processing']['gbif_sensitivity_processing'].get('max_partitions')
    if max_partitions:
        partition_files = partition_files[:max_partitions]

    logger.info(f"Found {len(partition_files)} GBIF partitions to process for sensitivity analysis.")
    return partition_files


_worker_state: Dict[str, Any] = {}


def _close_worker_resources() -> None:
    """Close raster datasets opened for a worker process."""
    global _worker_state
    for key in ("proximity_dataset", "ecoregion_dataset"):
        dataset = _worker_state.get(key)
        if dataset is not None:
            try:
                dataset.close()
            except Exception:
                pass
    _worker_state.clear()


def _initialize_worker(
    config: Dict[str, Any],
    combined_bounds: Tuple[float, float, float, float],
    proximity_cog_path: str,
    ecoregion_cog_path: str,
    total_partitions: int,
) -> None:
    """Initializer for worker processes to set up shared state."""
    global _worker_state

    log_config = config.get('logging', {})
    log_format = log_config.get(
        'format',
        "{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} - {message}",
    )
    log_level = log_config.get('level', 'INFO')

    logger.remove()
    logger.add(
        sys.stderr,
        format=log_format,
        level=log_level,
        colorize=log_config.get('colorize', True),
    )

    performance_cfg = config.get('performance', {})
    cache_gb = performance_cfg.get('raster_cache_max_gb')
    if cache_gb is not None:
        try:
            cache_mb = int(float(cache_gb) * 1024)
            if cache_mb > 0:
                os.environ['GDAL_CACHEMAX'] = str(cache_mb)
                logger.info(f"[Worker init] GDAL_CACHEMAX set to {cache_mb} MB")
        except (TypeError, ValueError):
            logger.warning(
                f"[Worker init] Invalid raster_cache_max_gb value '{cache_gb}'. "
                "Leaving GDAL cache at default."
            )

    sensitivity_cfg = config.get('sensitivity', {})
    _worker_state = {
        'config': config,
        'combined_bounds': combined_bounds,
        'chunk_size': int(config['gbif']['sampling']['chunk_size']),
        'buffer_pixels': _get_buffer_pixels(config),
        'proximity_nodata': int(sensitivity_cfg.get('proximity_nodata_value', 255)),
        'ecoregion_fallback': int(config['ecoregion'].get('fallback_value', -1)),
        'columns': config['gbif']['columns'],
        'gbif_bucket': config['gbif']['bucket'],
        'total_partitions': total_partitions,
    }

    _worker_state['proximity_dataset'] = rasterio.open(proximity_cog_path)
    _worker_state['ecoregion_dataset'] = rasterio.open(ecoregion_cog_path)

    atexit.register(_close_worker_resources)
    start_method = mp.get_start_method(allow_none=True)
    logger.info(
        f"[Worker init] PID {os.getpid()} using start method '{start_method}' "
        f"for {total_partitions} partitions"
    )


def summarise_species_sensitivity(df: pd.DataFrame, buffer_pixels: List[int]) -> pd.DataFrame:
    """Build per-species, per-ecoregion, per-year wetland/non-wetland counts."""
    metric_columns: List[str] = []
    for buffer in buffer_pixels:
        metric_columns.append(f"wetland_buffer{buffer}")
        metric_columns.append(f"non_wetland_buffer{buffer}")

    summary = df.groupby(['species', 'ecoregion', 'year'], as_index=False)[metric_columns].sum()
    summary[metric_columns] = summary[metric_columns].fillna(0).astype(np.int64)
    summary['ecoregion'] = summary['ecoregion'].astype(np.int32)
    summary['year'] = summary['year'].astype(np.int32)
    return summary


def get_existing_partition_behavior(config: Dict[str, Any]) -> str:
    """
    Resolve partition handling behavior for pre-existing sensitivity summary files.

    Returns:
        "skip" or "overwrite"
    """
    env_behavior = os.getenv('GBIF_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR')
    if env_behavior is not None and str(env_behavior).strip():
        behavior = str(env_behavior).strip().lower()
        logger.info(
            "Using sensitivity existing partition behavior override from "
            f"GBIF_SENSITIVITY_EXISTING_PARTITION_BEHAVIOR='{behavior}'"
        )
    else:
        sensitivity_cfg = config['processing'].get('gbif_sensitivity_processing', {})
        behavior = sensitivity_cfg.get('existing_partition_behavior')

        if behavior is None:
            behavior = config['processing']['gbif_processing'].get('existing_partition_behavior', 'skip')

    behavior = str(behavior).strip().lower()
    if behavior not in {'skip', 'overwrite'}:
        raise ValueError(
            "processing.gbif_sensitivity_processing.existing_partition_behavior must be "
            "'skip' or 'overwrite'."
        )
    return behavior


def _partition_summary_filename(partition_idx: int, config: Dict[str, Any]) -> str:
    """Build deterministic sensitivity partition summary filename."""
    prefix = config['outputs']['sensitivity_partition_summary_prefix']
    fmt = config['outputs']['sensitivity_partition_summary_format']
    return f"{prefix}{partition_idx:05d}.{fmt}"


def save_partition_summary(
    summary_df: pd.DataFrame,
    partition_idx: int,
    config: Dict[str, Any],
) -> Path:
    """Persist sensitivity partition summary locally."""
    local_dir = ensure_directory(config['local_storage']['gbif_sensitivity_summary_dir'])
    fmt = config['outputs']['sensitivity_partition_summary_format']
    filename = _partition_summary_filename(partition_idx, config)
    local_path = local_dir / filename

    if fmt == 'parquet':
        summary_df.to_parquet(local_path, index=False)
    elif fmt == 'csv':
        summary_df.to_csv(local_path, index=False)
    else:
        raise ValueError(f"Unsupported sensitivity partition summary format: {fmt}")

    return local_path


def partition_summary_exists(partition_idx: int, config: Dict[str, Any]) -> bool:
    """Check if a sensitivity partition summary already exists locally."""
    filename = _partition_summary_filename(partition_idx, config)
    local_dir = Path(config['local_storage']['gbif_sensitivity_summary_dir'])
    return (local_dir / filename).exists()


def _list_local_partition_summary_indices(
    config: Dict[str, Any],
) -> Tuple[List[int], List[str]]:
    """Return parsed partition indices from local sensitivity summary files."""
    summary_dir = Path(config['local_storage']['gbif_sensitivity_summary_dir'])
    prefix = config['outputs']['sensitivity_partition_summary_prefix']
    fmt = config['outputs']['sensitivity_partition_summary_format']

    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)\.{re.escape(fmt)}$")
    parsed_indices: List[int] = []
    unparsed_files: List[str] = []

    for summary_path in sorted(summary_dir.glob(f"{prefix}*.{fmt}")):
        match = pattern.match(summary_path.name)
        if not match:
            unparsed_files.append(summary_path.name)
            continue
        parsed_indices.append(int(match.group(1)))

    deduped_indices = sorted(set(parsed_indices))
    return deduped_indices, unparsed_files


def log_partition_summary_coverage(
    config: Dict[str, Any],
    total_partitions: int,
    total_processed: int,
    total_skipped: int,
    total_empty: int,
) -> None:
    """Log non-fatal sensitivity partition-summary coverage diagnostics."""
    local_indices, unparsed_files = _list_local_partition_summary_indices(config)
    local_index_set = set(local_indices)
    expected_index_set = set(range(1, total_partitions + 1))

    matching_indices = sorted(expected_index_set & local_index_set)
    missing_indices = sorted(expected_index_set - local_index_set)
    unexpected_indices = sorted(local_index_set - expected_index_set)

    partition_accounting_total = total_processed + total_skipped + total_empty

    logger.info("=" * 80)
    logger.info("SENSITIVITY PARTITION SUMMARY COVERAGE REPORT")
    logger.info("=" * 80)
    logger.info(f"GBIF partitions listed: {total_partitions}")
    logger.info(
        "Partition accounting (processed + skipped + empty): "
        f"{partition_accounting_total}"
    )
    if partition_accounting_total != total_partitions:
        logger.warning(
            "Partition accounting does not match GBIF partition count "
            f"({partition_accounting_total} vs {total_partitions})."
        )

    logger.info(
        "Local sensitivity partition summaries found (matching pattern): "
        f"{len(local_index_set)}"
    )
    logger.info(f"Matching partition indices: {len(matching_indices)}")
    logger.info(f"Missing partition summaries: {len(missing_indices)}")
    if missing_indices:
        sample_missing = [_partition_summary_filename(idx, config) for idx in missing_indices[:10]]
        logger.warning("Missing summary file examples: " + ", ".join(sample_missing))

    logger.info(f"Unexpected partition summaries: {len(unexpected_indices)}")
    if unexpected_indices:
        sample_unexpected = [_partition_summary_filename(idx, config) for idx in unexpected_indices[:10]]
        logger.warning("Unexpected summary file examples: " + ", ".join(sample_unexpected))

    if unparsed_files:
        logger.warning(
            f"Sensitivity summary files with non-standard names: {len(unparsed_files)} "
            f"(examples: {', '.join(unparsed_files[:10])})"
        )

    logger.info(
        "Note: partitions with no data post-filter do not write summary files. "
        f"This run recorded {total_empty} empty partition(s)."
    )


def _process_partition_worker(args: Tuple[int, str]) -> Tuple[bool, bool]:
    """
    Worker entry point to process a single GBIF partition.
    Returns tuple (processed, empty_after_filter).
    """
    idx, partition_key = args
    state = _worker_state
    config = state['config']

    prefix = f"[Sensitivity Partition {idx}/{state['total_partitions']}]"
    s3_path = f"s3://{state['gbif_bucket']}/{partition_key}"
    logger.info(f"{prefix} Reading GBIF partition from {s3_path} (PID {os.getpid()})")

    df = pd.read_parquet(
        s3_path,
        columns=state['columns'],
        engine='pyarrow',
        storage_options={'anon': True},
    )

    logger.info(f"{prefix} Loaded {len(df):,} rows before filtering.")
    df = filter_gbif_partition(df, config, state['combined_bounds'])

    if df.empty:
        logger.info(f"{prefix} No records after filtering. Skipping.")
        del df
        gc.collect()
        return False, True

    logger.info(f"{prefix} {len(df):,} rows after applying filters.")

    proximity_values = sample_raster(
        state['proximity_dataset'],
        df,
        state['chunk_size'],
        state['proximity_nodata'],
    )
    ecoregion_values = sample_raster(
        state['ecoregion_dataset'],
        df,
        state['chunk_size'],
        state['ecoregion_fallback'],
    )

    df = df.assign(
        ecoregion=ecoregion_values.astype(np.int32),
    )

    for buffer in state['buffer_pixels']:
        wetland_col = f"wetland_buffer{buffer}"
        non_wetland_col = f"non_wetland_buffer{buffer}"
        wetland_values = (proximity_values <= int(buffer)).astype(np.int64)
        df[wetland_col] = wetland_values
        df[non_wetland_col] = (1 - wetland_values).astype(np.int64)

    summary_df = summarise_species_sensitivity(df, state['buffer_pixels'])
    local_path = save_partition_summary(summary_df, idx, config)

    logger.info(
        f"{prefix} Summary saved locally ({local_path.name}, {len(summary_df)} rows)"
    )

    log_memory_usage(prefix)

    del df
    del summary_df
    gc.collect()

    return True, False


def process_partitions(config: Dict[str, Any]) -> None:
    """Process each GBIF partition for sensitivity analysis."""
    sensitivity_cfg = config.get('sensitivity', {})
    if not sensitivity_cfg.get('enabled', True):
        logger.info("Sensitivity analysis disabled in config; skipping GBIF sensitivity processing.")
        return

    proximity_cog_path = ensure_local_proximity_cog(config)
    ecoregion_cog_path = ensure_local_ecoregion_cog(config)
    partitions = get_gbif_partition_files(config)

    if not partitions:
        logger.warning("No GBIF partitions found to process.")
        return

    existing_partition_behavior = get_existing_partition_behavior(config)
    logger.info(f"Sensitivity existing partition behavior: {existing_partition_behavior}")

    total_processed = 0
    total_skipped = 0
    total_empty = 0

    with rasterio.open(proximity_cog_path) as proximity_dataset:
        proximity_bounds = proximity_dataset.bounds
    with rasterio.open(ecoregion_cog_path) as ecoregion_dataset:
        ecoregion_bounds = ecoregion_dataset.bounds

    combined_bounds = (
        min(proximity_bounds.left, ecoregion_bounds.left),
        min(proximity_bounds.bottom, ecoregion_bounds.bottom),
        max(proximity_bounds.right, ecoregion_bounds.right),
        max(proximity_bounds.top, ecoregion_bounds.top),
    )

    logger.info(
        "Spatial coverage: "
        f"lon [{combined_bounds[0]:.2f}, {combined_bounds[2]:.2f}], "
        f"lat [{combined_bounds[1]:.2f}, {combined_bounds[3]:.2f}]"
    )

    sensitivity_processing_cfg = config['processing'].get('gbif_sensitivity_processing', {})
    parallel_workers = max(1, int(sensitivity_processing_cfg.get('parallel_workers', 1)))
    total_partitions = len(partitions)

    logger.info(
        "Process pool configuration: "
        f"requested_workers={parallel_workers}, "
        f"available_cpu={os.cpu_count()}, "
        f"start_method='{mp.get_start_method(allow_none=True)}'"
    )

    tasks: List[Tuple[int, str]] = []
    for idx, partition_key in enumerate(partitions, start=1):
        prefix = f"[Sensitivity Partition {idx}/{total_partitions}]"
        if existing_partition_behavior == 'skip' and partition_summary_exists(idx, config):
            total_skipped += 1
            logger.info(f"{prefix} Summary exists. Skipping.")
            continue
        tasks.append((idx, partition_key))

    if not tasks:
        logger.info("All sensitivity partitions skipped (existing summaries). Nothing to process.")
    else:
        init_args = (
            config,
            combined_bounds,
            str(proximity_cog_path),
            str(ecoregion_cog_path),
            total_partitions,
        )

        max_workers = min(parallel_workers, len(tasks))
        start_method_cfg = sensitivity_processing_cfg.get('start_method')
        try:
            ctx = mp.get_context(start_method_cfg) if start_method_cfg else mp.get_context()
        except ValueError:
            logger.warning(
                f"Invalid start method '{start_method_cfg}'. Falling back to default context."
            )
            ctx = mp.get_context()

        start_method_effective = ctx.get_start_method()
        logger.info(
            "Launching process pool: "
            f"tasks={len(tasks)}, max_workers={max_workers}, "
            f"start_method='{start_method_effective}'"
        )

        max_tasks_per_worker = sensitivity_processing_cfg.get('max_tasks_per_worker')
        pool_kwargs: Dict[str, Any] = {}
        if max_tasks_per_worker:
            pool_kwargs['maxtasksperchild'] = int(max_tasks_per_worker)

        with ctx.Pool(
            processes=max_workers,
            initializer=_initialize_worker,
            initargs=init_args,
            **pool_kwargs,
        ) as pool:
            for processed, empty in pool.imap_unordered(_process_partition_worker, tasks):
                if processed:
                    total_processed += 1
                if empty:
                    total_empty += 1

    logger.info("=" * 80)
    logger.info("GBIF SENSITIVITY PARTITION PROCESSING COMPLETE")
    logger.info("=" * 80)
    logger.info(f"Sensitivity partitions processed: {total_processed}")
    logger.info(f"Sensitivity partitions skipped (existing summaries): {total_skipped}")
    logger.info(f"Sensitivity partitions with no data post-filter: {total_empty}")
    log_partition_summary_coverage(
        config=config,
        total_partitions=total_partitions,
        total_processed=total_processed,
        total_skipped=total_skipped,
        total_empty=total_empty,
    )


def main(config_path: str = "config.yaml") -> None:
    """Entry point for processing GBIF partitions for sensitivity analysis."""
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)

    logger.info("=" * 80)
    logger.info("GBIF SENSITIVITY PROCESSING VIA PROXIMITY RASTER SAMPLING")
    logger.info("=" * 80)

    process_partitions(config)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Process GBIF data with wetland sensitivity proximity raster sampling."
    )
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file (default: config.yaml)",
    )
    args = parser.parse_args()
    main(args.config)
