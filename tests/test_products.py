"""Tests for main_2020, sensitivity_2020 and uncertainty_bins products."""

import gzip

import numpy as np
import pandas as pd
import pytest
import rasterio

from conftest import gbif_frame, write_footprints, write_raster
from gbif_pass import CoverageGrid, sample_partition
from products import PartitionContext, get_enabled_products
from products.main_2020 import Main2020Product
from products.sensitivity_2020 import Sensitivity2020Product
from products.uncertainty_bins import UncertaintyBinsProduct, assign_uncertainty_bins, bin_labels

MAIN_COLUMNS = (
    ['species', 'ecoregion', 'year', 'class_0'] + [f'class_{c}' for c in range(180, 188)]
    + ['wetland_observations', 'total_observations', 'wetland_fraction', 'class_unmapped']
)
SENSITIVITY_COLUMNS = ['species', 'ecoregion', 'year', 'wetland_buffer1', 'non_wetland_buffer1',
                       'wetland_buffer3', 'non_wetland_buffer3', 'unmapped']


def sampled_frame(rows):
    """GBIF-like frame with the columns the pass adds."""
    df = gbif_frame(rows)
    df['year'] = df['year'].astype(np.int32)
    df['ecoregion'] = df.get('ecoregion', pd.Series(9, index=df.index)).astype(np.int32)
    df['wetland_class_2020'] = df.get('wetland_class_2020', pd.Series(0, index=df.index)).astype(np.int32)
    return df


def write_pass_stats(product, total):
    """Minimal pass stats so list_intermediates knows the partition count."""
    import json
    product.intermediate_dir.mkdir(parents=True, exist_ok=True)
    (product.intermediate_dir / "_pass_stats.json").write_text(json.dumps({'total_partitions': total}))


def test_main_2020_schema_and_counts(config):
    product = Main2020Product(config)
    df = sampled_frame([
        {'species': 'A', 'wetland_class_2020': 180, 'ecoregion': 9},
        {'species': 'A', 'wetland_class_2020': 0, 'ecoregion': 9},
        {'species': 'A', 'wetland_class_2020': 185, 'ecoregion': 9},
        {'species': 'A', 'wetland_class_2020': -1, 'ecoregion': 9},             # unmapped (D14)
        {'species': 'A', 'wetland_class_2020': 180, 'ecoregion': 9, 'coordinateuncertaintyinmeters': 600.0},
        {'species': 'A', 'wetland_class_2020': 180, 'ecoregion': 9, 'coordinateuncertaintyinmeters': np.nan},
        {'species': 'B', 'wetland_class_2020': 0, 'ecoregion': 7, 'year': 2026},
        {'species': 'B', 'wetland_class_2020': 99, 'ecoregion': 7, 'year': 2026},   # unexpected class
    ])
    product.process_partition(df, PartitionContext(1, 'k1', 2))
    product.process_partition(df.iloc[:1], PartitionContext(2, 'k2', 2))
    write_pass_stats(product, 2)

    details = product.aggregate('overwrite')
    assert details['files_written'] == ['species_wetland_counts_2010.csv.gz', 'species_wetland_counts_2026.csv.gz']
    out = pd.read_csv(product.output_dir / 'species_wetland_counts_2010.csv.gz')
    assert list(out.columns) == MAIN_COLUMNS
    row = out.iloc[0]
    assert (row['species'], row['ecoregion'], row['year']) == ('A', 9, 2010)
    assert (row['class_180'], row['class_185'], row['class_0']) == (2, 1, 1)
    assert (row['wetland_observations'], row['total_observations']) == (3, 4)
    assert row['wetland_fraction'] == pytest.approx(0.75)
    assert row['class_unmapped'] == 1          # D14: counted, excluded from the totals
    out_2026 = pd.read_csv(product.output_dir / 'species_wetland_counts_2026.csv.gz')
    assert out_2026['total_observations'].tolist() == [1] and out_2026['wetland_fraction'].tolist() == [0.0]

    # Deterministic gzip (D6): identical bytes on re-run.
    first = (product.output_dir / 'species_wetland_counts_2010.csv.gz').read_bytes()
    product.aggregate('overwrite')
    assert (product.output_dir / 'species_wetland_counts_2010.csv.gz').read_bytes() == first
    assert gzip.decompress(first).startswith(b'species,ecoregion,year,class_0')


