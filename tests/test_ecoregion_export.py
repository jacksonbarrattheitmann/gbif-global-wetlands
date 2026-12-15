"""
Tests for the ecoregion subset export (T4/T5a): point export product and wetland clip.

All data are synthetic (tiny rasters in tmp_path, small DataFrames); no GBIF access.
"""

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
import rasterio
from rasterio.transform import from_origin

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from products.base import PartitionContext  # noqa: E402
from products.ecoregion_point_export import (  # noqa: E402
    CATALOG_COLUMNS,
    CATALOG_PART_POINTS,
    CATALOG_PART_WETLANDS,
    EcoregionPointExportProduct,
    merge_catalog,
    update_catalog_part,
)
import export_ecoregion_wetlands as ew  # noqa: E402


# --------------------------------------------------------------------------- fixtures


def make_config(tmp_path: Path, **product_overrides) -> dict:
    product = {
        "enabled": True,
        "output_subdir": "ecoregion_subsets",
        "ecoregions": [5, 1],
        "uncertainty_max_m": None,
        "row_group_size": 2,  # force several row groups in tests
    }
    product.update(product_overrides)
    return {
        "local_storage": {
            "base_dir": str(tmp_path / "data"),
            "intermediate_dir": str(tmp_path / "data" / "intermediate"),
            "ecoregion_subsets_dir": str(tmp_path / "data" / "ecoregion_subsets"),
            "output_root": str(tmp_path / "outputs"),
            "temp_dir": str(tmp_path / "data" / "tmp"),
            "wetlands_cog_path": str(tmp_path / "wetlands.tif"),
            "ecoregion_cog_path": str(tmp_path / "ecoregions.tif"),
        },
        "gbif": {"snapshot_date": "2026-12-01", "filters": {"coordinate_uncertainty_max_m": 500}},
        "ecoregion": {"coastal_fill_pixels": 0},   # raw synthetic ecoregion raster (D15 off)
        "products": {"ecoregion_point_export": product},
        "publish": {"s3_bucket": "example-bucket"},
    }


def make_df(rows: list) -> pd.DataFrame:
    """Frame shaped like the pass output (spec section 6 dtypes)."""
    df = pd.DataFrame(
        rows,
        columns=["species", "decimallongitude", "decimallatitude",
                 "coordinateuncertaintyinmeters", "year", "ecoregion", "wetland_class_2020"],
    )
    df["coordinateuncertaintyinmeters"] = df["coordinateuncertaintyinmeters"].astype(np.float64)
    df["year"] = df["year"].astype(np.int32)
    df["ecoregion"] = df["ecoregion"].astype(np.int32)
    df["wetland_class_2020"] = df["wetland_class_2020"].astype(np.int32)
    df["gbifid"] = np.arange(len(df))  # extra pass column that must not be exported
    return df


PART1 = [
    ("Zeta zeta", 1.5, 1.5, np.nan, 2001, 5, 180),
    ("Alpha alpha", 1.2, 2.5, 30.0, 2010, 5, 0),
    ("Alpha alpha", 1.1, 1.2, 1500.0, 2020, 5, 185),
    ("Beta beta", 0.5, 3.5, 10.0, 2005, 1, 0),
    ("Gamma gamma", 3.5, 0.5, 5.0, 2005, 2, 181),   # not a target ecoregion
    ("Delta delta", 9.0, 9.0, 5.0, 2005, -1, 0),    # outside ecoregion raster
]
PART2 = [
    ("Alpha alpha", 2.5, 1.1, np.nan, 2024, 5, 182),
    ("Beta beta", 0.7, 3.1, 499.0, 2002, 1, 187),
]


def ctx(idx: int, total: int = 3) -> PartitionContext:
    return PartitionContext(partition_idx=idx, partition_key=f"part-{idx:05d}.parquet", total_partitions=total)


# --------------------------------------------------------------------------- selection


def test_select_rows_by_ecoregion_keeps_nan_uncertainty(tmp_path):
    product = EcoregionPointExportProduct(make_config(tmp_path))
    assert product.requires_uncertainty_cap() is False  # D2
    assert product.uncertainty_cap_m() is None
    selected = product.select_rows(make_df(PART1))
    assert sorted(selected["ecoregion"].unique().tolist()) == [1, 5]
    assert len(selected) == 4
    assert selected["coordinateuncertaintyinmeters"].isna().sum() == 1
    assert (selected["coordinateuncertaintyinmeters"] > 500).sum() == 1  # no cap applied


