"""Tests for the D15 coastal fill of the ecoregion raster and the shared raster choice."""

import copy
import json
from pathlib import Path

import numpy as np
import pytest
import rasterio

import prepare_ecoregion_fill as fill
from conftest import write_raster
from run_pipeline import STAGES
from utils import (
    ecoregion_raster_provenance,
    get_ecoregion_filled_path,
    resolve_ecoregion_raster_path,
    validate_config,
)


def brute_force_fill(array: np.ndarray, pixels: int) -> np.ndarray:
    """Reference: nearest non-zero cell (Euclidean) within `pixels`, same tie-break as the stage."""
    out = array.copy()
    nz_r, nz_c = np.nonzero(array)
    for r, c in zip(*np.nonzero(array == 0)):
        d2 = (nz_r - r) ** 2 + (nz_c - c) ** 2
        if d2.size == 0 or d2.min() > pixels * pixels:
            continue
        best = np.flatnonzero(d2 == d2.min())
        # tie-break: smaller dy (row offset), then smaller dx
        key = sorted(best, key=lambda i: (nz_r[i] - r, nz_c[i] - c))[0]
        out[r, c] = array[nz_r[key], nz_c[key]]
    return out


@pytest.mark.parametrize("pixels", [1, 2, 3])
def test_fill_array_matches_brute_force_nearest(pixels):
    rng = np.random.default_rng(pixels)
    array = rng.integers(1, 6, (30, 37)).astype(np.uint16)
    array[rng.random(array.shape) < 0.9] = 0
    out = fill.fill_array(array, pixels)
    assert np.array_equal(out, brute_force_fill(array, pixels))
    assert (out[array != 0] == array[array != 0]).all()                 # non-zero cells unchanged
    assert set(np.unique(out)) <= set(np.unique(array))                # categorical: no new values


def test_fill_offsets_are_within_radius_and_nearest_first():
    offsets = fill.fill_offsets(2)
    assert len(offsets) == 12 and offsets[0] == (-1, 0)
    d2 = [dy * dy + dx * dx for dy, dx in offsets]
    assert d2 == sorted(d2) and max(d2) == 4


def make_fill_config(config, tmp_path: Path, eco: np.ndarray, pixels: int = 2):
    cfg = copy.deepcopy(config)
    raw = write_raster(tmp_path / "resolve.tif", eco, (0.0, float(eco.shape[0])))
    cfg['local_storage']['ecoregion_cog_path'] = str(raw)
    cfg['local_storage']['ecoregion_filled_cog_path'] = str(tmp_path / "eco" / "resolve_filled_{pixels}px.tif")
    cfg['local_storage']['temp_dir'] = str(tmp_path / "tmp")
    cfg['ecoregion']['coastal_fill_pixels'] = pixels
    return cfg


def test_build_filled_raster_end_to_end(config, tmp_path):
    eco = np.zeros((40, 50), dtype=np.uint16)
    eco[10:20, 10:20] = 7          # "land" block
    eco[10:20, 20:30] = 9
    eco[35, 45] = 3                # islet
    cfg = make_fill_config(config, tmp_path, eco, pixels=2)
    stats = fill.run(cfg, band_rows=7)   # several bands with halos
    out_path = get_ecoregion_filled_path(cfg)
    assert out_path.name == "resolve_filled_2px.tif" and out_path.exists()
    with rasterio.open(out_path) as ds:
        out = ds.read(1)
        assert ds.nodata is None and ds.dtypes[0] == 'uint16'
        assert ds.tags()['COASTAL_FILL_PIXELS'] == '2'
        assert ds.tags(ns='IMAGE_STRUCTURE').get('LAYOUT') == 'COG'
    expected = brute_force_fill(eco, 2)
    assert np.array_equal(out, expected)
    assert out[7, 15] == 0 and out[8, 15] == 7       # 3 px away stays 0, 2 px away filled
    assert stats['cells_filled'] == int((expected != eco).sum())
    assert stats['verification']['cells_changed'] == stats['cells_filled']
    sidecar = json.loads(out_path.with_name(out_path.name + ".json").read_text())
    assert sidecar['coastal_fill_pixels'] == 2 and sidecar['cells_filled'] == stats['cells_filled']
    assert not any((tmp_path / "tmp").iterdir())    # temp files cleaned up

    # Second run: file exists, rebuild false -> skipped; provenance reads the sidecar.
    assert fill.run(cfg) is None
    record = ecoregion_raster_provenance(cfg)
    assert record['file'] == "resolve_filled_2px.tif" and record['source_file'] == "resolve.tif"
    assert record['coastal_fill_pixels'] == 2 and record['cells_filled'] == stats['cells_filled']


def test_fill_disabled_uses_raw_raster(config, tmp_path):
    eco = np.ones((4, 4), dtype=np.uint16)
    cfg = make_fill_config(config, tmp_path, eco, pixels=0)
    assert fill.run(cfg) is None
    assert resolve_ecoregion_raster_path(cfg) == Path(cfg['local_storage']['ecoregion_cog_path'])
    cfg['ecoregion']['coastal_fill_pixels'] = 3
    assert resolve_ecoregion_raster_path(cfg).name == "resolve_filled_3px.tif"
    del cfg['local_storage']['ecoregion_filled_cog_path']
    assert resolve_ecoregion_raster_path(cfg).name == "resolve_filled_3px.tif"   # default next to raw


def test_verify_detects_bad_fill(config, tmp_path):
    eco = np.zeros((10, 10), dtype=np.uint16)
    eco[5, 5] = 4
    cfg = make_fill_config(config, tmp_path, eco)
    bad = eco.copy()
    bad[0, 0] = 4                                    # filled far beyond N
    bad_path = write_raster(tmp_path / "bad.tif", bad, (0.0, 10.0))
    with pytest.raises(AssertionError):
        fill.verify_filled_raster(Path(cfg['local_storage']['ecoregion_cog_path']), bad_path, 2)


@pytest.mark.parametrize("value", [-1, 1.5, 'two', True, 51])
def test_validate_config_rejects_bad_fill_pixels(base_config, value):
    cfg = copy.deepcopy(base_config)
    cfg['ecoregion']['coastal_fill_pixels'] = value
    with pytest.raises(ValueError, match="coastal_fill_pixels"):
        validate_config(cfg)


def test_repo_config_defaults_fill_on_and_stage_order(base_config):
    assert base_config['ecoregion']['coastal_fill_pixels'] == 2
    assert resolve_ecoregion_raster_path(base_config).name == "resolve_ecoregion_2017_filled_2px.tif"
    stages = list(STAGES)
    assert stages.index('ecoregion-fill') < stages.index('gbif-pass')
    assert stages.index('ecoregion-fill') < stages.index('pixel-counts')
