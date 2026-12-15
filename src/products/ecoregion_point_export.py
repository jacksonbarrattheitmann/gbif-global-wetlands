"""
Ecoregion point export product (T4 points + T5a uncertainty retention).

For every GBIF partition handed over by the single GBIF pass (D1) this product keeps
the base-filtered rows (D2) whose RESOLVE ecoregion is one of the configured ECO_IDs
and writes them to a compact per-partition parquet intermediate. ``aggregate`` then
concatenates the intermediates per ecoregion and writes ONE GeoParquet file per
ecoregion (D9), plus small tracked summary/catalog files in the repo ``outputs/`` tree
(D5, schema 5.4).

The uncertainty cap is NOT applied by default (D2): ``coordinateuncertaintyinmeters``
is retained (NaN allowed) so the lead author can test thresholds (T5a). An optional
``uncertainty_max_m`` setting applies the cap if explicitly configured.

``wetland_class`` is the 2020 class (0, 180..187) or -1 when the point has no 2020
wetland-map coverage (D14: outside the COG extent, masked, or outside every 2020 tile
footprint); ``summary_by_ecoregion.csv`` reports those as ``class_unmapped``.

This module also hosts the small catalog helpers shared with
``src/export_ecoregion_wetlands.py``: each script writes its own partial catalog
CSV and ``merge_catalog`` builds ``catalog.csv`` / ``catalog.json`` from whatever
partials exist, so neither script clobbers the other's columns.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from loguru import logger

from products.base import PartitionContext, Product


REPO_DIR = Path(__file__).resolve().parents[2]

PRODUCT_NAME = "ecoregion_point_export"
DEFAULT_ECOREGIONS: List[int] = [488, 9, 749, 396, 231]
DEFAULT_PARTITION_PREFIX = "ecoregion_points"
DEFAULT_OUTPUT_SUBDIR = "ecoregion_subsets"
WETLAND_CLASSES: List[int] = [0, 180, 181, 182, 183, 184, 185, 186, 187]
WETLAND_ONLY_CLASSES: List[int] = [c for c in WETLAND_CLASSES if c != 0]
UNMAPPED_CLASS = -1   # D14: no 2020 wetland-map coverage (same code as gbif_pass.WETLAND_2020_UNMAPPED)

# Fallback names for the default ECO_IDs (RESOLVE 2017). Used only when
# products.ecoregion_point_export.eco_names_csv (default: the tracked
# src/resources/resolve_ecoregion_2017_names.csv, columns ECO_ID,ECO_NAME) is not configured.
KNOWN_ECOREGIONS: Dict[int, Dict[str, Any]] = {
    9: {"eco_name": "Eastern Arc forests"},
    231: {"eco_name": "Greater Negros-Panay rain forests"},
    396: {"eco_name": "Northern Shortgrass prairie"},
    488: {"eco_name": "Orinoco Delta swamp forests"},
    749: {"eco_name": "Altai alpine meadow and tundra"},
}

# Per-partition intermediate schema. Compact dtypes per D9; ``ecoregion`` is kept only
# to split the intermediates per ecoregion at aggregation time.
INTERMEDIATE_SCHEMA = pa.schema(
    [
        pa.field("ecoregion", pa.int32()),
        pa.field("species", pa.string()),
        pa.field("decimallongitude", pa.float64()),
        pa.field("decimallatitude", pa.float64()),
        pa.field("wetland_class", pa.int16()),
        pa.field("coordinateuncertaintyinmeters", pa.float32()),
        pa.field("year", pa.int16()),
    ]
)
POINT_COLUMNS: List[str] = [f.name for f in INTERMEDIATE_SCHEMA if f.name != "ecoregion"]
# Every point column is a sort key, so ties (same species and coordinates) do not depend on
# the scan order of the intermediates: identical inputs give identical files (D6).
SORT_KEYS = [
    ("species", "ascending"),
    ("decimallatitude", "ascending"),
    ("decimallongitude", "ascending"),
    ("year", "ascending"),
    ("coordinateuncertaintyinmeters", "ascending"),
    ("wetland_class", "ascending"),
]

# Catalog (schema 5.4). Columns in this order lead catalog.csv; extra columns from the
# partials (wetland pixel counts etc.) are appended after them.
CATALOG_COLUMNS: List[str] = [
    "ecoregion",
    "eco_name",
    "n_points",
    "n_points_wetland",
    "bbox_minx",
    "bbox_miny",
    "bbox_maxx",
    "bbox_maxy",
    "points_file",
    "points_bytes",
    "wetland_cog_file",
    "wetland_cog_bytes",
    "s3_points_uri",
    "s3_wetland_cog_uri",
]
CATALOG_PART_POINTS = "catalog_part_points.csv"
CATALOG_PART_WETLANDS = "catalog_part_wetlands.csv"


# ---------------------------------------------------------------------------------
# Path / config helpers (shared with export_ecoregion_wetlands.py)
# ---------------------------------------------------------------------------------


def _local_storage(config: Dict[str, Any]) -> Dict[str, Any]:
    return config.get("local_storage") or {}


def _base_dir(config: Dict[str, Any]) -> Path:
    base = _local_storage(config).get("base_dir")
    if base:
        return Path(base)
    return Path(os.path.expanduser("~/gbif_global_wetlands/data"))


def get_product_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Return the ``products.ecoregion_point_export`` section (empty dict if absent)."""
    return (config.get("products") or {}).get(PRODUCT_NAME) or {}


