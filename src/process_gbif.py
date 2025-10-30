"""
GBIF Data Processing and Spatial Intersection Script

This script reads GBIF occurrence data, applies filters, and performs
spatial intersection with wetland vectors to assign wetland classes.
"""

import argparse
import pandas as pd
import geopandas as gpd
from shapely.geometry import Point
from pathlib import Path
from typing import Dict, Any, List
from loguru import logger
import sys
import psutil
import os
import boto3
from botocore import UNSIGNED
from botocore.config import Config
import tempfile
import gc

from utils import (
    load_config, setup_logging, get_s3_client, list_s3_files,
    build_s3_path, get_s3_filesystem, upload_to_s3
)


def log_memory_usage(prefix: str = ""):
    """Log current memory usage"""
    process = psutil.Process(os.getpid())
    mem_info = process.memory_info()
    mem_mb = mem_info.rss / 1024 / 1024
    mem_percent = process.memory_percent()

    vm = psutil.virtual_memory()
    system_used_gb = vm.used / 1024 / 1024 / 1024
    system_total_gb = vm.total / 1024 / 1024 / 1024
    system_percent = vm.percent

    log_msg = f"Memory - Process: {mem_mb:.1f} MB ({mem_percent:.1f}%), "  \
              f"System: {system_used_gb:.1f}/{system_total_gb:.1f} GB ({system_percent:.1f}%)"

    if prefix:
        log_msg = f"{prefix} {log_msg}"

    logger.info(log_msg)


def partition_output_exists(partition_num: int, total_partitions: int, config: Dict[str, Any]) -> bool:
    """
    Check if output partition already exists in S3

    Args:
        partition_num: Partition number
        total_partitions: Total number of partitions
        config: Configuration dictionary

    Returns:
        True if partition output exists, False otherwise
    """
    bucket = config['s3']['bucket']
    s3_key = f"{config['s3']['intermediate']}partitions/partition_{partition_num:04d}.parquet"

    s3_client = get_s3_client(config['s3']['region'])

    try:
        s3_client.head_object(Bucket=bucket, Key=s3_key)
        return True
    except:
        return False


def load_wetland_vectors(config: Dict[str, Any]) -> gpd.GeoDataFrame:
    """
    Load vectorized wetland data from S3 partitioned parquet

    Args:
        config: Configuration dictionary

    Returns:
        GeoDataFrame containing wetland vectors
    """
    bucket = config['s3']['bucket']
    # Updated to read from partitioned directory
    vector_dir = f"{config['s3']['wetland_vectors']}wetlands_partitioned/"

    logger.info(f"Loading wetland vectors from partitioned directory: s3://{bucket}/{vector_dir}")

    # Use s3fs to read from S3
    fs = get_s3_filesystem(config['s3']['region'])

    try:
        # List all parquet files in the directory
        logger.info(f"Listing parquet files in directory...")

        # Get list of all parquet files
        s3_client = get_s3_client(config['s3']['region'])
        from utils import list_s3_files
        parquet_files = list_s3_files(bucket, vector_dir, suffix='.parquet', s3_client=s3_client)

        logger.info(f"Found {len(parquet_files)} parquet files")

        if not parquet_files:
            raise ValueError(f"No parquet files found in s3://{bucket}/{vector_dir}")

        # Read all parquet files and concatenate
        gdfs = []
        for i, parquet_file in enumerate(parquet_files, 1):
            s3_path = f"s3://{bucket}/{parquet_file}"
            logger.info(f"Reading partition {i}/{len(parquet_files)}: {parquet_file}")
            gdf_part = gpd.read_parquet(s3_path, filesystem=fs)
            gdfs.append(gdf_part)

        # Concatenate all partitions
        logger.info("Concatenating all partitions...")
        gdf = gpd.GeoDataFrame(pd.concat(gdfs, ignore_index=True))

        logger.info(f"Loaded {len(gdf):,} wetland features from {len(parquet_files)} partitions")
        logger.info(f"Wetland CRS: {gdf.crs}")

        # Ensure CRS is WGS84
        if gdf.crs != 'EPSG:4326':
            logger.info(f"Reprojecting wetlands from {gdf.crs} to EPSG:4326")
            gdf = gdf.to_crs('EPSG:4326')

        # Create spatial index for efficient queries
        if config['performance'].get('use_spatial_index', True):
            logger.info("Creating spatial index for wetland vectors")
            gdf.sindex  # This creates the spatial index

        return gdf

    except Exception as e:
        logger.error(f"Failed to load wetland vectors: {str(e)}")
        raise


