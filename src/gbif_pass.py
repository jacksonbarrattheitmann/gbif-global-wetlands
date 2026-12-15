"""
Single GBIF pass (D1).

Each GBIF parquet partition is read from S3 once, base-filtered once (D2),
sampled once against the RESOLVE ecoregion raster (coastal-filled by default,
D15) and the GWL_FCS30 2020 wetland COG, tested against the 2020 tile coverage
(D14), and then handed to every enabled product (src/products/). Products write
their own per-partition intermediates; aggregation happens later in
generate_outputs.py.
"""

import argparse
import gc
import json
import multiprocessing as mp
from multiprocessing import util as mp_util
import os
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

import boto3
import numpy as np
import pandas as pd
import rasterio
from botocore import UNSIGNED
from botocore.config import Config
from loguru import logger
from rasterio.transform import rowcol

from products import PartitionContext, Product, get_enabled_products
from products.base import PASS_STATS_FILENAME
from utils import (
    ensure_directory,
    load_config,
    log_memory_usage,
    resolve_behavior,
    resolve_ecoregion_raster_path,
    resolve_tile_footprints_path,
    setup_logging,
    validate_config,
)

Bounds = Tuple[float, float, float, float]

# Columns the base filter needs; always read regardless of config gbif.columns.
BASE_FILTER_COLUMNS = {
    'species', 'kingdom', 'taxonrank', 'basisofrecord',
    'decimallatitude', 'decimallongitude', 'coordinateuncertaintyinmeters', 'year',
}

# D14: points without 2020 wetland-map coverage (out of the COG extent, masked, or
# outside every GWL_FCS30 2020 source tile while reading 0) get this class code.
# The 2020 COG has no nodata value: ocean, non-wetland land and no-tile areas are all 0.
WETLAND_2020_UNMAPPED = -1
# Fill value used for masked samples before the coverage test is applied.
WETLAND_2020_FILL_VALUE = 0
# Wetland classes of the 2020 layer (a non-zero class outside the footprints is still mapped).
WETLAND_2020_NON_WETLAND = 0

# D14: resolution (degrees) of the in-memory coverage grid built from the tile footprints.
# The 2020 tiles are aligned to 5 degrees, so a 0.1 degree grid represents them exactly.
COVERAGE_GRID_DEG = 0.1

FAILED_PARTITIONS_FILENAME = "failed_partitions.txt"

READ_ATTEMPTS = 3
READ_RETRY_BACKOFF_S = 10


# ---------------------------------------------------------------------------- filters
def apply_base_filter(df: pd.DataFrame, filters: Dict[str, Any], bounds: Bounds) -> pd.DataFrame:
    """
    D2 base filters, applied by the pass to every row: bounds, year range, kingdom,
    basis of record, taxon rank, non-null coordinates and species. The coordinate
    uncertainty cap is NOT applied here (see `apply_uncertainty_cap`).

    Returns a new frame with `year` as int32 and `coordinateuncertaintyinmeters`
    as float64 (NaN allowed).
    """
    missing = BASE_FILTER_COLUMNS - set(df.columns)
    if missing:
        raise ValueError(f"GBIF partition is missing base filter columns: {sorted(missing)}")

    min_lon, min_lat, max_lon, max_lat = bounds
    lat = pd.to_numeric(df['decimallatitude'], errors='coerce')
    lon = pd.to_numeric(df['decimallongitude'], errors='coerce')
    year = pd.to_numeric(df['year'], errors='coerce')

    keep = (
        lat.between(min_lat, max_lat)
        & lon.between(min_lon, max_lon)
        & year.between(filters['year_min'], filters['year_max'])
        & df['kingdom'].isin(filters['kingdoms'])
        & ~df['basisofrecord'].isin(filters['exclude_basis_of_record'])
        & df['species'].notna()
    )
    if filters.get('taxon_rank'):
        keep &= df['taxonrank'] == filters['taxon_rank']

    filtered = df.loc[keep.to_numpy(dtype=bool, na_value=False)]
    return filtered.assign(
        year=year.loc[filtered.index].astype(np.int32),
        coordinateuncertaintyinmeters=pd.to_numeric(
            filtered['coordinateuncertaintyinmeters'], errors='coerce'
        ).astype(np.float64),
    )


def apply_uncertainty_cap(df: pd.DataFrame, max_m: Optional[float]) -> pd.DataFrame:
    """
    D2 uncertainty cap, applied by products that need it: keep rows whose
    coordinate uncertainty is not null, >= 0 and < max_m. `max_m=None` keeps all rows.
    """
    if max_m is None:
        return df
    values = pd.to_numeric(df['coordinateuncertaintyinmeters'], errors='coerce')
    keep = values.notna() & (values >= 0) & (values < float(max_m))
    return df.loc[keep.to_numpy(dtype=bool, na_value=False)]