def get_target_ecoregions(config: Dict[str, Any], override: Optional[Sequence[int]] = None) -> List[int]:
    """Return the configured ECO_IDs (CLI override wins), de-duplicated, order kept."""
    values = override if override else get_product_config(config).get("ecoregions", DEFAULT_ECOREGIONS)
    seen: List[int] = []
    for value in values:
        eco = int(value)
        if eco not in seen:
            seen.append(eco)
    if not seen:
        raise ValueError("products.ecoregion_point_export.ecoregions is empty.")
    return seen


def get_subsets_dir(config: Dict[str, Any]) -> Path:
    """Large-data root for ecoregion subsets (``data/ecoregion_subsets``)."""
    root = _local_storage(config).get("ecoregion_subsets_dir") or (_base_dir(config) / "ecoregion_subsets")
    return Path(root)


def get_output_dir(config: Dict[str, Any]) -> Path:
    """Tracked small-output dir: ``<output_root>/<output_subdir>`` (D5)."""
    output_root = _local_storage(config).get("output_root") or (REPO_DIR / "outputs")
    subdir = get_product_config(config).get("output_subdir", DEFAULT_OUTPUT_SUBDIR)
    return Path(output_root) / subdir


def get_temp_dir(config: Dict[str, Any]) -> Path:
    """Scratch directory for large temporary files."""
    root = _local_storage(config).get("temp_dir") or (_base_dir(config) / "tmp")
    return Path(root)


def points_filename(eco_id: int) -> str:
    return f"gbif_points_eco_{int(eco_id)}.parquet"


def wetland_cog_filename(eco_id: int) -> str:
    return f"wetlands_gwl_fcs30_2020_eco_{int(eco_id)}_cog.tif"


def relative_data_path(subsets_dir: Path, *parts: str) -> str:
    """
    Path of a large file relative to the data root, e.g.
    ``ecoregion_subsets/points/gbif_points_eco_9.parquet``. Catalogs never store absolute
    paths (they would leak local usernames into tracked files).
    """
    return "/".join([subsets_dir.name, *parts])


def s3_uri(config: Dict[str, Any], relative_path: str) -> str:
    """S3 URI the publish step (spec section 10) syncs ``relative_path`` to, or ''."""
    bucket = (config.get("publish") or {}).get("s3_bucket")
    if not bucket:
        return ""
    return f"s3://{bucket}/{relative_path}"


