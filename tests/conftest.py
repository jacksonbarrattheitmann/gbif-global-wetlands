"""Shared fixtures: synthetic rasters, GBIF frames and a tmp-path config."""

import copy
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.transform import from_origin

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from utils import load_config  # noqa: E402

# Synthetic grids (1-degree pixels, EPSG:4326).
# Wetland layer: lon 0..10, lat 0..10. Ecoregion layer: lon -5..15, lat -5..15.
WETLAND_ORIGIN = (0.0, 10.0)
ECO_ORIGIN = (-5.0, 15.0)


def write_raster(path: Path, array: np.ndarray, origin: tuple, nodata: Optional[float] = None) -> Path:
    """Write a single-band 1-degree GeoTIFF with the given top-left origin."""
    profile = {
        'driver': 'GTiff', 'height': array.shape[0], 'width': array.shape[1], 'count': 1,
        'dtype': array.dtype.name, 'crs': 'EPSG:4326',
        'transform': from_origin(origin[0], origin[1], 1.0, 1.0),
    }
    if nodata is not None:
        profile['nodata'] = nodata
    with rasterio.open(path, 'w', **profile) as dst:
        dst.write(array, 1)
    return path


def wetland_value(lon: float, lat: float) -> int:
    """Class of the synthetic wetland raster at a point inside 0..10."""
    col = int(np.floor(lon))
    return 180 + (col % 8) if col >= 5 else 0


@pytest.fixture
def rasters(tmp_path: Path) -> Dict[str, Path]:
    """Wetland (uint8, no nodata), ecoregion (uint16, no nodata) and proximity (nodata 255) rasters."""
    wet = np.zeros((10, 10), dtype=np.uint8)
    for col in range(5, 10):
        wet[:, col] = 180 + (col % 8)
    eco = np.full((20, 20), 7, dtype=np.uint16)
    eco[:, 10:] = 9                     # lon >= 5 -> ecoregion 9
    prox = np.full((10, 10), 255, dtype=np.uint8)
    prox[:, 5:] = 0                     # wetland pixels
    prox[:, 4] = 1
    prox[:, 2] = 3                      # lon 2..3 -> distance 3; lon 3..4 stays nodata
    return {
        'wetland': write_raster(tmp_path / "wetland.tif", wet, WETLAND_ORIGIN),
        'ecoregion': write_raster(tmp_path / "eco.tif", eco, ECO_ORIGIN),
        'proximity': write_raster(tmp_path / "prox.tif", prox, WETLAND_ORIGIN, nodata=255),
    }


def write_footprints(path: Path, tiles: list) -> Path:
    """Tile footprint CSV (D14) for (minx, miny) 5-degree tiles."""
    rows = [f"T{i},{x},{y},{x + 5},{y + 5}" for i, (x, y) in enumerate(tiles)]
    path.write_text("tile,minx,miny,maxx,maxy\n" + "\n".join(rows) + "\n")
    return path


@pytest.fixture
def base_config() -> Dict[str, Any]:
    """The repository config.yaml, loaded as the pipeline would."""
    return load_config(str(REPO_ROOT / "config.yaml"))


@pytest.fixture
def config(base_config: Dict[str, Any], rasters: Dict[str, Path], tmp_path: Path) -> Dict[str, Any]:
    """Repo config pointed at tmp paths, with core products only and 2 workers."""
    cfg = copy.deepcopy(base_config)
    storage = cfg['local_storage']
    storage.update({
        'wetlands_cog_path': str(rasters['wetland']),
        'ecoregion_cog_path': str(rasters['ecoregion']),
        'wetland_sensitivity_proximity_cog_path': str(rasters['proximity']),
        'output_root': str(tmp_path / "outputs"),
        'intermediate_dir': str(tmp_path / "intermediate"),
        'log_dir': str(tmp_path / "logs"),
    })
    # D14: synthetic tile footprints cover the whole synthetic wetland raster (lon/lat 0..10).
    cfg['wetlands']['tile_footprints_csv'] = str(
        write_footprints(tmp_path / "footprints.csv", [(0, 0), (0, 5), (5, 0), (5, 5)])
    )
    cfg['ecoregion']['coastal_fill_pixels'] = 0   # D15 off: sample the synthetic raster directly
    cfg['products']['annual_gwl_fcs30d']['enabled'] = False
    cfg['products']['ecoregion_point_export']['enabled'] = False
    cfg['products']['ecoregion_point_export']['ecoregions'] = [9]
    cfg['processing']['gbif_pass'].update(parallel_workers=2, max_tasks_per_worker=None, start_method='fork')
    cfg['logging']['log_to_file'] = False
    return cfg


def gbif_frame(rows: list) -> pd.DataFrame:
    """Build a GBIF-like frame; each row dict overrides a valid default record."""
    default = {
        'species': 'Anas superciliosa', 'kingdom': 'Animalia', 'taxonrank': 'SPECIES',
        'basisofrecord': 'HUMAN_OBSERVATION', 'decimallatitude': 5.5, 'decimallongitude': 6.5,
        'coordinateuncertaintyinmeters': 10.0, 'year': 2010,
    }
    return pd.DataFrame([{**default, **row} for row in rows])