def test_optional_uncertainty_cap(tmp_path):
    product = EcoregionPointExportProduct(make_config(tmp_path, uncertainty_max_m=100))
    selected = product.select_rows(make_df(PART1))
    assert selected["coordinateuncertaintyinmeters"].tolist() == [30.0, 10.0]


def test_process_partition_dtypes_and_empty_marker(tmp_path):
    config = make_config(tmp_path)
    product = EcoregionPointExportProduct(config)
    product.process_partition(make_df(PART1), ctx(1))
    product.process_partition(make_df([PART1[4]]), ctx(2))  # no target rows

    path1 = product.intermediate_path(1)
    assert path1.name == "ecoregion_points_00001.parquet"
    table = pq.read_table(path1)
    types = {f.name: str(f.type) for f in table.schema}
    assert types == {
        "ecoregion": "int32", "species": "string", "decimallongitude": "double",
        "decimallatitude": "double", "wetland_class": "int16",
        "coordinateuncertaintyinmeters": "float", "year": "int16",
    }
    assert table.num_rows == 4

    path2 = product.intermediate_path(2)
    assert path2.exists() and pq.read_table(path2).num_rows == 0  # empty parquet = done marker
    assert product.partition_done(ctx(2))
    assert not product.partition_done(ctx(3))

    # A different ecoregion selection makes existing intermediates "not done".
    changed = EcoregionPointExportProduct(make_config(tmp_path, ecoregions=[5]))
    assert not changed.partition_done(ctx(1))


# --------------------------------------------------------------------------- aggregation


def test_aggregate_writes_geoparquet_summary_and_catalog(tmp_path):
    import geopandas as gpd

    config = make_config(tmp_path, write_covering_bbox=True)
    product = EcoregionPointExportProduct(config)
    product.process_partition(make_df(PART1), ctx(1))
    product.process_partition(make_df([]), ctx(2))
    product.process_partition(make_df(PART2), ctx(3))
    details = product.aggregate("overwrite")
    assert details["partition_intermediates"] == 3
    assert details["status"] == "written"

    points = tmp_path / "data" / "ecoregion_subsets" / "points" / "gbif_points_eco_5.parquet"
    gdf = gpd.read_parquet(points)
    assert gdf.crs.to_epsg() == 4326
    assert list(gdf.columns[:6]) == ["species", "decimallongitude", "decimallatitude",
                                    "wetland_class", "coordinateuncertaintyinmeters", "year"]
    assert "gbifid" not in gdf.columns and "ecoregion" not in gdf.columns
    assert str(gdf["decimallongitude"].dtype) == "float64"
    assert str(gdf["wetland_class"].dtype) == "int16"
    assert str(gdf["coordinateuncertaintyinmeters"].dtype) == "float32"
    assert str(gdf["year"].dtype) == "int16"
    assert len(gdf) == 4
    assert gdf["coordinateuncertaintyinmeters"].isna().sum() == 2  # NaN retained (T5a)
    # Sorted by species, then latitude, longitude.
    assert gdf["species"].tolist() == ["Alpha alpha", "Alpha alpha", "Alpha alpha", "Zeta zeta"]
    assert gdf["decimallatitude"].tolist()[:3] == [1.1, 1.2, 2.5]
    assert np.allclose(gdf.geometry.x, gdf["decimallongitude"])
    assert np.allclose(gdf.geometry.y, gdf["decimallatitude"])

    meta = pq.ParquetFile(points)
    assert meta.metadata.num_row_groups == 2  # row_group_size=2
    geo = json.loads(meta.schema_arrow.metadata[b"geo"])
    assert geo["columns"]["geometry"]["bbox"] == [1.1, 1.1, 2.5, 2.5]  # full extent
    assert "covering" in geo["columns"]["geometry"]

    out_dir = tmp_path / "outputs" / "ecoregion_subsets"
    summary = pd.read_csv(out_dir / "summary_by_ecoregion.csv").set_index("ecoregion")
    assert summary.loc[5, "n_points"] == 4
    assert summary.loc[5, "class_0"] == 1 and summary.loc[5, "class_180"] == 1
    assert summary.loc[5, "n_points_wetland"] == 3
    assert summary.loc[5, "n_uncertainty_unknown"] == 2
    assert summary.loc[5, "n_species"] == 2
    assert summary.loc[1, "n_points"] == 2 and summary.loc[1, "class_187"] == 1

    catalog = pd.read_csv(out_dir / "catalog.csv")
    assert list(catalog.columns[: len(CATALOG_COLUMNS)]) == CATALOG_COLUMNS
    row = catalog.set_index("ecoregion").loc[5]
    assert row["points_file"] == "ecoregion_subsets/points/gbif_points_eco_5.parquet"
    assert row["s3_points_uri"] == "s3://example-bucket/ecoregion_subsets/points/gbif_points_eco_5.parquet"
    assert row["points_bytes"] == points.stat().st_size
    assert json.loads((out_dir / "catalog.json").read_text())["ecoregions"][0]["ecoregion"] in (1, 5)


