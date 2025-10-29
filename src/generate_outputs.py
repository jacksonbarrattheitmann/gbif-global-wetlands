"""
Output Generation Script

This script generates the two final output tables:
1. Wetland observations table (observations in wetlands only)
2. Species summary table (counts by habitat type)
"""

import argparse
import pandas as pd
from pathlib import Path
from typing import Dict, Any
from loguru import logger
import sys

from utils import (
    load_config, setup_logging, build_s3_path,
    get_wetland_class_name
)


def load_processed_data(config: Dict[str, Any]) -> pd.DataFrame:
    """
    Load processed GBIF data from intermediate storage

    Args:
        config: Configuration dictionary

    Returns:
        DataFrame containing processed observations
    """
    bucket = config['s3']['bucket']
    data_path = f"{config['s3']['intermediate']}processed_observations.parquet"
    s3_path = build_s3_path(bucket, data_path)

    logger.info(f"Loading processed data from {s3_path}")

    df = pd.read_parquet(
        s3_path,
        engine='pyarrow',
        storage_options={'anon': False}
    )

    logger.info(f"Loaded {len(df)} observations")
    logger.info(f"Wetland distribution:\n{df['wetland_class'].value_counts().sort_index()}")

    return df


def generate_wetland_observations_table(df: pd.DataFrame,
                                        config: Dict[str, Any]) -> pd.DataFrame:
    """
    Generate table of observations in wetlands only (wetland_class > 0)

    Args:
        df: Processed observations DataFrame
        config: Configuration dictionary

    Returns:
        DataFrame containing only wetland observations
    """
    logger.info("Generating wetland observations table...")

    # Filter to wetland observations only
    wetland_df = df[df['wetland_class'] > 0].copy()

    logger.info(f"Wetland observations: {len(wetland_df)}")

    # Add human-readable wetland type column
    wetland_df['wetland_type'] = wetland_df['wetland_class'].apply(
        lambda x: get_wetland_class_name(x, config)
    )

    # Select and order columns (use lowercase GBIF column names)
    output_columns = [
        'gbifid',
        'scientificname',
        'species',
        'kingdom',
        'phylum',
        'class',
        'order',
        'family',
        'genus',
        'decimallatitude',
        'decimallongitude',
        'coordinateuncertaintyinmeters',
        'year',
        'month',
        'day',
        'eventdate',
        'wetland_class',
        'wetland_type',
        'basisofrecord',
        'countrycode'
    ]

    # Only keep columns that exist
    available_columns = [col for col in output_columns if col in wetland_df.columns]
    wetland_df = wetland_df[available_columns]

    # Sort by species, then year
    wetland_df = wetland_df.sort_values(['species', 'year'])

    logger.info(f"Wetland observations table: {len(wetland_df)} rows, "
               f"{len(wetland_df.columns)} columns")

    return wetland_df


def generate_species_summary_table(df: pd.DataFrame,
                                   config: Dict[str, Any]) -> pd.DataFrame:
    """
    Generate species summary table with habitat type counts

    Args:
        df: Processed observations DataFrame
        config: Configuration dictionary

    Returns:
        DataFrame with species-level summaries
    """
    logger.info("Generating species summary table...")

    # Group by species
    summary_data = []

    for species, group in df.groupby('species'):
        # Get taxonomic info (take first record)
        first_record = group.iloc[0]

        # Count observations by habitat type
        n_wetland_obs = (group['wetland_class'] > 0).sum()
        n_non_wetland_obs = (group['wetland_class'] == 0).sum()
        total_obs = len(group)

        # Calculate proportion in wetlands
        prop_wetland = n_wetland_obs / total_obs if total_obs > 0 else 0

        summary = {
            'species': species,
            'kingdom': first_record.get('kingdom'),
            'phylum': first_record.get('phylum'),
            'class': first_record.get('class'),
            'order': first_record.get('order'),
            'family': first_record.get('family'),
            'genus': first_record.get('genus'),
            'n_wetland_obs': n_wetland_obs,
            'n_non_wetland_obs': n_non_wetland_obs,
            'total_obs': total_obs,
            'prop_wetland': prop_wetland
        }

        # Add counts per wetland type if configured
        if config['outputs'].get('include_wetland_type_counts', True):
            wetland_classes = config['wetlands']['wetland_classes']

            for wetland_class, wetland_name in wetland_classes.items():
                count = (group['wetland_class'] == wetland_class).sum()
                # Create column name like "n_permanent_water"
                col_name = f"n_{wetland_name.lower().replace(' ', '_')}"
                summary[col_name] = count

        summary_data.append(summary)

    # Create DataFrame
    summary_df = pd.DataFrame(summary_data)

    # Sort by total observations descending
    summary_df = summary_df.sort_values('total_obs', ascending=False)

    logger.info(f"Species summary table: {len(summary_df)} species")
    logger.info(f"Species with wetland observations: "
               f"{(summary_df['n_wetland_obs'] > 0).sum()}")

    return summary_df


def save_output_table(df: pd.DataFrame,
                      output_name: str,
                      config: Dict[str, Any]) -> str:
    """
    Save output table to S3 in configured format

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

    logger.info(f"Saving {output_name} to {s3_path}")

    # Save to S3
    if output_format == 'parquet':
        df.to_parquet(
            s3_path,
            engine='pyarrow',
            compression=compression,
            index=False,
            storage_options={'anon': False}
        )
    else:
        df.to_csv(
            s3_path,
            index=False,
            storage_options={'anon': False}
        )

    logger.info(f"Saved {len(df)} rows to {s3_path}")

    return s3_path


def main(config_path: str = "config.yaml"):
    """
    Main function to generate output tables

    Args:
        config_path: Path to configuration file
    """
    # Load configuration
    config = load_config(config_path)
    setup_logging(config)

    logger.info("=" * 80)
    logger.info("OUTPUT GENERATION")
    logger.info("=" * 80)

    # Load processed data
    df = load_processed_data(config)

    # Generate Output 1: Wetland observations table
    logger.info("\n" + "=" * 80)
    logger.info("GENERATING OUTPUT 1: Wetland Observations Table")
    logger.info("=" * 80)

    wetland_obs_df = generate_wetland_observations_table(df, config)
    output1_path = save_output_table(
        wetland_obs_df,
        config['outputs']['wetland_observations'],
        config
    )

    # Generate Output 2: Species summary table
    logger.info("\n" + "=" * 80)
    logger.info("GENERATING OUTPUT 2: Species Summary Table")
    logger.info("=" * 80)

    species_summary_df = generate_species_summary_table(df, config)
    output2_path = save_output_table(
        species_summary_df,
        config['outputs']['species_summary'],
        config
    )

    # Print summary statistics
    logger.info("\n" + "=" * 80)
    logger.info("OUTPUT GENERATION COMPLETE")
    logger.info("=" * 80)
    logger.info(f"\nOutput 1: {output1_path}")
    logger.info(f"  - {len(wetland_obs_df):,} wetland observations")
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
