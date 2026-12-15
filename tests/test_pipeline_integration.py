"""End-to-end pass + aggregation on synthetic partitions (no network)."""

import json

import numpy as np
import pandas as pd
import pytest

import gbif_pass
import generate_outputs
from conftest import gbif_frame
from products.main_2020 import Main2020Product

PARTITIONS = {
    'occurrence/2026-12-01/occurrence.parquet/000000': gbif_frame([
        {'species': 'A', 'decimallongitude': 6.5},
        {'species': 'A', 'decimallongitude': 1.5, 'coordinateuncertaintyinmeters': np.nan},
        {'species': 'B', 'decimallongitude': 12.0, 'year': 2026},
    ]),
    'occurrence/2026-12-01/occurrence.parquet/000001': gbif_frame([
        {'species': 'A', 'decimallongitude': 6.5},
        {'species': 'C', 'kingdom': 'Fungi'},
    ]),
    'occurrence/2026-12-01/occurrence.parquet/000002': gbif_frame([{'species': 'C', 'kingdom': 'Fungi'}]),
}


@pytest.fixture
def fake_s3(monkeypatch):
    """Serve PARTITIONS instead of the GBIF bucket (inherited by forked workers)."""
    monkeypatch.setattr(gbif_pass, 'get_gbif_partition_files', lambda config: (sorted(PARTITIONS), 3))
    monkeypatch.setattr(gbif_pass, 'read_partition', lambda bucket, key, columns: PARTITIONS[key][columns])


def test_pass_and_outputs_end_to_end(config, fake_s3):
    record = gbif_pass.run_gbif_pass(config)
    assert record['status'] == 'complete'
    assert record['partitions_processed'] == 3 and record['partitions_empty_after_base_filter'] == 1
    assert record['rows_read'] == 6 and record['rows_base_filtered'] == 4
    assert record['rows_wetland_2020_out_of_extent'] == 1
    assert record['rows_wetland_2020_unmapped'] == 1          # D14: lon 12 is outside the COG

    generate_outputs.run_output_generation(config, 'config.yaml')
    main_dir = Main2020Product(config).output_dir
    out = pd.read_csv(main_dir / 'species_wetland_counts_2010.csv.gz')
    assert out[['species', 'ecoregion', 'class_0', 'class_186', 'total_observations']].values.tolist() == [
        ['A', 9, 0, 2, 2]]
    out_2026 = pd.read_csv(main_dir / 'species_wetland_counts_2026.csv.gz')
    # D14: the only 2026 record is unmapped -> row kept, excluded from the totals.
    assert out_2026[['species', 'ecoregion', 'class_0', 'total_observations', 'wetland_fraction',
                     'class_unmapped']].values.tolist() == [['B', 9, 0, 0, 0.0, 1]]

    manifest = json.loads((main_dir / 'run_manifest.json').read_text())
    assert set(manifest['products']) == {'main_2020', 'sensitivity_2020'}
    assert manifest['status'] == 'complete'
    assert manifest['gbif']['snapshot_date'] == '2026-12-01'
    assert 'gdal' in manifest['software']
    assert manifest['products']['main_2020']['gbif_pass']['coverage']['present'] == 3
    assert str(config['local_storage']['output_root']) not in json.dumps(manifest)
    assert manifest['ecoregion_raster']['coastal_fill_pixels'] == 0
    assert manifest['wetland_coverage_2020']['n_tile_footprints'] == 4
    assert manifest['products']['main_2020']['class_unmapped'] == 1

    bins = pd.read_csv(main_dir.parent / 'uncertainty_sensitivity' / 'uncertainty_bins_by_ecoregion.csv')
    # no cap: NaN uncertainty kept as 'unknown'; the unmapped record is excluded from totals (D14)
    assert bins['total_observations'].sum() == 3 and bins['class_unmapped'].sum() == 1

    # Second run with skip: nothing to do.
    record = gbif_pass.run_gbif_pass(config)
    assert record['partitions_skipped'] == 3 and record['partitions_processed'] == 0


def _failing_process_partition(self, df, ctx):
    if ctx.partition_idx == 2:
        raise ValueError("boom")
    return ORIGINAL_PROCESS(self, df, ctx)


ORIGINAL_PROCESS = Main2020Product.process_partition


def test_product_error_fails_loudly(config, fake_s3, monkeypatch):
    monkeypatch.setattr(Main2020Product, 'process_partition', _failing_process_partition)
    with pytest.raises(RuntimeError, match="boom"):
        gbif_pass.run_gbif_pass(config)


def test_continue_on_partition_error_records_failures(config, fake_s3, monkeypatch, tmp_path):
    monkeypatch.setattr(Main2020Product, 'process_partition', _failing_process_partition)
    config['processing']['gbif_pass']['continue_on_partition_error'] = True
    record = gbif_pass.run_gbif_pass(config)
    assert record['status'] == 'completed_with_failures'
    assert record['partitions_failed'] == [2]
    failed = (tmp_path / 'logs' / 'failed_partitions.txt').read_text().splitlines()
    assert failed[1].startswith('2\toccurrence/2026-12-01/occurrence.parquet/000001\t')
    assert 'ValueError: boom' in failed[1]