def test_unmapped_points_keep_class_minus_one_and_no_covering_by_default(tmp_path):
    """D14: wetland_class -1 (no 2020 coverage) is exported and summarised as class_unmapped."""
    config = make_config(tmp_path)
    product = EcoregionPointExportProduct(config)
    assert product.write_covering_bbox is False
    product.process_partition(make_df(PART1 + [("Eta eta", 1.4, 1.4, 20.0, 2015, 5, -1)]), ctx(1))
    details = product.aggregate("overwrite")
    points = tmp_path / "data" / "ecoregion_subsets" / "points" / "gbif_points_eco_5.parquet"
    table = pq.read_table(points)
    assert -1 in table.column("wetland_class").to_pylist()
    assert "bbox" not in table.column_names
    geo = json.loads(pq.ParquetFile(points).schema_arrow.metadata[b"geo"])
    assert "covering" not in geo["columns"]["geometry"]
    summary = pd.read_csv(tmp_path / "outputs" / "ecoregion_subsets" / "summary_by_ecoregion.csv")
    row = summary.set_index("ecoregion").loc[5]
    assert row["class_unmapped"] == 1 and row["class_other"] == 0 and row["n_points"] == 4
    assert row["n_points_wetland"] == 2   # unmapped is never wetland
    assert list(summary.columns).index("class_unmapped") == list(summary.columns).index("class_187") + 1
    assert details["status"] == "written"
    catalog = json.loads((tmp_path / "outputs" / "ecoregion_subsets" / "catalog.json").read_text())
    assert catalog["wetland_class_unmapped"] == -1


def test_aggregate_with_no_points_writes_empty_geoparquet(tmp_path):
    import geopandas as gpd

    config = make_config(tmp_path)
    product = EcoregionPointExportProduct(config)
    product.process_partition(make_df([PART1[4]]), ctx(1))
    product.aggregate("overwrite")
    gdf = gpd.read_parquet(tmp_path / "data" / "ecoregion_subsets" / "points" / "gbif_points_eco_1.parquet")
    assert len(gdf) == 0 and gdf.crs.to_epsg() == 4326


# --------------------------------------------------------------------------- clipping


