"""
T1 sensitivity product: wetland vs non-wetland counts within N-pixel buffers.

Port of the legacy process_gbif_sensitivity.py. The proximity COG holds the
pixel distance to the nearest 2020 wetland pixel (nodata, 255, beyond the max
distance); an observation counts as wetland for buffer N when distance <= N.
Output (legacy columns and order, plus `unmapped` appended last, D14):
species,ecoregion,year,wetland_buffer1,non_wetland_buffer1,wetland_buffer3,non_wetland_buffer3,unmapped

D14 / Oceania report N1: an observation is UNMAPPED when the pass marked it as having
no 2020 wetland-map coverage (`wetland_class_2020` == -1) or when its proximity sample
is out of the proximity raster's extent. Unmapped observations are counted only in
`unmapped`, never in wetland_bufferN / non_wetland_bufferN. (The legacy run read
out-of-extent points as distance 0 = wetland at every buffer.) A proximity value of
255 / nodata INSIDE the extent means "no wetland within the max distance" and counts as
non-wetland, as before.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
import rasterio
from loguru import logger

from gbif_pass import WETLAND_2020_UNMAPPED, apply_uncertainty_cap, ensure_local_raster, sample_raster
from products.base import PartitionContext, Product, sum_intermediates, write_table

GROUP_COLS = ['species', 'ecoregion', 'year']
OUTPUT_FILENAME = "species_wetland_sensitivity_counts.csv.gz"
UNMAPPED_COLUMN = "unmapped"   # D14


def metric_columns(buffer_pixels: List[int]) -> List[str]:
    """Ordered wetland/non-wetland column names for each buffer."""
    columns: List[str] = []
    for buffer in buffer_pixels:
        columns += [f"wetland_buffer{buffer}", f"non_wetland_buffer{buffer}"]
    return columns


def summarise_species_sensitivity(
    df: pd.DataFrame,
    proximity: np.ndarray,
    buffer_pixels: List[int],
    unmapped: Optional[np.ndarray] = None,
) -> pd.DataFrame:
    """
    Per-species, per-ecoregion, per-year wetland/non-wetland counts per buffer plus
    the `unmapped` count (D14).

    Args:
        df: Frame with species, ecoregion, year (one row per observation)
        proximity: Pixel distance to nearest wetland per row (nodata -> large value)
        buffer_pixels: Sorted buffer distances in pixels
        unmapped: Boolean per row; True rows go to `unmapped` only (default: none)
    """
    if unmapped is None:
        unmapped = np.zeros(len(df), dtype=bool)
    mapped = (~unmapped).astype(np.int64)
    frame = pd.DataFrame({
        'species': df['species'].to_numpy(),
        'ecoregion': df['ecoregion'].to_numpy(dtype=np.int32),
        'year': df['year'].to_numpy(dtype=np.int32),
    })
    for buffer in buffer_pixels:
        is_wetland = (proximity <= int(buffer)).astype(np.int64) * mapped
        frame[f"wetland_buffer{buffer}"] = is_wetland
        frame[f"non_wetland_buffer{buffer}"] = mapped - is_wetland
    frame[UNMAPPED_COLUMN] = unmapped.astype(np.int64)
    columns = metric_columns(buffer_pixels) + [UNMAPPED_COLUMN]
    summary = frame.groupby(GROUP_COLS, as_index=False)[columns].sum()
    summary[columns] = summary[columns].astype(np.int64)
    return summary


class Sensitivity2020Product(Product):
    """T1 sensitivity: proximity-buffer counts around GWL_FCS30 2020 wetlands."""

    name = "sensitivity_2020"
    intermediate_prefix = "gbif_sensitivity_partition_summary"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self.buffer_pixels = sorted({int(value) for value in self.product_config.get('buffer_pixels', [1, 3])})
        self.proximity_nodata = int((config.get('sensitivity') or {}).get('proximity_nodata_value', 255))
        self.chunk_size = int(config['gbif']['sampling']['chunk_size'])
        self._proximity: Optional[rasterio.io.DatasetReader] = None

    def worker_init(self) -> None:
        """Open the proximity COG once per worker."""
        path = ensure_local_raster(
            self.config['local_storage']['wetland_sensitivity_proximity_cog_path'],
            "Wetland sensitivity proximity COG",
        )
        self._proximity = rasterio.open(path)
        nodata = self._proximity.nodata
        # Masked samples are filled with proximity_nodata_value (= non-wetland). A different
        # declared nodata (e.g. 0) would mask real distances and silently turn wetland into
        # non-wetland, so refuse it (Oceania report N1 follow-up: check the workstation COG).
        if nodata is not None and int(nodata) != self.proximity_nodata:
            self._proximity.close()
            self._proximity = None
            raise ValueError(
                f"Proximity COG {path.name} declares nodata={nodata}; expected none or "
                f"sensitivity.proximity_nodata_value={self.proximity_nodata}"
            )

    def worker_close(self) -> None:
        """Close the proximity COG."""
        if self._proximity is not None:
            self._proximity.close()
            self._proximity = None

    def process_partition(self, df: pd.DataFrame, ctx: PartitionContext) -> None:
        """Apply the uncertainty cap (D2), sample proximity, summarise and write."""
        capped = apply_uncertainty_cap(df, self.uncertainty_cap_m())
        # Masked samples take the nodata value (255 = beyond max distance -> non-wetland).
        proximity = sample_raster(
            self._proximity,
            capped['decimallongitude'].to_numpy(dtype=np.float64),
            capped['decimallatitude'].to_numpy(dtype=np.float64),
            self.chunk_size,
            self.proximity_nodata,
        )
        # D14 / N1: no 2020 coverage, or outside the proximity raster -> unmapped.
        unmapped = proximity.out_of_extent.copy()
        if 'wetland_class_2020' in capped.columns:
            unmapped |= capped['wetland_class_2020'].to_numpy() == WETLAND_2020_UNMAPPED
        summary = summarise_species_sensitivity(capped, proximity.values, self.buffer_pixels, unmapped)
        self.write_intermediate(summary, ctx)
        logger.info(
            f"{ctx.log_prefix} [{self.name}] {len(capped):,} rows after cap "
            f"(unmapped={int(unmapped.sum()):,}, proximity out-of-extent={int(proximity.out_of_extent.sum()):,}, "
            f"proximity masked={int(proximity.masked.sum()):,}) -> {len(summary):,} summary rows"
        )

    @property
    def output_path(self) -> Path:
        """Final cross-year output path."""
        return self.output_dir / OUTPUT_FILENAME

    def aggregate(self, behavior: str) -> Dict[str, Any]:
        """Aggregate intermediates into one cross-year gzip CSV."""
        filters = self.config['gbif']['filters']
        details: Dict[str, Any] = {
            'years': [int(filters['year_min']), int(filters['year_max'])],
            'uncertainty_cap_m': self.uncertainty_cap_m(),
            'buffer_pixels': self.buffer_pixels,
            'schema': GROUP_COLS + metric_columns(self.buffer_pixels) + [UNMAPPED_COLUMN],
            'notes': [
                "D14: `unmapped` counts records without 2020 wetland-map coverage (wetland_class_2020 "
                "== -1: outside the 2020 COG extent, masked, or outside every 2020 tile footprint) "
                "or outside the proximity raster. They are excluded from wetland_bufferN and "
                "non_wetland_bufferN (fixes Oceania report N1: the legacy run counted points west "
                "of 175W / south of 60S as wetland at every buffer).",
                "Proximity 255 / nodata inside the raster = no wetland within the max distance -> "
                "non-wetland.",
                "Legacy columns and their order are unchanged; `unmapped` is appended last.",
            ],
        }
        if behavior == 'skip' and self.output_path.exists():
            logger.info(f"[{self.name}] output exists and behavior=skip; skipping aggregation.")
            return dict(details, status='skipped_existing')

        paths = self.list_intermediates()
        if not paths:
            raise RuntimeError(f"[{self.name}] no intermediates in {self.intermediate_dir}; run the GBIF pass first.")
        columns = metric_columns(self.buffer_pixels) + [UNMAPPED_COLUMN]
        chunk_size = int(self.config['processing']['aggregation']['chunk_size'])
        summary = sum_intermediates(paths, GROUP_COLS, columns, chunk_size, self.name)
        if summary is None:
            raise RuntimeError(f"[{self.name}] all {len(paths)} intermediates are empty.")

        summary['ecoregion'] = summary['ecoregion'].astype(np.int64)
        summary['year'] = summary['year'].astype(np.int32)
        summary = summary[GROUP_COLS + columns].sort_values(['year', 'species', 'ecoregion']).reset_index(drop=True)
        write_table(summary, self.output_path)
        logger.info(f"[{self.name}] {len(summary):,} rows written to {self.output_path.name}")
        return dict(
            details,
            status='written',
            intermediates_aggregated=len(paths),
            files_written=[self.output_path.name],
            rows=len(summary),
            unmapped=int(summary[UNMAPPED_COLUMN].sum()),
        )
