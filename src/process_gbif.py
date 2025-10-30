"""
GBIF Data Processing and Spatial Intersection Script

This script reads GBIF occurrence data, applies filters, and performs
spatial intersection with wetland vectors to assign wetland classes.
"""

import argparse
import pandas as pd
import geopandas as gpd
import dask
import dask.dataframe as dd
from dask.distributed import Client, LocalCluster
from shapely.geometry import Point
from pathlib import Path
from typing import Dict, Any, Optional
import tempfile
import logging
from loguru import logger
import sys
import pyarrow.parquet as pq

from utils import (
    load_config, setup_logging, get_s3_client,
    build_s3_path, get_s3_filesystem
)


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
    s3_path = build_s3_path(bucket, vector_dir)

    logger.info(f"Loading wetland vectors from partitioned directory: {s3_path}")

    # Use s3fs to read from S3
    fs = get_s3_filesystem(config['s3']['region'])

    try:
        # List all parquet files in the directory
        s3_key_pattern = f"{bucket}/{vector_dir}*.parquet"
        logger.info(f"Reading parquet files from: {s3_key_pattern}")

        # Read all partitions - geopandas can handle a list of files or a directory pattern
        gdf = gpd.read_parquet(s3_path, filesystem=fs)

        logger.info(f"Loaded {len(gdf)} wetland features from partitioned dataset")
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


def filter_gbif_chunk(df: pd.DataFrame, config: Dict[str, Any]) -> pd.DataFrame:
    """
    Apply filters to a chunk of GBIF data

    Args:
        df: GBIF data chunk
        config: Configuration dictionary

    Returns:
        Filtered DataFrame
    """
    initial_count = len(df)

    filters = config['gbif']['filters']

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
    logger.debug(f"Filtered {initial_count} -> {filtered_count} records "
                f"({filtered_count/initial_count*100:.1f}%)")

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
    predicate = config['processing']['spatial_join']['predicate']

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


