"""
Final output generation.

Calls aggregate() of every enabled product (D1) and writes a run_manifest.json
(D6) into each product's output folder. Products that share a folder (main_2020
and sensitivity_2020) share one manifest with one entry per product.
Manifests carry no hostnames, usernames or absolute local paths.
"""

import argparse
import json
import os
import platform
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pyarrow
import rasterio
from loguru import logger

from products import Product, get_enabled_products
from utils import (
    REPO_ROOT,
    ecoregion_raster_provenance,
    load_config,
    resolve_behavior,
    resolve_tile_footprints_path,
    setup_logging,
    validate_config,
)

MANIFEST_FILENAME = "run_manifest.json"


def _utc_now() -> str:
    """Current UTC time as ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _git(*args: str) -> Optional[str]:
    """Run a read-only git command in the repo; None when git or the repo is unavailable."""
    try:
        completed = subprocess.run(
            ['git', *args], cwd=REPO_ROOT, capture_output=True, text=True, check=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip()


def get_output_behavior(config: Dict[str, Any]) -> str:
    """Resolve skip/overwrite for existing final outputs (env GBIF_OUTPUT_BEHAVIOR wins)."""
    return resolve_behavior(
        config['outputs'].get('existing_output_behavior'),
        env_var='GBIF_OUTPUT_BEHAVIOR',
        setting_name='outputs.existing_output_behavior',
        default='overwrite',
    )


def build_common_provenance(config: Dict[str, Any], config_path: str) -> Dict[str, Any]:
    """Provenance shared by every product manifest of this run."""
    # GIT_COMMIT lets containers without the .git directory record the commit.
    commit = _git('rev-parse', 'HEAD') or os.environ.get('GIT_COMMIT')
    dirty = _git('status', '--porcelain', '--untracked-files=no')
    return {
        'generated_at': _utc_now(),
        'config_file': Path(config_path).name,
        'git_commit': commit,
        'git_dirty': None if dirty is None else bool(dirty),
        'gbif': {
            'bucket': config['gbif']['bucket'],
            'snapshot_date': config['gbif']['snapshot_date'],
            'base_path': config['gbif']['base_path'],
        },
        # D15: which ecoregion raster (raw or coastal-filled) every ecoregion column comes from.
        'ecoregion_raster': ecoregion_raster_provenance(config),
        # D14: how "unmapped" (no 2020 wetland-map coverage) is decided.
        'wetland_coverage_2020': wetland_coverage_provenance(config),
        'software': {
            'python': platform.python_version(),
            'numpy': np.__version__,
            'pandas': pd.__version__,
            'pyarrow': pyarrow.__version__,
            'rasterio': rasterio.__version__,
            'gdal': rasterio.__gdal_version__,
        },
    }


def wetland_coverage_provenance(config: Dict[str, Any]) -> Dict[str, Any]:
    """D14 coverage-test record for manifests (file names only)."""
    footprints = resolve_tile_footprints_path(config)
    n_tiles = None
    if footprints is not None and footprints.exists():
        n_tiles = int(len(pd.read_csv(footprints, usecols=['tile'])))
    return {
        'wetland_layer': Path(config['local_storage']['wetlands_cog_path']).name,
        'tile_footprints_file': None if footprints is None else footprints.name,
        'n_tile_footprints': n_tiles,
        'unmapped_code': -1,
        'definition': (
            "unmapped = outside the 2020 COG extent, masked, or reading 0 outside every "
            "GWL_FCS30 2020 source tile footprint (0.1 degree grid; tiles are 5-degree aligned). "
            "Reported as class_unmapped (main_2020, uncertainty_bins, ecoregion summary), "
            "unmapped (sensitivity_2020) and wetland_class -1 (point export); excluded from "
            "totals and fractions. The annual product uses its own coverage (GWL_FCS30D 255, "
            "no tile) under the same column name."
            if footprints is not None else
            "unmapped = outside the 2020 COG extent or masked (tile footprint test disabled)"
        ),
    }


def build_product_entry(
    product: Product, details: Dict[str, Any], started_at: str, finished_at: str
) -> Dict[str, Any]:
    """
    Combine aggregate() details with the GBIF pass stats for one product. A pass whose
    stats still say "running" (in progress, or killed before its final write) or that may
    have mixed two settings is never complete.
    """
    stats = product.load_pass_stats()
    entry: Dict[str, Any] = {
        'aggregation_started_at': started_at,
        'aggregation_finished_at': finished_at,
        **details,
    }
    if stats is None:
        entry['gbif_pass'] = None
        entry['complete'] = False
        return entry
    last_run = stats['runs'][-1] if stats.get('runs') else {}
    pass_status = stats.get('status', last_run.get('status'))
    entry['gbif_pass'] = {
        'status': pass_status,
        'snapshot_date': stats['snapshot_date'],
        'base_filters': stats['base_filters'],
        'uncertainty_cap_m': stats['uncertainty_cap_m'],
        'partitions_available': stats['partitions_available'],
        'max_partitions': stats['max_partitions'],
        'partition_start': stats.get('partition_start', 1),
        'partition_end': stats.get('partition_end', stats['total_partitions']),
        'total_partitions': stats['total_partitions'],
        'coverage': stats['coverage'],
        'mixed_settings_risk': bool(stats.get('mixed_settings_risk')),
        'runs': stats['runs'],
    }
    entry['complete'] = (
        pass_status != 'running'
        and not stats.get('mixed_settings_risk')
        and stats['coverage']['missing_count'] == 0
        and not last_run.get('partitions_failed')
        and stats['max_partitions'] in (None, 0)
        and int(stats.get('partition_start') or 1) == 1
    )
    return entry


def redact_local_paths(value: Any, replacements: List[Tuple[str, str]]) -> Any:
    """
    Recursively replace local absolute path prefixes in manifest values (e.g. the
    repo root, data root, home directory) with placeholders, so committed manifests
    never contain usernames or machine-specific paths.
    """
    if isinstance(value, dict):
        return {key: redact_local_paths(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_local_paths(item, replacements) for item in value]
    if isinstance(value, str):
        for prefix, placeholder in replacements:
            value = value.replace(prefix, placeholder)
    return value


def path_replacements(config: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Local path prefixes to redact, longest first."""
    storage = config['local_storage']
    pairs = {
        str(Path(storage['output_root']).resolve()): '<output_root>',
        str(Path(storage['output_root'])): '<output_root>',
        str(Path(storage['base_dir'])): '<data>',
        str(REPO_ROOT): '<repo>',
        str(Path.home()): '~',
    }
    return sorted(pairs.items(), key=lambda item: len(item[0]), reverse=True)


