"""
Wetland Tile Vectorization Script

This script processes wetland GeoTIFF tiles and converts them to vector format,
keeping only wetland classes (180-187).
"""

import argparse
import pandas as pd
import rasterio
from rasterio.features import shapes
import geopandas as gpd
from shapely.geometry import shape
import numpy as np
from pathlib import Path
from typing import Dict, Any, List
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from loguru import logger
import sys

from utils import (
    load_config, setup_logging, get_s3_client,
    get_wetland_tile_list, build_s3_path,
    download_from_s3, upload_to_s3
)


def vectorize_tile(tile_s3_key: str, config: Dict[str, Any],
                   temp_dir: str) -> gpd.GeoDataFrame:
    """
    Vectorize a single wetland tile

    Args:
        tile_s3_key: Full S3 key to the tile file (e.g., "wetlands_data/folder/tile.tif")
        config: Configuration dictionary
        temp_dir: Temporary directory for downloads

    Returns:
        GeoDataFrame containing vectorized wetlands
    """
    # Extract just the filename for logging and local storage
    tile_name = Path(tile_s3_key).name
    logger.info(f"Processing tile: {tile_name} (from {tile_s3_key})")

    s3_client = get_s3_client(config['s3']['region'])
    bucket = config['s3']['bucket']

    # Download tile to temp directory (using just filename to avoid path issues)
    s3_key = tile_s3_key
    local_path = Path(temp_dir) / tile_name

    try:
        download_from_s3(bucket, s3_key, str(local_path), s3_client)

        # Read raster and vectorize
        with rasterio.open(local_path) as src:
            # Read raster data
            data = src.read(1)
            transform = src.transform
            crs = src.crs

            logger.info(f"Tile shape: {data.shape}, CRS: {crs}")

            # Get wetland classes to extract
            wetland_classes = list(config['wetlands']['wetland_classes'].keys())

            # Create mask for wetland pixels only
            mask = np.isin(data, wetland_classes)

            if not mask.any():
                logger.warning(f"No wetland pixels found in {tile_name}")
                return gpd.GeoDataFrame()

            logger.info(f"Found {mask.sum()} wetland pixels in {tile_name}")

            # Vectorize using rasterio.features.shapes
            shapes_gen = shapes(data, mask=mask, transform=transform)

            # Convert to list of (geometry, value) tuples
            geometries = []
            values = []

            for geom, value in shapes_gen:
                geometries.append(shape(geom))
                values.append(int(value))

            logger.info(f"Created {len(geometries)} wetland polygons")

            # Create GeoDataFrame
            gdf = gpd.GeoDataFrame(
                {'wetland_class': values},
                geometry=geometries,
                crs=crs
            )

            # Simplify geometries if configured
            simplify_tolerance = config['wetlands']['vectorization'].get('simplify_tolerance', 0)
            if simplify_tolerance > 0:
                logger.info(f"Simplifying geometries with tolerance {simplify_tolerance}")
                gdf['geometry'] = gdf['geometry'].simplify(simplify_tolerance)

            # Ensure CRS is WGS84 (EPSG:4326)
            if gdf.crs != 'EPSG:4326':
                logger.info(f"Reprojecting from {gdf.crs} to EPSG:4326")
                gdf = gdf.to_crs('EPSG:4326')

            # Add tile name for tracking
            gdf['tile_name'] = tile_name

            logger.info(f"Successfully vectorized {tile_name}: {len(gdf)} features")

            return gdf

    except Exception as e:
        logger.error(f"Error processing {tile_name}: {str(e)}")
        raise

    finally:
        # Clean up local file
        if local_path.exists():
            local_path.unlink()


def vectorize_tile_wrapper(args):
    """Wrapper for multiprocessing"""
    tile_name, config, temp_dir = args
    try:
        return vectorize_tile(tile_name, config, temp_dir)
    except Exception as e:
        logger.error(f"Failed to process {tile_name}: {str(e)}")
        return gpd.GeoDataFrame()


