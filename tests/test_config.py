"""Tests for config loading/validation and the product registry."""

import copy
import os

import pytest

import products
from conftest import REPO_ROOT
from products import get_enabled_products
from utils import validate_config


def test_repo_config_validates_and_expands_repo_dir(base_config):
    assert validate_config(base_config)
    assert base_config['local_storage']['output_root'] == str(REPO_ROOT / "outputs")
    assert os.environ['REPO_DIR']
    assert base_config['gbif']['snapshot_date'] == "2026-12-01"
    assert base_config['gbif']['filters']['year_max'] == 2026
    assert base_config['products']['sensitivity_2020']['buffer_pixels'] == [1, 3]


@pytest.mark.parametrize("mutate, message", [
    (lambda c: c.pop('products'), "products"),
    (lambda c: c['local_storage'].pop('intermediate_dir'), "intermediate_dir"),
    (lambda c: c['local_storage'].pop('wetland_sensitivity_proximity_cog_path'), "proximity"),
    (lambda c: c['processing']['gbif_pass'].update(existing_partition_behavior='maybe'), "existing_partition"),
    (lambda c: c['outputs'].update(existing_output_behavior='maybe'), "existing_output_behavior"),
    (lambda c: c['products']['sensitivity_2020'].update(buffer_pixels=[1, 5]), "max distance"),
    (lambda c: c['products']['uncertainty_bins'].update(bin_edges_m=[0, 100, 50]), "increasing"),
    (lambda c: c['gbif'].update(base_path="occurrence/2024-12-01/occurrence.parquet"), "snapshot_date"),
    (lambda c: c['products']['main_2020'].update(enabled='yes'), "enabled"),
])
def test_validate_config_rejects(base_config, mutate, message):
    cfg = copy.deepcopy(base_config)
    mutate(cfg)
    with pytest.raises(ValueError, match=message):
        validate_config(cfg)


def test_sensitivity_keys_not_required_when_disabled(base_config):
    cfg = copy.deepcopy(base_config)
    cfg['products']['sensitivity_2020']['enabled'] = False
    cfg['local_storage'].pop('wetland_sensitivity_proximity_cog_path')
    cfg.pop('sensitivity')
    assert validate_config(cfg)


def test_registry_skips_missing_modules(config, monkeypatch):
    monkeypatch.setitem(products.PRODUCT_MODULES, 'main_2020', 'products.does_not_exist')
    names = [p.name for p in get_enabled_products(config)]
    assert names == ['sensitivity_2020', 'uncertainty_bins']


def test_registry_rejects_unknown_product(config):
    config['products']['mystery'] = {'enabled': True, 'output_subdir': 'x'}
    with pytest.raises(ValueError, match="mystery"):
        get_enabled_products(config)