def load_eco_names(config: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
    """
    Return ``{ECO_ID: {"eco_name": str}}`` (names only: they go into the catalog and
    summary_by_ecoregion.csv, never into the count tables).

    Reads ``products.ecoregion_point_export.eco_names_csv`` (UTF-8, columns ECO_ID,
    ECO_NAME; other columns ignored) when configured and present, otherwise falls back to
    ``KNOWN_ECOREGIONS``.
    """
    names: Dict[int, Dict[str, Any]] = {k: dict(v) for k, v in KNOWN_ECOREGIONS.items()}
    csv_path = get_product_config(config).get("eco_names_csv")
    if csv_path and Path(csv_path).exists():
        table = pd.read_csv(csv_path, usecols=["ECO_ID", "ECO_NAME"], encoding="utf-8")
        for row in table.itertuples(index=False):
            names[int(row.ECO_ID)] = {"eco_name": str(row.ECO_NAME)}
    elif csv_path:
        logger.warning(f"eco_names_csv not found ({csv_path}); using built-in names.")
    return names


def eco_name(names: Dict[int, Dict[str, Any]], eco_id: int) -> str:
    return str(names.get(int(eco_id), {}).get("eco_name", ""))


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _atomic_write_csv(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------
# Catalog partials + merge (shared by both export scripts)
# ---------------------------------------------------------------------------------


def update_catalog_part(output_dir: Path, part_name: str, rows: Iterable[Dict[str, Any]]) -> Path:
    """
    Upsert rows (keyed on ``ecoregion``) into a partial catalog CSV.

    Rows for ecoregions not in ``rows`` are kept, so running one script for a subset of
    ecoregions never removes the others.
    """
    path = Path(output_dir) / part_name
    new = pd.DataFrame(list(rows))
    if new.empty:
        return path
    new["ecoregion"] = new["ecoregion"].astype("int64")
    if path.exists():
        old = pd.read_csv(path)
        old = old[~old["ecoregion"].astype("int64").isin(new["ecoregion"])]
        new = pd.concat([old, new], ignore_index=True)
    new = new.sort_values("ecoregion").reset_index(drop=True)
    _atomic_write_csv(new, path)
    return path


def merge_catalog(output_dir: Path, ecoregions: Optional[Sequence[int]] = None) -> pd.DataFrame:
    """
    Build ``catalog.csv`` and ``catalog.json`` from the point and wetland partials.

    Schema 5.4 columns come first (missing values left empty); any extra partial columns
    (wetland pixel counts, ecoregion bbox, etc.) are appended. The 5.4 ``bbox_*`` columns
    prefer the wetland COG extent (= bbox of the ecoregion's raster pixels, D8) and fall
    back to the extent of the exported points.
    """
    output_dir = Path(output_dir)
    frames: List[pd.DataFrame] = []
    for part, suffix in ((CATALOG_PART_POINTS, "_points"), (CATALOG_PART_WETLANDS, "_wetlands")):
        path = output_dir / part
        if path.exists():
            frame = pd.read_csv(path)
            frame["ecoregion"] = frame["ecoregion"].astype("int64")
            frames.append(frame.set_index("ecoregion").add_suffix(suffix))
    if frames:
        merged = pd.concat(frames, axis=1, join="outer")
    else:
        merged = pd.DataFrame(index=pd.Index([], name="ecoregion", dtype="int64"))
    if ecoregions:
        merged = merged.reindex(sorted(set(merged.index) | {int(e) for e in ecoregions}))
    merged.index.name = "ecoregion"

    def _pick(*cols: str) -> pd.Series:
        result = pd.Series(np.nan, index=merged.index, dtype="object")
        for col in cols:
            if col in merged.columns:
                result = result.where(result.notna(), merged[col])
        return result

    out = pd.DataFrame(index=merged.index)
    out["eco_name"] = _pick("eco_name_points", "eco_name_wetlands")
    for col in ("n_points", "n_points_wetland", "points_file", "points_bytes", "s3_points_uri"):
        out[col] = _pick(f"{col}_points")
    for col in ("wetland_cog_file", "wetland_cog_bytes", "s3_wetland_cog_uri"):
        out[col] = _pick(f"{col}_wetlands")
    for col in ("bbox_minx", "bbox_miny", "bbox_maxx", "bbox_maxy"):
        out[col] = _pick(f"{col}_wetlands", f"{col}_points")

    shared = {"eco_name", "n_points", "n_points_wetland", "points_file", "points_bytes",
              "s3_points_uri", "wetland_cog_file", "wetland_cog_bytes", "s3_wetland_cog_uri",
              "bbox_minx", "bbox_miny", "bbox_maxx", "bbox_maxy"}
    for col in merged.columns:
        base, _, origin = col.rpartition("_")
        if base in shared:
            if base.startswith("bbox_"):  # keep both extents for reference
                out[f"{origin}_{base}"] = merged[col]
            continue
        # Extra partial columns keep their own name unless both partials define it.
        out[base if base not in out.columns else col] = merged[col]

    out = out.reset_index()
    ordered = CATALOG_COLUMNS + [c for c in out.columns if c not in CATALOG_COLUMNS]
    out = out.reindex(columns=ordered)
    for col in ("n_points", "n_points_wetland", "points_bytes", "wetland_cog_bytes"):
        out[col] = pd.to_numeric(out[col], errors="coerce").astype("Int64")

    _atomic_write_csv(out, output_dir / "catalog.csv")
    records = json.loads(out.to_json(orient="records"))
    payload = {
        "description": (
            "Ecoregion subsets (T4): GBIF points per RESOLVE 2017 ecoregion (GeoParquet, "
            "EPSG:4326) and GWL_FCS30 2020 wetland layer clipped to each ecoregion (COG, "
            "uint8, nodata 255 outside the ecoregion). File paths are relative to the data "
            "root (e.g. data/ecoregion_subsets/...)."
        ),
        "generated_utc": _utc_now(),
        "crs": "EPSG:4326",
        "wetland_classes": WETLAND_CLASSES,
        "wetland_class_unmapped": UNMAPPED_CLASS,
        "wetland_class_note": (
            "Point wetland_class is the GWL_FCS30 2020 class (0 = non-wetland, 180..187 = "
            "wetland) or -1 = unmapped (D14: outside the 2020 COG extent, masked, or outside "
            "every 2020 source tile footprint). Inside the clipped wetland COGs, 0 is both "
            "non-wetland and unmapped (the 2020 layer has no nodata) and 255 is outside the "
            "ecoregion."
        ),
        "ecoregions": records,
    }
    _atomic_write_text(output_dir / "catalog.json", json.dumps(payload, indent=2) + "\n")
    logger.info(f"Catalog written: {output_dir / 'catalog.csv'} ({len(out)} ecoregions)")
    return out


# ---------------------------------------------------------------------------------
# Manifest helpers
# ---------------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_commit() -> Optional[str]:
    """Current git commit of the repo (read-only), or None."""
    try:
        result = subprocess.run(
            ["git", "-C", str(REPO_DIR), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, check=True,
        )
        return result.stdout.strip() or None
    except Exception:
        return None


def software_versions() -> Dict[str, str]:
    """Versions of the main libraries used by the export."""
    versions = {"python": platform.python_version(), "numpy": np.__version__,
                "pandas": pd.__version__, "pyarrow": pa.__version__}
    for module in ("geopandas", "shapely", "rasterio"):
        try:
            mod = __import__(module)
            versions[module] = str(mod.__version__)
            if module == "rasterio":
                versions["gdal"] = str(mod.__gdal_version__)
        except Exception:
            pass
    return versions


WETLAND_MANIFEST = "run_manifest_wetland_cogs.json"


def write_json(path: Path, payload: Dict[str, Any]) -> Path:
    """Atomically write ``payload`` as indented JSON (D6 manifests)."""
    _atomic_write_text(Path(path), json.dumps(payload, indent=2, default=str) + "\n")
    return Path(path)


# ---------------------------------------------------------------------------------
# Intermediate + GeoParquet writing
# ---------------------------------------------------------------------------------


def build_intermediate_table(df: pd.DataFrame) -> pa.Table:
    """
    Convert selected rows to the compact intermediate schema (D9 dtypes + ecoregion).

    NaN uncertainty is stored as null (read back as NaN by pandas/geopandas).
    """
    columns = {
        "ecoregion": pa.array(df["ecoregion"].to_numpy(dtype=np.int32), type=pa.int32()),
        "species": pa.array(df["species"].astype(str).to_numpy(dtype=object), type=pa.string()),
        "decimallongitude": pa.array(df["decimallongitude"].to_numpy(dtype=np.float64)),
        "decimallatitude": pa.array(df["decimallatitude"].to_numpy(dtype=np.float64)),
        "wetland_class": pa.array(df["wetland_class_2020"].to_numpy(dtype=np.int16), type=pa.int16()),
        "coordinateuncertaintyinmeters": pa.array(
            pd.to_numeric(df["coordinateuncertaintyinmeters"], errors="coerce").to_numpy(dtype=np.float32),
            type=pa.float32(),
            from_pandas=True,
        ),
        "year": pa.array(df["year"].to_numpy(dtype=np.int16), type=pa.int16()),
    }
    return pa.Table.from_pydict(columns, schema=INTERMEDIATE_SCHEMA)


def write_points_geoparquet(
    table: pa.Table,
    path: Path,
    row_group_size: int = 1_000_000,
    compression: str = "zstd",
    write_covering_bbox: bool = False,
) -> None:
    """
    Write a point table (``POINT_COLUMNS``) as GeoParquet (EPSG:4326, WKB, D9).

    Geometry encoding and the GeoParquet ``geo`` metadata come from geopandas; the file
    is written chunk-by-chunk (one row group per chunk) so only one chunk of shapely
    geometries exists at a time. The file-level ``bbox`` metadata is set to the full
    extent. Falls back to ``GeoDataFrame.to_parquet`` if geopandas' arrow converter is
    unavailable.
    """
    import geopandas as gpd

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    row_group_size = max(int(row_group_size), 1)

    def _to_gdf(chunk: pa.Table) -> "gpd.GeoDataFrame":
        frame = chunk.select(POINT_COLUMNS).to_pandas()
        geometry = gpd.points_from_xy(frame["decimallongitude"], frame["decimallatitude"], crs="EPSG:4326")
        return gpd.GeoDataFrame(frame, geometry=geometry, crs="EPSG:4326")

    try:
        from geopandas.io.arrow import _geopandas_to_arrow
    except ImportError:  # pragma: no cover - older/newer geopandas
        _geopandas_to_arrow = None

    if _geopandas_to_arrow is None or table.num_rows == 0:
        _to_gdf(table).to_parquet(
            tmp, index=False, compression=compression, row_group_size=row_group_size,
            **({"write_covering_bbox": write_covering_bbox} if write_covering_bbox else {}),
        )
        os.replace(tmp, path)
        return

    extent = [
        pc.min(table["decimallongitude"]).as_py(), pc.min(table["decimallatitude"]).as_py(),
        pc.max(table["decimallongitude"]).as_py(), pc.max(table["decimallatitude"]).as_py(),
    ]
    writer: Optional[pq.ParquetWriter] = None
    try:
        for offset in range(0, table.num_rows, row_group_size):
            chunk = _geopandas_to_arrow(
                _to_gdf(table.slice(offset, row_group_size)),
                index=False,
                write_covering_bbox=write_covering_bbox,
            )
            if writer is None:
                metadata = dict(chunk.schema.metadata or {})
                geo = json.loads(metadata[b"geo"])
                geo["columns"][geo["primary_column"]]["bbox"] = extent
                metadata[b"geo"] = json.dumps(geo).encode("utf-8")
                schema = chunk.schema.with_metadata(metadata)
                writer = pq.ParquetWriter(tmp, schema, compression=compression)
            writer.write_table(chunk.replace_schema_metadata(schema.metadata), row_group_size=row_group_size)
    finally:
        if writer is not None:
            writer.close()
    os.replace(tmp, path)


def _value_counts(array: pa.ChunkedArray) -> Dict[int, int]:
    counts: Dict[int, int] = {}
    for item in pc.value_counts(array).to_pylist():
        if item["values"] is not None:
            counts[int(item["values"])] = int(item["counts"])
    return counts


def summarise_points(table: pa.Table) -> Dict[str, Any]:
    """Counts for ``summary_by_ecoregion.csv`` / catalog from one ecoregion's points."""
    n = table.num_rows
    class_counts = _value_counts(table["wetland_class"]) if n else {}
    unc = table["coordinateuncertaintyinmeters"]
    n_unknown = unc.null_count + (int(pc.sum(pc.is_nan(unc)).as_py() or 0) if n else 0)
    summary: Dict[str, Any] = {"n_points": n}
    for cls in WETLAND_CLASSES:
        summary[f"class_{cls}"] = class_counts.get(cls, 0)
    summary["class_unmapped"] = class_counts.get(UNMAPPED_CLASS, 0)
    other = {k: v for k, v in class_counts.items() if k not in WETLAND_CLASSES and k != UNMAPPED_CLASS}
    summary["class_other"] = int(sum(other.values()))
    if other:
        logger.warning(f"Unexpected wetland_class values in points: {other}")
    summary["n_points_wetland"] = int(sum(class_counts.get(c, 0) for c in WETLAND_ONLY_CLASSES))
    summary["n_uncertainty_unknown"] = int(n_unknown)
    summary["n_species"] = int(pc.count_distinct(table["species"]).as_py()) if n else 0
    if n:
        summary.update(
            bbox_minx=pc.min(table["decimallongitude"]).as_py(),
            bbox_miny=pc.min(table["decimallatitude"]).as_py(),
            bbox_maxx=pc.max(table["decimallongitude"]).as_py(),
            bbox_maxy=pc.max(table["decimallatitude"]).as_py(),
            year_min=int(pc.min(table["year"]).as_py()),
            year_max=int(pc.max(table["year"]).as_py()),
        )
    return summary


# ---------------------------------------------------------------------------------
# Product
# ---------------------------------------------------------------------------------


class EcoregionPointExportProduct(Product):
    """
    T4 point export + T5a uncertainty retention (D2, D9).

    Config: ``products.ecoregion_point_export`` with keys ``enabled``, ``output_subdir``,
    ``ecoregions``, ``uncertainty_max_m`` (null = keep all, D2), and optional
    ``row_group_size``, ``compression``, ``write_covering_bbox``, ``eco_names_csv``.

    Per-partition intermediates: ``<intermediate_dir>/ecoregion_point_export/
    ecoregion_points_<partition:05d>.parquet``. A partition with no matching rows still
    gets a zero-row parquet file with the full schema, which doubles as the "done" marker
    and keeps aggregation free of special cases.
    """

    name = PRODUCT_NAME
    intermediate_prefix = DEFAULT_PARTITION_PREFIX

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        cfg = self.product_config
        self.ecoregions: List[int] = get_target_ecoregions(config)
        cap = cfg.get("uncertainty_max_m")
        self.uncertainty_max_m: Optional[float] = None if cap is None else float(cap)
        self.row_group_size: int = int(cfg.get("row_group_size", 1_000_000))
        self.compression: str = str(cfg.get("compression", "zstd"))
        self.write_covering_bbox: bool = bool(cfg.get("write_covering_bbox", False))
        self.subsets_dir: Path = get_subsets_dir(config)
        # Stored in each intermediate's schema metadata so that a config change makes
        # stale partitions "not done" instead of silently mixing selections.
        self._selection_tag = json.dumps(
            {"ecoregions": sorted(self.ecoregions), "uncertainty_max_m": self.uncertainty_max_m},
            sort_keys=True,
        )

    # -- interface -------------------------------------------------------------------

    def requires_uncertainty_cap(self) -> bool:
        """D2: the point export keeps coordinate uncertainty (NaN allowed)."""
        return False

    def uncertainty_cap_m(self) -> Optional[float]:
        """Optional product-specific cap (``uncertainty_max_m``); None keeps everything."""
        return self.uncertainty_max_m

    def extra_columns(self) -> Set[str]:
        return {"species", "decimallongitude", "decimallatitude", "coordinateuncertaintyinmeters", "year"}

    def partition_done(self, ctx: PartitionContext) -> bool:
        """Done when the intermediate exists AND was written with the current selection."""
        path = self.intermediate_path(ctx.partition_idx)
        if not path.exists():
            return False
        try:
            return self._read_selection_tag(path) == self._selection_tag
        except Exception as exc:  # corrupt/partial file -> redo
            logger.warning(f"[{self.name}] unreadable intermediate {path.name}: {exc}")
            return False

    def select_rows(self, df: pd.DataFrame) -> pd.DataFrame:
        """Rows in the target ecoregions; uncertainty cap only if configured (D2)."""
        selected = df.loc[df["ecoregion"].isin(self.ecoregions)]
        if self.uncertainty_max_m is not None and not selected.empty:
            unc = pd.to_numeric(selected["coordinateuncertaintyinmeters"], errors="coerce")
            # Same semantics as the D2 cap: not null, >= 0 and < max.
            selected = selected.loc[unc.notna() & (unc >= 0) & (unc < self.uncertainty_max_m)]
        return selected

    def process_partition(self, df: pd.DataFrame, ctx: PartitionContext) -> None:
        selected = self.select_rows(df)
        table = build_intermediate_table(selected)
        if table.num_rows:
            table = table.sort_by([("ecoregion", "ascending")])
        table = table.replace_schema_metadata({b"ecoregion_point_export": self._selection_tag.encode()})
        path = self.intermediate_path(ctx.partition_idx)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        pq.write_table(table, tmp, compression="zstd")
        os.replace(tmp, path)
        logger.debug(
            f"{ctx.log_prefix if hasattr(ctx, 'log_prefix') else ''}[{self.name}] "
            f"{table.num_rows:,} of {len(df):,} rows in target ecoregions"
        )

    def aggregate(self, behavior: str = "overwrite") -> Dict[str, Any]:
        """
        Write one GeoParquet per ecoregion (D9), ``summary_by_ecoregion.csv``, the points
        catalog partial and the merged ``catalog.csv/json`` (schema 5.4).

        ``behavior == "skip"`` keeps existing GeoParquet files (stats are still
        recomputed from the intermediates). Memory is bounded by one ecoregion's points in
        compact Arrow form (~50 B/row) plus one row group of shapely geometries.

        Returns manifest details; generate_outputs writes ``run_manifest.json`` (D6).
        """
        started = _utc_now()
        behavior = str(behavior or "overwrite").strip().lower()
        files = self.list_intermediates()
        stale = [f.name for f in files if self._read_selection_tag(f) != self._selection_tag]
        if stale:
            raise ValueError(
                f"{len(stale)} intermediate(s) in {self.intermediate_dir} were written with a "
                f"different ecoregion/uncertainty selection (e.g. {stale[:3]}). Re-run the GBIF "
                "pass for this product with existing_partition_behavior=overwrite."
            )
        logger.info(f"[{self.name}] aggregating {len(files):,} partition intermediates")
        dataset = ds.dataset([str(f) for f in files], format="parquet", schema=INTERMEDIATE_SCHEMA) if files else None

        names = load_eco_names(self.config)
        points_dir = self.subsets_dir / "points"
        summary_rows: List[Dict[str, Any]] = []
        catalog_rows: List[Dict[str, Any]] = []
        written: List[str] = []
        skipped: List[str] = []
        for eco in self.ecoregions:
            if dataset is not None:
                table = dataset.to_table(columns=POINT_COLUMNS, filter=pc.field("ecoregion") == eco)
            else:
                table = INTERMEDIATE_SCHEMA.empty_table().select(POINT_COLUMNS)
            stats = summarise_points(table)
            out_path = points_dir / points_filename(eco)
            rel = relative_data_path(self.subsets_dir, "points", out_path.name)
            if behavior == "skip" and out_path.exists():
                logger.info(f"[{self.name}] eco {eco}: keeping existing {out_path.name}")
                skipped.append(rel)
            else:
                logger.info(f"[{self.name}] eco {eco}: sorting + writing {table.num_rows:,} points")
                if table.num_rows:
                    table = table.sort_by(SORT_KEYS)
                write_points_geoparquet(
                    table, out_path, row_group_size=self.row_group_size,
                    compression=self.compression, write_covering_bbox=self.write_covering_bbox,
                )
                written.append(rel)
            del table
            name = eco_name(names, eco)
            summary_rows.append(
                {"ecoregion": eco, "eco_name": name, "n_points": stats["n_points"],
                 **{f"class_{c}": stats[f"class_{c}"] for c in WETLAND_CLASSES},
                 "class_unmapped": stats["class_unmapped"],
                 "class_other": stats["class_other"],
                 "n_points_wetland": stats["n_points_wetland"],
                 "n_uncertainty_unknown": stats["n_uncertainty_unknown"],
                 "n_species": stats["n_species"]}
            )
            catalog_rows.append(
                {"ecoregion": eco, "eco_name": name,
                 "n_points": stats["n_points"], "n_points_wetland": stats["n_points_wetland"],
                 "bbox_minx": stats.get("bbox_minx"), "bbox_miny": stats.get("bbox_miny"),
                 "bbox_maxx": stats.get("bbox_maxx"), "bbox_maxy": stats.get("bbox_maxy"),
                 "points_file": rel, "points_bytes": out_path.stat().st_size,
                 "s3_points_uri": s3_uri(self.config, rel),
                 "n_species": stats["n_species"],
                 "n_uncertainty_unknown": stats["n_uncertainty_unknown"],
                 "n_points_unmapped": stats["class_unmapped"],
                 "year_min": stats.get("year_min"), "year_max": stats.get("year_max")}
            )
            logger.info(
                f"[{self.name}] eco {eco} ({name}): {stats['n_points']:,} points, "
                f"{stats['n_species']:,} species, {out_path.stat().st_size / 1e6:.1f} MB"
            )

        self.output_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_csv(pd.DataFrame(summary_rows), self.output_dir / "summary_by_ecoregion.csv")
        update_catalog_part(self.output_dir, CATALOG_PART_POINTS, catalog_rows)
        merge_catalog(self.output_dir, self.ecoregions)
        logger.info(f"[{self.name}] aggregation complete -> {self.output_dir}")
        return {
            "status": "written" if written or not skipped else "skipped_existing",
            "task": "T4 points / T5a",
            "decisions": ["D2", "D5", "D6", "D8", "D9", "D14", "D15"],
            "wetland_class_note": (
                "wetland_class = GWL_FCS30 2020 class (0, 180..187) or -1 = unmapped (D14: outside "
                "the 2020 COG extent, masked, or outside every 2020 tile footprint); "
                "summary_by_ecoregion.csv: class_unmapped."
            ),
            "uncertainty_cap_applied_m": self.uncertainty_max_m,
            "uncertainty_note": (
                "D2: the 500 m cap is NOT applied to this product unless "
                "uncertainty_max_m is set; NaN coordinateuncertaintyinmeters = unknown"
            ),
            "ecoregions": self.ecoregions,
            "partition_intermediates": len(files),
            "files_written": written + ["summary_by_ecoregion.csv", "catalog.csv", "catalog.json"],
            "files_skipped": skipped,
            "geoparquet": {
                "crs": "EPSG:4326", "geometry_encoding": "WKB",
                "row_group_size": self.row_group_size, "compression": self.compression,
                "covering_bbox": self.write_covering_bbox,
                "sort_order": [k for k, _ in SORT_KEYS],
                "columns": POINT_COLUMNS + ["geometry"] + (["bbox"] if self.write_covering_bbox else []),
            },
            "per_ecoregion": catalog_rows,
            "wetland_cogs_manifest": WETLAND_MANIFEST,
            "started_utc": started,
            "finished_utc": _utc_now(),
        }

    # -- helpers ---------------------------------------------------------------------

    @staticmethod
    def _read_selection_tag(path: Path) -> Optional[str]:
        metadata = pq.read_schema(path).metadata or {}
        value = metadata.get(b"ecoregion_point_export")
        return value.decode() if value is not None else None
