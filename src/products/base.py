"""
Product framework for the single GBIF pass (D1).

A product receives every base-filtered GBIF partition (with ecoregion and 2020
wetland class already sampled), writes its own per-partition intermediate, and
owns the aggregation of those intermediates into final outputs.
"""

import gc
import gzip
import io
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional, Sequence, Set

import numpy as np
import pandas as pd
from loguru import logger

from utils import log_memory_usage

PASS_STATS_FILENAME = "_pass_stats.json"


@dataclass(frozen=True)
class PartitionContext:
    """Identifies the GBIF partition being processed."""

    partition_idx: int          # 1-based index into the sorted partition listing
    partition_key: str          # S3 key of the partition
    total_partitions: int

    @property
    def log_prefix(self) -> str:
        """Prefix used for per-partition log lines."""
        return f"[Partition {self.partition_idx}/{self.total_partitions}]"


class Product:
    """
    Base class for GBIF pass products.

    Subclasses set `name` (the key under `products:` in config.yaml and the
    intermediate subdirectory name) and `intermediate_prefix`, and implement
    `process_partition` and `aggregate`. Instances are created once in the parent
    process (for skip checks and aggregation) and once per worker process.
    """

    name: ClassVar[str] = "abstract"
    intermediate_prefix: ClassVar[str] = "partition_summary"

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.product_config: Dict[str, Any] = (config.get('products') or {}).get(self.name) or {}

    # ------------------------------------------------------------------ configuration
    def enabled(self) -> bool:
        """Return True when products.<name>.enabled is true."""
        return bool(self.product_config.get('enabled', False))

    def requires_uncertainty_cap(self) -> bool:
        """D2: whether this product applies the coordinate-uncertainty cap itself."""
        return True

    def uncertainty_cap_m(self) -> Optional[float]:
        """Cap (metres) this product applies, or None when it keeps all uncertainty values."""
        if not self.requires_uncertainty_cap():
            return None
        value = self.config['gbif']['filters'].get('coordinate_uncertainty_max_m')
        return None if value is None else float(value)

    def extra_columns(self) -> Set[str]:
        """GBIF columns needed beyond the pass default set (config gbif.columns)."""
        return set()

    @property
    def intermediate_dir(self) -> Path:
        """Directory holding this product's per-partition intermediates."""
        return Path(self.config['local_storage']['intermediate_dir']) / self.name

    @property
    def output_dir(self) -> Path:
        """Directory (under the repo outputs/ tree, D5) for this product's final outputs."""
        return Path(self.config['local_storage']['output_root']) / self.product_config['output_subdir']

    # ------------------------------------------------------------------ worker hooks
    def worker_init(self) -> None:
        """Called once per worker process before any partition (open rasters etc.)."""

    def worker_close(self) -> None:
        """Called when a worker process exits (close rasters etc.)."""

    # ------------------------------------------------------------------ per partition
    def intermediate_path(self, partition_idx: int) -> Path:
        """Deterministic intermediate path for a partition index."""
        return self.intermediate_dir / f"{self.intermediate_prefix}_{partition_idx:05d}.parquet"

    def partition_done(self, ctx: PartitionContext) -> bool:
        """True when this product's intermediate for the partition already exists."""
        return self.intermediate_path(ctx.partition_idx).exists()

    def write_intermediate(self, df: pd.DataFrame, ctx: PartitionContext) -> Path:
        """
        Atomically write a partition intermediate (temp file + rename), so a killed
        worker never leaves a partial file that `partition_done` would accept.
        Empty frames are written too, marking the partition as done.
        """
        path = self.intermediate_path(ctx.partition_idx)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        df.to_parquet(tmp_path, index=False)
        os.replace(tmp_path, path)
        return path

    def process_partition(self, df: pd.DataFrame, ctx: PartitionContext) -> None:
        """
        Process one base-filtered, sampled partition and write the intermediate.

        `df` is shared between products and must not be modified in place.
        """
        raise NotImplementedError

    # ------------------------------------------------------------------ aggregation
    def list_intermediates(self) -> List[Path]:
        """
        List intermediates to aggregate. When pass stats exist, only partition
        indices inside the latest pass's window (partition_start .. partition_end; older
        stats: 1 .. total_partitions) are used; stale files from another window are
        ignored with a warning.
        """
        pattern = re.compile(rf"^{re.escape(self.intermediate_prefix)}_(\d+)\.parquet$")
        indexed: Dict[int, Path] = {}
        for path in sorted(self.intermediate_dir.glob(f"{self.intermediate_prefix}_*.parquet")):
            match = pattern.match(path.name)
            if match:
                indexed[int(match.group(1))] = path

        stats = self.load_pass_stats()
        if stats is None:
            logger.warning(f"[{self.name}] No {PASS_STATS_FILENAME}; aggregating all intermediates found.")
            return [indexed[idx] for idx in sorted(indexed)]

        first = int(stats.get('partition_start') or 1)
        last = int(stats.get('partition_end') or first + int(stats['total_partitions']) - 1)
        ignored = [idx for idx in indexed if not first <= idx <= last]
        if ignored:
            logger.warning(
                f"[{self.name}] Ignoring {len(ignored)} intermediate(s) outside partitions "
                f"{first}..{last} of the latest pass."
            )
        return [indexed[idx] for idx in sorted(indexed) if first <= idx <= last]

    def load_pass_stats(self) -> Optional[Dict[str, Any]]:
        """Load the pass stats JSON written by gbif_pass, if present."""
        path = self.intermediate_dir / PASS_STATS_FILENAME
        if not path.exists():
            return None
        with open(path) as handle:
            return json.load(handle)

    def aggregate(self, behavior: str) -> Dict[str, Any]:
        """
        Combine intermediates into final outputs under `output_dir`.

        Args:
            behavior: "skip" (keep existing output files) or "overwrite"

        Returns:
            Product-specific manifest details (files written/skipped, row counts,
            notes). generate_outputs adds shared provenance and writes run_manifest.json.
        """
        raise NotImplementedError


