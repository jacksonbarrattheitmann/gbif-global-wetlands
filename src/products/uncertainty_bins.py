"""
T5b product: species-agnostic observation counts by ecoregion x coordinate
uncertainty bin x 2020 wetland class (spec 5.3).

No uncertainty cap is applied (D2). Bins are right-open [lo, hi) over
products.uncertainty_bins.bin_edges_m plus a final open-ended bin ("10000+");
missing (NaN) or negative uncertainty goes to "unknown".
Columns: ecoregion,uncertainty_bin,class_0,...,class_187,wetland_observations,total_observations,class_unmapped
D14: class_unmapped (wetland_class_2020 == -1, no 2020 map coverage) is excluded from
wetland_observations and total_observations.
"""

from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd
from loguru import logger

from gbif_pass import WETLAND_2020_UNMAPPED
from products.base import (
    PartitionContext,
    Product,
    class_columns,
    drop_unexpected_classes,
    sum_intermediates,
    write_table,
)
from utils import get_wetland_classes

UNKNOWN_BIN = "unknown"
LONG_GROUP_COLS = ['ecoregion', 'uncertainty_bin', 'wetland_class']
OUTPUT_FILENAME = "uncertainty_bins_by_ecoregion.csv"
SELECTED_OUTPUT_FILENAME = "uncertainty_bins_selected_ecoregions.csv"
UNMAPPED_COLUMN = "class_unmapped"   # D14


def _format_edge(edge: float) -> str:
    """Format a bin edge without a trailing '.0' for whole numbers."""
    return f"{edge:g}"


def bin_labels(edges: List[float]) -> List[str]:
    """Ordered bin labels, e.g. ['0-50', ..., '5000-10000', '10000+', 'unknown']."""
    labels = [f"{_format_edge(lo)}-{_format_edge(hi)}" for lo, hi in zip(edges, edges[1:])]
    return labels + [f"{_format_edge(edges[-1])}+", UNKNOWN_BIN]


def assign_uncertainty_bins(values: pd.Series, edges: List[float]) -> np.ndarray:
    """
    Map uncertainty values (metres) to bin labels: right-open bins over `edges`,
    a final '<last>+' bin, and 'unknown' for NaN or values below the first edge.
    """
    labels = np.array(bin_labels(edges), dtype=object)
    numeric = pd.to_numeric(values, errors='coerce').to_numpy(dtype=np.float64)
    # searchsorted(side='right') - 1 gives i with edges[i] <= v < edges[i+1]; the last
    # index (len(edges) - 1) is the open-ended bin.
    positions = np.searchsorted(np.asarray(edges, dtype=np.float64), numeric, side='right') - 1
    unknown = np.isnan(numeric) | (positions < 0)
    positions[unknown] = len(labels) - 1
    return labels[positions]


