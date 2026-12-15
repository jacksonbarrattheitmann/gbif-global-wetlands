"""
Annual GWL_FCS30D product (T2).

GBIF records of year Y (2000..2022, D3) are sampled against the GWL_FCS30D layer
of year Y and summarised per species x ecoregion x year x class (schema 5.2).

Semantics (D7, D14):
- ``class_unmapped`` = no wetland-map coverage, defined as for every product (D14):
  value 255 (GWL_FCS30D nodata: ocean / outside the mapped area), masked reads,
  points outside the raster, and points in a 5-degree cell with no tile (open ocean);
- class 188 (undocumented) is counted in ``class_188``;
- both are EXCLUDED from ``wetland_observations`` (sum of 180..187) and from
  ``total_observations`` (class_0 + wetland_observations).

Layers (D4): per-tile COGs under ``<gwl_fcs30d_dir>/<year>/`` plus one VRT per year
``<gwl_fcs30d_dir>/vrt/gwl_fcs30d_<year>.vrt`` (built by prepare_gwl_fcs30d.py).
Two sampling modes (``products.annual_gwl_fcs30d.sampling_mode``, default ``tiles``):

- ``tiles`` (default): exact. Each point is assigned to the tile whose nominal
  5-degree cell contains it, its pixel is computed on that tile's own grid, and
  pixels are read block-wise. Measured ~14x faster than sampling the single 2020 COG
  (D4 benchmark, helpers/gwl_fcs30d_notes.md).
- ``vrt``: chunked ``dataset.sample(masked=True)`` on the per-year VRT, the same
  approach the pass uses for the 2020 COG. Because GWL_FCS30D tiles have offset
  pixel grids, the VRT grid cannot match every tile, so a point can receive the
  value of a neighbouring source pixel (nearest-neighbour shift of up to 0.5 px;
  ~0.2% of points differ from ``tiles``, see helpers/gwl_fcs30d_notes.md).

Intermediates (long format, one parquet per partition):
``species, ecoregion, year, wetland_class, count`` where wetland_class 255 means
unmapped. ``aggregate`` pivots them into one ``species_wetland_counts_annual_<YYYY>.csv.gz``
per year and returns manifest details (generate_outputs writes run_manifest.json).
"""

from __future__ import annotations

import json
import math
import os
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import rasterio
from loguru import logger
from rasterio.windows import Window

from products.base import PartitionContext, Product, write_table

PRODUCT_NAME = "annual_gwl_fcs30d"
GWL_YEARS: Tuple[int, int] = (2000, 2022)
UNMAPPED_CODE = 255
NON_WETLAND_CLASS = 0
WETLAND_CLASSES: List[int] = list(range(180, 188))        # counted as wetland (D7)
UNDOCUMENTED_CLASS = 188                                   # reported, not counted (D7)
VALID_CODES: Set[int] = {NON_WETLAND_CLASS, *WETLAND_CLASSES, UNDOCUMENTED_CLASS}
TILE_DEGREES = 5.0

CLASS_COLUMNS: List[str] = (
    [f"class_{NON_WETLAND_CLASS}"]
    + [f"class_{c}" for c in WETLAND_CLASSES]
    + [f"class_{UNDOCUMENTED_CLASS}", "class_unmapped"]
)
# Schema 5.2 (exact column order).
OUTPUT_COLUMNS: List[str] = (
    ["species", "ecoregion", "year"]
    + CLASS_COLUMNS
    + ["wetland_observations", "total_observations", "wetland_fraction"]
)
INTERMEDIATE_COLUMNS: List[str] = ["species", "ecoregion", "year", "wetland_class", "count"]
# Parquet schema-metadata key recording which layer years / sampling mode an intermediate
# was produced with (a partition is "done" only for the same layers).
LAYER_TAG_KEY = b"annual_gwl_fcs30d_layers"


# ---------------------------------------------------------------------------
# Paths and small helpers
# ---------------------------------------------------------------------------