# ---------------------------------------------------------------------------- shared helpers
def write_table(df: pd.DataFrame, path: Path) -> Path:
    """
    Atomically write a final CSV output. A `.gz` suffix writes gzip with a fixed
    header timestamp (D6), so re-running with identical data gives identical bytes.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    if path.suffix == '.gz':
        # Empty header file name + mtime 0: pandas' gzip handle would store the temp file
        # name (which contains the PID) in the header, so identical data gave different bytes.
        with open(tmp_path, 'wb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as gz, \
                io.TextIOWrapper(gz, encoding='utf-8', newline='') as text:
            df.to_csv(text, index=False)
    else:
        df.to_csv(tmp_path, index=False)
    os.replace(tmp_path, path)
    return path


def sum_intermediates(
    paths: Sequence[Path],
    group_cols: List[str],
    value_cols: List[str],
    chunk_size: int,
    label: str,
) -> Optional[pd.DataFrame]:
    """
    Sum `value_cols` by `group_cols` across partition intermediates, combining
    `chunk_size` files at a time to bound memory (port of the legacy chunked
    aggregation). Value columns missing from a file count as 0.

    Returns:
        Aggregated frame (int64 values), or None when every intermediate is empty.
    """
    aggregated: Optional[pd.DataFrame] = None
    for start in range(0, len(paths), chunk_size):
        frames = []
        for path in paths[start:start + chunk_size]:
            df = pd.read_parquet(path)
            if df.empty:
                continue
            for col in value_cols:
                if col not in df.columns:
                    df[col] = 0
            frames.append(df[group_cols + value_cols])
        if not frames:
            continue
        chunk = pd.concat(frames, ignore_index=True)
        if aggregated is not None:
            chunk = pd.concat([aggregated, chunk], ignore_index=True)
        aggregated = chunk.groupby(group_cols, as_index=False, sort=False)[value_cols].sum()
        aggregated[value_cols] = aggregated[value_cols].fillna(0).astype(np.int64)
        del frames, chunk
        gc.collect()
        log_memory_usage(f"[{label} aggregation chunk {start // chunk_size + 1}]")
    return aggregated


def class_columns(wetland_classes: Sequence[int]) -> List[str]:
    """Column names class_<code> for the given wetland classes."""
    return [f"class_{cls}" for cls in wetland_classes]


def drop_unexpected_classes(
    df: pd.DataFrame, column: str, wetland_classes: Sequence[int], log_prefix: str
) -> pd.DataFrame:
    """
    Drop rows whose wetland class is not a configured class, with a warning.
    Matches the legacy outputs, where unknown class values never reached the
    class_* columns or totals.
    """
    unexpected = ~df[column].isin(list(wetland_classes))
    if unexpected.any():
        values = sorted(int(v) for v in df.loc[unexpected, column].unique())
        logger.warning(f"{log_prefix} dropping {int(unexpected.sum())} rows with unexpected {column} {values}")
        return df.loc[~unexpected]
    return df