def test_skip_refuses_intermediates_from_other_snapshot(config, fake_s3):
    gbif_pass.run_gbif_pass(config)
    config['gbif'].update(snapshot_date='2027-01-01', base_path='occurrence/2027-01-01/occurrence.parquet')
    with pytest.raises(ValueError, match="snapshot"):
        gbif_pass.run_gbif_pass(config)
    config['processing']['gbif_pass']['existing_partition_behavior'] = 'overwrite'
    assert gbif_pass.run_gbif_pass(config)['partitions_processed'] == 3


def test_skip_refuses_intermediates_from_other_ecoregion_raster_or_coverage(config, fake_s3):
    """D14/D15: per-row ecoregion and wetland class depend on the raster choice and coverage test."""
    gbif_pass.run_gbif_pass(config)
    config['wetlands']['tile_footprints_csv'] = None          # coverage test changed
    with pytest.raises(ValueError, match="D14/D15"):
        gbif_pass.run_gbif_pass(config)
    config['processing']['gbif_pass']['existing_partition_behavior'] = 'overwrite'
    assert gbif_pass.run_gbif_pass(config)['partitions_processed'] == 3
    stats = json.loads((Main2020Product(config).intermediate_dir / '_pass_stats.json').read_text())
    assert stats['ecoregion_raster'] == 'eco.tif' and stats['wetland_coverage'] == 'D14:extent-only'


def _dying_process_partition(self, df, ctx):
    import os
    if ctx.partition_idx == 2:
        os._exit(1)   # simulate an OOM kill / segfault
    return ORIGINAL_PROCESS(self, df, ctx)


def test_worker_death_fails_instead_of_hanging(config, fake_s3, monkeypatch):
    monkeypatch.setattr(Main2020Product, 'process_partition', _dying_process_partition)
    with pytest.raises(RuntimeError, match="died abruptly"):
        gbif_pass.run_gbif_pass(config)


def test_manifest_redacts_local_paths(config, tmp_path):
    replacements = generate_outputs.path_replacements(config)
    entry = {'output_dir': f"{config['local_storage']['output_root']}/annual", 'nested': [str(tmp_path.home())]}
    redacted = generate_outputs.redact_local_paths(entry, replacements)
    assert redacted == {'output_dir': '<output_root>/annual', 'nested': ['~']}


def test_partition_window_keeps_true_indices_and_is_incomplete(config, fake_s3):
    """A1: partition_start + max_partitions select a window; files keep the true index."""
    config['processing']['gbif_pass'].update(partition_start=2, max_partitions=1)
    record = gbif_pass.run_gbif_pass(config)
    assert record['partitions_processed'] == 1 and record['rows_read'] == 2
    product = Main2020Product(config)
    assert sorted(p.name for p in product.intermediate_dir.glob('*.parquet')) == [
        'gbif_partition_summary_00002.parquet']
    stats = json.loads((product.intermediate_dir / '_pass_stats.json').read_text())
    assert (stats['partition_start'], stats['partition_end'], stats['total_partitions']) == (2, 2, 1)
    assert stats['coverage']['present'] == 1 and stats['coverage']['missing_count'] == 0

    # Stale intermediates outside the window (from an earlier full run) are not aggregated.
    product.write_intermediate(pd.read_parquet(product.intermediate_path(2)), gbif_pass.PartitionContext(1, 'k', 3))
    assert [p.name for p in product.list_intermediates()] == ['gbif_partition_summary_00002.parquet']

    generate_outputs.run_output_generation(config, 'config.yaml')
    manifest = json.loads((product.output_dir / 'run_manifest.json').read_text())
    entry = manifest['products']['main_2020']
    assert manifest['status'] == 'incomplete' and entry['complete'] is False
    assert (entry['gbif_pass']['partition_start'], entry['gbif_pass']['partition_end']) == (2, 2)
    out = pd.read_csv(product.output_dir / 'species_wetland_counts_2010.csv.gz')
    assert out['total_observations'].sum() == 1      # partition 2 only

    # Skip-resume of the same window: nothing to do; a partition_start-only window is still incomplete.
    assert gbif_pass.run_gbif_pass(config)['partitions_skipped'] == 1
    config['processing']['gbif_pass'].update(partition_start=2, max_partitions=None)
    gbif_pass.run_gbif_pass(config)
    generate_outputs.run_output_generation(config, 'config.yaml')
    manifest = json.loads((product.output_dir / 'run_manifest.json').read_text())
    assert manifest['products']['main_2020']['complete'] is False


def test_pass_with_worker_recycling_batches(config, fake_s3):
    """Worker recycling (max_tasks_per_worker) runs fresh pools per batch and processes everything."""
    config['processing']['gbif_pass'].update(parallel_workers=2, max_tasks_per_worker=1)
    record = gbif_pass.run_gbif_pass(config)
    assert record['status'] == 'complete' and record['partitions_processed'] == 3


