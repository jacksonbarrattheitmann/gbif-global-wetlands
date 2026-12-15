"""
Tests for the GWL_FCS30D components (T2): VRT building and sampling, exact per-tile
sampling, nominal-cell clipping for pixel counts, and the schema 5.2 product output.

Synthetic tiles mimic the real geometry at small scale: a 5-degree cell spans
20.25 px, but each tile is 21 px wide, so neighbouring tiles overlap by 0.75 px
and their pixel grids are offset (GWL_FCS30D: 18,553.25 px per cell, 18,554 px tiles).
"""

from __future__ import annotations

import gzip
import json
import zlib
import sys
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.transform import Affine

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import prepare_gwl_fcs30d as prep  # noqa: E402
import wetland_pixel_counts as wpc  # noqa: E402
from products.annual_gwl_fcs30d import (  # noqa: E402
    OUTPUT_COLUMNS,
    UNMAPPED_CODE,
    AnnualGwlFcs30dProduct,
    TileSampler,
    long_to_wide,
    sample_dataset_masked,
    tile_codes_for_points,
    tile_name,
)
from products.base import PartitionContext  # noqa: E402

PX_PER_CELL = 20.25
RES = 5.0 / PX_PER_CELL
SIZE = 21
TILES = ["E150S30", "E155S30", "E150S35", "E155S35"]
CODES = np.array([0, 0, 0, 180, 181, 182, 183, 184, 185, 186, 187, 188, 255], dtype=np.uint8)


def _tile_array(tile: str, year: int) -> np.ndarray:
    """Deterministic random class array per tile-year; E155S35 is half ocean (255)."""
    seed = zlib.crc32(f"{tile}_{year}".encode())
    arr = np.random.default_rng(seed).choice(CODES, size=(SIZE, SIZE)).astype(np.uint8)
    if tile == "E155S35":
        arr[:, 10:] = 255
    return arr


def _write_tile(gwl_dir: Path, tile: str, year: int) -> np.ndarray:
    west, north = prep.parse_tile_name(tile)
    arr = _tile_array(tile, year)
    path = gwl_dir / str(year) / f"{tile}_{year}.tif"
    path.parent.mkdir(parents=True, exist_ok=True)
    profile = dict(
        driver="GTiff", width=SIZE, height=SIZE, count=1, dtype="uint8", nodata=255,
        crs="EPSG:4326", transform=Affine(RES, 0, west, 0, -RES, north),
        tiled=True, blockxsize=16, blockysize=16, compress="deflate",
    )
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(arr, 1)
    return arr


def _write_ecoregions(path: Path) -> None:
    """Coarse eco raster: 1 west of lon 155, 2 east of it (no nodata, like RESOLVE)."""
    res = 0.5
    west, north = 149.0, -29.0
    width, height = 24, 24
    centres = west + (np.arange(width) + 0.5) * res
    arr = np.tile(np.where(centres < 155, 1, 2).astype(np.uint16), (height, 1))
    with rasterio.open(
        path, "w", driver="GTiff", width=width, height=height, count=1, dtype="uint16",
        crs="EPSG:4326", transform=Affine(res, 0, west, 0, -res, north),
    ) as dst:
        dst.write(arr, 1)


