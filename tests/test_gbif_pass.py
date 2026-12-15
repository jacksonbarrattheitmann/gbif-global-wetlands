"""Tests for base filtering, uncertainty cap, masked sampling and skip planning."""

import numpy as np
import pandas as pd
import rasterio

import pytest

from conftest import gbif_frame, write_footprints
from gbif_pass import (
    WETLAND_2020_UNMAPPED,
    CoverageGrid,
    apply_base_filter,
    apply_uncertainty_cap,
    load_coverage_grid,
    plan_tasks,
    sample_partition,
    sample_raster,
    select_partition_window,
)
from utils import DEFAULT_TILE_FOOTPRINTS_CSV
from products import PartitionContext, get_enabled_products

BOUNDS = (-5.0, -5.0, 15.0, 15.0)


def test_base_filter_applies_d2_filters_without_uncertainty_cap(config):
    df = gbif_frame([
        {'species': 'keep'},
        {'species': 'keep_no_uncertainty', 'coordinateuncertaintyinmeters': np.nan},
        {'species': 'keep_large_uncertainty', 'coordinateuncertaintyinmeters': 50000.0},
        {'species': 'out_of_bounds', 'decimallongitude': 50.0},
        {'species': 'old', 'year': 1999},
        {'species': 'future', 'year': 2027},
        {'species': 'no_year', 'year': np.nan},
        {'species': 'fungus', 'kingdom': 'Fungi'},
        {'species': 'zoo', 'basisofrecord': 'LIVING_SPECIMEN'},
        {'species': 'fossil', 'basisofrecord': 'FOSSIL_SPECIMEN'},
        {'species': 'genus_rank', 'taxonrank': 'GENUS'},
        {'species': 'no_lat', 'decimallatitude': np.nan},
        {'species': None},
    ])
    out = apply_base_filter(df, config['gbif']['filters'], BOUNDS)
    assert out['species'].tolist() == ['keep', 'keep_no_uncertainty', 'keep_large_uncertainty']
    assert out['year'].dtype == np.int32
    assert out['coordinateuncertaintyinmeters'].dtype == np.float64
    assert out['coordinateuncertaintyinmeters'].isna().sum() == 1


def test_base_filter_keeps_year_max_2026(config):
    df = gbif_frame([{'year': 2026}, {'year': 2000}])
    assert len(apply_base_filter(df, config['gbif']['filters'], BOUNDS)) == 2


def test_uncertainty_cap():
    df = gbif_frame([{'coordinateuncertaintyinmeters': v} for v in
                     [np.nan, -1.0, 0.0, 499.9, 500.0, 1000.0]])
    capped = apply_uncertainty_cap(df, 500)
    assert capped['coordinateuncertaintyinmeters'].tolist() == [0.0, 499.9]
    assert apply_uncertainty_cap(df, None) is df


def test_sample_raster_detects_out_of_extent_and_nodata(rasters):
    lons = np.array([2.5, 6.5, -1.0, 3.5, 20.0])
    lats = np.array([5.5, 5.5, 5.5, 5.5, 5.5])
    with rasterio.open(rasters['proximity']) as ds:
        result = sample_raster(ds, lons, lats, chunk_size=2, fill_value=255)
    assert result.values.tolist() == [3, 0, 255, 255, 255]
    assert result.out_of_extent.tolist() == [False, False, True, False, True]
    assert result.masked.tolist() == [False, False, True, True, True]   # nodata pixel at lon 3.5


def test_sample_partition_marks_out_of_extent_unmapped_and_ecoregion_fallback(rasters):
    df = pd.DataFrame({
        'decimallongitude': [6.5, 1.5, -2.0, 14.5, 20.0],
        'decimallatitude': [5.5, 5.5, 5.5, 14.5, 5.5],
    })
    with rasterio.open(rasters['wetland']) as wet, rasterio.open(rasters['ecoregion']) as eco:
        out, counters = sample_partition(df, wet, eco, chunk_size=3, ecoregion_fallback=-1)
    assert out['wetland_class_2020'].tolist() == [186, 0, -1, -1, -1]   # D14: outside -> unmapped
    assert out['ecoregion'].tolist() == [9, 7, 7, 9, -1]
    assert out['wetland_class_2020'].dtype == np.int32 and out['ecoregion'].dtype == np.int32
    assert counters == {'wetland_2020_masked': 3, 'wetland_2020_out_of_extent': 3,
                        'wetland_2020_outside_footprints': 0, 'wetland_2020_wetland_outside_footprints': 0,
                        'wetland_2020_unmapped': 3, 'ecoregion_masked': 1}


def test_sample_partition_tile_footprints_mark_no_tile_areas_unmapped(rasters, tmp_path):
    """D14: inside the COG extent but outside every tile footprint -> unmapped, unless wetland."""
    # Tiles only over lon 5..10 (lat 0..10): lon 0..5 reads 0 but has no tile.
    coverage = CoverageGrid.from_csv(write_footprints(tmp_path / "fp.csv", [(5, 0), (5, 5)]))
    df = pd.DataFrame({
        'decimallongitude': [6.5, 1.5, 4.999, 5.0, 9.99],
        'decimallatitude': [5.5, 5.5, 2.0, 0.5, 9.99],
    })
    with rasterio.open(rasters['wetland']) as wet, rasterio.open(rasters['ecoregion']) as eco:
        out, counters = sample_partition(df, wet, eco, chunk_size=10, ecoregion_fallback=-1, coverage=coverage)
    assert out['wetland_class_2020'].tolist() == [186, -1, -1, 185, 181]
    assert counters['wetland_2020_outside_footprints'] == 2 and counters['wetland_2020_unmapped'] == 2

    # A wetland class outside the footprints is kept (the pixel was mapped by some tile).
    coverage_none = CoverageGrid(pd.DataFrame(columns=['tile', 'minx', 'miny', 'maxx', 'maxy']))
    with rasterio.open(rasters['wetland']) as wet, rasterio.open(rasters['ecoregion']) as eco:
        out, counters = sample_partition(df, wet, eco, 10, -1, coverage=coverage_none)
    assert out['wetland_class_2020'].tolist() == [186, -1, -1, 185, 181]
    assert counters['wetland_2020_wetland_outside_footprints'] == 3