def process_gbif_in_chunks(config: Dict[str, Any],
                           wetland_gdf: gpd.GeoDataFrame) -> str:
    """
    Process GBIF data in chunks and perform spatial intersection

    Args:
        config: Configuration dictionary
        wetland_gdf: GeoDataFrame of wetland vectors

    Returns:
        Path to output file in S3
    """
    # Configure Dask cluster
    n_workers = config['processing'].get('dask_workers', 4)
    memory_limit = config['processing'].get('memory_limit', '8GB')

    logger.info(f"Setting up Dask with {n_workers} workers, {memory_limit} memory per worker")

    # Create local cluster with specified resources
    cluster = LocalCluster(
        n_workers=n_workers,
        threads_per_worker=2,
        memory_limit=memory_limit,
        silence_logs=logging.WARNING
    )
    client = Client(cluster)

    logger.info(f"Dask dashboard available at: {client.dashboard_link}")

    try:
        # GBIF data location
        gbif_bucket = config['gbif']['bucket']
        gbif_path = config['gbif']['base_path']

        # Ensure path ends with / for partitioned dataset
        if not gbif_path.endswith('/'):
            gbif_path = gbif_path + '/'

        s3_path = f"s3://{gbif_bucket}/{gbif_path}"

        logger.info(f"Processing GBIF data from {s3_path}")

        # Get columns to read
        columns = config['gbif']['columns']

        # Setup S3 filesystem
        fs = get_s3_filesystem(config['s3']['region'])

        # Output configuration
        output_bucket = config['s3']['bucket']
        output_key = f"{config['s3']['intermediate']}processed_observations.parquet"
        output_s3_path = build_s3_path(output_bucket, output_key)

        # Use Dask to read parquet in chunks
        logger.info("Reading GBIF parquet dataset with Dask...")

        # Read GBIF data with Dask
        # Note: The GBIF public bucket allows anonymous access
        # GBIF uses partitioned parquet without .parquet extension on individual files
        ddf = dd.read_parquet(
            s3_path,
            columns=columns,
            engine='pyarrow',
            storage_options={'anon': True},
            # Allow files without .parquet extension
            parquet_file_extension=None
        )

        logger.info(f"GBIF dataset partitions: {ddf.npartitions}")

        # SPATIAL OPTIMIZATION: Get bounding box of wetlands and filter GBIF data
        logger.info("Calculating wetland bounding box for spatial filtering...")
        bounds = wetland_gdf.total_bounds  # [minx, miny, maxx, maxy]
        min_lon, min_lat, max_lon, max_lat = bounds

        # Add buffer (e.g., 0.5 degrees) to account for coordinate uncertainty
        buffer = 0.5
        min_lon -= buffer
        min_lat -= buffer
        max_lon += buffer
        max_lat += buffer

        logger.info(f"Wetland bounding box: ({min_lat:.2f}, {min_lon:.2f}) to ({max_lat:.2f}, {max_lon:.2f})")

        # Apply spatial filter to GBIF data BEFORE processing
        # This uses Dask's lazy evaluation to only read relevant partitions
        logger.info("Applying spatial filter to GBIF data...")
        ddf = ddf[
            (ddf['decimallatitude'] >= min_lat) &
            (ddf['decimallatitude'] <= max_lat) &
            (ddf['decimallongitude'] >= min_lon) &
            (ddf['decimallongitude'] <= max_lon)
        ]

        # Re-optimize partitions after filtering
        ddf = ddf.repartition(partition_size="100MB")
        logger.info(f"After spatial filtering: {ddf.npartitions} partitions")

        # Estimate filtered size
        try:
            approx_records = len(ddf)
            logger.info(f"Estimated records in wetland region: {approx_records:,}")
        except:
            logger.info("Unable to estimate filtered size (will process all partitions)")

        # Process in chunks
        chunk_size = config['gbif']['chunk_size']
        checkpointing = config['processing'].get('checkpointing', True)
        checkpoint_interval = config['processing'].get('checkpoint_interval', 10)

        processed_chunks = []
        chunk_num = 0
        total_records_processed = 0
        total_wetland_records = 0

        # Process each partition
        for partition_num in range(ddf.npartitions):
            logger.info(f"Processing partition {partition_num + 1}/{ddf.npartitions}")

            # Get partition as pandas DataFrame
            df_partition = ddf.get_partition(partition_num).compute()

            logger.info(f"Partition size: {len(df_partition)} records")

            # Filter GBIF data
            df_filtered = filter_gbif_chunk(df_partition, config)

            if len(df_filtered) == 0:
                logger.warning(f"Partition {partition_num} has no records after filtering")
                continue

            logger.info(f"After filtering: {len(df_filtered)} records")

            # Process in smaller batches for spatial join
            batch_size = config['processing']['spatial_join']['batch_size']
            n_batches = (len(df_filtered) + batch_size - 1) // batch_size

            for batch_idx in range(n_batches):
                start_idx = batch_idx * batch_size
                end_idx = min((batch_idx + 1) * batch_size, len(df_filtered))

                df_batch = df_filtered.iloc[start_idx:end_idx].copy()

                logger.info(f"Processing batch {batch_idx + 1}/{n_batches} "
                          f"({len(df_batch)} records)")

                # Convert to GeoDataFrame
                gdf_batch = create_geodataframe_from_gbif(df_batch)

                # Spatial join with wetlands
                df_result = spatial_join_with_wetlands(gdf_batch, wetland_gdf, config)

                processed_chunks.append(df_result)

                total_records_processed += len(df_result)
                total_wetland_records += (df_result['wetland_class'] > 0).sum()

                chunk_num += 1

                # Checkpoint: save intermediate results
                if checkpointing and chunk_num % checkpoint_interval == 0:
                    logger.info(f"Checkpoint: Saving intermediate results ({chunk_num} chunks)")

                    temp_df = pd.concat(processed_chunks, ignore_index=True)

                    # Save to temporary location
                    checkpoint_key = f"{config['s3']['intermediate']}checkpoint_{chunk_num}.parquet"
                    checkpoint_path = build_s3_path(output_bucket, checkpoint_key)

                    temp_df.to_parquet(
                        checkpoint_path,
                        engine='pyarrow',
                        compression=config['outputs'].get('compression', 'snappy'),
                        storage_options={'anon': False}
                    )

                    logger.info(f"Checkpoint saved: {checkpoint_path}")

                    # Clear processed chunks to free memory
                    processed_chunks = []

            logger.info(f"Completed partition {partition_num + 1}: "
                      f"{total_records_processed} total records processed, "
                      f"{total_wetland_records} in wetlands")

        # Combine all processed chunks
        logger.info("Combining all processed chunks...")

        if processed_chunks:
            final_df = pd.concat(processed_chunks, ignore_index=True)
        else:
            # Load from checkpoints if chunks were cleared
            logger.info("Loading from checkpoints...")
            checkpoint_files = []

            for i in range(checkpoint_interval, chunk_num + 1, checkpoint_interval):
                checkpoint_key = f"{config['s3']['intermediate']}checkpoint_{i}.parquet"
                checkpoint_path = build_s3_path(output_bucket, checkpoint_key)
                checkpoint_files.append(checkpoint_path)

            if checkpoint_files:
                dfs = [pd.read_parquet(f, storage_options={'anon': False})
                       for f in checkpoint_files]
                final_df = pd.concat(dfs, ignore_index=True)
            else:
                raise ValueError("No processed data available")

        logger.info(f"Final dataset: {len(final_df)} records")
        logger.info(f"Wetland observations: {(final_df['wetland_class'] > 0).sum()}")
        logger.info(f"Non-wetland observations: {(final_df['wetland_class'] == 0).sum()}")

        # Save final output
        logger.info(f"Saving final results to {output_s3_path}")

        final_df.to_parquet(
            output_s3_path,
            engine='pyarrow',
            compression=config['outputs'].get('compression', 'snappy'),
            storage_options={'anon': False}
        )

        logger.info(f"GBIF processing complete: {output_s3_path}")

        return output_s3_path

    except Exception as e:
        logger.error(f"Error processing GBIF data: {str(e)}")
        raise

    finally:
        # Close Dask client and cluster
        logger.info("Closing Dask client and cluster...")
        client.close()
        cluster.close()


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
    output_path = process_gbif_in_chunks(config, wetland_gdf)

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
