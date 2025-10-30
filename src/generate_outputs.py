"""
Output Generation Script

This script generates the two final output tables:
1. Wetland observations table (observations in wetlands only)
2. Species summary table (counts by habitat type)
"""

import argparse
import pandas as pd
from pathlib import Path
from typing import Dict, Any, List
from loguru import logger
import sys
import tempfile
import gc
import psutil
import os

from utils import (
    load_config, setup_logging, build_s3_path,
    get_wetland_class_name, get_s3_client, get_s3_filesystem, upload_to_s3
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


def get_partition_files(config: Dict[str, Any]) -> List[str]:
    """
    Get list of processed partition files from S3

    Args:
        config: Configuration dictionary

    Returns:
        List of S3 keys to partition files
    """
    bucket = config['s3']['bucket']
    partitions_dir = f"{config['s3']['intermediate']}partitions/"

    logger.info(f"Listing partition files from s3://{bucket}/{partitions_dir}")

    s3_client = get_s3_client(config['s3']['region'])
    paginator = s3_client.get_paginator('list_objects_v2')
    pages = paginator.paginate(Bucket=bucket, Prefix=partitions_dir)

    partition_files = []
    for page in pages:
        if 'Contents' not in page:
            continue
        for obj in page['Contents']:
            key = obj['Key']
            # Only include parquet files
            if key.endswith('.parquet') and obj['Size'] > 0:
                partition_files.append(key)

    partition_files.sort()
    logger.info(f"Found {len(partition_files)} partition files")

    return partition_files


def generate_wetland_observations_table(partition_files: List[str],
                                        config: Dict[str, Any]) -> str:
    """
    Generate table of observations in wetlands only (wetland_class > 0)
    Processes partitions sequentially to avoid loading all data into memory

    Args:
        partition_files: List of S3 keys to partition files
        config: Configuration dictionary

    Returns:
        S3 path to saved wetland observations table
    """
    logger.info("Generating wetland observations table...")
    logger.info(f"Processing {len(partition_files)} partitions sequentially")

    bucket = config['s3']['bucket']
    output_format = config['outputs']['format']
    compression = config['outputs'].get('compression', 'snappy')

    # Output columns (use lowercase GBIF column names)
    output_columns = [
        'gbifid', 'scientificname', 'species', 'kingdom', 'phylum', 'class',
        'order', 'family', 'genus', 'decimallatitude', 'decimallongitude',
        'coordinateuncertaintyinmeters', 'year', 'month', 'day', 'eventdate',
        'wetland_class', 'wetland_type', 'basisofrecord', 'countrycode'
    ]

    # Collect wetland observation chunks temporarily
    temp_partition_paths = []
    total_wetland_obs = 0

    for idx, partition_file in enumerate(partition_files, 1):
        prefix = f"[Partition {idx}/{len(partition_files)}]"
        s3_path = build_s3_path(bucket, partition_file)

        try:
            logger.info(f"{prefix} Reading {partition_file}")
            df = pd.read_parquet(s3_path, storage_options={'anon': False})

            # Filter to wetland observations only
            wetland_df = df[df['wetland_class'] > 0].copy()
            del df
            gc.collect()

            if len(wetland_df) == 0:
                logger.info(f"{prefix} No wetland observations")
                continue

            # Add human-readable wetland type column
            wetland_df['wetland_type'] = wetland_df['wetland_class'].apply(
                lambda x: get_wetland_class_name(x, config)
            )

            # Select available columns
            available_columns = [col for col in output_columns if col in wetland_df.columns]
            wetland_df = wetland_df[available_columns]

            total_wetland_obs += len(wetland_df)
            logger.info(f"{prefix} Found {len(wetland_df):,} wetland observations")

            # Save partition temporarily
            with tempfile.NamedTemporaryFile(suffix='.parquet', delete=False) as tmp:
                temp_path = tmp.name

            wetland_df.to_parquet(temp_path, index=False)
            temp_partition_paths.append(temp_path)

            del wetland_df
            gc.collect()

        except Exception as e:
            logger.error(f"{prefix} ERROR: {str(e)}")
            import traceback
            logger.error(traceback.format_exc())
            continue

    logger.info(f"Total wetland observations across all partitions: {total_wetland_obs:,}")

    # Combine all temp partitions and save final output
    logger.info("Combining partitions and saving final output...")

    if not temp_partition_paths:
        logger.warning("No wetland observations found in any partition!")
        return None

    # Read all temp partitions and concatenate
    dfs = []
    for temp_path in temp_partition_paths:
        dfs.append(pd.read_parquet(temp_path))
        Path(temp_path).unlink()  # Clean up as we go

    combined_df = pd.concat(dfs, ignore_index=True)
    del dfs
    gc.collect()

    # Sort by species, then year
    logger.info("Sorting final output...")
    combined_df = combined_df.sort_values(['species', 'year'])

    logger.info(f"Wetland observations table: {len(combined_df):,} rows, "
               f"{len(combined_df.columns)} columns")

    # Save final output
    output_name = config['outputs']['wetland_observations']
    output_path = save_output_table(combined_df, output_name, config)

    del combined_df
    gc.collect()

    return output_path


def generate_species_summary_table(partition_files: List[str],
                                   config: Dict[str, Any]) -> pd.DataFrame:
    """
    Generate species summary table with habitat type counts
    Processes partitions sequentially and accumulates statistics

    Args:
        partition_files: List of S3 keys to partition files
        config: Configuration dictionary

    Returns:
        DataFrame with species-level summaries
    """
    logger.info("Generating species summary table...")
    logger.info(f"Processing {len(partition_files)} partitions sequentially")

    bucket = config['s3']['bucket']

    # Dictionary to accumulate species statistics across all partitions
    # Structure: {species: {stat_name: value, ...}}
    species_stats = {}

    for idx, partition_file in enumerate(partition_files, 1):
        prefix = f"[Partition {idx}/{len(partition_files)}]"
        s3_path = build_s3_path(bucket, partition_file)

        try:
            logger.info(f"{prefix} Reading {partition_file}")
            df = pd.read_parquet(s3_path, storage_options={'anon': False})

            logger.info(f"{prefix} Processing {len(df):,} records")

            # Group by species in this partition
            for species, group in df.groupby('species'):
                if species not in species_stats:
                    # Initialize species entry with taxonomic info
                    first_record = group.iloc[0]
                    species_stats[species] = {
                        'species': species,
                        'kingdom': first_record.get('kingdom'),
                        'phylum': first_record.get('phylum'),
                        'class': first_record.get('class'),
                        'order': first_record.get('order'),
                        'family': first_record.get('family'),
                        'genus': first_record.get('genus'),
                        'n_wetland_obs': 0,
                        'n_non_wetland_obs': 0,
                        'total_obs': 0
                    }

                    # Initialize wetland type counts if configured
                    if config['outputs'].get('include_wetland_type_counts', True):
                        wetland_classes = config['wetlands']['wetland_classes']
                        for wetland_class, wetland_name in wetland_classes.items():
                            col_name = f"n_{wetland_name.lower().replace(' ', '_')}"
                            species_stats[species][col_name] = 0

                # Accumulate counts for this species
                n_wetland = (group['wetland_class'] > 0).sum()
                n_non_wetland = (group['wetland_class'] == 0).sum()

                species_stats[species]['n_wetland_obs'] += n_wetland
                species_stats[species]['n_non_wetland_obs'] += n_non_wetland
                species_stats[species]['total_obs'] += len(group)

                # Accumulate wetland type counts if configured
                if config['outputs'].get('include_wetland_type_counts', True):
                    wetland_classes = config['wetlands']['wetland_classes']
                    for wetland_class, wetland_name in wetland_classes.items():
                        count = (group['wetland_class'] == wetland_class).sum()
                        col_name = f"n_{wetland_name.lower().replace(' ', '_')}"
                        species_stats[species][col_name] += count

            logger.info(f"{prefix} Updated statistics for {len(df['species'].unique()):,} species")

            del df
            gc.collect()
            log_memory_usage(prefix)

        except Exception as e:
            logger.error(f"{prefix} ERROR: {str(e)}")
            import traceback
            logger.error(traceback.format_exc())
            continue

    # Convert accumulated statistics to DataFrame
    logger.info("Creating final species summary table...")
    summary_df = pd.DataFrame(list(species_stats.values()))

    # Calculate proportion in wetlands
    summary_df['prop_wetland'] = summary_df.apply(
        lambda row: row['n_wetland_obs'] / row['total_obs'] if row['total_obs'] > 0 else 0,
        axis=1
    )

    # Sort by total observations descending
    summary_df = summary_df.sort_values('total_obs', ascending=False)

    logger.info(f"Species summary table: {len(summary_df):,} species")
    logger.info(f"Species with wetland observations: "
               f"{(summary_df['n_wetland_obs'] > 0).sum():,}")

    return summary_df


def save_output_table(df: pd.DataFrame,
                      output_name: str,
                      config: Dict[str, Any]) -> str:
    """
    Save output table to S3 in configured format via temp file (memory efficient)

    Args:
        df: DataFrame to save
        output_name: Base name for output file
        config: Configuration dictionary

    Returns:
        S3 path to saved file
    """
    bucket = config['s3']['bucket']
    output_format = config['outputs']['format']

    # Build output path
    if output_format == 'parquet':
        file_name = f"{output_name}.parquet"
        compression = config['outputs'].get('compression', 'snappy')
    else:
        file_name = f"{output_name}.csv"
        compression = None

    s3_key = f"{config['s3']['outputs']}{file_name}"
    s3_path = build_s3_path(bucket, s3_key)

    logger.info(f"Saving {output_name} to {s3_path} ({output_format} format)")

    # Save via temp file (memory efficient)
    with tempfile.NamedTemporaryFile(
        suffix=f'.{output_format}',
        delete=False
    ) as tmp:
        temp_path = tmp.name

    try:
        logger.info(f"Writing to local temp file...")
        if output_format == 'parquet':
            df.to_parquet(temp_path, compression=compression, index=False)
        else:
            df.to_csv(temp_path, index=False)

        logger.info(f"Uploading to S3...")
        s3_client = get_s3_client(config['s3']['region'])
        upload_to_s3(temp_path, bucket, s3_key, s3_client, verbose=False)

        logger.info(f"Saved {len(df):,} rows to {s3_path}")

    finally:
        # Clean up temp file
        Path(temp_path).unlink(missing_ok=True)

    return s3_path


def main(config_path: str = "config.yaml"):
    """
    Main function to generate output tables
    Processes partitions sequentially to avoid loading all data into memory

    Args:
        config_path: Path to configuration file
    """
    # Load configuration
    config = load_config(config_path)
    setup_logging(config)

    logger.info("=" * 80)
    logger.info("OUTPUT GENERATION")
    logger.info("=" * 80)

    log_memory_usage("Initial")

    # Get list of partition files
    partition_files = get_partition_files(config)

    if not partition_files:
        logger.error("No partition files found! Ensure GBIF processing completed successfully.")
        sys.exit(1)

    # Generate Output 1: Wetland observations table
    logger.info("\n" + "=" * 80)
    logger.info("GENERATING OUTPUT 1: Wetland Observations Table")
    logger.info("=" * 80)

    output1_path = generate_wetland_observations_table(partition_files, config)

    if output1_path:
        logger.info(f"Output 1 saved to: {output1_path}")
    else:
        logger.warning("No wetland observations found")

    log_memory_usage("After Output 1")

    # Generate Output 2: Species summary table
    logger.info("\n" + "=" * 80)
    logger.info("GENERATING OUTPUT 2: Species Summary Table")
    logger.info("=" * 80)

    species_summary_df = generate_species_summary_table(partition_files, config)

    output2_path = save_output_table(
        species_summary_df,
        config['outputs']['species_summary'],
        config
    )

    log_memory_usage("After Output 2")

    # Print summary statistics
    logger.info("\n" + "=" * 80)
    logger.info("OUTPUT GENERATION COMPLETE")
    logger.info("=" * 80)

    if output1_path:
        logger.info(f"\nOutput 1: {output1_path}")
        logger.info(f"  - Wetland observations table (filtered from partitions)")

    logger.info(f"\nOutput 2: {output2_path}")
    logger.info(f"  - {len(species_summary_df):,} species")
    logger.info(f"  - {(species_summary_df['n_wetland_obs'] > 0).sum():,} species "
               f"with wetland observations")

    # Show top species by wetland observations
    logger.info("\nTop 10 species by wetland observations:")
    top_species = species_summary_df.nlargest(10, 'n_wetland_obs')[
        ['species', 'kingdom', 'n_wetland_obs', 'total_obs', 'prop_wetland']
    ]
    logger.info("\n" + top_species.to_string(index=False))

    del species_summary_df
    gc.collect()
    log_memory_usage("Final")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate output tables")
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file"
    )
    args = parser.parse_args()

    main(args.config)