@pytest.fixture()
def gwl(tmp_path: Path) -> Dict[str, object]:
    """Synthetic GWL_FCS30D tree for 2020 (4 tiles) plus an ecoregion raster and config."""
    gwl_dir = tmp_path / "GWL_FCS30D"
    arrays = {t: _write_tile(gwl_dir, t, 2020) for t in TILES}
    eco_path = tmp_path / "eco.tif"
    _write_ecoregions(eco_path)
    config = {
        "local_storage": {
            "base_dir": str(tmp_path),
            "gwl_fcs30d_dir": str(gwl_dir),
            "ecoregion_cog_path": str(eco_path),
            "intermediate_dir": str(tmp_path / "intermediate"),
            "output_root": str(tmp_path / "outputs"),
            "temp_dir": str(tmp_path / "tmp"),
        },
        "gbif": {"filters": {"coordinate_uncertainty_max_m": 500}, "sampling": {"chunk_size": 7}},
        "ecoregion": {"fallback_value": -1, "coastal_fill_pixels": 0},   # raw synthetic raster (D15 off)
        "products": {
            "annual_gwl_fcs30d": {"enabled": True, "output_subdir": "annual_gwl_fcs30d",
                                  "year_min": 2000, "year_max": 2022},
            "main_2020": {"enabled": True, "output_subdir": "main_gwl_fcs30_2020"},
        },
    }
    return {"dir": gwl_dir, "arrays": arrays, "config": config, "tmp": tmp_path}