def merge_and_save_vectors(gdfs: List[gpd.GeoDataFrame],
                           config: Dict[str, Any],
                           output_name: str = "wetlands_merged.parquet") -> str:
    """
    Merge all vectorized tiles and save to S3

    Args:
        gdfs: List of GeoDataFrames to merge
        config: Configuration dictionary
        output_name: Output file name

    Returns:
        S3 path to saved file
    """
    logger.info(f"Merging {len(gdfs)} GeoDataFrames")

    # Filter out empty GeoDataFrames
    gdfs = [gdf for gdf in gdfs if len(gdf) > 0]

    if not gdfs:
        raise ValueError("No wetland data to merge!")

    # Concatenate all GeoDataFrames
    merged_gdf = gpd.GeoDataFrame(
        pd.concat(gdfs, ignore_index=True),
        crs=gdfs[0].crs
    )

    logger.info(f"Merged GeoDataFrame: {len(merged_gdf)} total features")
    logger.info(f"Wetland class distribution:\n{merged_gdf['wetland_class'].value_counts()}")

    # Optimize geometries if configured
    if config['performance'].get('optimize_vector_geometries', True):
        logger.info("Optimizing geometries...")

        # Remove invalid geometries
        invalid_mask = ~merged_gdf.geometry.is_valid
        if invalid_mask.any():
            logger.warning(f"Found {invalid_mask.sum()} invalid geometries, attempting to fix")
            merged_gdf.loc[invalid_mask, 'geometry'] = merged_gdf.loc[invalid_mask, 'geometry'].buffer(0)

        # Remove empty geometries
        merged_gdf = merged_gdf[~merged_gdf.geometry.is_empty]

    # Save to temporary file then upload to S3
    with tempfile.NamedTemporaryFile(suffix='.parquet', delete=False) as tmp:
        temp_path = tmp.name

    try:
        logger.info(f"Saving merged vectors to {temp_path}")
        merged_gdf.to_parquet(temp_path)

        # Upload to S3
        bucket = config['s3']['bucket']
        s3_key = f"{config['s3']['wetland_vectors']}{output_name}"

        s3_client = get_s3_client(config['s3']['region'])
        upload_to_s3(temp_path, bucket, s3_key, s3_client)

        s3_path = build_s3_path(bucket, s3_key)
        logger.info(f"Saved merged vectors to {s3_path}")

        return s3_path

    finally:
        # Clean up temp file
        Path(temp_path).unlink(missing_ok=True)


def main(config_path: str = "config.yaml"):
    """
    Main function to orchestrate wetland vectorization

    Args:
        config_path: Path to configuration file
    """
    # Load configuration
    config = load_config(config_path)
    setup_logging(config)

    logger.info("=" * 80)
    logger.info("WETLAND VECTORIZATION PIPELINE")
    logger.info("=" * 80)

    # Get list of tiles to process
    tile_list = get_wetland_tile_list(config)
    logger.info(f"Processing {len(tile_list)} tiles")

    if not tile_list:
        logger.error("No tiles to process!")
        sys.exit(1)

    # Create temporary directory for downloads
    temp_dir = tempfile.mkdtemp(prefix="wetlands_")
    logger.info(f"Using temporary directory: {temp_dir}")

    try:
        # Process tiles in parallel
        n_workers = config['processing']['parallel_workers']
        logger.info(f"Using {n_workers} parallel workers")

        # Prepare arguments for parallel processing
        args_list = [(tile, config, temp_dir) for tile in tile_list]

        gdfs = []

        with ProcessPoolExecutor(max_workers=n_workers) as executor:
            futures = [executor.submit(vectorize_tile_wrapper, args) for args in args_list]

            for future in as_completed(futures):
                gdf = future.result()
                if len(gdf) > 0:
                    gdfs.append(gdf)

        logger.info(f"Completed vectorization of {len(gdfs)} tiles")

        # Merge and save vectors
        output_path = merge_and_save_vectors(gdfs, config)

        logger.info("=" * 80)
        logger.info(f"VECTORIZATION COMPLETE: {output_path}")
        logger.info("=" * 80)

    finally:
        # Clean up temp directory
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    import pandas as pd  # Import here to avoid issues in multiprocessing

    parser = argparse.ArgumentParser(description="Vectorize wetland GeoTIFF tiles")
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file"
    )
    args = parser.parse_args()

    main(args.config)