# ---------------------------------------------------------------------------- coverage (D14)
class CoverageGrid:
    """
    Boolean lon/lat grid (default 0.1 degree, 3600 x 1800 cells, ~6.5 MB) marking cells
    inside at least one GWL_FCS30 2020 source tile footprint (D14).

    Built from a CSV with columns tile,minx,miny,maxx,maxy (degrees, EPSG:4326). Footprint
    edges are snapped to the grid; with 5-degree aligned tiles this is exact.
    """

    def __init__(self, footprints: pd.DataFrame, cell_deg: float = COVERAGE_GRID_DEG):
        self.cell_deg = float(cell_deg)
        self.n_cols = int(round(360.0 / self.cell_deg))
        self.n_rows = int(round(180.0 / self.cell_deg))
        self.grid = np.zeros((self.n_rows, self.n_cols), dtype=bool)
        self.n_tiles = len(footprints)
        for row in footprints.itertuples(index=False):
            col0 = max(0, int(round((float(row.minx) + 180.0) / self.cell_deg)))
            col1 = min(self.n_cols, int(round((float(row.maxx) + 180.0) / self.cell_deg)))
            row0 = max(0, int(round((90.0 - float(row.maxy)) / self.cell_deg)))
            row1 = min(self.n_rows, int(round((90.0 - float(row.miny)) / self.cell_deg)))
            self.grid[row0:row1, col0:col1] = True

    @classmethod
    def from_csv(cls, path: Path, cell_deg: float = COVERAGE_GRID_DEG) -> "CoverageGrid":
        """Load footprints from `path` (columns tile,minx,miny,maxx,maxy)."""
        footprints = pd.read_csv(path)
        missing = {'minx', 'miny', 'maxx', 'maxy'} - set(footprints.columns)
        if missing:
            raise ValueError(f"Tile footprint file {path} is missing columns {sorted(missing)}")
        return cls(footprints, cell_deg)

    def covered(self, lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
        """True for points inside a tile footprint (points outside +-180/+-90 are False)."""
        cols = np.floor((np.asarray(lons, dtype=np.float64) + 180.0) / self.cell_deg)
        rows = np.floor((90.0 - np.asarray(lats, dtype=np.float64)) / self.cell_deg)
        valid = (cols >= 0) & (cols < self.n_cols) & (rows >= 0) & (rows < self.n_rows)
        out = np.zeros(len(cols), dtype=bool)
        out[valid] = self.grid[rows[valid].astype(np.int64), cols[valid].astype(np.int64)]
        return out


def load_coverage_grid(config: Dict[str, Any]) -> Optional[CoverageGrid]:
    """
    Coverage grid from wetlands.tile_footprints_csv (D14), or None when the key is
    explicitly null (footprint test disabled; extent/mask tests still apply).
    """
    path = resolve_tile_footprints_path(config)
    if path is None:
        return None
    if not path.exists():
        raise FileNotFoundError(f"GWL_FCS30 2020 tile footprint file not found: {path}")
    return CoverageGrid.from_csv(path)


# ---------------------------------------------------------------------------- sampling
@dataclass
class RasterSample:
    """Result of masked point sampling of a single-band raster."""

    values: np.ndarray          # int32; masked positions hold the fill value
    masked: np.ndarray          # bool; out-of-extent or masked by the dataset (nodata/alpha)
    out_of_extent: np.ndarray   # bool; point outside the raster grid


def sample_raster(
    dataset: rasterio.io.DatasetReader,
    lons: np.ndarray,
    lats: np.ndarray,
    chunk_size: int,
    fill_value: int,
) -> RasterSample:
    """
    Sample band 1 at each point using masked reads, in chunks of `chunk_size`
    points, so out-of-extent and nodata samples are detectable (D7).
    """
    n_points = len(lons)
    values = np.full(n_points, fill_value, dtype=np.int32)
    masked = np.ones(n_points, dtype=bool)
    if n_points == 0:
        return RasterSample(values, masked, np.zeros(0, dtype=bool))

    rows, cols = rowcol(dataset.transform, lons, lats)
    rows = np.asarray(rows)
    cols = np.asarray(cols)
    in_extent = (rows >= 0) & (rows < dataset.height) & (cols >= 0) & (cols < dataset.width)

    in_idx = np.flatnonzero(in_extent)
    for start in range(0, len(in_idx), chunk_size):
        sel = in_idx[start:start + chunk_size]
        samples = list(dataset.sample(zip(lons[sel], lats[sel]), indexes=1, masked=True))
        chunk_mask = np.fromiter(
            (bool(np.ma.getmaskarray(sample)[0]) for sample in samples), dtype=bool, count=len(sel)
        )
        chunk_values = np.fromiter(
            (sample.data[0] for sample in samples), dtype=np.float64, count=len(sel)
        )
        chunk_mask |= np.isnan(chunk_values)
        chunk_values[chunk_mask] = fill_value
        values[sel] = chunk_values.astype(np.int32)
        masked[sel] = chunk_mask
        del samples

    return RasterSample(values, masked, ~in_extent)


def sample_partition(
    df: pd.DataFrame,
    wetland_dataset: rasterio.io.DatasetReader,
    ecoregion_dataset: rasterio.io.DatasetReader,
    chunk_size: int,
    ecoregion_fallback: int,
    coverage: Optional[CoverageGrid] = None,
) -> Tuple[pd.DataFrame, Dict[str, int]]:
    """
    Add `ecoregion` (int32, fallback when masked/out-of-extent) and
    `wetland_class_2020` (int32) to `df`.

    D14: a point is UNMAPPED (`wetland_class_2020` = -1) when it is outside the 2020
    COG extent, masked, or reads 0 outside every 2020 tile footprint (`coverage`;
    skipped when None). A non-zero wetland class is always kept (the pixel was mapped).

    Returns the new frame and counters of masked / out-of-extent / unmapped samples.
    """
    lons = df['decimallongitude'].to_numpy(dtype=np.float64)
    lats = df['decimallatitude'].to_numpy(dtype=np.float64)

    wetland = sample_raster(wetland_dataset, lons, lats, chunk_size, WETLAND_2020_FILL_VALUE)
    ecoregion = sample_raster(ecoregion_dataset, lons, lats, chunk_size, ecoregion_fallback)

    unmapped = wetland.masked.copy()
    outside_footprints = np.zeros(len(lons), dtype=bool)
    if coverage is not None:
        outside_footprints = ~coverage.covered(lons, lats)
        unmapped |= outside_footprints & (wetland.values == WETLAND_2020_NON_WETLAND)
    classes = wetland.values.copy()
    classes[unmapped] = WETLAND_2020_UNMAPPED

    counters = {
        'wetland_2020_masked': int(wetland.masked.sum()),
        'wetland_2020_out_of_extent': int(wetland.out_of_extent.sum()),
        'wetland_2020_outside_footprints': int(outside_footprints.sum()),
        'wetland_2020_wetland_outside_footprints': int(
            (outside_footprints & ~wetland.masked & (wetland.values != WETLAND_2020_NON_WETLAND)).sum()
        ),
        'wetland_2020_unmapped': int(unmapped.sum()),
        'ecoregion_masked': int(ecoregion.masked.sum()),
    }
    sampled = df.assign(ecoregion=ecoregion.values, wetland_class_2020=classes)
    return sampled, counters


# ---------------------------------------------------------------------------- setup
def ensure_local_raster(path: str, description: str) -> Path:
    """Return the raster path or raise a FileNotFoundError naming what is missing."""
    raster_path = Path(path)
    if not raster_path.exists():
        raise FileNotFoundError(
            f"{description} not found at {raster_path}. Sync the data directory or run the prepare stage."
        )
    return raster_path


def get_combined_bounds(*raster_paths: Path) -> Bounds:
    """Union of the bounds of the given rasters (legacy spatial pre-filter)."""
    lefts, bottoms, rights, tops = [], [], [], []
    for path in raster_paths:
        with rasterio.open(path) as dataset:
            lefts.append(dataset.bounds.left)
            bottoms.append(dataset.bounds.bottom)
            rights.append(dataset.bounds.right)
            tops.append(dataset.bounds.top)
    return min(lefts), min(bottoms), max(rights), max(tops)


def get_gbif_partition_files(config: Dict[str, Any]) -> Tuple[List[str], int]:
    """
    List ALL GBIF parquet partition keys of the snapshot (sorted, anonymous S3). The
    1-based position in this listing is the partition index used in intermediate file
    names; `select_partition_window` picks the slice to process.

    Returns:
        (sorted partition keys, number of partitions available in the snapshot)
    """
    gbif_bucket = config['gbif']['bucket']
    gbif_path = config['gbif']['base_path'].rstrip('/') + '/'
    logger.info(f"Listing GBIF partitions from s3://{gbif_bucket}/{gbif_path}")

    s3_client = boto3.client('s3', config=Config(signature_version=UNSIGNED))
    paginator = s3_client.get_paginator('list_objects_v2')
    partition_files: List[str] = []
    for page in paginator.paginate(Bucket=gbif_bucket, Prefix=gbif_path):
        for obj in page.get('Contents', []):
            key = obj['Key']
            if key.endswith('/') or '_metadata' in key or '_common_metadata' in key:
                continue
            if obj['Size'] > 0:
                partition_files.append(key)
    partition_files.sort()

    logger.info(f"Found {len(partition_files)} GBIF partitions.")
    return partition_files, len(partition_files)


def select_partition_window(
    partitions: List[str], pass_cfg: Dict[str, Any]
) -> Tuple[int, List[str]]:
    """
    Partition window to process: start at processing.gbif_pass.partition_start (1-based,
    null = 1) and take at most max_partitions partitions (null/0 = to the end).

    Returns:
        (1-based index of the first selected partition, selected keys). Intermediates keep
        the TRUE partition index (start, start + 1, ...), never the position in the window.
    """
    start = int(pass_cfg.get('partition_start') or 1)
    if start < 1:
        raise ValueError("processing.gbif_pass.partition_start must be >= 1 (1-based)")
    if partitions and start > len(partitions):
        raise ValueError(
            f"processing.gbif_pass.partition_start={start} is beyond the {len(partitions)} "
            "partitions of the snapshot"
        )
    max_partitions = pass_cfg.get('max_partitions')
    stop = start - 1 + int(max_partitions) if max_partitions else len(partitions)
    return start, partitions[start - 1:stop]


def get_existing_partition_behavior(config: Dict[str, Any]) -> str:
    """Resolve skip/overwrite for existing intermediates (env GBIF_EXISTING_PARTITION_BEHAVIOR wins)."""
    return resolve_behavior(
        config['processing']['gbif_pass'].get('existing_partition_behavior'),
        env_var='GBIF_EXISTING_PARTITION_BEHAVIOR',
        setting_name='processing.gbif_pass.existing_partition_behavior',
        default='skip',
    )


def get_pass_columns(config: Dict[str, Any], products: Iterable[Product]) -> List[str]:
    """GBIF columns to read: config gbif.columns + base filter columns + product extras."""
    columns = set(config['gbif']['columns']) | BASE_FILTER_COLUMNS
    for product in products:
        columns |= set(product.extra_columns())
    return sorted(columns)


def plan_tasks(
    partitions: List[str],
    products: List[Product],
    behavior: str,
    start: int = 1,
    total: Optional[int] = None,
) -> Tuple[List[Tuple[int, str, Tuple[str, ...]]], int]:
    """
    Decide which products each partition is dispatched to.

    `partitions` is the selected window; its first key has the true 1-based partition
    index `start`. `total` (default: last index of the window) is only used for logging.
    With behavior 'skip', a partition is skipped only if EVERY enabled product
    reports partition_done; otherwise it is dispatched to the products not done.

    Returns:
        (tasks as (partition_idx, key, product names), number of skipped partitions)
    """
    total = total if total is not None else start - 1 + len(partitions)
    tasks: List[Tuple[int, str, Tuple[str, ...]]] = []
    skipped = 0
    for idx, key in enumerate(partitions, start=start):
        ctx = PartitionContext(partition_idx=idx, partition_key=key, total_partitions=total)
        if behavior == 'overwrite':
            pending = tuple(product.name for product in products)
        else:
            pending = tuple(product.name for product in products if not product.partition_done(ctx))
        if pending:
            tasks.append((idx, key, pending))
        else:
            skipped += 1
    return tasks, skipped


def sampling_signature(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    What the shared per-row columns depend on besides the snapshot: the ecoregion raster
    (D15) and the 2020 coverage test (D14). Stored in pass stats; intermediates written
    under a different signature must not be mixed with new ones.
    """
    footprints = resolve_tile_footprints_path(config)
    return {
        'ecoregion_raster': resolve_ecoregion_raster_path(config).name,
        'wetland_coverage': f"D14:{footprints.name}" if footprints is not None else "D14:extent-only",
    }


def base_filter_settings(config: Dict[str, Any]) -> Dict[str, Any]:
    """D2 base filters as stored in pass stats (the uncertainty cap is per product)."""
    return {k: v for k, v in config['gbif']['filters'].items() if k != 'coordinate_uncertainty_max_m'}


def check_snapshot_consistency(config: Dict[str, Any], products: List[Product], behavior: str) -> None:
    """
    Refuse to skip partitions whose intermediates were produced from another GBIF
    snapshot (partition indices would refer to different files) or with another
    ecoregion raster / coverage test (D14, D15: per-row ecoregion and wetland class differ).

    Stats are written at pass START (status "running") as well as at the end, so a resume
    after a killed run is validated against the settings that run was started with. A
    "running" pass that was overwriting intermediates written under DIFFERENT settings
    (`mixed_settings_risk`) may have left old and new intermediates side by side; skip is
    refused until an overwrite pass finishes.
    """
    if behavior != 'skip':
        return
    snapshot = config['gbif']['snapshot_date']
    signature = sampling_signature(config)
    for product in products:
        stats = product.load_pass_stats()
        if not stats or not any(product.intermediate_dir.glob(f"{product.intermediate_prefix}_*.parquet")):
            continue
        if stats.get('mixed_settings_risk'):
            raise ValueError(
                f"[{product.name}] intermediates in {product.intermediate_dir} may mix two settings: an "
                f"overwrite pass that changed snapshot/filters/sampling ended with status "
                f"'{stats.get('status')}'. Re-run with existing_partition_behavior=overwrite over every "
                "partition present, or clear that directory."
            )
        if stats.get('snapshot_date') != snapshot:
            raise ValueError(
                f"[{product.name}] intermediates in {product.intermediate_dir} come from snapshot "
                f"{stats.get('snapshot_date')}, config is {snapshot}. Use "
                "existing_partition_behavior=overwrite or clear that directory."
            )
        previous = {key: stats.get(key) for key in signature}
        if previous != signature:
            raise ValueError(
                f"[{product.name}] intermediates in {product.intermediate_dir} were written with "
                f"{previous}, config now gives {signature} (D14/D15). Use "
                "existing_partition_behavior=overwrite or clear that directory."
            )
        # D2: base filters (year range, kingdoms, ...) and the product's uncertainty cap shape
        # every intermediate; a resumed pass must not mix two filter settings.
        filters = {'base_filters': base_filter_settings(config), 'uncertainty_cap_m': product.uncertainty_cap_m()}
        previous = {key: stats[key] for key in filters if key in stats}
        if any(previous[key] != filters[key] for key in previous):
            raise ValueError(
                f"[{product.name}] intermediates in {product.intermediate_dir} were written with "
                f"filters {previous}, config now gives {filters} (D2). Use "
                "existing_partition_behavior=overwrite or clear that directory."
            )


# ---------------------------------------------------------------------------- workers
_worker_state: Dict[str, Any] = {}


def _close_worker_resources() -> None:
    """Close rasters and product resources held by a worker process."""
    for product in _worker_state.get('products', {}).values():
        try:
            product.worker_close()
        except Exception:
            logger.exception(f"[{product.name}] worker_close failed")
    for key in ('wetland_dataset', 'ecoregion_dataset'):
        dataset = _worker_state.get(key)
        if dataset is not None:
            dataset.close()
    _worker_state.clear()


def _configure_worker_logging(config: Dict[str, Any]) -> None:
    """Workers log to stderr only (the parent owns the log file)."""
    log_config = config.get('logging', {})
    logger.remove()
    logger.add(
        sys.stderr,
        format=log_config.get('format', "{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {message}"),
        level=log_config.get('level', 'INFO'),
        colorize=log_config.get('colorize', True),
    )


def _set_gdal_cache(config: Dict[str, Any]) -> None:
    """Apply performance.raster_cache_max_gb as GDAL_CACHEMAX for this worker."""
    cache_gb = config.get('performance', {}).get('raster_cache_max_gb')
    if cache_gb is None:
        return
    cache_mb = int(float(cache_gb) * 1024)
    if cache_mb > 0:
        os.environ['GDAL_CACHEMAX'] = str(cache_mb)


def _initialize_worker(
    config: Dict[str, Any],
    bounds: Bounds,
    wetland_cog_path: str,
    ecoregion_cog_path: str,
    columns: List[str],
    product_names: List[str],
    total_partitions: int,
) -> None:
    """
    Pool initializer: open shared rasters once and run every product's worker_init.

    Initialisation errors are stored rather than raised (a raising initializer only
    surfaces as an opaque BrokenProcessPool); each task then fails with the traceback.
    """
    global _worker_state
    _configure_worker_logging(config)
    _set_gdal_cache(config)
    _worker_state = {
        'config': config,
        'bounds': bounds,
        'columns': columns,
        'total_partitions': total_partitions,
        'chunk_size': int(config['gbif']['sampling']['chunk_size']),
        'ecoregion_fallback': int(config['ecoregion'].get('fallback_value', -1)),
        'products': {},
        'init_error': None,
    }
    # Runs when the worker exits normally (executor shutdown or max_tasks_per_worker recycling).
    mp_util.Finalize(None, _close_worker_resources, exitpriority=10)
    try:
        _worker_state['wetland_dataset'] = rasterio.open(wetland_cog_path)
        _worker_state['ecoregion_dataset'] = rasterio.open(ecoregion_cog_path)
        _worker_state['coverage'] = load_coverage_grid(config)   # D14
        products = {product.name: product for product in get_enabled_products(config, product_names)}
        for product in products.values():
            product.worker_init()
            _worker_state['products'][product.name] = product
    except Exception:
        _worker_state['init_error'] = traceback.format_exc()
        logger.error(f"[Worker init] PID {os.getpid()} failed:\n{_worker_state['init_error']}")


def read_partition(bucket: str, key: str, columns: List[str]) -> pd.DataFrame:
    """
    Read selected columns of one GBIF parquet partition anonymously from S3,
    retrying any read error (network hiccups are common over ~10k reads) up to
    READ_ATTEMPTS times with linear backoff.
    """
    attempt = 1
    while True:
        try:
            return pd.read_parquet(
                f"s3://{bucket}/{key}",
                columns=columns,
                engine='pyarrow',
                storage_options={'anon': True},
            )
        except Exception as exc:
            if attempt >= READ_ATTEMPTS:
                raise
            logger.warning(f"Read of {key} failed (attempt {attempt}/{READ_ATTEMPTS}): {exc}; retrying")
            time.sleep(READ_RETRY_BACKOFF_S * attempt)
            attempt += 1


def process_dataframe(
    df: pd.DataFrame,
    state: Dict[str, Any],
    ctx: PartitionContext,
    product_names: Tuple[str, ...],
) -> Dict[str, int]:
    """
    Base-filter, sample and dispatch one partition frame to the named products.
    Empty frames are dispatched too so products can mark the partition done.

    Returns per-partition counters.
    """
    config = state['config']
    rows_read = len(df)
    df = apply_base_filter(df, config['gbif']['filters'], state['bounds'])
    df, counters = sample_partition(
        df,
        state['wetland_dataset'],
        state['ecoregion_dataset'],
        state['chunk_size'],
        state['ecoregion_fallback'],
        state.get('coverage'),
    )
    counters.update(rows_read=rows_read, rows_base_filtered=len(df))
    logger.info(
        f"{ctx.log_prefix} rows read={rows_read:,}, base-filtered={len(df):,}, "
        f"wetland_2020 unmapped={counters['wetland_2020_unmapped']:,} "
        f"(out-of-extent={counters['wetland_2020_out_of_extent']:,}, "
        f"masked={counters['wetland_2020_masked']:,}, "
        f"outside tile footprints={counters['wetland_2020_outside_footprints']:,}, "
        f"of which wetland class kept={counters['wetland_2020_wetland_outside_footprints']:,}), "
        f"ecoregion masked={counters['ecoregion_masked']:,}"
    )
    for name in product_names:
        state['products'][name].process_partition(df, ctx)
    del df
    return counters


def _process_partition_worker(task: Tuple[int, str, Tuple[str, ...]]) -> Dict[str, Any]:
    """
    Worker entry point: read, filter, sample and dispatch one partition.
    Never raises; failures are returned with their traceback for the parent to handle.
    """
    idx, key, product_names = task
    state = _worker_state
    ctx = PartitionContext(partition_idx=idx, partition_key=key, total_partitions=state['total_partitions'])
    result: Dict[str, Any] = {'partition_idx': idx, 'partition_key': key, 'products': list(product_names)}
    started = time.monotonic()
    try:
        if state['init_error']:
            raise RuntimeError(f"Worker initialisation failed:\n{state['init_error']}")
        df = read_partition(state['config']['gbif']['bucket'], key, state['columns'])
        result.update(process_dataframe(df, state, ctx, product_names))
        result['status'] = 'processed'
        del df
    except Exception as exc:
        result['status'] = 'failed'
        result['error'] = f"{type(exc).__name__}: {exc}"
        result['traceback'] = traceback.format_exc()
        logger.error(f"{ctx.log_prefix} FAILED ({key}):\n{result['traceback']}")
    finally:
        gc.collect()
    result['seconds'] = round(time.monotonic() - started, 2)
    if result['status'] == 'processed':
        log_memory_usage(ctx.log_prefix)
    return result


# ---------------------------------------------------------------------------- reporting
def _utc_now() -> str:
    """Current UTC time as ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def product_coverage(product: Product, total_partitions: int, start: int = 1) -> Dict[str, Any]:
    """Count which expected intermediates (partitions start .. start + total - 1) exist for a product."""
    expected = range(start, start + total_partitions)
    present = [idx for idx in expected if product.intermediate_path(idx).exists()]
    missing = sorted(set(expected) - set(present))
    return {
        'expected': total_partitions,
        'present': len(present),
        'missing_count': len(missing),
        'missing_examples': missing[:20],
    }


def log_coverage_report(
    products: List[Product], total_partitions: int, start: int = 1
) -> Dict[str, Dict[str, Any]]:
    """Log and return per-product intermediate coverage for partitions start .. start + total - 1."""
    logger.info("=" * 80)
    logger.info(f"PARTITION COVERAGE REPORT (partitions {start}..{start + total_partitions - 1})")
    coverage: Dict[str, Dict[str, Any]] = {}
    for product in products:
        cov = product_coverage(product, total_partitions, start)
        coverage[product.name] = cov
        line = f"[{product.name}] intermediates {cov['present']}/{cov['expected']}"
        if cov['missing_count']:
            logger.warning(f"{line}; missing {cov['missing_count']} (e.g. {cov['missing_examples'][:10]})")
        else:
            logger.info(f"{line}; complete")
    logger.info("=" * 80)
    return coverage


def _settings_record(config: Dict[str, Any], product: Product) -> Dict[str, Any]:
    """Settings that shape every intermediate of a product (compared on skip-resume)."""
    return {
        'snapshot_date': config['gbif']['snapshot_date'],
        'base_filters': base_filter_settings(config),
        'uncertainty_cap_m': product.uncertainty_cap_m(),
        **sampling_signature(config),
    }


def _run_history(previous: Dict[str, Any], snapshot: str, total_partitions: int, partition_start: int) -> List[Dict[str, Any]]:
    """
    Earlier runs kept while the snapshot and partition window are unchanged (resumed runs);
    otherwise the history restarts. A run still marked "running" never wrote its final
    record (killed), so it is kept as "interrupted".
    """
    if not (
        previous.get('snapshot_date') == snapshot
        and previous.get('total_partitions') == total_partitions
        and int(previous.get('partition_start') or 1) == partition_start
    ):
        return []
    return [
        dict(run, status='interrupted') if run.get('status') == 'running' else run
        for run in previous.get('runs', [])
    ]


def _write_stats_file(product: Product, stats: Dict[str, Any]) -> None:
    """Atomic write: a truncated stats file would break every later skip-resume (json.load)."""
    ensure_directory(str(product.intermediate_dir))
    path = product.intermediate_dir / PASS_STATS_FILENAME
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp_path, 'w') as handle:
        json.dump(stats, handle, indent=2)
    os.replace(tmp_path, path)


def _has_intermediates_outside(product: Product, first: int, last: int) -> bool:
    """True when the product directory holds intermediates outside partitions first..last."""
    prefix = f"{product.intermediate_prefix}_"
    for path in product.intermediate_dir.glob(f"{prefix}*.parquet"):
        digits = path.stem[len(prefix):]
        if digits.isdigit() and not first <= int(digits) <= last:
            return True
    return False


def write_pass_stats_start(
    config: Dict[str, Any],
    products: List[Product],
    run_record: Dict[str, Any],
    total_partitions: int,
    partitions_available: int,
    dispatched: Dict[str, int],
    partition_start: int = 1,
) -> Dict[str, Dict[str, Any]]:
    """
    Write <intermediate_dir>/<product>/_pass_stats.json at pass START with status
    "running" (snapshot, filters, cap, sampling signature, window, start time), so a
    resume after a killed run can still validate config consistency. The end-of-pass
    `write_pass_stats` overwrites it with the final record.

    Returns per-product state (run history, mixed-settings flag) for `write_pass_stats`.
    """
    snapshot = config['gbif']['snapshot_date']
    state: Dict[str, Dict[str, Any]] = {}
    for product in products:
        previous = product.load_pass_stats() or {}
        settings = _settings_record(config, product)
        has_files = any(product.intermediate_dir.glob(f"{product.intermediate_prefix}_*.parquet"))
        # Overwriting intermediates written under other settings: until an overwrite pass
        # finishes, old and new files may sit side by side (check_snapshot_consistency).
        changed = bool(previous) and has_files and any(
            key in previous and previous[key] != value for key, value in settings.items()
        )
        state[product.name] = {
            'history': _run_history(previous, snapshot, total_partitions, partition_start),
            'mixed_settings_risk': bool(previous.get('mixed_settings_risk')) or changed,
        }
        stats = _build_pass_stats(
            config, product, settings, run_record, total_partitions, partitions_available, dispatched,
            partition_start, product_coverage(product, total_partitions, partition_start), state[product.name],
        )
        _write_stats_file(product, stats)
    return state


def _build_pass_stats(
    config: Dict[str, Any],
    product: Product,
    settings: Dict[str, Any],
    run_record: Dict[str, Any],
    total_partitions: int,
    partitions_available: int,
    dispatched: Dict[str, int],
    partition_start: int,
    coverage: Dict[str, Any],
    state: Dict[str, Any],
) -> Dict[str, Any]:
    """One product's pass stats record (shared by the start and end writes)."""
    gbif_cfg = config['gbif']
    product_run = dict(run_record, partitions_dispatched=dispatched.get(product.name, 0))
    return {
        'product': product.name,
        'status': run_record['status'],
        'started_at': run_record['started_at'],
        'updated_at': _utc_now(),
        'gbif_bucket': gbif_cfg['bucket'],
        'base_path': gbif_cfg['base_path'],
        **settings,
        'partitions_available': partitions_available,
        'max_partitions': config['processing']['gbif_pass'].get('max_partitions'),
        'partition_start': partition_start,
        'partition_end': partition_start + total_partitions - 1,
        'total_partitions': total_partitions,
        'coverage': coverage,
        'mixed_settings_risk': state['mixed_settings_risk'],
        'runs': state['history'] + [product_run],
    }


def write_pass_stats(
    config: Dict[str, Any],
    products: List[Product],
    run_record: Dict[str, Any],
    total_partitions: int,
    partitions_available: int,
    dispatched: Dict[str, int],
    partition_start: int = 1,
    start_state: Optional[Dict[str, Dict[str, Any]]] = None,
) -> None:
    """
    Write the final <intermediate_dir>/<product>/_pass_stats.json for each product,
    replacing the "running" record of `write_pass_stats_start`. Runs are appended while
    the snapshot and partition window are unchanged (resumed runs); otherwise the history
    restarts. The window (partition_start .. partition_end, true 1-based indices) tells
    aggregation which intermediates belong to this pass.
    """
    coverage = log_coverage_report(products, total_partitions, partition_start)
    partition_end = partition_start + total_partitions - 1
    for product in products:
        state = (start_state or {}).get(product.name)
        if state is None:   # no start record (direct call): derive history from the file
            previous = product.load_pass_stats() or {}
            state = {
                'history': _run_history(previous, config['gbif']['snapshot_date'], total_partitions, partition_start),
                'mixed_settings_risk': bool(previous.get('mixed_settings_risk')),
            }
        # The mixed-settings risk ends only when a pass completes and no intermediate outside
        # its window (possibly written under the old settings) remains.
        mixed = state['mixed_settings_risk'] and (
            run_record['status'] != 'complete'
            or _has_intermediates_outside(product, partition_start, partition_end)
        )
        stats = _build_pass_stats(
            config, product, _settings_record(config, product), run_record, total_partitions,
            partitions_available, dispatched, partition_start, coverage[product.name],
            dict(state, mixed_settings_risk=mixed),
        )
        _write_stats_file(product, stats)


def write_failed_partitions(config: Dict[str, Any], failures: List[Dict[str, Any]]) -> Optional[Path]:
    """Write failed partitions of this run to <log_dir>/failed_partitions.txt (removed when none)."""
    path = Path(config['local_storage']['log_dir']) / FAILED_PARTITIONS_FILENAME
    if not failures:
        if path.exists():
            path.unlink()
        return None
    ensure_directory(str(path.parent))
    with open(path, 'w') as handle:
        handle.write("partition_idx\tpartition_key\tproducts\terror\n")
        for failure in sorted(failures, key=lambda item: item['partition_idx']):
            error = failure['error'].replace('\n', ' ').replace('\t', ' ')
            handle.write(
                f"{failure['partition_idx']}\t{failure['partition_key']}\t"
                f"{','.join(failure['products'])}\t{error}\n"
            )
    return path


# ---------------------------------------------------------------------------- driver
def run_gbif_pass(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Run the single GBIF pass for every enabled product.

    Returns:
        The run record (counts, timings, status) also stored in each product's pass stats.
    """
    products = get_enabled_products(config)
    if not products:
        logger.warning("No enabled products with available modules; nothing to do in the GBIF pass.")
        return {'status': 'no_products'}
    logger.info(
        "Products: " + ", ".join(
            f"{product.name} (uncertainty cap: {product.uncertainty_cap_m()})" for product in products
        )
    )

    wetland_cog_path = ensure_local_raster(config['local_storage']['wetlands_cog_path'], "Wetlands COG")
    # D15: the coastal-filled ecoregion raster when ecoregion.coastal_fill_pixels > 0.
    ecoregion_cog_path = ensure_local_raster(str(resolve_ecoregion_raster_path(config)), "Ecoregion raster")
    logger.info(f"Ecoregion raster: {ecoregion_cog_path.name}")
    coverage = load_coverage_grid(config)   # D14 preflight: fail early on a bad footprint file
    if coverage is None:
        logger.warning("wetlands.tile_footprints_csv is null: 2020 coverage test uses extent/mask only (D14)")
    else:
        logger.info(f"2020 wetland coverage: {coverage.n_tiles} tile footprints (D14)")
    # Preflight: run each product's worker hooks once in the parent so missing inputs
    # (e.g. the proximity COG) fail before any partition is read.
    for product in products:
        product.worker_init()
        product.worker_close()

    pass_cfg = config['processing']['gbif_pass']
    behavior = get_existing_partition_behavior(config)
    check_snapshot_consistency(config, products, behavior)

    all_partitions, partitions_available = get_gbif_partition_files(config)
    if not all_partitions:
        raise RuntimeError("No GBIF partitions found to process.")
    partition_start, partitions = select_partition_window(all_partitions, pass_cfg)
    total_partitions = len(partitions)
    logger.info(
        f"Partition window: {partition_start}..{partition_start + total_partitions - 1} "
        f"({total_partitions} of {partitions_available})"
    )

    bounds = get_combined_bounds(wetland_cog_path, ecoregion_cog_path)
    logger.info(
        f"Spatial coverage: lon [{bounds[0]:.2f}, {bounds[2]:.2f}], lat [{bounds[1]:.2f}, {bounds[3]:.2f}]"
    )

    tasks, skipped = plan_tasks(partitions, products, behavior, partition_start, partitions_available)
    dispatched = {product.name: sum(product.name in task[2] for task in tasks) for product in products}
    logger.info(
        f"Existing partition behavior: {behavior}; partitions to process: {len(tasks)}, "
        f"skipped (all products done): {skipped}; per product: {dispatched}"
    )

    run_record: Dict[str, Any] = {
        'started_at': _utc_now(),
        'finished_at': None,
        'status': 'running',
        'existing_partition_behavior': behavior,
        'partitions_processed': 0,
        'partitions_skipped': skipped,
        'partitions_empty_after_base_filter': 0,
        'partitions_failed': [],
        'rows_read': 0,
        'rows_base_filtered': 0,
        'rows_wetland_2020_masked': 0,
        'rows_wetland_2020_out_of_extent': 0,
        'rows_wetland_2020_outside_footprints': 0,
        'rows_wetland_2020_wetland_outside_footprints': 0,
        'rows_wetland_2020_unmapped': 0,
        'rows_ecoregion_masked': 0,
    }
    failures: List[Dict[str, Any]] = []
    continue_on_error = bool(pass_cfg.get('continue_on_partition_error', False))
    # Status "running" record now, so a killed pass still leaves its settings behind.
    start_state = write_pass_stats_start(config, products, run_record, total_partitions,
                                         partitions_available, dispatched, partition_start)

    try:
        if tasks:
            _run_pool(config, tasks, products, bounds, wetland_cog_path, ecoregion_cog_path,
                      partitions_available, run_record, failures, continue_on_error)
        run_record['status'] = 'complete' if not failures else 'completed_with_failures'
    except BaseException:
        run_record['status'] = 'failed'
        raise
    finally:
        run_record['finished_at'] = _utc_now()
        run_record['partitions_failed'] = sorted(failure['partition_idx'] for failure in failures)
        failed_path = write_failed_partitions(config, failures)
        write_pass_stats(config, products, run_record, total_partitions, partitions_available, dispatched,
                         partition_start, start_state)
        logger.info(
            f"GBIF pass {run_record['status']}: processed={run_record['partitions_processed']}, "
            f"skipped={run_record['partitions_skipped']}, "
            f"empty={run_record['partitions_empty_after_base_filter']}, failed={len(failures)}, "
            f"rows read={run_record['rows_read']:,}, base-filtered={run_record['rows_base_filtered']:,}, "
            f"wetland_2020 unmapped (D14): {run_record['rows_wetland_2020_unmapped']:,}"
        )
        if failed_path:
            logger.error(f"{len(failures)} partition(s) failed; see {failed_path}")
    return run_record


def _create_executor(
    config: Dict[str, Any],
    n_tasks: int,
    initializer: Callable[..., None],
    init_args: Tuple[Any, ...],
) -> ProcessPoolExecutor:
    """
    Build one worker pool. ProcessPoolExecutor (rather than multiprocessing.Pool)
    is used because it raises BrokenProcessPool when a worker dies abruptly
    (OOM kill, segfault) instead of waiting forever for the lost task.

    `max_tasks_per_child` is deliberately NOT used: in CPython 3.12 (gh-115634) a worker
    that exits after its quota is not replaced (the idle-worker semaphore is consumed
    instead), so the pool drains to zero workers and the remaining futures hang forever.
    Worker recycling is done by `_iter_pool_results` (one fresh pool per batch).
    """
    pass_cfg = config['processing']['gbif_pass']
    max_workers = min(max(1, int(pass_cfg.get('parallel_workers', 1))), n_tasks)
    start_method = pass_cfg.get('start_method')
    ctx = mp.get_context(start_method) if start_method else mp.get_context()
    logger.info(
        f"Launching pool: tasks={n_tasks}, workers={max_workers}, start_method='{ctx.get_start_method()}', "
        f"cpu={os.cpu_count()}"
    )
    return ProcessPoolExecutor(
        max_workers=max_workers, mp_context=ctx, initializer=initializer, initargs=init_args,
    )


def _iter_pool_results(
    config: Dict[str, Any],
    tasks: List[Any],
    worker_fn: Callable[[Any], Dict[str, Any]],
    initializer: Callable[..., None],
    init_args: Tuple[Any, ...],
) -> Iterator[Dict[str, Any]]:
    """
    Run `worker_fn` over `tasks` and yield results as they complete. With
    processing.gbif_pass.max_tasks_per_worker set, tasks run in batches of
    workers x max_tasks_per_worker on a FRESH pool per batch (workers exit between
    batches, running their worker_close hooks), which bounds per-worker memory growth
    without relying on ProcessPoolExecutor's broken max_tasks_per_child.
    """
    pass_cfg = config['processing']['gbif_pass']
    workers = min(max(1, int(pass_cfg.get('parallel_workers', 1))), max(1, len(tasks)))
    max_tasks = pass_cfg.get('max_tasks_per_worker')
    batch_size = workers * int(max_tasks) if max_tasks else len(tasks)
    n_batches = -(-len(tasks) // batch_size) if tasks else 0
    for number, offset in enumerate(range(0, len(tasks), batch_size), start=1):
        batch = tasks[offset:offset + batch_size]
        if n_batches > 1:
            logger.info(f"Worker batch {number}/{n_batches} ({len(batch)} tasks; fresh workers per batch)")
        executor = _create_executor(config, len(batch), initializer, init_args)
        try:
            futures = [executor.submit(worker_fn, task) for task in batch]
            for future in as_completed(futures):
                yield future.result()
        except BaseException:
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        # Graceful shutdown so workers exit normally and run their product worker_close hooks.
        executor.shutdown(wait=True)


def _record_result(run_record: Dict[str, Any], result: Dict[str, Any]) -> None:
    """Add a processed partition's counters to the run record."""
    run_record['partitions_processed'] += 1
    if result['rows_base_filtered'] == 0:
        run_record['partitions_empty_after_base_filter'] += 1
    for key in ('rows_read', 'rows_base_filtered'):
        run_record[key] += result[key]
    for key in ('wetland_2020_masked', 'wetland_2020_out_of_extent', 'wetland_2020_outside_footprints',
                'wetland_2020_wetland_outside_footprints', 'wetland_2020_unmapped', 'ecoregion_masked'):
        run_record[f'rows_{key}'] += result.get(key, 0)


def _run_pool(
    config: Dict[str, Any],
    tasks: List[Tuple[int, str, Tuple[str, ...]]],
    products: List[Product],
    bounds: Bounds,
    wetland_cog_path: Path,
    ecoregion_cog_path: Path,
    total_partitions: int,
    run_record: Dict[str, Any],
    failures: List[Dict[str, Any]],
    continue_on_error: bool,
) -> None:
    """Run tasks on the process pool, updating run_record/failures as results arrive."""
    init_args = (
        config, bounds, str(wetland_cog_path), str(ecoregion_cog_path),
        get_pass_columns(config, products), [product.name for product in products], total_partitions,
    )
    started = time.monotonic()
    results = _iter_pool_results(config, tasks, _process_partition_worker, _initialize_worker, init_args)
    try:
        for done, result in enumerate(results, start=1):
            if result['status'] == 'failed':
                failures.append(result)
                if not continue_on_error:
                    raise RuntimeError(
                        f"Partition {result['partition_idx']} ({result['partition_key']}) failed: "
                        f"{result['error']}\n{result['traceback']}"
                    )
                logger.error(f"Partition {result['partition_idx']} failed; continuing (continue_on_partition_error)")
            else:
                _record_result(run_record, result)
            eta_min = (time.monotonic() - started) / done * (len(tasks) - done) / 60
            logger.info(
                f"Progress {done}/{len(tasks)} (partition {result['partition_idx']} "
                f"{result['status']} in {result['seconds']}s; ETA {eta_min:.1f} min)"
            )
    except BrokenProcessPool as exc:
        raise RuntimeError(
            "A GBIF pass worker died abruptly (out of memory or crash?). Lower "
            "processing.gbif_pass.parallel_workers and re-run with existing_partition_behavior=skip."
        ) from exc
    finally:
        # No-op after normal exhaustion (pools already shut down gracefully); on error this
        # cancels pending work and stops the current pool.
        results.close()


def main(config_path: str = "config.yaml") -> None:
    """Entry point for the single GBIF pass."""
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)
    logger.info("=" * 80)
    logger.info("GBIF PASS (single read, many products)")
    logger.info("=" * 80)
    run_gbif_pass(config)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Single GBIF pass feeding all enabled products.")
    parser.add_argument("--config", type=str, default="config.yaml",
                        help="Path to configuration file (default: config.yaml)")
    args = parser.parse_args()
    main(args.config)
