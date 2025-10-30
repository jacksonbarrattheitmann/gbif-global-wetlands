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
import psutil
import os

from utils import (
    load_config, setup_logging, get_s3_client,
    get_wetland_tile_list, build_s3_path,
    download_from_s3, upload_to_s3
)


def log_memory_usage():
    """Log current memory usage"""
    process = psutil.Process(os.getpid())
    mem_info = process.memory_info()
    mem_mb = mem_info.rss / 1024 / 1024
    mem_percent = process.memory_percent()

    # Get system memory
    vm = psutil.virtual_memory()
    system_used_gb = vm.used / 1024 / 1024 / 1024
    system_total_gb = vm.total / 1024 / 1024 / 1024
    system_percent = vm.percent

    logger.info(f"Memory - Process: {mem_mb:.1f} MB ({mem_percent:.1f}%), "
               f"System: {system_used_gb:.1f}/{system_total_gb:.1f} GB ({system_percent:.1f}%)")


def partition_exists(tile_s3_key: str, config: Dict[str, Any]) -> bool:
    """
    Check if partition already exists in S3 for this tile

    Args:
        tile_s3_key: Full S3 key to the tile file
        config: Configuration dictionary

    Returns:
        True if partition exists, False otherwise
    """
    tile_name = Path(tile_s3_key).name
    partition_name = Path(tile_name).stem

    bucket = config['s3']['bucket']
    s3_key = f"{config['s3']['wetland_vectors']}wetlands_partitioned/{partition_name}.parquet"

    s3_client = get_s3_client(config['s3']['region'])

    try:
        s3_client.head_object(Bucket=bucket, Key=s3_key)
        return True
    except:
        return False


def vectorize_tile(tile_s3_key: str, config: Dict[str, Any],
                   temp_dir: str, tile_index: int, total_tiles: int) -> gpd.GeoDataFrame:
    """
    Vectorize a single wetland tile

    Args:
        tile_s3_key: Full S3 key to the tile file (e.g., "wetlands_data/folder/tile.tif")
        config: Configuration dictionary
        temp_dir: Temporary directory for downloads
        tile_index: Current tile number (for logging)
        total_tiles: Total number of tiles (for logging)

    Returns:
        GeoDataFrame containing vectorized wetlands
    """
    # Extract just the filename for logging and local storage
    tile_name = Path(tile_s3_key).name
    prefix = f"[Tile {tile_index}/{total_tiles}]"

    logger.info(f"{prefix} Processing: {tile_name}")

    s3_client = get_s3_client(config['s3']['region'])
    bucket = config['s3']['bucket']

    # Download tile to temp directory (using just filename to avoid path issues)
    s3_key = tile_s3_key
    local_path = Path(temp_dir) / tile_name

    try:
        logger.info(f"{prefix} Downloading from S3...")
        download_from_s3(bucket, s3_key, str(local_path), s3_client, verbose=False)
        logger.info(f"{prefix} Download complete")

        # Read raster and vectorize
        with rasterio.open(local_path) as src:
            # Read raster data
            data = src.read(1)
            transform = src.transform
            crs = src.crs

            logger.info(f"{prefix} Tile shape: {data.shape}, CRS: {crs}")

            # Get wetland classes to extract
            wetland_classes = list(config['wetlands']['wetland_classes'].keys())

            # Create mask for wetland pixels only
            mask = np.isin(data, wetland_classes)

            # If no wetland pixels, return None (we don't save empty partitions)
            # During GBIF processing, points that don't intersect with ANY wetland
            # geometry will automatically get wetland_class = 0 (non-wetland)
            if not mask.any():
                logger.info(f"{prefix} No wetland pixels found - this is normal for many tiles")
                # Clean up large arrays before returning
                del data
                del mask
                return None

            logger.info(f"{prefix} Found {mask.sum():,} wetland pixels")

            # Vectorize using rasterio.features.shapes
            logger.info(f"{prefix} Vectorizing raster to polygons...")
            shapes_gen = shapes(data, mask=mask, transform=transform)

            # Convert to list of (geometry, value) tuples
            geometries = []
            values = []

            for geom, value in shapes_gen:
                geometries.append(shape(geom))
                values.append(int(value))

            logger.info(f"{prefix} Created {len(geometries):,} wetland polygons")

            # Create GeoDataFrame
            gdf = gpd.GeoDataFrame(
                {'wetland_class': values},
                geometry=geometries,
                crs=crs
            )

            # Clean up large intermediate data structures
            del data
            del mask
            del geometries
            del values

            # Simplify geometries if configured
            simplify_tolerance = config['wetlands']['vectorization'].get('simplify_tolerance', 0)
            if simplify_tolerance > 0:
                logger.info(f"{prefix} Simplifying geometries with tolerance {simplify_tolerance}")
                gdf['geometry'] = gdf['geometry'].simplify(simplify_tolerance)

            # Ensure CRS is WGS84 (EPSG:4326)
            if gdf.crs != 'EPSG:4326':
                logger.info(f"{prefix} Reprojecting from {gdf.crs} to EPSG:4326")
                gdf = gdf.to_crs('EPSG:4326')

            # Add tile name for tracking
            gdf['tile_name'] = tile_name

            logger.info(f"{prefix} Vectorization complete: {len(gdf):,} features")

            return gdf

    except Exception as e:
        logger.error(f"{prefix} Error: {str(e)}")
        raise

    finally:
        # Clean up local file
        if local_path.exists():
            local_path.unlink()


