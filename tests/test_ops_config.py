"""Tests for the smoke-config generator presets and the pixel-count smoke caps."""

import importlib.util
import sys

import yaml

import wetland_pixel_counts as wpc
from conftest import REPO_ROOT

_spec = importlib.util.spec_from_file_location("make_smoke_config", REPO_ROOT / "scripts/local/make_smoke_config.py")
make_smoke_config = importlib.util.module_from_spec(_spec)
sys.modules["make_smoke_config"] = make_smoke_config
_spec.loader.exec_module(make_smoke_config)


def generate(tmp_path, *args):
    out = tmp_path / "config.smoke.yaml"
    assert make_smoke_config.main(["--out", str(out), *args]) == 0
    return yaml.safe_load(out.read_text())


def test_mac_preset(tmp_path):
    root = tmp_path / "smoke"
    cfg = generate(tmp_path, "--preset", "mac", "--smoke-root", str(root), "--ecoregions", "1", "2")
    assert cfg['gwl_fcs30d']['years'] == [2020, 2021]
    annual = cfg['products']['annual_gwl_fcs30d']
    assert (annual['year_min'], annual['year_max']) == (2020, 2021)
    assert cfg['products']['sensitivity_2020']['enabled'] is False
    assert cfg['processing']['pixel_counts']['max_tiles'] == 2
    assert cfg['processing']['pixel_counts']['max_windows'] == 200
    assert cfg['processing']['gbif_pass']['max_partitions'] == 2
    storage = cfg['local_storage']
    for key in ('output_root', 'intermediate_dir', 'ecoregion_subsets_dir', 'log_dir', 'temp_dir'):
        assert storage[key].startswith(str(root)), key
    assert cfg['products']['ecoregion_point_export']['ecoregions'] == [1, 2]
    assert cfg['ecoregion']['coastal_fill_pixels'] == 2


def test_explicit_caps_override_preset_and_zero_removes_cap(tmp_path):
    cfg = generate(tmp_path, "--preset", "workstation", "--max-tiles", "0", "--max-windows", "7",
                   "--temp-dir", str(tmp_path / "t"))
    assert cfg['processing']['pixel_counts']['max_tiles'] is None
    assert cfg['processing']['pixel_counts']['max_windows'] == 7
    assert cfg['local_storage']['temp_dir'] == str(tmp_path / "t")


def test_pixel_counts_cli_reads_config_caps(config, tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(wpc, "run_main2020", lambda cfg, workers, max_windows: calls.update(windows=max_windows)
                        or tmp_path / "main" / "wetland_pixel_count.csv")
    monkeypatch.setattr(wpc, "run_gwl_fcs30d", lambda cfg, years, workers, max_tiles, overwrite: calls.update(
        tiles=max_tiles) or [tmp_path / "annual" / "wetland_pixel_count_annual.csv"])
    (tmp_path / "main").mkdir()
    (tmp_path / "annual").mkdir()
    config['processing']['pixel_counts'] = {'max_tiles': 3, 'max_windows': 11}
    config['products']['annual_gwl_fcs30d']['enabled'] = True
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(config))
    assert wpc.main(["--config", str(path)]) == 0
    assert calls == {'windows': 11, 'tiles': 3}
    assert wpc.main(["--config", str(path), "--max-tiles", "1", "--max-windows", "2"]) == 0
    assert calls == {'windows': 2, 'tiles': 1}


def test_partition_start_option(tmp_path):
    cfg = generate(tmp_path, "--preset", "mac", "--partition-start", "5000")
    gbif_pass = cfg['processing']['gbif_pass']
    assert (gbif_pass['partition_start'], gbif_pass['max_partitions']) == (5000, 2)
    assert generate(tmp_path, "--preset", "mac")['processing']['gbif_pass']['partition_start'] is None
    assert make_smoke_config.main(["--out", str(tmp_path / "x.yaml"), "--partition-start", "0"]) == 2


def test_pixel_counts_write_their_own_manifest(config, tmp_path):
    """D6: wetland_pixel_counts writes run_manifest_pixel_counts.json, never the product run_manifest.json."""
    import json
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(config))
    assert wpc.main(["--config", str(path), "--layer", "main2020", "--max-windows", "100"]) == 0
    out_dir = tmp_path / "outputs" / "main_gwl_fcs30_2020"
    assert (out_dir / "wetland_pixel_count.csv").exists()
    assert not (out_dir / "run_manifest.json").exists()
    manifest = json.loads((out_dir / wpc.MANIFEST_FILENAME).read_text())
    entry = manifest["layers"]["main2020"]
    assert entry["files"] == ["wetland_pixel_count.csv"] and entry["max_windows"] == 100
    assert entry["status"] == "partial" and manifest["status"] == "partial"
    assert manifest["ecoregion_raster"]["coastal_fill_pixels"] == 0
    assert str(tmp_path) not in json.dumps(manifest)