def test_coverage_grid_from_shipped_footprints_is_exact():
    """D14: the tracked 2020 footprints give an exact 0.1-degree grid (5-degree aligned tiles)."""
    footprints = pd.read_csv(DEFAULT_TILE_FOOTPRINTS_CSV)
    assert list(footprints.columns) == ['tile', 'minx', 'miny', 'maxx', 'maxy'] and len(footprints) == 962
    grid = CoverageGrid(footprints)
    assert grid.grid.shape == (1800, 3600)
    assert int(grid.grid.sum()) == 962 * 50 * 50      # no overlaps, every tile = 50 x 50 cells
    lons = np.array([151.2, 151.2, -157.9, -178.0, 0.0, 179.99, -175.0])
    lats = np.array([-33.9, -45.0, 21.3, -29.25, -70.0, 65.0, 52.0])
    # Sydney covered; Tasman Sea, Oahu, Kermadec (west of the COG), Antarctica not; E175N70 and W175N55 covered.
    assert grid.covered(lons, lats).tolist() == [True, False, False, False, False, True, True]


def test_load_coverage_grid_null_disables_and_missing_file_fails(config, tmp_path):
    config['wetlands']['tile_footprints_csv'] = None
    assert load_coverage_grid(config) is None
    config['wetlands']['tile_footprints_csv'] = str(tmp_path / "missing.csv")
    with pytest.raises(FileNotFoundError):
        load_coverage_grid(config)


def test_unmapped_code_is_minus_one():
    assert WETLAND_2020_UNMAPPED == -1


def test_plan_tasks_skips_only_when_every_product_is_done(config):
    products = get_enabled_products(config)
    names = [p.name for p in products]
    assert names == ['main_2020', 'sensitivity_2020', 'uncertainty_bins']
    partitions = ['k1', 'k2', 'k3']
    empty = pd.DataFrame({'a': []})
    for product in products:   # partition 2 done for all products
        product.write_intermediate(empty, PartitionContext(2, 'k2', 3))
    products[0].write_intermediate(empty, PartitionContext(1, 'k1', 3))   # partition 1 main only

    tasks, skipped = plan_tasks(partitions, products, 'skip')
    assert skipped == 1
    assert tasks == [(1, 'k1', tuple(names[1:])), (3, 'k3', tuple(names))]

    tasks, skipped = plan_tasks(partitions, products, 'overwrite')
    assert skipped == 0 and [t[2] for t in tasks] == [tuple(names)] * 3


def test_select_partition_window_keeps_true_indices():
    keys = [f'k{i}' for i in range(1, 11)]
    assert select_partition_window(keys, {}) == (1, keys)
    assert select_partition_window(keys, {'max_partitions': 2}) == (1, ['k1', 'k2'])
    assert select_partition_window(keys, {'partition_start': 5, 'max_partitions': 2}) == (5, ['k5', 'k6'])
    assert select_partition_window(keys, {'partition_start': 9, 'max_partitions': 5}) == (9, ['k9', 'k10'])
    assert select_partition_window(keys, {'partition_start': 10}) == (10, ['k10'])
    with pytest.raises(ValueError, match="beyond"):
        select_partition_window(keys, {'partition_start': 11})
    with pytest.raises(ValueError, match=">= 1"):
        select_partition_window(keys, {'partition_start': -1})


def test_plan_tasks_uses_true_partition_index_with_window_start(config):
    products = get_enabled_products(config)
    products[0].write_intermediate(pd.DataFrame({'a': []}), PartitionContext(5001, 'k5001', 10))
    tasks, skipped = plan_tasks(['k5000', 'k5001'], products[:1], 'skip', start=5000, total=10139)
    assert skipped == 1 and tasks == [(5000, 'k5000', ('main_2020',))]
    assert products[0].intermediate_path(5001).name == 'gbif_partition_summary_05001.parquet'


def _pid_task(task):
    import os
    import time
    time.sleep(0.01)
    return {'task': task, 'pid': os.getpid()}


def _noop_init(*args):
    pass


def test_worker_recycling_does_not_hang_with_forkserver(config):
    """
    Regression: ProcessPoolExecutor(max_tasks_per_child=N) never replaced exited workers on
    CPython 3.12 (gh-115634), so the full run would hang after workers x N partitions.
    Recycling now uses a fresh pool per batch of workers x max_tasks_per_worker tasks.
    """
    from gbif_pass import _iter_pool_results

    config['processing']['gbif_pass'].update(parallel_workers=2, max_tasks_per_worker=2, start_method='forkserver')
    results = list(_iter_pool_results(config, list(range(9)), _pid_task, _noop_init, ()))
    assert sorted(r['task'] for r in results) == list(range(9))
    assert len({r['pid'] for r in results}) >= 3          # 3 batches -> fresh workers each time