def filter_gbif_partition(df: pd.DataFrame, config: Dict[str, Any],
                          wetland_bounds: tuple, prefix: str = "") -> pd.DataFrame:
    """
    Apply filters to a GBIF partition

    Args:
        df: GBIF data partition
        config: Configuration dictionary
        wetland_bounds: Bounding box (min_lon, min_lat, max_lon, max_lat) with buffer
        prefix: Logging prefix

    Returns:
        Filtered DataFrame
    """
    initial_count = len(df)

    filters = config['gbif']['filters']

    # First: spatial filter (most selective, reduces data early)
    min_lon, min_lat, max_lon, max_lat = wetland_bounds
    df = df[
        (df['decimallatitude'] >= min_lat) &
        (df['decimallatitude'] <= max_lat) &
        (df['decimallongitude'] >= min_lon) &
        (df['decimallongitude'] <= max_lon)
    ]

    if len(df) == 0:
        logger.info(f"{prefix} No records in wetland region - skipping")
        return df

    # Filter by year
    if 'year' in df.columns:
        df = df[
            (df['year'] >= filters['year_min']) &
            (df['year'] <= filters['year_max'])
        ]

    # Filter by kingdom
    if 'kingdom' in df.columns:
        df = df[df['kingdom'].isin(filters['kingdoms'])]

    # Exclude basis of record
    if 'basisofrecord' in df.columns:
        df = df[~df['basisofrecord'].isin(filters['exclude_basis_of_record'])]

    # Filter by taxon rank
    if 'taxonrank' in df.columns and filters.get('taxon_rank'):
        df = df[df['taxonrank'] == filters['taxon_rank']]

    # Require valid coordinates
    if filters.get('require_coordinates', True):
        df = df[
            df['decimallatitude'].notna() &
            df['decimallongitude'].notna() &
            (df['decimallatitude'].between(-90, 90)) &
            (df['decimallongitude'].between(-180, 180))
        ]

    # Require species name
    if 'species' in df.columns:
        df = df[df['species'].notna()]

    filtered_count = len(df)

    if initial_count > 0:
        pct = (filtered_count / initial_count * 100) if initial_count > 0 else 0
        logger.info(f"{prefix} Filtered {initial_count:,} → {filtered_count:,} records ({pct:.1f}%)")

    return df


def create_geodataframe_from_gbif(df: pd.DataFrame) -> gpd.GeoDataFrame:
    """
    Convert GBIF DataFrame to GeoDataFrame with Point geometries

    Args:
        df: GBIF DataFrame with decimallatitude/decimallongitude

    Returns:
        GeoDataFrame
    """
    geometry = [Point(xy) for xy in zip(df['decimallongitude'], df['decimallatitude'])]

    gdf = gpd.GeoDataFrame(df, geometry=geometry, crs='EPSG:4326')

    return gdf


def spatial_join_with_wetlands(gbif_gdf: gpd.GeoDataFrame,
                               wetland_gdf: gpd.GeoDataFrame,
                               config: Dict[str, Any]) -> pd.DataFrame:
    """
    Perform spatial join between GBIF points and wetland polygons

    Args:
        gbif_gdf: GeoDataFrame of GBIF points
        wetland_gdf: GeoDataFrame of wetland polygons
        config: Configuration dictionary

    Returns:
        DataFrame with wetland_class assigned
    """
    predicate = config['processing']['gbif_processing']['spatial_join_predicate']

    logger.debug(f"Performing spatial join with {len(gbif_gdf)} GBIF points "
                f"and {len(wetland_gdf)} wetland features")

    # Perform spatial join
    joined = gpd.sjoin(
        gbif_gdf,
        wetland_gdf[['wetland_class', 'geometry']],
        how='left',
        predicate=predicate
    )

    # Fill NaN wetland_class with 0 (non-wetland)
    joined['wetland_class'] = joined['wetland_class'].fillna(0).astype(int)

    # Drop geometry and index columns from join
    result = pd.DataFrame(joined.drop(columns=['geometry', 'index_right']))

    logger.debug(f"Spatial join complete: {(result['wetland_class'] > 0).sum()} "
                f"wetland observations, {(result['wetland_class'] == 0).sum()} non-wetland")

    return result