def _exact_values(arrays: Dict[str, np.ndarray], lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
    """Reference: value of the tile pixel containing each point (nominal-cell tile)."""
    out = np.full(len(lons), 255, dtype=np.int16)
    west, north = tile_codes_for_points(lons, lats)
    for i, (x, y, w, n) in enumerate(zip(lons, lats, west, north)):
        name = tile_name(w, n)
        if name in arrays:
            col, row = int(np.floor((x - w) / RES)), int(np.floor((n - y) / RES))
            out[i] = arrays[name][row, col]
    return out


def _random_points(n: int, seed: int = 0) -> tuple:
    rng = np.random.default_rng(seed)
    return rng.uniform(150, 160, n), rng.uniform(-40, -30, n)


# --------------------------------------------------------------------------- naming


def test_tile_name_roundtrip_and_point_assignment() -> None:
    assert prep.parse_tile_name("E150S30") == (150.0, -30.0)
    assert prep.parse_tile_name("W75S55_2000") == (-75.0, -55.0)
    assert prep.parse_tile_name("E0N5") == (0.0, 5.0)
    assert prep.tile_name_for(-75, -55) == "W75S55"
    west, north = tile_codes_for_points(np.array([151.2, 155.0, -0.1, 180.0]), np.array([-33.9, -30.0, 0.0, 10.0]))
    names = [tile_name(w, n) for w, n in zip(west, north)]
    # upper-left naming; lat -30.0 belongs to the S25 row cell [-30, -25)
    assert names == ["E150S30", "E155S25", "W5N5", "E175N15"]


def test_bbox_selection_uses_nominal_cells() -> None:
    bbox = [140, -40, 155, -25]
    inside = [t for t in ["E140S25", "E150S35", "E135S25", "E155S30", "E150S20", "E145S40"]
              if prep.tile_intersects_bbox(t, bbox)]
    # E135 (ends at 140) and S20 (ends at -25) only touch the bbox edge; E145S40 starts at -40.
    assert inside == ["E140S25", "E150S35"]


# --------------------------------------------------------------------------- clipping


def test_nominal_cell_window_real_geometry() -> None:
    res = 0.00026949458523585647
    t = Affine(res, 0, 150.0, 0, -res, -30.0)
    win = wpc.nominal_cell_window(t, 18554, 18554, 150.0, -30.0)
    assert (win.col_off, win.row_off, win.width, win.height) == (0, 0, 18553, 18553)


def test_nominal_cell_window_synthetic() -> None:
    t = Affine(RES, 0, 150.0, 0, -RES, -30.0)
    win = wpc.nominal_cell_window(t, SIZE, SIZE, 150.0, -30.0)
    assert (win.width, win.height) == (20, 20)  # centres < 5 deg: ceil(20.25 - 0.5)


def test_pixel_counts_clip_overlap_and_ecoregions(gwl: Dict[str, object]) -> None:
    arrays: Dict[str, np.ndarray] = gwl["arrays"]  # type: ignore[assignment]
    frame = wpc.count_gwl_years(gwl["config"], [2020], workers=2)  # type: ignore[arg-type]
    assert list(frame.columns) == wpc.gwl_frame_columns()
    expected: Dict[int, Dict[str, int]] = {}
    for tile, arr in arrays.items():
        clipped = arr[:20, :20]  # nominal cell only: the 0.75 px overlap is not counted twice
        eco = 1 if tile.startswith("E150") else 2
        row = expected.setdefault(eco, {c: 0 for c in wpc.gwl_frame_columns()[2:]})
        for code in list(range(180, 189)):
            row[f"class_{code}"] += int((clipped == code).sum())
        row["class_unmapped"] += int((clipped == 255).sum())
    for eco, row in expected.items():
        row["total_wetland_pixels"] = sum(row[f"class_{c}"] for c in range(180, 188))
        got = frame[frame["ecoregion"] == eco].iloc[0]
        assert int(got["year"]) == 2020
        for col, value in row.items():
            assert int(got[col]) == value, (eco, col)
    # partial coverage (4 of 957 tiles) is never cached
    cache = Path(gwl["config"]["local_storage"]["intermediate_dir"]) / "wetland_pixel_counts_gwl_fcs30d"  # type: ignore[index]
    assert not list(cache.glob("*.csv"))


def test_compare_2020_vs_2020d() -> None:
    main = pd.DataFrame({"ecoregion": [1, 2], **{f"class_{c}": [10, 0] for c in range(180, 188)},
                         "total_wetland_pixels": [80, 0]})
    annual = pd.DataFrame({"year": [2020, 2020], "ecoregion": [1, 3],
                           **{f"class_{c}": [15, 4] for c in range(180, 189)},
                           "class_unmapped": [7, 0], "total_wetland_pixels": [120, 32]})
    out = wpc.compare_2020_vs_2020d(main, annual)
    assert out["ecoregion"].tolist() == [1, 2, 3]
    r1 = out[out["ecoregion"] == 1].iloc[0]
    assert r1["class_180_diff"] == 5 and r1["class_180_rel_diff"] == pytest.approx(0.5)
    assert np.isnan(out[out["ecoregion"] == 3].iloc[0]["class_180_rel_diff"])
    assert r1["class_unmapped_2020d"] == 7


# --------------------------------------------------------------------------- VRT + sampling


@pytest.mark.parametrize("builder", ["python"] + (["gdal"] if prep.find_gdalbuildvrt() else []))
def test_vrt_build_and_sampling(gwl: Dict[str, object], builder: str) -> None:
    gwl_dir: Path = gwl["dir"]  # type: ignore[assignment]
    arrays: Dict[str, np.ndarray] = gwl["arrays"]  # type: ignore[assignment]
    status = prep.build_year_vrts(gwl_dir, [2020], rebuild=True, builder=builder)
    assert status[2020].startswith("built")
    # idempotent: second call does not rebuild
    assert prep.build_year_vrts(gwl_dir, [2020], builder=builder)[2020] == "up-to-date"
    vrt = prep.vrt_path_for(gwl_dir, 2020)
    with rasterio.open(vrt) as ds:
        assert ds.nodata == 255
        assert ds.res[0] == pytest.approx(RES)
        assert (ds.bounds.left, ds.bounds.top) == (pytest.approx(150.0), pytest.approx(-30.0))
        # The anchor tile E150S30 shares the VRT grid: sampling at its pixel centres is exact.
        rows, cols = np.meshgrid(np.arange(20), np.arange(20), indexing="ij")
        lons = 150.0 + (cols.ravel() + 0.5) * RES
        lats = -30.0 - (rows.ravel() + 0.5) * RES
        got = sample_dataset_masked(ds, lons, lats, chunk_size=50)
        ref = arrays["E150S30"][:20, :20].ravel().astype(np.int16)
        assert np.array_equal(got, ref)
        # outside the mosaic and ocean (255) are both unmapped (D7)
        out = sample_dataset_masked(ds, np.array([100.0, 159.9]), np.array([-35.0, -39.99]))
        assert out.tolist() == [UNMAPPED_CODE, UNMAPPED_CODE]
        # Offset tiles: VRT is nearest-neighbour on its own grid, so a few points may differ
        rl, rt = _random_points(2000)
        vrt_vals = sample_dataset_masked(ds, rl, rt)
        assert np.mean(vrt_vals == _exact_values(arrays, rl, rt)) > 0.6


def test_vrt_relative_paths(gwl: Dict[str, object]) -> None:
    gwl_dir: Path = gwl["dir"]  # type: ignore[assignment]
    prep.build_year_vrts(gwl_dir, [2020], rebuild=True, builder="python")
    text = prep.vrt_path_for(gwl_dir, 2020).read_text()
    assert 'relativeToVRT="1">../2020/E150S30_2020.tif' in text
    assert str(gwl_dir) not in text


def test_tile_sampler_is_exact(gwl: Dict[str, object]) -> None:
    arrays: Dict[str, np.ndarray] = gwl["arrays"]  # type: ignore[assignment]
    lons, lats = _random_points(5000, seed=1)
    lons = np.concatenate([lons, [140.0, 160.0 - 1e-9]])  # no tile / last column
    lats = np.concatenate([lats, [-32.0, -30.5]])
    sampler = TileSampler(gwl["dir"], max_open=2)  # type: ignore[arg-type]
    got = sampler.sample(2020, lons, lats)
    sampler.close()
    assert np.array_equal(got, _exact_values(arrays, lons, lats))
    assert got[-2] == UNMAPPED_CODE


# --------------------------------------------------------------------------- schema 5.2 / product


def test_long_to_wide_schema_5_2() -> None:
    long_df = pd.DataFrame(
        {"species": ["b sp", "a sp", "a sp", "a sp", "a sp", "c sp"],
         "ecoregion": [5, 1, 1, 1, 1, 2], "year": [2020] * 6,
         "wetland_class": [0, 0, 181, 188, 255, 255], "count": [3, 2, 1, 4, 5, 6]}
    )
    wide = long_to_wide(long_df)
    assert list(wide.columns) == OUTPUT_COLUMNS
    assert OUTPUT_COLUMNS[:3] == ["species", "ecoregion", "year"]
    assert OUTPUT_COLUMNS[-5:] == ["class_188", "class_unmapped", "wetland_observations",
                                   "total_observations", "wetland_fraction"]
    assert wide["species"].tolist() == ["a sp", "b sp", "c sp"]
    a = wide.iloc[0]
    assert (a["class_0"], a["class_181"], a["class_188"], a["class_unmapped"]) == (2, 1, 4, 5)
    assert (a["wetland_observations"], a["total_observations"]) == (1, 3)  # 188 + unmapped excluded (D7)
    assert a["wetland_fraction"] == pytest.approx(1 / 3)
    c = wide.iloc[2]
    assert (c["total_observations"], c["wetland_fraction"]) == (0, 0.0)


@pytest.mark.parametrize("mode", ["tiles", "vrt"])
def test_product_end_to_end(gwl: Dict[str, object], mode: str) -> None:
    config = gwl["config"]
    config["products"]["annual_gwl_fcs30d"]["sampling_mode"] = mode  # type: ignore[index]
    gwl_dir: Path = gwl["dir"]  # type: ignore[assignment]
    prep.build_year_vrts(gwl_dir, [2020], builder="python")
    arrays: Dict[str, np.ndarray] = gwl["arrays"]  # type: ignore[assignment]

    # E150S30 anchor tile pixel centres -> identical in both modes
    lon_a = 150.0 + (np.array([0, 3, 7, 19]) + 0.5) * RES
    lat_a = -30.0 - (np.array([0, 5, 2, 19]) + 0.5) * RES
    n = len(lon_a)
    df = pd.DataFrame({
        "species": ["Sp one"] * n + ["Sp two", "Sp two", "Sp two", "Sp two"],
        "decimallongitude": np.concatenate([lon_a, [152.0, 152.0, 152.0, 100.0]]),
        "decimallatitude": np.concatenate([lat_a, [-31.0, -31.0, -31.0, -31.0]]),
        # row 6: uncertainty NaN (dropped by cap); row 7: year 2021 has no layer; row 8: outside tiles
        "coordinateuncertaintyinmeters": [10.0, 499.0, 0.0, 30.0, 10.0, np.nan, 10.0, 10.0],
        "year": np.array([2020, 2020, 2020, 2020, 2020, 2020, 2021, 2020], dtype=np.int32),
        "ecoregion": np.array([7, 7, 7, 7, 8, 8, 8, 8], dtype=np.int32),
        "wetland_class_2020": np.zeros(8, dtype=np.int32),
    })
    product = AnnualGwlFcs30dProduct(config)  # type: ignore[arg-type]
    assert product.enabled()
    product.worker_init()
    ctx = PartitionContext(partition_idx=1, partition_key="k", total_partitions=1)
    product.process_partition(df, ctx)
    product.worker_close()
    assert product.partition_done(ctx)

    details = product.aggregate("overwrite")
    out_dir = Path(config["local_storage"]["output_root"]) / "annual_gwl_fcs30d"  # type: ignore[index]
    files = sorted(p.name for p in out_dir.glob("species_wetland_counts_annual_*.csv.gz"))
    assert len(files) == 23 and files[0].endswith("2000.csv.gz") and files[-1].endswith("2022.csv.gz")
    assert 2021 in details["years_missing_layer"]

    with gzip.open(out_dir / "species_wetland_counts_annual_2020.csv.gz", "rt") as fh:
        out = pd.read_csv(fh)
    assert list(out.columns) == OUTPUT_COLUMNS
    one = out[out["species"] == "Sp one"].iloc[0]
    expected_codes = [int(arrays["E150S30"][r, c]) for r, c in zip([0, 5, 2, 19], [0, 3, 7, 19])]
    for code in set(expected_codes):
        col = "class_unmapped" if code == 255 else f"class_{code}"
        assert one[col] == expected_codes.count(code)
    two = out[out["species"] == "Sp two"].iloc[0]
    # one sampled point inside tiles + one outside all tiles (unmapped); NaN-uncertainty row dropped
    class_sum = int(two[[c for c in OUTPUT_COLUMNS if c.startswith("class_")]].sum())
    assert class_sum == 2 and two["class_unmapped"] >= 1
    with gzip.open(out_dir / "species_wetland_counts_annual_2021.csv.gz", "rt") as fh:
        assert pd.read_csv(fh).empty

    # skip behaviour keeps existing files
    again = product.aggregate("skip")
    assert all(v["status"] == "skipped" for v in again["files"].values())
    assert details["status"] == "written" and again["status"] == "skipped_existing"
    # Manifest details carry no absolute local paths.
    assert str(gwl["tmp"]) not in json.dumps(details)


def test_partition_redone_when_layer_years_or_mode_change(gwl: Dict[str, object]) -> None:
    """
    Records of a year without a GWL_FCS30D layer are skipped; once that layer exists (or the
    sampling mode changes) the partition must no longer count as done, otherwise a skip-resume
    would silently keep the intermediates that lack those years.
    """
    config = gwl["config"]
    gwl_dir: Path = gwl["dir"]  # type: ignore[assignment]
    df = pd.DataFrame({
        "species": ["A", "A"], "decimallongitude": [151.0, 151.0], "decimallatitude": [-31.0, -31.0],
        "coordinateuncertaintyinmeters": [10.0, 10.0], "year": np.array([2020, 2021], dtype=np.int32),
        "ecoregion": np.array([1, 1], dtype=np.int32), "wetland_class_2020": np.zeros(2, dtype=np.int32),
    })
    ctx = PartitionContext(partition_idx=1, partition_key="k", total_partitions=1)
    product = AnnualGwlFcs30dProduct(config)  # type: ignore[arg-type]
    product.worker_init()
    product.process_partition(df, ctx)
    assert product.partition_done(ctx)
    assert set(pd.read_parquet(product.intermediate_path(1))["year"]) == {2020}

    _write_tile(gwl_dir, "E150S30", 2021)          # the 2021 layer arrives later
    resumed = AnnualGwlFcs30dProduct(config)  # type: ignore[arg-type]
    resumed.worker_init()
    assert not resumed.partition_done(ctx)
    resumed.process_partition(df, ctx)
    assert resumed.partition_done(ctx)
    assert set(pd.read_parquet(resumed.intermediate_path(1))["year"]) == {2020, 2021}

    config["products"]["annual_gwl_fcs30d"]["sampling_mode"] = "vrt"  # type: ignore[index]
    prep.build_year_vrts(gwl_dir, [2020, 2021], builder="python")
    vrt_product = AnnualGwlFcs30dProduct(config)  # type: ignore[arg-type]
    vrt_product.worker_init()
    assert not vrt_product.partition_done(ctx)
    with pytest.raises(ValueError, match="different"):
        vrt_product.aggregate("overwrite")


def _write_index(gwl_dir: Path, tiles_years: list) -> None:
    """Minimal STAC-GeoParquet index (columns used by prepare_gwl_fcs30d.load_index)."""
    rows = [{
        "id": f"{tile}_{year}", "start_datetime": f"{year}-01-01T00:00:00Z",
        "assets": {"data": {"href": f"{prep.HTTPS_BASE}{prep.DEFAULT_PREFIX}/{year}/x/{tile}_{year}/{tile}_{year}.tif",
                            "file:size": 1, "file:checksum": None}},
    } for tile, year in tiles_years]
    pd.DataFrame(rows).to_parquet(gwl_dir / "items.parquet")


def test_worker_init_refuses_partially_downloaded_year(gwl: Dict[str, object]) -> None:
    """A tile listed in the index but missing on disk would be sampled as unmapped ocean: refuse."""
    config = gwl["config"]
    gwl_dir: Path = gwl["dir"]  # type: ignore[assignment]
    _write_index(gwl_dir, [(t, 2020) for t in TILES] + [("E140S30", 2020)])
    product = AnnualGwlFcs30dProduct(config)  # type: ignore[arg-type]
    with pytest.raises(FileNotFoundError, match="E140S30"):
        product.worker_init()
    # Smoke subsets: tiles outside gwl_fcs30d.tile_filter_bbox are not expected.
    config["gwl_fcs30d"] = {"tile_filter_bbox": [150.0, -40.0, 160.0, -25.0]}  # type: ignore[index]
    AnnualGwlFcs30dProduct(config).worker_init()  # type: ignore[arg-type]


def test_compare_2020_vs_2020d_header_only_main_csv_no_future_warning(tmp_path: Path) -> None:
    """A header-only main CSV (smoke run) reads as object columns; no pandas FutureWarning."""
    import warnings
    cols = [f"class_{c}" for c in range(180, 188)] + ["total_wetland_pixels"]
    (tmp_path / "main.csv").write_text(",".join(["ecoregion"] + cols) + "\n")
    main = pd.read_csv(tmp_path / "main.csv")
    annual = pd.DataFrame({"year": [2020], "ecoregion": [5], **{f"class_{c}": [2] for c in range(180, 189)},
                           "class_unmapped": [1], "total_wetland_pixels": [16]})
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        out = wpc.compare_2020_vs_2020d(main, annual)
    assert out["ecoregion"].tolist() == [5]
    assert out["total_wetland_pixels_2020"].tolist() == [0] and out["total_wetland_pixels_2020d"].tolist() == [16]
    assert np.isnan(out["class_180_rel_diff"].iloc[0]) and out["class_unmapped_2020d"].tolist() == [1]