def write_raster(path: Path, array: np.ndarray, res: float, dtype: str, nodata=None) -> None:
    profile = {
        "driver": "GTiff", "height": array.shape[0], "width": array.shape[1], "count": 1,
        "dtype": dtype, "crs": "EPSG:4326", "transform": from_origin(0.0, 4.0, res, res),
        "nodata": nodata,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(array.astype(dtype), 1)


# 4x4 one-degree ecoregion grid over lon 0..4, lat 0..4 (row 0 = lat 3..4).
ECO = np.array([[1, 1, 2, 2],
                [1, 5, 5, 2],
                [0, 5, 5, 0],
                [0, 0, 0, 0]])
FINE = 16  # wetland pixels per ecoregion pixel (res 1/16 degree, 64x64 grid)


@pytest.fixture()
def rasters(tmp_path):
    rng = np.random.default_rng(0)
    classes = np.array([0, 0, 0, 180, 181, 185, 187])
    wet = rng.choice(classes, size=(4 * FINE, 4 * FINE))
    write_raster(tmp_path / "ecoregions.tif", ECO, 1.0, "uint16")
    write_raster(tmp_path / "wetlands.tif", wet, 1.0 / FINE, "uint8")
    return wet


def test_clip_chunk_outside_255_inside_keeps_classes():
    wet = np.array([[0, 180], [185, 0]], dtype=np.uint8)
    eco = np.array([[7, 7], [3, 7]], dtype=np.uint16)
    out = ew.clip_chunk(wet, eco, 7)
    assert out.dtype == np.uint8
    assert out.tolist() == [[0, 180], [255, 0]]


def test_find_extents_and_window(rasters, tmp_path):
    extents = ew.find_ecoregion_extents(tmp_path / "ecoregions.tif", [1, 5, 99], strip_rows=2)
    assert extents[5].n_pixels == 4 and extents[5].bounds == (1.0, 1.0, 3.0, 3.0)
    assert extents[1].n_pixels == 3 and extents[1].bounds == (0.0, 2.0, 2.0, 4.0)
    assert not extents[99].present
    with rasterio.open(tmp_path / "wetlands.tif") as wet:
        win = ew.window_for_bounds(extents[1].bounds, wet.transform, wet.width, wet.height)
    assert (win.col_off, win.row_off, win.width, win.height) == (0, 0, 32, 32)


def test_cap_window_smoke_helper():
    from rasterio.windows import Window

    win, truncated = ew.cap_window(Window(5, 7, 100, 50), 1000)
    assert truncated and (win.col_off, win.row_off, win.width, win.height) == (5, 7, 100, 10)
    win, truncated = ew.cap_window(Window(0, 0, 10, 10), None)
    assert not truncated and win.height == 10


def test_export_ecoregion_clips_and_counts(rasters, tmp_path):
    wet = rasters
    extents = ew.find_ecoregion_extents(tmp_path / "ecoregions.tif", [1])
    out = tmp_path / "out" / "eco1.tif"
    result = ew.export_ecoregion(
        1, extents[1], tmp_path / "wetlands.tif", tmp_path / "ecoregions.tif", out,
        tmp_path / "tmp", chunk=16, blocksize=16,
    )
    with rasterio.open(out) as src:
        assert src.dtypes[0] == "uint8" and src.nodata == 255
        assert src.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") == "COG"
        assert src.bounds == (0.0, 2.0, 2.0, 4.0)
        arr = src.read(1)
    expected_inside = np.kron(ECO[:2, :2] == 1, np.ones((FINE, FINE), dtype=bool))
    assert (arr[~expected_inside] == 255).all()
    assert np.array_equal(arr[expected_inside], wet[:32, :32][expected_inside])
    assert (arr[expected_inside] == 0).any()  # class 0 kept inside
    assert result.n_pixels_ecoregion == int(expected_inside.sum())
    values, counts = np.unique(wet[:32, :32][expected_inside], return_counts=True)
    for value, count in zip(values, counts):
        assert result.pixel_counts[f"pixels_class_{value}"] == count
    assert result.pixel_counts["pixels_wetland"] == int(counts[values != 0].sum())


def test_run_cli_path_and_catalog_merge(rasters, tmp_path):
    config = make_config(tmp_path)
    results = ew.run(config, ecoregions=[5, 1, 99], overwrite=True)
    assert {r.ecoregion for r in results if r.present} == {1, 5}
    out_dir = tmp_path / "outputs" / "ecoregion_subsets"
    catalog = pd.read_csv(out_dir / "catalog.csv").set_index("ecoregion")
    assert catalog.loc[5, "wetland_cog_file"] == "ecoregion_subsets/wetlands/wetlands_gwl_fcs30_2020_eco_5_cog.tif"
    assert catalog.loc[5, "n_pixels_ecoregion"] == 4 * FINE * FINE
    assert pd.isna(catalog.loc[99, "wetland_cog_file"])  # requested but absent from raster
    manifest = json.loads((out_dir / "run_manifest_wetland_cogs.json").read_text())
    assert manifest["missing_ecoregions"] == [99]

    # Points aggregation afterwards must not clobber the wetland columns.
    product = EcoregionPointExportProduct(config)
    product.process_partition(make_df(PART1), ctx(1))
    product.aggregate("overwrite")
    catalog = pd.read_csv(out_dir / "catalog.csv").set_index("ecoregion")
    assert catalog.loc[5, "n_points"] == 3
    assert catalog.loc[5, "wetland_cog_bytes"] > 0
    assert catalog.loc[5, "bbox_minx"] == 1.0  # wetland/ecoregion extent preferred


def test_catalog_partials_upsert_and_merge(tmp_path):
    update_catalog_part(tmp_path, CATALOG_PART_POINTS, [
        {"ecoregion": 9, "eco_name": "A", "n_points": 10, "n_points_wetland": 1, "bbox_minx": 0.5,
         "bbox_miny": 0.5, "bbox_maxx": 1.5, "bbox_maxy": 1.5, "points_file": "p9", "points_bytes": 100,
         "s3_points_uri": "", "n_species": 3},
        {"ecoregion": 231, "eco_name": "B", "n_points": 5, "n_points_wetland": 0, "points_file": "p231",
         "points_bytes": 50, "s3_points_uri": "", "n_species": 2},
    ])
    update_catalog_part(tmp_path, CATALOG_PART_WETLANDS, [
        {"ecoregion": 9, "eco_name": "A", "bbox_minx": 0.0, "bbox_miny": 0.0, "bbox_maxx": 2.0,
         "bbox_maxy": 2.0, "wetland_cog_file": "w9", "wetland_cog_bytes": 7, "s3_wetland_cog_uri": "",
         "pixels_wetland": 42},
    ])
    # Upserting one ecoregion keeps the other row intact.
    update_catalog_part(tmp_path, CATALOG_PART_POINTS, [
        {"ecoregion": 9, "eco_name": "A", "n_points": 11, "n_points_wetland": 1, "points_file": "p9",
         "points_bytes": 101, "s3_points_uri": "", "n_species": 3},
    ])
    catalog = merge_catalog(tmp_path, [9, 231, 488]).set_index("ecoregion")
    assert list(catalog.reset_index().columns[: len(CATALOG_COLUMNS)]) == CATALOG_COLUMNS
    assert catalog.loc[9, "n_points"] == 11
    assert catalog.loc[231, "n_points"] == 5
    assert catalog.loc[9, "wetland_cog_file"] == "w9"
    assert catalog.loc[9, "bbox_maxx"] == 2.0
    assert catalog.loc[9, "pixels_wetland"] == 42 and catalog.loc[9, "n_species"] == 3
    assert 488 in catalog.index
    assert (tmp_path / "catalog.json").exists()


def test_shipped_eco_names_csv_is_configured_and_names_only():
    """A2: tracked ECO_ID -> ECO_NAME table (UTF-8, no area column) is the configured names source."""
    from utils import load_config
    from products.ecoregion_point_export import load_eco_names

    repo = Path(__file__).resolve().parents[1]
    config = load_config(str(repo / "config.yaml"))
    path = Path(config["products"]["ecoregion_point_export"]["eco_names_csv"])
    assert path == repo / "src" / "resources" / "resolve_ecoregion_2017_names.csv"
    table = pd.read_csv(path, encoding="utf-8")
    assert list(table.columns) == ["ECO_ID", "ECO_NAME"]
    assert len(table) == 847 and table["ECO_ID"].is_unique and table["ECO_NAME"].notna().all()
    names = load_eco_names(config)
    assert names[396] == {"eco_name": "Northern Shortgrass prairie"}     # no area_m2 shipped
    assert names[27]["eco_name"] == "São Tomé, Príncipe, and Annobón forests"


def test_eco_names_csv_feeds_summary_and_both_catalog_partials(rasters, tmp_path):
    """A2: names from eco_names_csv reach summary_by_ecoregion.csv and catalog.csv/json (UTF-8)."""
    names_csv = tmp_path / "names.csv"
    names_csv.write_text("ECO_ID,ECO_NAME\n1,\"Ilha, São Tomé\"\n5,Five forests\n", encoding="utf-8")
    config = make_config(tmp_path, eco_names_csv=str(names_csv))
    ew.run(config, ecoregions=[5, 1], overwrite=True)
    product = EcoregionPointExportProduct(config)
    product.process_partition(make_df(PART1), ctx(1))
    product.aggregate("overwrite")
    out_dir = tmp_path / "outputs" / "ecoregion_subsets"
    summary = pd.read_csv(out_dir / "summary_by_ecoregion.csv", encoding="utf-8").set_index("ecoregion")
    assert summary.loc[1, "eco_name"] == "Ilha, São Tomé" and summary.loc[5, "eco_name"] == "Five forests"
    catalog = pd.read_csv(out_dir / "catalog.csv", encoding="utf-8").set_index("ecoregion")
    assert catalog.loc[1, "eco_name"] == "Ilha, São Tomé"
    wet_part = pd.read_csv(out_dir / CATALOG_PART_WETLANDS, encoding="utf-8").set_index("ecoregion")
    assert wet_part.loc[5, "eco_name"] == "Five forests"
    records = json.loads((out_dir / "catalog.json").read_text(encoding="utf-8"))["ecoregions"]
    assert {r["ecoregion"]: r["eco_name"] for r in records} == {1: "Ilha, São Tomé", 5: "Five forests"}
