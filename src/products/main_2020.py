"""
T1 main product: species x ecoregion x year counts per GWL_FCS30 2020 wetland class.

Port of the legacy process_gbif.summarise_species + generate_outputs main
aggregation. Output schema 5.1 keeps the legacy columns and order (downstream R code
keeps working) and appends one column (D14):
species,ecoregion,year,class_0,class_180..class_187,wetland_observations,total_observations,wetland_fraction,class_unmapped

D14: `class_unmapped` counts records without 2020 wetland-map coverage
(`wetland_class_2020` == -1: outside the COG extent, masked, or outside every 2020
tile footprint). They are EXCLUDED from total_observations and wetland_fraction.
Rows whose only observations are unmapped are kept (total_observations 0).
"""

from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd
from loguru import logger

from gbif_pass import WETLAND_2020_UNMAPPED, apply_uncertainty_cap
from products.base import (
    PartitionContext,
    Product,
    class_columns,
    drop_unexpected_classes,
    sum_intermediates,
    write_table,
)
from utils import get_wetland_classes

GROUP_COLS = ['species', 'ecoregion', 'year']
UNMAPPED_COLUMN = 'class_unmapped'   # D14


def summarise_species(df: pd.DataFrame, wetland_classes: List[int]) -> pd.DataFrame:
    """
    Build per-species, per-ecoregion, per-year summary counts for each wetland class
    (partition summary: GROUP_COLS + class_* + class_unmapped + total_observations).

    Args:
        df: Frame with species, ecoregion, year and wetland_class columns; wetland_class
            -1 (D14) is counted in class_unmapped and excluded from total_observations
        wetland_classes: Sorted class codes; every class gets a column
    """
    columns = class_columns(wetland_classes)
    if df.empty:
        empty = pd.DataFrame({
            'species': pd.Series(dtype=object),
            'ecoregion': pd.Series(dtype=np.int32),
            'year': pd.Series(dtype=np.int32),
        })
        for col in columns + [UNMAPPED_COLUMN, 'total_observations']:
            empty[col] = pd.Series(dtype=np.int64)
        return empty

    summary = (
        df.groupby(GROUP_COLS + ['wetland_class'])
        .size()
        .rename('count')
        .reset_index()
    )
    pivot = summary.pivot_table(
        index=GROUP_COLS,
        columns='wetland_class',
        values='count',
        fill_value=0,
        aggfunc='sum',
    )
    for cls in list(wetland_classes) + [WETLAND_2020_UNMAPPED]:
        if cls not in pivot.columns:
            pivot[cls] = 0
    pivot = pivot[list(wetland_classes) + [WETLAND_2020_UNMAPPED]].astype(np.int64).reset_index()
    pivot.columns.name = None
    pivot = pivot.rename(columns={**{cls: f"class_{cls}" for cls in wetland_classes},
                                  WETLAND_2020_UNMAPPED: UNMAPPED_COLUMN})
    pivot['total_observations'] = pivot[columns].sum(axis=1).astype(np.int64)
    return pivot


def finalise_main_summary(summary: pd.DataFrame, numeric_cols: List[str]) -> pd.DataFrame:
    """
    Add wetland_observations (classes 180..187), total_observations (sum of the class
    columns in `numeric_cols`; class_unmapped is never part of it, D14) and
    wetland_fraction (0 when total is 0).
    """
    wetland_cols = [col for col in numeric_cols if col != "class_0"]
    summary['wetland_observations'] = summary[wetland_cols].sum(axis=1).astype(np.int64)
    summary['total_observations'] = summary[numeric_cols].sum(axis=1).astype(np.int64)
    nonzero = summary['total_observations'] > 0
    summary['wetland_fraction'] = 0.0
    summary.loc[nonzero, 'wetland_fraction'] = (
        summary.loc[nonzero, 'wetland_observations'] / summary.loc[nonzero, 'total_observations']
    )
    return summary