def test_main_2020_empty_partition_writes_empty_intermediate(config):
    product = Main2020Product(config)
    ctx = PartitionContext(1, 'k1', 1)
    product.process_partition(sampled_frame([{'coordinateuncertaintyinmeters': np.nan}]), ctx)
    assert product.partition_done(ctx)
    assert pd.read_parquet(product.intermediate_path(1)).empty


def test_main_2020_skip_behavior(config):
    product = Main2020Product(config)
    product.output_dir.mkdir(parents=True)
    for year in range(2000, 2027):
        product.yearly_output_path(year).write_text("x")
    assert product.aggregate('skip')['status'] == 'skipped_existing'


def test_sensitivity_buffer_counting(config):
    product = Sensitivity2020Product(config)
    product.worker_init()
    df = sampled_frame([
        {'decimallongitude': 6.5},                      # distance 0 -> wetland at 1 and 3
        {'decimallongitude': 4.5},                      # distance 1 -> wetland at 1 and 3
        {'decimallongitude': 2.5},                      # distance 3 -> wetland at 3 only
        {'decimallongitude': 3.5},                      # nodata -> non-wetland
        {'decimallongitude': 4.5, 'coordinateuncertaintyinmeters': 900.0},   # capped out
    ])
    product.process_partition(df, PartitionContext(1, 'k1', 1))
    product.worker_close()
    write_pass_stats(product, 1)
    product.aggregate('overwrite')
    out = pd.read_csv(product.output_path)
    assert list(out.columns) == SENSITIVITY_COLUMNS
    assert out.iloc[0][['wetland_buffer1', 'non_wetland_buffer1', 'wetland_buffer3',
                        'non_wetland_buffer3', 'unmapped']].tolist() == [2, 2, 3, 1, 0]


@pytest.mark.parametrize("proximity_nodata", [None, 255])
def test_sensitivity_out_of_extent_is_unmapped_never_wetland(config, tmp_path, proximity_nodata):
    """
    Regression for Oceania report N1: a point at lon -178, lat -29.25 (Kermadec, west of the
    rasters' -175 edge) must be unmapped at every buffer, never wetland. The legacy run read
    it as proximity 0 when the proximity COG had no nodata value.
    """
    # Rasters shaped like the real ones: west edge at -175, proximity 0 (= wetland) everywhere.
    origin = (-175.0, -25.0)
    wet = write_raster(tmp_path / "wet_real.tif", np.full((10, 10), 180, dtype=np.uint8), origin)
    eco = write_raster(tmp_path / "eco_real.tif", np.full((20, 20), 624, dtype=np.uint16), (-180.0, -20.0))
    prox = write_raster(tmp_path / "prox_real.tif", np.zeros((10, 10), dtype=np.uint8), origin,
                        nodata=proximity_nodata)
    config['local_storage']['wetland_sensitivity_proximity_cog_path'] = str(prox)
    coverage = CoverageGrid.from_csv(write_footprints(tmp_path / "fp_real.csv", [(-175, -35), (-175, -30)]))

    df = gbif_frame([
        {'species': 'Kermadec', 'decimallongitude': -178.0, 'decimallatitude': -29.25},
        {'species': 'Inside', 'decimallongitude': -174.5, 'decimallatitude': -29.25},
    ])
    df['year'] = df['year'].astype(np.int32)
    with rasterio.open(wet) as wet_ds, rasterio.open(eco) as eco_ds:
        sampled, _ = sample_partition(df, wet_ds, eco_ds, 10, -1, coverage=coverage)
    assert sampled['wetland_class_2020'].tolist() == [-1, 180]

    product = Sensitivity2020Product(config)
    product.worker_init()
    product.process_partition(sampled, PartitionContext(1, 'k1', 1))
    product.worker_close()
    write_pass_stats(product, 1)
    product.aggregate('overwrite')
    out = pd.read_csv(product.output_path).set_index('species')
    assert list(out.reset_index().columns) == SENSITIVITY_COLUMNS
    kermadec = out.loc['Kermadec']
    for buffer in (1, 3):
        assert kermadec[f'wetland_buffer{buffer}'] == 0
        assert kermadec[f'non_wetland_buffer{buffer}'] == 0
    assert kermadec['unmapped'] == 1
    inside = out.loc['Inside']
    assert (inside['wetland_buffer1'], inside['wetland_buffer3'], inside['unmapped']) == (1, 1, 0)


def test_sensitivity_refuses_unexpected_proximity_nodata(config, tmp_path):
    prox = write_raster(tmp_path / "prox_nd0.tif", np.zeros((2, 2), dtype=np.uint8), (0.0, 2.0), nodata=0)
    config['local_storage']['wetland_sensitivity_proximity_cog_path'] = str(prox)
    with pytest.raises(ValueError, match="nodata"):
        Sensitivity2020Product(config).worker_init()


