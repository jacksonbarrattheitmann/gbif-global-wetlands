"""
GBIF Processing with Raster Sampling

This script iterates through GBIF parquet partitions, applies configured filters,
samples the wetlands COG at each observation point, and produces per-partition
species summaries.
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

import numpy as np
import pandas as pd
import psutil
import rasterio
from botocore import UNSIGNED
from botocore.config import Config
import boto3
from loguru import logger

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


def ensure_local_cog(config: Dict[str, Any]) -> Path:
    """
    Ensure the wetlands COG is available locally.
    """
    cog_path = Path(config['local_storage']['wetlands_cog_path'])
    if cog_path.exists():
        return cog_path

    raise FileNotFoundError(
        f"Wetlands COG not found at {cog_path}. "
        "Sync the data directory or run prepare_wetlands_cog.py first."
    )


def ensure_local_ecoregion_cog(config: Dict[str, Any]) -> Path:
    """
    Ensure the ecoregion COG is available locally.
    """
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


_worker_state: Dict[str, Any] = {}


def _close_worker_resources() -> None:
    """Close raster datasets opened for a worker process."""
    global _worker_state
    for key in ("wetland_dataset", "ecoregion_dataset"):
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
    wetland_classes: List[int],
    cog_path: str,
    ecoregion_cog_path: str,
    total_partitions: int,
) -> None:
    """
    Initializer for worker processes to set up shared state and open datasets once.
    """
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
            else:
                logger.warning(
                    "[Worker init] raster_cache_max_gb is non-positive. "
                    "Leaving GDAL cache at default."
                )
        except (TypeError, ValueError):
            logger.warning(
                f"[Worker init] Invalid raster_cache_max_gb value '{cache_gb}'. "
                "Leaving GDAL cache at default."
            )

    _worker_state = {
        'config': config,
        'combined_bounds': combined_bounds,
        'wetland_classes': wetland_classes,
        'chunk_size': int(config['gbif']['sampling']['chunk_size']),
        'wetland_fallback': int(config['gbif']['sampling'].get('fallback_class', 0)),
        'ecoregion_fallback': int(config['ecoregion'].get('fallback_value', -1)),
        'columns': config['gbif']['columns'],
        'gbif_bucket': config['gbif']['bucket'],
        'total_partitions': total_partitions,
    }

    _worker_state['wetland_dataset'] = rasterio.open(cog_path)
    _worker_state['ecoregion_dataset'] = rasterio.open(ecoregion_cog_path)

    atexit.register(_close_worker_resources)
    start_method = mp.get_start_method(allow_none=True)
    logger.info(
        f"[Worker init] PID {os.getpid()} using start method '{start_method}' "
        f"for {total_partitions} partitions"
    )


def get_gbif_partition_files(config: Dict[str, Any]) -> List[str]:
    """
    List GBIF parquet partition files to process.
    """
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

    max_partitions = config['processing']['gbif_processing'].get('max_partitions')
    if max_partitions:
        partition_files = partition_files[:max_partitions]

    logger.info(f"Found {len(partition_files)} GBIF partitions to process.")
    return partition_files


def filter_gbif_partition(df: pd.DataFrame, config: Dict[str, Any], bounds: Tuple[float, float, float, float]) -> pd.DataFrame:
    """
    Apply configured filters to a GBIF partition.
    """
    filters = config['gbif']['filters']

    min_lon, min_lat, max_lon, max_lat = bounds
    df = df[
        (df['decimallatitude'].between(min_lat, max_lat)) &
        (df['decimallongitude'].between(min_lon, max_lon))
    ]

    if df.empty:
        return df

    year_values = pd.to_numeric(df['year'], errors='coerce')
    df = df[year_values.between(filters['year_min'], filters['year_max'])]

    if 'kingdom' in df.columns:
        df = df[df['kingdom'].isin(filters['kingdoms'])]

    if 'basisofrecord' in df.columns:
        df = df[~df['basisofrecord'].isin(filters['exclude_basis_of_record'])]

    if filters.get('taxon_rank') and 'taxonrank' in df.columns:
        df = df[df['taxonrank'] == filters['taxon_rank']]

    uncertainty_max_m = filters.get('coordinate_uncertainty_max_m')
    if uncertainty_max_m is not None:
        if 'coordinateuncertaintyinmeters' not in df.columns:
            raise ValueError(
                "Missing required column 'coordinateuncertaintyinmeters' for "
                "coordinate uncertainty filtering."
            )
        uncertainty_values = pd.to_numeric(df['coordinateuncertaintyinmeters'], errors='coerce')
        df = df[
            uncertainty_values.notna()
            & (uncertainty_values >= 0)
            & (uncertainty_values < float(uncertainty_max_m))
        ]

    df = df[
        df['decimallatitude'].notna() &
        df['decimallongitude'].notna()
    ]

    if 'species' in df.columns:
        df = df[df['species'].notna()]

    if 'year' in df.columns:
        year_values = pd.to_numeric(df['year'], errors='coerce')
        df = df[year_values.notna()]
        df = df.assign(year=year_values.loc[df.index].astype(np.int32))

    return df


def sample_raster(
    dataset: rasterio.io.DatasetReader,
    df: pd.DataFrame,
    chunk_size: int,
    fallback: int,
) -> np.ndarray:
    """
    Sample integer raster values for each observation in the dataframe.
    """
    lons = df['decimallongitude'].to_numpy(dtype=float)
    lats = df['decimallatitude'].to_numpy(dtype=float)

    values = np.empty(len(df), dtype=np.int32)

    for start in range(0, len(df), chunk_size):
        end = min(start + chunk_size, len(df))
        coords = list(zip(lons[start:end], lats[start:end]))
        samples = list(dataset.sample(coords))
        chunk_values = np.empty(len(samples), dtype=np.int32)

        for idx, sample in enumerate(samples):
            sample_val = fallback
            if len(sample):
                raw_val = sample[0]
                if raw_val is not None and not (isinstance(raw_val, float) and np.isnan(raw_val)):
                    sample_val = int(raw_val)
            chunk_values[idx] = sample_val

        if dataset.nodata is not None:
            chunk_values[chunk_values == dataset.nodata] = fallback

        values[start:end] = chunk_values

    return values


def summarise_species(df: pd.DataFrame, wetland_classes: List[int]) -> pd.DataFrame:
    """
    Build per-species, per-ecoregion, per-year summary counts for each wetland class.
    """
    summary = (
        df.groupby(['species', 'ecoregion', 'year', 'wetland_class'])
        .size()
        .rename('count')
        .reset_index()
    )

    pivot = (
        summary.pivot_table(
            index=['species', 'ecoregion', 'year'],
            columns='wetland_class',
            values='count',
            fill_value=0,
            aggfunc='sum',
        )
    )

    for cls in wetland_classes:
        if cls not in pivot.columns:
            pivot[cls] = 0

    pivot = pivot[sorted(pivot.columns)]
    pivot = pivot.astype(np.int64)
    pivot = pivot.reset_index()

    rename_map = {cls: f"class_{cls}" for cls in wetland_classes}
    pivot = pivot.rename(columns=rename_map)

    class_columns = [rename_map[cls] for cls in wetland_classes]
    pivot['total_observations'] = pivot[class_columns].sum(axis=1).astype(np.int64)

    return pivot


def get_existing_partition_behavior(config: Dict[str, Any]) -> str:
    """
    Resolve partition handling behavior for pre-existing summary files.

    Returns:
        "skip" or "overwrite"
    """
    env_behavior = os.getenv('GBIF_EXISTING_PARTITION_BEHAVIOR')
    if env_behavior is not None and str(env_behavior).strip():
        behavior = str(env_behavior).strip().lower()
        logger.info(
            "Using existing partition behavior override from "
            f"GBIF_EXISTING_PARTITION_BEHAVIOR='{behavior}'"
        )
    else:
        gbif_processing_cfg = config['processing']['gbif_processing']
        behavior = gbif_processing_cfg.get('existing_partition_behavior')

        # Backwards compatibility with prior boolean config.
        if behavior is None:
            skip_existing = gbif_processing_cfg.get('skip_existing', True)
            behavior = 'skip' if skip_existing else 'overwrite'

    behavior = str(behavior).strip().lower()
    if behavior not in {'skip', 'overwrite'}:
        raise ValueError(
            "processing.gbif_processing.existing_partition_behavior must be "
            "'skip' or 'overwrite'."
        )
    return behavior


def save_partition_summary(
    summary_df: pd.DataFrame,
    partition_idx: int,
    config: Dict[str, Any],
) -> Path:
    """
    Persist partition summary locally.
    """
    local_dir = ensure_directory(config['local_storage']['gbif_summary_dir'])
    fmt = config['outputs']['partition_summary_format']
    filename = _partition_summary_filename(partition_idx, config)
    local_path = local_dir / filename

    if fmt == 'parquet':
        summary_df.to_parquet(local_path, index=False)
    elif fmt == 'csv':
        summary_df.to_csv(local_path, index=False)
    else:
        raise ValueError(f"Unsupported partition summary format: {fmt}")

    return local_path


def partition_summary_exists(partition_idx: int, config: Dict[str, Any]) -> bool:
    """Check if a partition summary already exists locally."""
    filename = _partition_summary_filename(partition_idx, config)
    local_dir = Path(config['local_storage']['gbif_summary_dir'])
    return (local_dir / filename).exists()


def _partition_summary_filename(partition_idx: int, config: Dict[str, Any]) -> str:
    """Build a deterministic partition summary filename."""
    prefix = config['outputs']['partition_summary_prefix']
    fmt = config['outputs']['partition_summary_format']
    return f"{prefix}{partition_idx:05d}.{fmt}"


def _list_local_partition_summary_indices(
    config: Dict[str, Any],
) -> Tuple[List[int], List[str]]:
    """
    Return parsed partition indices from local summary files plus non-standard filenames.
    """
    summary_dir = Path(config['local_storage']['gbif_summary_dir'])
    prefix = config['outputs']['partition_summary_prefix']
    fmt = config['outputs']['partition_summary_format']

    # Accepts zero-padded and non-padded numeric index values.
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
    """
    Log non-fatal partition-summary coverage diagnostics.
    """
    local_indices, unparsed_files = _list_local_partition_summary_indices(config)
    local_index_set = set(local_indices)
    expected_index_set = set(range(1, total_partitions + 1))

    matching_indices = sorted(expected_index_set & local_index_set)
    missing_indices = sorted(expected_index_set - local_index_set)
    unexpected_indices = sorted(local_index_set - expected_index_set)

    partition_accounting_total = total_processed + total_skipped + total_empty

    logger.info("=" * 80)
    logger.info("PARTITION SUMMARY COVERAGE REPORT")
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
        "Local partition summaries found (matching pattern): "
        f"{len(local_index_set)}"
    )
    logger.info(f"Matching partition indices: {len(matching_indices)}")
    logger.info(f"Missing partition summaries: {len(missing_indices)}")
    if missing_indices:
        sample_missing = [
            _partition_summary_filename(idx, config) for idx in missing_indices[:10]
        ]
        logger.warning(
            "Missing summary file examples: "
            + ", ".join(sample_missing)
        )

    logger.info(f"Unexpected partition summaries: {len(unexpected_indices)}")
    if unexpected_indices:
        sample_unexpected = [
            _partition_summary_filename(idx, config) for idx in unexpected_indices[:10]
        ]
        logger.warning(
            "Unexpected summary file examples: "
            + ", ".join(sample_unexpected)
        )

    if unparsed_files:
        logger.warning(
            f"Summary files with non-standard names: {len(unparsed_files)} "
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

    prefix = f"[Partition {idx}/{state['total_partitions']}]"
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

    wetland_values = sample_raster(
        state['wetland_dataset'],
        df,
        state['chunk_size'],
        state['wetland_fallback'],
    )
    ecoregion_values = sample_raster(
        state['ecoregion_dataset'],
        df,
        state['chunk_size'],
        state['ecoregion_fallback'],
    )

    df = df.assign(
        wetland_class=wetland_values,
        ecoregion=ecoregion_values.astype(np.int32),
    )

    summary_df = summarise_species(df, state['wetland_classes'])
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
    """
    Process each GBIF partition: filter, sample, summarise, and persist results.
    """
    cog_path = ensure_local_cog(config)
    wetland_classes = sorted(int(k) for k in config['wetlands']['wetland_classes'].keys())

    partitions = get_gbif_partition_files(config)
    if not partitions:
        logger.warning("No GBIF partitions found to process.")
        return

    existing_partition_behavior = get_existing_partition_behavior(config)
    logger.info(
        "Existing partition behavior: "
        f"{existing_partition_behavior}"
    )

    total_processed = 0
    total_skipped = 0
    total_empty = 0

    ecoregion_cog_path = ensure_local_ecoregion_cog(config)

    with rasterio.open(cog_path) as wetland_dataset:
        wetland_bounds = wetland_dataset.bounds
    with rasterio.open(ecoregion_cog_path) as ecoregion_dataset:
        ecoregion_bounds = ecoregion_dataset.bounds

    combined_bounds = (
        min(wetland_bounds.left, ecoregion_bounds.left),
        min(wetland_bounds.bottom, ecoregion_bounds.bottom),
        max(wetland_bounds.right, ecoregion_bounds.right),
        max(wetland_bounds.top, ecoregion_bounds.top),
    )

    logger.info(
        "Spatial coverage: "
        f"lon [{combined_bounds[0]:.2f}, {combined_bounds[2]:.2f}], "
        f"lat [{combined_bounds[1]:.2f}, {combined_bounds[3]:.2f}]"
    )

    parallel_workers = max(1, int(config['processing']['gbif_processing'].get('parallel_workers', 1)))
    total_partitions = len(partitions)

    logger.info(
        "Process pool configuration: "
        f"requested_workers={parallel_workers}, "
        f"available_cpu={os.cpu_count()}, "
        f"start_method='{mp.get_start_method(allow_none=True)}'"
    )

    tasks: List[Tuple[int, str]] = []
    for idx, partition_key in enumerate(partitions, start=1):
        prefix = f"[Partition {idx}/{total_partitions}]"
        if (
            existing_partition_behavior == 'skip'
            and partition_summary_exists(idx, config)
        ):
            total_skipped += 1
            logger.info(f"{prefix} Summary exists. Skipping.")
            continue
        tasks.append((idx, partition_key))

    if not tasks:
        logger.info("All partitions skipped (existing summaries). Nothing to process.")
    else:
        init_args = (
            config,
            combined_bounds,
            wetland_classes,
            str(cog_path),
            str(ecoregion_cog_path),
            total_partitions,
        )

        max_workers = min(parallel_workers, len(tasks))
        start_method_cfg = config['processing']['gbif_processing'].get('start_method')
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

        max_tasks_per_worker = config['processing']['gbif_processing'].get('max_tasks_per_worker')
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
    logger.info("GBIF PARTITION PROCESSING COMPLETE")
    logger.info("=" * 80)
    logger.info(f"Partitions processed: {total_processed}")
    logger.info(f"Partitions skipped (existing summaries): {total_skipped}")
    logger.info(f"Partitions with no data post-filter: {total_empty}")
    log_partition_summary_coverage(
        config=config,
        total_partitions=total_partitions,
        total_processed=total_processed,
        total_skipped=total_skipped,
        total_empty=total_empty,
    )


def main(config_path: str = "config.yaml") -> None:
    """Entry point for processing GBIF partitions."""
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)

    logger.info("=" * 80)
    logger.info("GBIF PROCESSING VIA RASTER SAMPLING")
    logger.info("=" * 80)

    process_partitions(config)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Process GBIF data with raster sampling.")
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file (default: config.yaml)",
    )
    args = parser.parse_args()
    main(args.config)