def get_gbif_partition_files(config: Dict[str, Any]) -> List[str]:
    """
    Get list of all GBIF partition files

    Args:
        config: Configuration dictionary

    Returns:
        List of S3 keys to GBIF partition files
    """
    gbif_bucket = config['gbif']['bucket']
    gbif_path = config['gbif']['base_path']

    # Ensure path ends with / for partitioned dataset
    if not gbif_path.endswith('/'):
        gbif_path = gbif_path + '/'

    logger.info(f"Listing GBIF partition files from s3://{gbif_bucket}/{gbif_path}")

    # GBIF partitions are files like: occurrence/2023-01-01/occurrence.parquet/000000, 000001, etc.
    # No file extension, just 6-digit numbers
    s3_client = boto3.client('s3', config=Config(signature_version=UNSIGNED))

    paginator = s3_client.get_paginator('list_objects_v2')
    pages = paginator.paginate(Bucket=gbif_bucket, Prefix=gbif_path)

    partition_files = []
    for page in pages:
        if 'Contents' not in page:
            continue
        for obj in page['Contents']:
            key = obj['Key']
            # Skip directories and metadata files
            if key.endswith('/') or '_metadata' in key or '_common_metadata' in key:
                continue
            # Only include actual data files (not empty, looks like a partition file)
            if obj['Size'] > 0:
                partition_files.append(key)

    # Sort partition files to process in order
    partition_files.sort()

    logger.info(f"Found {len(partition_files)} GBIF partition files")
    if partition_files:
        logger.info(f"First partition: {partition_files[0]}")
        logger.info(f"Last partition: {partition_files[-1]}")

    return partition_files