def test_sensitivity_no_tile_point_is_unmapped_even_near_wetland(config):
    """D14: wetland_class_2020 == -1 inside the proximity extent still goes to `unmapped`."""
    product = Sensitivity2020Product(config)
    product.worker_init()
    df = sampled_frame([{'decimallongitude': 6.5, 'wetland_class_2020': -1},   # proximity 0
                        {'decimallongitude': 3.5, 'wetland_class_2020': 0}])  # nodata 255 -> non-wetland
    product.process_partition(df, PartitionContext(1, 'k1', 1))
    product.worker_close()
    summary = pd.read_parquet(product.intermediate_path(1))
    assert summary[['wetland_buffer1', 'non_wetland_buffer1', 'wetland_buffer3', 'non_wetland_buffer3',
                    'unmapped']].values.tolist() == [[0, 1, 0, 1, 1]]


def test_sensitivity_disabled_is_not_instantiated(config):
    config['products']['sensitivity_2020']['enabled'] = False
    assert 'sensitivity_2020' not in [p.name for p in get_enabled_products(config)]


def test_uncertainty_bin_labels_and_assignment():
    edges = [0, 50, 100, 200, 300, 500, 1000, 5000, 10000]
    labels = bin_labels([float(e) for e in edges])
    assert labels == ['0-50', '50-100', '100-200', '200-300', '300-500', '500-1000',
                      '1000-5000', '5000-10000', '10000+', 'unknown']
    values = pd.Series([0.0, 49.99, 50.0, 499.0, 500.0, 9999.0, 10000.0, 1e7, np.nan, -3.0])
    assert assign_uncertainty_bins(values, [float(e) for e in edges]).tolist() == [
        '0-50', '0-50', '50-100', '300-500', '500-1000', '5000-10000', '10000+', '10000+',
        'unknown', 'unknown']


def test_uncertainty_bins_product_outputs(config):
    product = UncertaintyBinsProduct(config)
    assert product.uncertainty_cap_m() is None
    df = sampled_frame([
        {'ecoregion': 9, 'coordinateuncertaintyinmeters': 10.0, 'wetland_class_2020': 180},
        {'ecoregion': 9, 'coordinateuncertaintyinmeters': 20.0, 'wetland_class_2020': 0},
        {'ecoregion': 9, 'coordinateuncertaintyinmeters': np.nan, 'wetland_class_2020': 181},
        {'ecoregion': 7, 'coordinateuncertaintyinmeters': 20000.0, 'wetland_class_2020': 0},
        {'ecoregion': 9, 'coordinateuncertaintyinmeters': 30.0, 'wetland_class_2020': -1},   # D14
    ])
    product.process_partition(df, PartitionContext(1, 'k1', 1))
    write_pass_stats(product, 1)
    details = product.aggregate('overwrite')
    out = pd.read_csv(product.output_dir / 'uncertainty_bins_by_ecoregion.csv')
    assert list(out.columns) == (['ecoregion', 'uncertainty_bin', 'class_0']
                                 + [f'class_{c}' for c in range(180, 188)]
                                 + ['wetland_observations', 'total_observations', 'class_unmapped'])
    assert out[['ecoregion', 'uncertainty_bin', 'wetland_observations', 'total_observations',
                'class_unmapped']].values.tolist() == [
        [7, '10000+', 0, 1, 0], [9, '0-50', 1, 2, 1], [9, 'unknown', 1, 1, 0]]
    selected = pd.read_csv(product.output_dir / 'uncertainty_bins_selected_ecoregions.csv')
    assert selected['ecoregion'].unique().tolist() == [9]
    assert details['total_observations'] == 4 and details['class_unmapped'] == 1


def test_write_table_gzip_is_byte_deterministic(tmp_path):
    """D6: the gzip header carries no file name / mtime, so identical data -> identical bytes."""
    from products.base import write_table
    df = pd.DataFrame({'species': ['São Tomé', 'b'], 'n': [1, 2]})
    a = write_table(df, tmp_path / 'a' / 'x_2020.csv.gz')
    b = write_table(df, tmp_path / 'b' / 'other_name.csv.gz')
    assert a.read_bytes() == b.read_bytes()
    assert a.read_bytes()[3] == 0                      # no FNAME flag in the gzip header
    assert pd.read_csv(a)['species'].tolist() == ['São Tomé', 'b']