class UncertaintyBinsProduct(Product):
    """T5b: global uncertainty-bin summary (species-agnostic, small)."""

    name = "uncertainty_bins"
    intermediate_prefix = "uncertainty_bins_partition"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self.wetland_classes = get_wetland_classes(config)
        self.edges = [float(edge) for edge in self.product_config.get('bin_edges_m', [])]
        self.labels = bin_labels(self.edges) if self.edges else []

    def requires_uncertainty_cap(self) -> bool:
        """D2: keeps every uncertainty value (NaN included)."""
        return False

    def selected_ecoregions(self) -> List[int]:
        """ECO_IDs from products.ecoregion_point_export.ecoregions (read even if that product is disabled)."""
        export_cfg = (self.config.get('products') or {}).get('ecoregion_point_export') or {}
        return [int(value) for value in export_cfg.get('ecoregions') or []]

    def process_partition(self, df: pd.DataFrame, ctx: PartitionContext) -> None:
        """Count observations by ecoregion, uncertainty bin and wetland class."""
        kept = drop_unexpected_classes(df, 'wetland_class_2020', self.wetland_classes + [WETLAND_2020_UNMAPPED],
                                       f"{ctx.log_prefix} [{self.name}]")
        frame = pd.DataFrame({
            'ecoregion': kept['ecoregion'].to_numpy(dtype=np.int32),
            'uncertainty_bin': assign_uncertainty_bins(kept['coordinateuncertaintyinmeters'], self.edges),
            'wetland_class': kept['wetland_class_2020'].to_numpy(dtype=np.int32),
        })
        counts = frame.groupby(LONG_GROUP_COLS, as_index=False).size().rename(columns={'size': 'count'})
        counts['count'] = counts['count'].astype(np.int64)
        self.write_intermediate(counts, ctx)

    def to_wide(self, long_counts: pd.DataFrame) -> pd.DataFrame:
        """Pivot long counts to the 5.3 schema, ordered by ecoregion then bin order."""
        wide = long_counts.pivot_table(
            index=['ecoregion', 'uncertainty_bin'], columns='wetland_class',
            values='count', fill_value=0, aggfunc='sum',
        )
        codes = self.wetland_classes + [WETLAND_2020_UNMAPPED]
        for cls in codes:
            if cls not in wide.columns:
                wide[cls] = 0
        wide = wide[codes].astype(np.int64).reset_index()
        wide.columns = ['ecoregion', 'uncertainty_bin'] + class_columns(self.wetland_classes) + [UNMAPPED_COLUMN]
        numeric_cols = class_columns(self.wetland_classes)
        wide['wetland_observations'] = wide[[c for c in numeric_cols if c != 'class_0']].sum(axis=1).astype(np.int64)
        wide['total_observations'] = wide[numeric_cols].sum(axis=1).astype(np.int64)
        wide = wide[['ecoregion', 'uncertainty_bin'] + numeric_cols
                    + ['wetland_observations', 'total_observations', UNMAPPED_COLUMN]]
        order = {label: idx for idx, label in enumerate(self.labels)}
        wide['ecoregion'] = wide['ecoregion'].astype(np.int64)
        wide = (
            wide.assign(_bin_order=wide['uncertainty_bin'].map(order))
            .sort_values(['ecoregion', '_bin_order'])
            .drop(columns='_bin_order')
        )
        return wide.reset_index(drop=True)

    def aggregate(self, behavior: str) -> Dict[str, Any]:
        """Write the global table and the selected-ecoregions subset."""
        out_all: Path = self.output_dir / OUTPUT_FILENAME
        out_selected: Path = self.output_dir / SELECTED_OUTPUT_FILENAME
        details: Dict[str, Any] = {
            'uncertainty_cap_m': None,
            'bin_edges_m': self.edges,
            'bin_labels': self.labels,
            'selected_ecoregions': self.selected_ecoregions(),
            'notes': [
                "Bins are right-open [lo, hi); 'unknown' = missing or negative uncertainty.",
                "wetland class from the 2020 layer. D14: class_unmapped = no 2020 map coverage "
                "(outside the COG extent, masked, or outside every 2020 tile footprint); excluded "
                "from wetland_observations and total_observations.",
            ],
        }
        if behavior == 'skip' and out_all.exists() and out_selected.exists():
            logger.info(f"[{self.name}] outputs exist and behavior=skip; skipping aggregation.")
            return dict(details, status='skipped_existing')

        paths = self.list_intermediates()
        if not paths:
            raise RuntimeError(f"[{self.name}] no intermediates in {self.intermediate_dir}; run the GBIF pass first.")
        chunk_size = int(self.config['processing']['aggregation']['chunk_size'])
        long_counts = sum_intermediates(paths, LONG_GROUP_COLS, ['count'], chunk_size, self.name)
        if long_counts is None:
            raise RuntimeError(f"[{self.name}] all {len(paths)} intermediates are empty.")

        wide = self.to_wide(long_counts)
        selected = wide[wide['ecoregion'].isin(self.selected_ecoregions())].reset_index(drop=True)
        written, skipped = [], []
        for table, path in ((wide, out_all), (selected, out_selected)):
            if behavior == 'skip' and path.exists():
                skipped.append(path.name)
                continue
            write_table(table, path)
            written.append(path.name)
        logger.info(f"[{self.name}] {len(wide):,} rows ({len(selected):,} in selected ecoregions)")
        return dict(
            details,
            status='written',
            intermediates_aggregated=len(paths),
            files_written=written,
            files_skipped=skipped,
            rows=len(wide),
            rows_selected=len(selected),
            total_observations=int(wide['total_observations'].sum()),
            class_unmapped=int(wide[UNMAPPED_COLUMN].sum()),
        )