def process_gbif_partitions(config: Dict[str, Any],
                            wetland_gdf: gpd.GeoDataFrame) -> str:
    """
    Process GBIF data by iterating through native partitions

    Args:
        config: Configuration dictionary
        wetland_gdf: GeoDataFrame of wetland vectors

    Returns:
        Path to intermediate output directory in S3
    """
    logger.info("=" * 80)
    logger.info("Processing GBIF partitions with wetland intersection")
    logger.info("=" * 80)

    # Get wetland bounding box for spatial filtering
    logger.info("Calculating wetland bounding box...")
    bounds = wetland_gdf.total_bounds  # [minx, miny, maxx, maxy]
    min_lon, min_lat, max_lon, max_lat = bounds

    # Add buffer to account for coordinate uncertainty
    buffer = 0.5
    wetland_bounds = (min_lon - buffer, min_lat - buffer, max_lon + buffer, max_lat + buffer)
    logger.info(f"Wetland bounding box: ({wetland_bounds[1]:.2f}, {wetland_bounds[0]:.2f}) to "
               f"({wetland_bounds[3]:.2f}, {wetland_bounds[2]:.2f})")

    # Get list of all GBIF partition files
    partition_files = get_gbif_partition_files(config)
    total_partitions = len(partition_files)

    # Get columns to read
    columns = config['gbif']['columns']

    # Output configuration
    output_bucket = config['s3']['bucket']
    output_dir = f"{config['s3']['intermediate']}partitions/"

    # Statistics
    partitions_processed = 0
    partitions_skipped = 0
    partitions_no_data = 0
    total_records = 0
    total_wetland_records = 0

    gbif_bucket = config['gbif']['bucket']

    logger.info(f"Processing {total_partitions} GBIF partitions...")
    logger.info("")

    # Process each partition
    for partition_idx, partition_file in enumerate(partition_files, 1):
        prefix = f"[Partition {partition_idx}/{total_partitions}]"
        partition_num = partition_idx

        # Check if already processed
        if partition_output_exists(partition_num, total_partitions, config):
            partitions_skipped += 1
            partitions_processed += 1
            logger.info(f"{prefix} SKIPPED - output already exists")
            log_memory_usage(prefix)
            continue

        try:
            # Read partition from S3
            logger.info(f"{prefix} Reading from S3: {partition_file}")
            s3_path = f"s3://{gbif_bucket}/{partition_file}"

            df = pd.read_parquet(
                s3_path,
                columns=columns,
                engine='pyarrow',
                storage_options={'anon': True}
            )

            logger.info(f"{prefix} Loaded {len(df):,} records")

            # Filter data
            df_filtered = filter_gbif_partition(df, config, wetland_bounds, prefix)

            # Clear original df from memory
            del df

            # Check if we have any data after filtering
            if len(df_filtered) == 0:
                partitions_no_data += 1
                partitions_processed += 1
                del df_filtered
                gc.collect()
                logger.info(f"{prefix} No data after filtering")
                log_memory_usage(prefix)
                continue

            # Convert to GeoDataFrame
            logger.info(f"{prefix} Creating geometries...")
            gdf = create_geodataframe_from_gbif(df_filtered)

            # Clear df_filtered from memory
            del df_filtered

            # Spatial join with wetlands
            logger.info(f"{prefix} Performing spatial join with wetlands...")
            df_result = spatial_join_with_wetlands(gdf, wetland_gdf, config)

            # Clear gdf from memory
            del gdf

            # Update statistics
            partition_wetland_count = (df_result['wetland_class'] > 0).sum()
            total_records += len(df_result)
            total_wetland_records += partition_wetland_count

            logger.info(f"{prefix} Processed {len(df_result):,} records, "
                       f"{partition_wetland_count:,} in wetlands")

            # Save partition output via temp file (memory efficient)
            output_key = f"{output_dir}partition_{partition_num:04d}.parquet"
            output_s3_path = build_s3_path(output_bucket, output_key)

            with tempfile.NamedTemporaryFile(suffix='.parquet', delete=False) as tmp:
                temp_path = tmp.name

            try:
                logger.info(f"{prefix} Writing to local parquet...")
                df_result.to_parquet(temp_path)

                logger.info(f"{prefix} Uploading to S3...")
                s3_client = get_s3_client(config['s3']['region'])
                upload_to_s3(temp_path, output_bucket, output_key, s3_client, verbose=False)

                logger.info(f"{prefix} Complete! Saved to {output_s3_path}")

            finally:
                # Clean up temp file
                Path(temp_path).unlink(missing_ok=True)

            # Clear result from memory
            del df_result

            # Force garbage collection to free memory immediately
            gc.collect()

            partitions_processed += 1

            logger.info(f"Progress: {partitions_processed}/{total_partitions} partitions "
                       f"({partitions_skipped} skipped, {partitions_no_data} no data, "
                       f"{total_records:,} total records, {total_wetland_records:,} in wetlands)")
            log_memory_usage(prefix)

        except Exception as e:
            logger.error(f"{prefix} ERROR: {str(e)}")
            import traceback
            logger.error(traceback.format_exc())

            # Clean up any data that might be in memory
            if 'df' in locals():
                del df
            if 'df_filtered' in locals():
                del df_filtered
            if 'gdf' in locals():
                del gdf
            if 'df_result' in locals():
                del df_result

            # Force garbage collection after error
            gc.collect()

            # Continue with next partition rather than failing entirely
            continue

    # Final summary
    logger.info("=" * 80)
    logger.info("GBIF PARTITION PROCESSING COMPLETE")
    logger.info("=" * 80)
    logger.info(f"Total partitions: {total_partitions}")
    logger.info(f"  - Processed: {partitions_processed - partitions_skipped - partitions_no_data}")
    logger.info(f"  - Skipped (already existed): {partitions_skipped}")
    logger.info(f"  - No data after filtering: {partitions_no_data}")
    logger.info(f"Total records processed: {total_records:,}")
    logger.info(f"Records in wetlands: {total_wetland_records:,}")
    logger.info(f"Records in non-wetlands: {(total_records - total_wetland_records):,}")
    logger.info(f"Output directory: s3://{output_bucket}/{output_dir}")
    logger.info("=" * 80)

    return build_s3_path(output_bucket, output_dir)


def main(config_path: str = "config.yaml"):
    """
    Main function to orchestrate GBIF processing

    Args:
        config_path: Path to configuration file
    """
    # Load configuration
    config = load_config(config_path)
    setup_logging(config)

    logger.info("=" * 80)
    logger.info("GBIF DATA PROCESSING AND SPATIAL INTERSECTION")
    logger.info("=" * 80)

    # Load wetland vectors
    wetland_gdf = load_wetland_vectors(config)

    # Process GBIF data
    output_path = process_gbif_partitions(config, wetland_gdf)

    logger.info("=" * 80)
    logger.info(f"GBIF PROCESSING COMPLETE: {output_path}")
    logger.info("=" * 80)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Process GBIF data and perform spatial intersection")
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file"
    )
    args = parser.parse_args()

    main(args.config)