class Main2020Product(Product):
    """T1: class-level counts against the static GWL_FCS30 2020 layer."""

    name = "main_2020"
    intermediate_prefix = "gbif_partition_summary"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self.wetland_classes = get_wetland_classes(config)

    def process_partition(self, df: pd.DataFrame, ctx: PartitionContext) -> None:
        """Apply the uncertainty cap (D2), summarise and write the partition intermediate."""
        capped = apply_uncertainty_cap(df, self.uncertainty_cap_m())
        capped = drop_unexpected_classes(capped, 'wetland_class_2020',
                                         self.wetland_classes + [WETLAND_2020_UNMAPPED],
                                         f"{ctx.log_prefix} [{self.name}]")
        frame = pd.DataFrame({
            'species': capped['species'],
            'ecoregion': capped['ecoregion'],
            'year': capped['year'],
            'wetland_class': capped['wetland_class_2020'],
        })
        summary = summarise_species(frame, self.wetland_classes)
        self.write_intermediate(summary, ctx)
        n_unmapped = int((capped['wetland_class_2020'] == WETLAND_2020_UNMAPPED).sum())
        logger.info(f"{ctx.log_prefix} [{self.name}] {len(capped):,} rows after cap "
                    f"({n_unmapped:,} unmapped, D14) -> {len(summary):,} summary rows")

    def yearly_output_path(self, year: int) -> Path:
        """Final output path for one year."""
        return self.output_dir / f"species_wetland_counts_{year}.csv.gz"

    def aggregate(self, behavior: str) -> Dict[str, Any]:
        """Aggregate intermediates into one gzip CSV per year (schema 5.1)."""
        filters = self.config['gbif']['filters']
        years = list(range(int(filters['year_min']), int(filters['year_max']) + 1))
        details: Dict[str, Any] = {
            'years': [years[0], years[-1]],
            'uncertainty_cap_m': self.uncertainty_cap_m(),
            'wetland_layer': 'GWL_FCS30 2020 (static)',
            'schema': GROUP_COLS + class_columns(self.wetland_classes)
            + ['wetland_observations', 'total_observations', 'wetland_fraction', UNMAPPED_COLUMN],
            'notes': [
                "D14: class_unmapped counts records without 2020 wetland-map coverage (outside the "
                "COG extent lon -175..180 / lat -60..80.11, masked, or reading 0 outside every "
                "GWL_FCS30 2020 source tile footprint). They are excluded from total_observations "
                "and wetland_fraction; rows whose only records are unmapped are kept with "
                "total_observations 0. class_0 is now non-wetland inside mapped tiles only (it "
                "still includes ocean pixels inside tiles: the 2020 layer stores ocean as 0).",
                "Legacy columns and their order are unchanged; class_unmapped is appended last.",
                f"D3: {years[-1]} is a partial year (GBIF snapshot {self.config['gbif']['snapshot_date']}).",
            ],
        }
        if behavior == 'skip' and all(self.yearly_output_path(year).exists() for year in years):
            logger.info(f"[{self.name}] all yearly outputs exist and behavior=skip; skipping aggregation.")
            return dict(details, status='skipped_existing')

        paths = self.list_intermediates()
        if not paths:
            raise RuntimeError(f"[{self.name}] no intermediates in {self.intermediate_dir}; run the GBIF pass first.")
        numeric_cols = class_columns(self.wetland_classes)
        chunk_size = int(self.config['processing']['aggregation']['chunk_size'])
        # Intermediates written before D14 have no class_unmapped column: counted as 0.
        summary = sum_intermediates(paths, GROUP_COLS, numeric_cols + [UNMAPPED_COLUMN], chunk_size, self.name)
        if summary is None:
            raise RuntimeError(f"[{self.name}] all {len(paths)} intermediates are empty.")

        summary['ecoregion'] = summary['ecoregion'].astype(np.int64)
        summary['year'] = summary['year'].astype(np.int32)
        summary = finalise_main_summary(summary, numeric_cols)
        summary = summary[GROUP_COLS + numeric_cols + ['wetland_observations', 'total_observations',
                                                       'wetland_fraction', UNMAPPED_COLUMN]]

        written, skipped, rows_per_year = [], [], {}
        for year, year_df in summary.groupby('year', sort=True):
            path = self.yearly_output_path(int(year))
            rows_per_year[int(year)] = len(year_df)
            if behavior == 'skip' and path.exists():
                skipped.append(path.name)
                continue
            write_table(year_df.sort_values(['species', 'ecoregion']).reset_index(drop=True), path)
            written.append(path.name)

        missing_years = sorted(set(years) - set(rows_per_year))
        if missing_years:
            logger.warning(f"[{self.name}] no observations for {len(missing_years)}/{len(years)} years "
                           "(listed in the manifest); no file written for them.")
        logger.info(
            f"[{self.name}] {len(summary):,} rows from {len(paths)} intermediates; "
            f"files written={len(written)}, skipped={len(skipped)}"
        )
        return dict(
            details,
            status='written',
            intermediates_aggregated=len(paths),
            files_written=written,
            files_skipped=skipped,
            rows_per_year=rows_per_year,
            years_without_data=missing_years,
            total_observations=int(summary['total_observations'].sum()),
            class_unmapped=int(summary[UNMAPPED_COLUMN].sum()),
            rows_only_unmapped=int((summary['total_observations'] == 0).sum()),
        )