def test_skip_refuses_intermediates_from_other_filters_or_cap(config, fake_s3):
    """Base filters (e.g. year range) and the per-product uncertainty cap shape every intermediate."""
    gbif_pass.run_gbif_pass(config)
    config['gbif']['filters']['year_max'] = 2025
    with pytest.raises(ValueError, match="filters"):
        gbif_pass.run_gbif_pass(config)
    config['gbif']['filters']['year_max'] = 2026
    config['gbif']['filters']['coordinate_uncertainty_max_m'] = 1000
    with pytest.raises(ValueError, match="filters"):
        gbif_pass.run_gbif_pass(config)
    config['processing']['gbif_pass']['existing_partition_behavior'] = 'overwrite'
    assert gbif_pass.run_gbif_pass(config)['partitions_processed'] == 3


def _kill_before_final_stats(monkeypatch):
    """Simulate a pass killed (SIGKILL / docker kill) before its end-of-pass stats write."""
    monkeypatch.setattr(gbif_pass, 'write_pass_stats', lambda *args, **kwargs: None)


def test_pass_stats_written_at_start_with_status_running(config, fake_s3, monkeypatch):
    """The start-of-pass record carries snapshot, filters, cap, signature and window."""
    seen = {}
    real_run_pool = gbif_pass._run_pool

    def spy_run_pool(*args, **kwargs):
        seen['stats'] = Main2020Product(config).load_pass_stats()
        return real_run_pool(*args, **kwargs)

    monkeypatch.setattr(gbif_pass, '_run_pool', spy_run_pool)
    config['processing']['gbif_pass'].update(partition_start=2, max_partitions=2)
    gbif_pass.run_gbif_pass(config)
    stats = seen['stats']
    assert stats['status'] == 'running' and stats['runs'][-1]['status'] == 'running'
    assert stats['runs'][-1]['finished_at'] is None and stats['started_at'] == stats['runs'][-1]['started_at']
    assert stats['snapshot_date'] == '2026-12-01' and stats['base_filters']['year_max'] == 2026
    assert stats['uncertainty_cap_m'] == 500.0
    assert (stats['ecoregion_raster'], stats['wetland_coverage']) == ('eco.tif', 'D14:footprints.csv')
    assert (stats['partition_start'], stats['partition_end'], stats['total_partitions']) == (2, 3, 2)
    final = Main2020Product(config).load_pass_stats()
    assert final['status'] == 'complete' and len(final['runs']) == 1
    assert final['coverage']['present'] == 2 and final['mixed_settings_risk'] is False


def test_resume_after_killed_first_run_validates_against_start_stats(config, fake_s3, monkeypatch):
    with monkeypatch.context() as patch:
        _kill_before_final_stats(patch)
        gbif_pass.run_gbif_pass(config)
    product = Main2020Product(config)
    assert product.load_pass_stats()['status'] == 'running'

    # A "running" pass is never complete in the manifest.
    generate_outputs.run_output_generation(config, 'config.yaml')
    manifest = json.loads((product.output_dir / 'run_manifest.json').read_text())
    assert manifest['status'] == 'incomplete'
    assert manifest['products']['main_2020']['gbif_pass']['status'] == 'running'
    assert manifest['products']['main_2020']['complete'] is False

    # Config drift is caught even though the killed run never wrote its final stats.
    config['gbif']['filters']['year_max'] = 2025
    with pytest.raises(ValueError, match="filters"):
        gbif_pass.run_gbif_pass(config)
    config['gbif']['filters']['year_max'] = 2026

    record = gbif_pass.run_gbif_pass(config)
    assert record['partitions_skipped'] == 3
    stats = product.load_pass_stats()
    assert stats['status'] == 'complete'
    assert [run['status'] for run in stats['runs']] == ['interrupted', 'complete']
    generate_outputs.run_output_generation(config, 'config.yaml')
    manifest = json.loads((product.output_dir / 'run_manifest.json').read_text())
    assert manifest['products']['main_2020']['complete'] is True


def test_killed_overwrite_with_new_settings_blocks_skip_until_overwrite_finishes(config, fake_s3, monkeypatch):
    gbif_pass.run_gbif_pass(config)
    config['gbif']['filters']['year_max'] = 2025
    config['processing']['gbif_pass']['existing_partition_behavior'] = 'overwrite'
    with monkeypatch.context() as patch:
        _kill_before_final_stats(patch)
        gbif_pass.run_gbif_pass(config)
    product = Main2020Product(config)
    stats = product.load_pass_stats()
    assert stats['status'] == 'running' and stats['mixed_settings_risk'] is True

    config['processing']['gbif_pass']['existing_partition_behavior'] = 'skip'
    with pytest.raises(ValueError, match="mix two settings"):
        gbif_pass.run_gbif_pass(config)

    config['processing']['gbif_pass']['existing_partition_behavior'] = 'overwrite'
    assert gbif_pass.run_gbif_pass(config)['status'] == 'complete'
    assert product.load_pass_stats()['mixed_settings_risk'] is False
    config['processing']['gbif_pass']['existing_partition_behavior'] = 'skip'
    assert gbif_pass.run_gbif_pass(config)['partitions_skipped'] == 3