def vectorize_tile_wrapper(args):
    """Wrapper for multiprocessing"""
    tile_s3_key, config, temp_dir, tile_index, total_tiles = args

    tile_name = Path(tile_s3_key).name
    prefix = f"[Tile {tile_index}/{total_tiles}]"

    # Check if partition already exists
    if partition_exists(tile_s3_key, config):
        logger.info(f"{prefix} SKIPPED - partition already exists")
        return "SKIPPED"

    try:
        return vectorize_tile(tile_s3_key, config, temp_dir, tile_index, total_tiles)
    except Exception as e:
        logger.error(f"{prefix} FAILED - {str(e)}")
        return None


def save_tile_partition(gdf: gpd.GeoDataFrame,
                        tile_s3_key: str,
                        config: Dict[str, Any],
                        tile_index: int,
                        total_tiles: int) -> str:
    """
    Save a single vectorized tile as a partition in S3

    Args:
        gdf: GeoDataFrame containing vectorized wetlands from one tile (or None if no wetlands)
        tile_s3_key: Original S3 key of the tile
        config: Configuration dictionary
        tile_index: Current tile number (for logging)
        total_tiles: Total number of tiles (for logging)

    Returns:
        S3 path to saved partition, or None if no data to save
    """
    prefix = f"[Tile {tile_index}/{total_tiles}]"

    # Handle None or empty GeoDataFrame (tiles with no wetlands)
    if gdf is None:
        logger.info(f"{prefix} No wetland data - skipping save (this is normal)")
        return None

    if len(gdf) == 0:
        logger.warning(f"{prefix} Empty GeoDataFrame - skipping save")
        return None

    tile_name = Path(tile_s3_key).name
    # Remove .tif extension and use as partition name
    partition_name = Path(tile_name).stem

    logger.info(f"{prefix} Saving {len(gdf):,} features to S3...")

    # Optimize geometries if configured
    if config['performance'].get('optimize_vector_geometries', True):
        # Remove invalid geometries
        invalid_mask = ~gdf.geometry.is_valid
        if invalid_mask.any():
            logger.warning(f"{prefix} Found {invalid_mask.sum()} invalid geometries, fixing")
            gdf.loc[invalid_mask, 'geometry'] = gdf.loc[invalid_mask, 'geometry'].buffer(0)

        # Remove empty geometries
        gdf = gdf[~gdf.geometry.is_empty]

        # Check if filtering removed all geometries
        if len(gdf) == 0:
            logger.warning(f"{prefix} All geometries were empty after optimization - skipping save")
            return None

    # Save to temporary file then upload to S3
    with tempfile.NamedTemporaryFile(suffix='.parquet', delete=False) as tmp:
        temp_path = tmp.name

    try:
        logger.info(f"{prefix} Writing to local geoparquet...")
        # GeoPandas automatically writes in GeoParquet format with default settings
        gdf.to_parquet(temp_path)

        # Upload to S3 in partitioned structure
        bucket = config['s3']['bucket']
        # Save to wetlands_data/vectors/wetlands_partitioned/tile_name.parquet
        s3_key = f"{config['s3']['wetland_vectors']}wetlands_partitioned/{partition_name}.parquet"

        logger.info(f"{prefix} Uploading to S3...")
        s3_client = get_s3_client(config['s3']['region'])
        upload_to_s3(temp_path, bucket, s3_key, s3_client, verbose=False)

        s3_path = build_s3_path(bucket, s3_key)
        logger.info(f"{prefix} Save complete: {s3_path}")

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
        n_workers = config['processing']['vectorization']['parallel_workers']
        logger.info(f"Using {n_workers} parallel workers")

        total_tiles = len(tile_list)
        logger.info(f"Total tiles to process: {total_tiles}")

        # Prepare arguments for parallel processing with tile indices
        args_list = [(tile, config, temp_dir, i+1, total_tiles)
                     for i, tile in enumerate(tile_list)]

        # Track statistics
        tiles_processed = 0
        tiles_skipped = 0
        tiles_with_data = 0
        tiles_no_data = 0
        total_features = 0
        saved_partitions = []

        with ProcessPoolExecutor(max_workers=n_workers) as executor:
            # Submit all tasks
            future_to_tile = {
                executor.submit(vectorize_tile_wrapper, args): args
                for args in args_list
            }

            # Process results as they complete
            for future in as_completed(future_to_tile):
                tile_s3_key, _, _, tile_index, _ = future_to_tile[future]
                tiles_processed += 1

                # Initialize gdf to None for clean state each iteration
                gdf = None

                try:
                    result = future.result()

                    # Remove completed future from dict to free memory immediately
                    del future_to_tile[future]

                    # Handle skipped tiles (partition already exists)
                    if isinstance(result, str) and result == "SKIPPED":
                        tiles_skipped += 1
                        del result  # Clean up immediately
                        logger.info(f"Progress: {tiles_processed}/{total_tiles} tiles processed "
                                  f"({tiles_skipped} skipped, {tiles_with_data} with data, "
                                  f"{tiles_no_data} without data)")
                        log_memory_usage()
                        continue

                    # Handle tiles with no wetland data (result is None)
                    if result is None:
                        tiles_no_data += 1
                        del result  # Clean up immediately
                        logger.info(f"Progress: {tiles_processed}/{total_tiles} tiles processed "
                                  f"({tiles_skipped} skipped, {tiles_with_data} with data, "
                                  f"{tiles_no_data} without data)")
                        log_memory_usage()
                        continue

                    # Handle tiles with wetland data (result is GeoDataFrame)
                    gdf = result
                    del result  # Transfer ownership to gdf, clean up result variable

                    # Double-check we have data (defensive programming)
                    if len(gdf) > 0:
                        tiles_with_data += 1
                        total_features += len(gdf)

                        # Save partition to S3 and clear from memory
                        partition_path = save_tile_partition(
                            gdf, tile_s3_key, config, tile_index, total_tiles
                        )
                        if partition_path:
                            saved_partitions.append(partition_path)

                        # Explicitly delete gdf to free memory
                        del gdf

                        logger.info(f"Progress: {tiles_processed}/{total_tiles} tiles processed "
                                  f"({tiles_skipped} skipped, {tiles_with_data} with data, "
                                  f"{tiles_no_data} without data, {total_features} features)")
                        log_memory_usage()
                    else:
                        # Empty GeoDataFrame (shouldn't happen with our logic, but handle it)
                        tiles_no_data += 1
                        logger.warning(f"Tile returned empty GeoDataFrame instead of None")

                        # Explicitly delete gdf to free memory
                        del gdf

                        logger.info(f"Progress: {tiles_processed}/{total_tiles} tiles processed "
                                  f"({tiles_skipped} skipped, {tiles_with_data} with data, "
                                  f"{tiles_no_data} without data)")
                        log_memory_usage()

                except Exception as e:
                    logger.error(f"Error processing tile {tile_index}: {str(e)}")
                    import traceback
                    logger.error(traceback.format_exc())

                    # Clean up gdf if it was created before the exception
                    if gdf is not None:
                        del gdf
                        gdf = None

                    # Clean up result if it exists
                    if 'result' in locals():
                        del result

                    # Remove failed future from dict
                    if future in future_to_tile:
                        del future_to_tile[future]

        logger.info("=" * 80)
        logger.info("VECTORIZATION COMPLETE")
        logger.info("=" * 80)
        logger.info(f"Total tiles processed: {tiles_processed}/{total_tiles}")
        logger.info(f"  - Skipped (already existed): {tiles_skipped}")
        logger.info(f"  - Newly processed with data: {tiles_with_data}")
        logger.info(f"  - Newly processed without data: {tiles_no_data}")
        logger.info(f"Total features saved (this run): {total_features}")
        logger.info(f"Partitions saved to: s3://{config['s3']['bucket']}/"
                   f"{config['s3']['wetland_vectors']}wetlands_partitioned/")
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