def gwl_dir_from_config(config: Dict[str, Any]) -> Path:
    """GWL_FCS30D data directory (local_storage.gwl_fcs30d_dir, with a base_dir fallback)."""
    local = config.get("local_storage", {}) or {}
    if local.get("gwl_fcs30d_dir"):
        return Path(local["gwl_fcs30d_dir"])
    base = local.get("base_dir", str(Path.home() / "gbif_global_wetlands" / "data"))
    return Path(base) / "wetlands_data" / "GWL_FCS30D"


def vrt_path_for(gwl_dir: Path, year: int) -> Path:
    """Per-year VRT path (D4); must match prepare_gwl_fcs30d.vrt_path_for."""
    return gwl_dir / "vrt" / f"gwl_fcs30d_{year}.vrt"


def tile_path_for(gwl_dir: Path, tile: str, year: int) -> Path:
    """Per-tile COG path; must match prepare_gwl_fcs30d.TileItem.local_path."""
    return gwl_dir / str(year) / f"{tile}_{year}.tif"


def tile_codes_for_points(lons: np.ndarray, lats: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """
    Nominal 5-degree cell (west, north) containing each point.

    Tile codes name the UPPER-LEFT corner, so a point belongs to the tile with
    west = floor(lon / 5) * 5 and north = floor(lat / 5) * 5 + 5. lon == 180 is
    folded into the last column of tiles.
    """
    west = np.floor(lons / TILE_DEGREES) * TILE_DEGREES
    west = np.where(west >= 180.0, 180.0 - TILE_DEGREES, west)
    north = np.floor(lats / TILE_DEGREES) * TILE_DEGREES + TILE_DEGREES
    return west, north


def tile_name(west: float, north: float) -> str:
    """Tile code for an integer-degree upper-left corner (e.g. (150, -30) -> 'E150S30')."""
    ew = "E" if west >= 0 else "W"
    ns = "N" if north >= 0 else "S"
    return f"{ew}{abs(int(round(west)))}{ns}{abs(int(round(north)))}"


def normalise_codes(raw: np.ndarray, mask: Optional[np.ndarray] = None) -> np.ndarray:
    """
    Map raw raster values to product codes (int16): valid classes pass through,
    masked / 255 / anything unexpected -> UNMAPPED_CODE (D7).
    """
    codes = raw.astype(np.int16, copy=True)
    unmapped = ~np.isin(codes, list(VALID_CODES))
    if mask is not None:
        unmapped |= mask
    codes[unmapped] = UNMAPPED_CODE
    return codes


def apply_uncertainty_cap(df: pd.DataFrame, max_m: Optional[float]) -> pd.DataFrame:
    """
    D2 uncertainty cap. Uses gbif_pass.apply_uncertainty_cap when available,
    otherwise the same rule: value not null, >= 0 and < max_m.
    """
    if max_m is None:
        return df
    try:
        from gbif_pass import apply_uncertainty_cap as _cap  # lazy: avoids import cycles
    except ImportError:
        _cap = None
    if _cap is not None:
        return _cap(df, max_m)
    values = pd.to_numeric(df["coordinateuncertaintyinmeters"], errors="coerce")
    return df[values.notna() & (values >= 0) & (values < float(max_m))]


# ---------------------------------------------------------------------------
# Sampling
# ---------------------------------------------------------------------------


def sample_dataset_masked(
    dataset: rasterio.io.DatasetReader,
    lons: np.ndarray,
    lats: np.ndarray,
    chunk_size: int = 50_000,
) -> np.ndarray:
    """
    Chunked ``dataset.sample(masked=True)`` (the pass's approach) returning product
    codes; masked samples (nodata or outside the raster) become UNMAPPED_CODE.
    """
    out = np.empty(len(lons), dtype=np.int16)
    for start in range(0, len(lons), chunk_size):
        end = min(start + chunk_size, len(lons))
        coords = list(zip(lons[start:end].tolist(), lats[start:end].tolist()))
        samples = list(dataset.sample(coords, indexes=1, masked=True))
        raw = np.array([int(s.data[0]) for s in samples], dtype=np.int32)
        mask = np.array([bool(np.ma.getmaskarray(s)[0]) for s in samples], dtype=bool)
        out[start:end] = normalise_codes(raw, mask)
    return out


def read_pixels_blockwise(
    dataset: rasterio.io.DatasetReader, rows: np.ndarray, cols: np.ndarray
) -> np.ndarray:
    """
    Read band-1 values at integer (row, col) positions, reading each internal block
    that contains points exactly once. Positions outside the raster return 255.
    """
    out = np.full(len(rows), UNMAPPED_CODE, dtype=np.int32)
    inside = (rows >= 0) & (rows < dataset.height) & (cols >= 0) & (cols < dataset.width)
    if not inside.any():
        return out
    idx = np.nonzero(inside)[0]
    r, c = rows[idx], cols[idx]
    bh, bw = dataset.block_shapes[0]
    n_bx = math.ceil(dataset.width / bw)
    keys = (r // bh) * n_bx + (c // bw)
    order = np.argsort(keys, kind="stable")
    keys_sorted = keys[order]
    splits = np.flatnonzero(np.diff(keys_sorted)) + 1
    for group in np.split(order, splits):
        key = int(keys[group[0]])
        br, bc = divmod(key, n_bx)
        row0, col0 = br * bh, bc * bw
        window = Window(col0, row0, min(bw, dataset.width - col0), min(bh, dataset.height - row0))
        block = dataset.read(1, window=window)
        out[idx[group]] = block[r[group] - row0, c[group] - col0]
    return out


class TileSampler:
    """
    Exact GWL_FCS30D sampling from the per-tile COGs of one data directory.

    Keeps an LRU cache of open tile datasets (bounded to stay below per-process
    file-descriptor limits).
    """

    def __init__(self, gwl_dir: Path, max_open: int = 128):
        self.gwl_dir = gwl_dir
        self.max_open = max(1, int(max_open))
        self._open: "OrderedDict[Tuple[int, str], Optional[rasterio.io.DatasetReader]]" = OrderedDict()

    def _get(self, year: int, tile: str) -> Optional[rasterio.io.DatasetReader]:
        key = (year, tile)
        if key in self._open:
            self._open.move_to_end(key)
            return self._open[key]
        path = tile_path_for(self.gwl_dir, tile, year)
        ds = rasterio.open(path) if path.exists() else None  # missing tile = open ocean
        self._open[key] = ds
        while len(self._open) > self.max_open:
            _, old = self._open.popitem(last=False)
            if old is not None:
                old.close()
        return ds

    def sample(self, year: int, lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
        """Return product codes (int16) for points of a single year."""
        out = np.full(len(lons), UNMAPPED_CODE, dtype=np.int16)
        if len(lons) == 0:
            return out
        west, north = tile_codes_for_points(lons, lats)
        cell_keys = (np.round(west).astype(np.int64) + 180) * 1000 + (np.round(north).astype(np.int64) + 90)
        order = np.argsort(cell_keys, kind="stable")
        splits = np.flatnonzero(np.diff(cell_keys[order])) + 1
        for sel in np.split(order, splits):
            w, n = float(west[sel[0]]), float(north[sel[0]])
            ds = self._get(year, tile_name(w, n))
            if ds is None:
                continue
            t = ds.transform
            cols = np.floor((lons[sel] - t.c) / t.a).astype(np.int64)
            rows = np.floor((lats[sel] - t.f) / t.e).astype(np.int64)
            raw = read_pixels_blockwise(ds, rows, cols)
            out[sel] = normalise_codes(raw)
        return out

    def close(self) -> None:
        """Close all cached datasets."""
        for ds in self._open.values():
            if ds is not None:
                ds.close()
        self._open.clear()


def available_years(gwl_dir: Path, years: Sequence[int], mode: str) -> Tuple[List[int], List[int]]:
    """Split ``years`` into (available, missing) for the chosen sampling mode."""
    ok, missing = [], []
    for year in years:
        if mode == "vrt":
            present = vrt_path_for(gwl_dir, year).exists()
        else:
            year_dir = gwl_dir / str(year)
            present = year_dir.exists() and any(year_dir.glob(f"*_{year}.tif"))
        (ok if present else missing).append(year)
    return ok, missing


def missing_index_tiles(config: Dict[str, Any], gwl_dir: Path, years: Sequence[int]) -> Optional[Dict[int, List[str]]]:
    """
    Tiles listed in the cached STAC index (``<gwl_dir>/items.parquet``, written by
    prepare_gwl_fcs30d.py) for ``years`` (restricted to gwl_fcs30d.tile_filter_bbox) that are
    not on disk. A missing tile would otherwise be sampled as "no tile" (= unmapped ocean).
    Returns None when the index is not cached (check not possible).
    """
    index_path = gwl_dir / "items.parquet"
    if not index_path.exists() or not years:
        return None
    from prepare_gwl_fcs30d import get_gwl_settings, load_index, select_items  # lazy: download deps

    settings = get_gwl_settings(config)
    expected = select_items(load_index(index_path, settings["bucket"]), years, settings["bbox"])
    missing: Dict[int, List[str]] = {}
    for item in expected:
        if not tile_path_for(gwl_dir, item.tile, item.year).exists():
            missing.setdefault(item.year, []).append(item.tile)
    return missing


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------


def summarise_long(df: pd.DataFrame) -> pd.DataFrame:
    """Count rows per species x ecoregion x year x wetland_class (intermediate schema)."""
    if df.empty:
        return empty_intermediate()
    out = (
        df.groupby(["species", "ecoregion", "year", "wetland_class"], observed=True)
        .size()
        .rename("count")
        .reset_index()
    )
    return out.astype(
        {"species": "string", "ecoregion": "int32", "year": "int16", "wetland_class": "int16", "count": "int64"}
    )[INTERMEDIATE_COLUMNS]


def empty_intermediate() -> pd.DataFrame:
    """Empty frame with the intermediate schema."""
    return pd.DataFrame(
        {
            "species": pd.Series(dtype="string"),
            "ecoregion": pd.Series(dtype="int32"),
            "year": pd.Series(dtype="int16"),
            "wetland_class": pd.Series(dtype="int16"),
            "count": pd.Series(dtype="int64"),
        }
    )


def long_to_wide(long_df: pd.DataFrame) -> pd.DataFrame:
    """
    Pivot long counts into schema 5.2 with the D7 totals:
    wetland_observations = sum(class_180..187); total_observations = class_0 +
    wetland_observations (class_188 and class_unmapped excluded); wetland_fraction =
    wetland / total (0 when total is 0). Rows sorted by species, ecoregion.
    """
    if long_df.empty:
        return pd.DataFrame({c: pd.Series(dtype="float64" if c == "wetland_fraction" else "int64")
                             for c in OUTPUT_COLUMNS}).astype({"species": "object"})
    col_of = {NON_WETLAND_CLASS: "class_0", UNDOCUMENTED_CLASS: f"class_{UNDOCUMENTED_CLASS}",
              UNMAPPED_CODE: "class_unmapped", **{c: f"class_{c}" for c in WETLAND_CLASSES}}
    tmp = long_df.assign(column=long_df["wetland_class"].astype(int).map(col_of).fillna("class_unmapped"))
    wide = tmp.pivot_table(
        index=["species", "ecoregion", "year"], columns="column", values="count",
        aggfunc="sum", fill_value=0,
    )
    for col in CLASS_COLUMNS:
        if col not in wide.columns:
            wide[col] = 0
    wide = wide[CLASS_COLUMNS].astype(np.int64).reset_index()
    wetland_cols = [f"class_{c}" for c in WETLAND_CLASSES]
    wide["wetland_observations"] = wide[wetland_cols].sum(axis=1).astype(np.int64)
    wide["total_observations"] = (wide["class_0"] + wide["wetland_observations"]).astype(np.int64)
    total = wide["total_observations"].to_numpy()
    wide["wetland_fraction"] = np.where(
        total > 0, wide["wetland_observations"].to_numpy() / np.maximum(total, 1), 0.0
    )
    wide["species"] = wide["species"].astype(str)
    wide["ecoregion"] = wide["ecoregion"].astype(np.int64)
    wide["year"] = wide["year"].astype(np.int64)
    return wide.sort_values(["species", "ecoregion"]).reset_index(drop=True)[OUTPUT_COLUMNS]


def annual_output_filename(year: int) -> str:
    """Final per-year output file name (section 4)."""
    return f"species_wetland_counts_annual_{year}.csv.gz"


# ---------------------------------------------------------------------------
# Product
# ---------------------------------------------------------------------------


class AnnualGwlFcs30dProduct(Product):
    """T2: GBIF records of year Y against GWL_FCS30D layer Y (D3, D4, D7)."""

    name = PRODUCT_NAME
    intermediate_prefix = "annual_gwl_fcs30d_summary"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        pc = self.product_config
        self.year_min = max(int(pc.get("year_min", GWL_YEARS[0])), GWL_YEARS[0])
        self.year_max = min(int(pc.get("year_max", GWL_YEARS[1])), GWL_YEARS[1])
        self.sampling_mode = str(pc.get("sampling_mode", "tiles")).strip().lower()
        if self.sampling_mode not in {"vrt", "tiles"}:
            raise ValueError(f"products.{self.name}.sampling_mode must be 'vrt' or 'tiles'")
        self.max_open_tiles = int(pc.get("max_open_tiles", 128))
        self.chunk_size = int(((config.get("gbif") or {}).get("sampling") or {}).get("chunk_size", 50_000))
        self.gwl_dir = gwl_dir_from_config(config)
        self._vrts: Dict[int, rasterio.io.DatasetReader] = {}
        self._tile_sampler: Optional[TileSampler] = None
        self._years_ok: Optional[List[int]] = None

    @property
    def years(self) -> List[int]:
        """Configured product years clipped to the GWL_FCS30D range (D3)."""
        return list(range(self.year_min, self.year_max + 1))

    # ---------------------------------------------------------------- worker hooks
    def worker_init(self) -> None:
        """Resolve available years once per worker; datasets are opened lazily on first use."""
        self._vrts = {}
        self._tile_sampler = None
        ok, missing = available_years(self.gwl_dir, self.years, self.sampling_mode)
        self._years_ok = ok
        if not ok:
            # gbif_pass runs worker_init in the parent as a preflight: fail before reading GBIF.
            raise FileNotFoundError(
                f"[{self.name}] no GWL_FCS30D layers ({self.sampling_mode}) under {self.gwl_dir} for "
                f"{self.year_min}..{self.year_max}; run src/prepare_gwl_fcs30d.py first."
            )
        if missing:
            logger.warning(
                f"[{self.name}] PID {os.getpid()}: no GWL_FCS30D layer ({self.sampling_mode}) for "
                f"years {missing}; records of those years are skipped by this product."
            )
        # A partially downloaded year would silently turn points in the missing tiles into
        # class_unmapped: refuse it (re-run gwl-prepare, which resumes the download).
        incomplete = missing_index_tiles(self.config, self.gwl_dir, ok)
        if incomplete is None:
            logger.warning(f"[{self.name}] no cached items.parquet in {self.gwl_dir.name}; tile completeness unchecked")
        elif incomplete:
            summary = {year: len(tiles) for year, tiles in sorted(incomplete.items())}
            example = next(iter(incomplete.values()))[:5]
            raise FileNotFoundError(
                f"[{self.name}] GWL_FCS30D tiles missing on disk (per year: {summary}; e.g. {example}); "
                "points there would be counted as unmapped. Run src/prepare_gwl_fcs30d.py (stage gwl-prepare)."
            )

    def worker_close(self) -> None:
        """Close any open VRT / tile datasets."""
        for ds in self._vrts.values():
            ds.close()
        self._vrts = {}
        if self._tile_sampler is not None:
            self._tile_sampler.close()
            self._tile_sampler = None

    def _sample_year(self, year: int, lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
        """Sample one year's layer with the configured mode."""
        if self.sampling_mode == "tiles":
            if self._tile_sampler is None:
                self._tile_sampler = TileSampler(self.gwl_dir, self.max_open_tiles)
            return self._tile_sampler.sample(year, lons, lats)
        ds = self._vrts.get(year)
        if ds is None:
            ds = rasterio.open(vrt_path_for(self.gwl_dir, year))
            self._vrts[year] = ds
        return sample_dataset_masked(ds, lons, lats, self.chunk_size)

    # ---------------------------------------------------------------- layer tag
    def layer_tag(self) -> str:
        """
        Layer years actually sampled + sampling mode. Records of a year without a layer are
        skipped, so an intermediate is only valid for the same tag: when a missing year's
        layer is downloaded later (or the mode changes), the partition is redone on resume.
        """
        if self._years_ok is None:
            self._years_ok = available_years(self.gwl_dir, self.years, self.sampling_mode)[0]
        return json.dumps({"years_sampled": self._years_ok, "sampling_mode": self.sampling_mode}, sort_keys=True)

    @staticmethod
    def read_layer_tag(path: Path) -> Optional[str]:
        """Layer tag stored in an intermediate (None for untagged files)."""
        value = (pq.read_schema(path).metadata or {}).get(LAYER_TAG_KEY)
        return value.decode() if value is not None else None

    def partition_done(self, ctx: PartitionContext) -> bool:
        """Done when the intermediate exists AND was written with the current layer tag."""
        path = self.intermediate_path(ctx.partition_idx)
        if not path.exists():
            return False
        try:
            return self.read_layer_tag(path) == self.layer_tag()
        except Exception as exc:  # unreadable -> redo
            logger.warning(f"[{self.name}] unreadable intermediate {path.name}: {exc}")
            return False

    def write_intermediate(self, df: pd.DataFrame, ctx: PartitionContext) -> Path:
        """Atomic write (temp + rename) with the layer tag in the parquet schema metadata."""
        path = self.intermediate_path(ctx.partition_idx)
        path.parent.mkdir(parents=True, exist_ok=True)
        table = pa.Table.from_pandas(df, preserve_index=False)
        table = table.replace_schema_metadata({**(table.schema.metadata or {}),
                                               LAYER_TAG_KEY: self.layer_tag().encode()})
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        pq.write_table(table, tmp_path)
        os.replace(tmp_path, path)
        return path

    # ---------------------------------------------------------------- per partition
    def process_partition(self, df: pd.DataFrame, ctx: PartitionContext) -> None:
        """Cap uncertainty (D2), keep product years with a layer, sample year-by-year, write long counts."""
        if self._years_ok is None:
            self.worker_init()
        assert self._years_ok is not None
        work = apply_uncertainty_cap(df, self.uncertainty_cap_m())
        years = work["year"].to_numpy()
        work = work[np.isin(years, self._years_ok)]
        if work.empty:
            self.write_intermediate(empty_intermediate(), ctx)
            return

        codes = np.full(len(work), UNMAPPED_CODE, dtype=np.int16)
        lons = work["decimallongitude"].to_numpy(dtype=np.float64)
        lats = work["decimallatitude"].to_numpy(dtype=np.float64)
        year_values = work["year"].to_numpy()
        for year in np.unique(year_values):
            sel = np.flatnonzero(year_values == year)
            codes[sel] = self._sample_year(int(year), lons[sel], lats[sel])

        sampled = pd.DataFrame(
            {
                "species": work["species"].to_numpy(),
                "ecoregion": work["ecoregion"].to_numpy(dtype=np.int32),
                "year": year_values.astype(np.int16),
                "wetland_class": codes,
            }
        )
        summary = summarise_long(sampled)
        self.write_intermediate(summary, ctx)
        logger.info(
            f"{ctx.log_prefix} [{self.name}] {len(work):,} records sampled "
            f"({int((codes == UNMAPPED_CODE).sum()):,} unmapped) -> {len(summary):,} rows"
        )

    # ---------------------------------------------------------------- aggregation
    def _load_long(self, files: Sequence[Path]) -> pd.DataFrame:
        """Sum all partition intermediates with DuckDB (one pass, spills if needed)."""
        if not files:
            return empty_intermediate()
        import duckdb

        con = duckdb.connect()
        try:
            temp_dir = (self.config.get("local_storage") or {}).get("temp_dir")
            if temp_dir:
                Path(temp_dir).mkdir(parents=True, exist_ok=True)
                con.execute(f"SET temp_directory = '{temp_dir}'")
            query = (
                "SELECT species, ecoregion::INTEGER AS ecoregion, year::SMALLINT AS year, "
                "wetland_class::SMALLINT AS wetland_class, SUM(count)::BIGINT AS count "
                "FROM read_parquet(?) GROUP BY ALL"
            )
            return con.execute(query, [[str(f) for f in files]]).df()
        finally:
            con.close()

    def aggregate(self, behavior: str = "overwrite") -> Dict[str, Any]:
        """
        Write ``species_wetland_counts_annual_<YYYY>.csv.gz`` (schema 5.2) for every
        product year and return manifest details. ``behavior == 'skip'`` keeps
        existing per-year files.
        """
        behavior = str(behavior or "overwrite").strip().lower()
        out_dir = self.output_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        files = self.list_intermediates()
        tag = self.layer_tag()
        stale = [f.name for f in files if self.read_layer_tag(f) != tag]
        if stale:
            raise ValueError(
                f"[{self.name}] {len(stale)} intermediate(s) were written with different GWL_FCS30D "
                f"layer years / sampling mode than now available ({tag}; e.g. {stale[:3]}). Re-run the "
                "GBIF pass (existing_partition_behavior=skip redoes exactly those partitions)."
            )
        logger.info(f"[{self.name}] aggregating {len(files):,} partition intermediates into {out_dir}")

        targets = {y: out_dir / annual_output_filename(y) for y in self.years}
        need = [y for y, p in targets.items() if not (behavior == "skip" and p.exists())]
        long_df = self._load_long(files) if need else empty_intermediate()

        per_year: Dict[str, Dict[str, Any]] = {}
        for year, path in targets.items():
            if year not in need:
                logger.info(f"[{self.name}] {year}: keeping existing {path.name}")
                per_year[str(year)] = {"file": path.name, "status": "skipped"}
                continue
            wide = long_to_wide(long_df[long_df["year"] == year])
            write_table(wide, path)   # D6: deterministic gzip, atomic
            per_year[str(year)] = {
                "file": path.name,
                "status": "written",
                "rows": int(len(wide)),
                "species": int(wide["species"].nunique()) if len(wide) else 0,
                "total_observations": int(wide["total_observations"].sum()) if len(wide) else 0,
                "wetland_observations": int(wide["wetland_observations"].sum()) if len(wide) else 0,
                "class_188": int(wide["class_188"].sum()) if len(wide) else 0,
                "class_unmapped": int(wide["class_unmapped"].sum()) if len(wide) else 0,
            }
            logger.info(f"[{self.name}] {year}: wrote {path.name} ({len(wide):,} rows)")

        ok, missing = available_years(self.gwl_dir, self.years, self.sampling_mode)
        if missing:
            logger.warning(f"[{self.name}] GWL_FCS30D layer missing for years {missing} at aggregation time")
        statuses = {entry["status"] for entry in per_year.values()}
        # Manifests carry no absolute local paths: directory names only.
        return {
            "status": "written" if "written" in statuses else "skipped_existing",
            "product": self.name,
            "output_subdir": out_dir.name,
            "intermediates": len(files),
            "years": [self.year_min, self.year_max],
            "years_missing_layer": missing,
            "sampling_mode": self.sampling_mode,
            "gwl_fcs30d_dir": f"<data>/wetlands_data/{self.gwl_dir.name}",
            "uncertainty_cap_m": self.uncertainty_cap_m(),
            "files": per_year,
            "schema": OUTPUT_COLUMNS,
            "notes": [
                "D7/D14: class_unmapped = no wetland-map coverage: GWL_FCS30D value 255 (ocean / "
                "outside mapped area), masked reads, points outside the raster and points in a "
                "5-degree cell without a tile; excluded from total_observations and wetland_fraction "
                "(same definition as class_unmapped / unmapped in the 2020-based products).",
                "D7: class_188 is undocumented by the producers; reported but excluded from "
                "wetland_observations and total_observations.",
                "wetland_observations = sum(class_180..class_187); total_observations = class_0 + "
                "wetland_observations; wetland_fraction = wetland/total (0 when total is 0).",
                "Records of year Y are sampled against the GWL_FCS30D layer of year Y (D3: 2000..2022).",
                "Source: GWL_FCS30D (Liu & Zhang 2023, doi:10.5281/zenodo.10068479; Zhang et al. 2024 "
                "Sci Data 11:310), source.coop mirror portolan-mirrors/gwl-fcs30d.",
            ],
        }