def update_run_manifest(
    output_dir: Path, common: Dict[str, Any], product_name: str, entry: Dict[str, Any]
) -> Path:
    """
    Merge one product's entry into <output_dir>/run_manifest.json. Entries from
    another GBIF snapshot are discarded. `status` is 'complete' only when every
    product entry is complete (full snapshot, no missing or failed partitions).
    """
    path = output_dir / MANIFEST_FILENAME
    products: Dict[str, Any] = {}
    if path.exists():
        with open(path) as handle:
            previous = json.load(handle)
        if previous.get('gbif', {}).get('snapshot_date') == common['gbif']['snapshot_date']:
            products = previous.get('products', {})
    products[product_name] = entry
    manifest = {
        **common,
        'status': 'complete' if all(item.get('complete') for item in products.values()) else 'incomplete',
        'products': products,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp_path, 'w') as handle:
        json.dump(manifest, handle, indent=2, default=str)
        handle.write("\n")
    os.replace(tmp_path, path)   # atomic: publish never reads a half-written manifest
    return path


def run_output_generation(
    config: Dict[str, Any], config_path: str, product_names: Optional[List[str]] = None
) -> None:
    """Aggregate every enabled product (optionally only `product_names`) and write manifests."""
    behavior = get_output_behavior(config)
    products = get_enabled_products(config, product_names)
    if not products:
        logger.warning("No enabled products with available modules; nothing to aggregate.")
        return
    logger.info(f"Output behavior: {behavior}; products: {', '.join(p.name for p in products)}")
    common = build_common_provenance(config, config_path)
    replacements = path_replacements(config)

    for product in products:
        logger.info("-" * 80)
        logger.info(f"Aggregating {product.name} -> {product.output_dir}")
        started_at = _utc_now()
        details = product.aggregate(behavior)
        entry = redact_local_paths(build_product_entry(product, details, started_at, _utc_now()), replacements)
        manifest_path = update_run_manifest(product.output_dir, common, product.name, entry)
        logger.info(f"[{product.name}] status={details.get('status')}, complete={entry['complete']}; "
                    f"manifest {manifest_path.name} updated")


def main(config_path: str = "config.yaml", product_names: Optional[List[str]] = None) -> None:
    """Aggregate partition intermediates into final output products."""
    config = load_config(config_path)
    setup_logging(config)
    validate_config(config)
    logger.info("=" * 80)
    logger.info("FINAL OUTPUT GENERATION")
    logger.info("=" * 80)
    run_output_generation(config, config_path, product_names)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Aggregate product intermediates into final outputs.")
    parser.add_argument("--config", type=str, default="config.yaml",
                        help="Path to configuration file (default: config.yaml)")
    parser.add_argument("--product", action="append", dest="products", default=None,
                        help="Only aggregate this product (repeatable); default: all enabled")
    args = parser.parse_args()
    main(args.config, args.products)
