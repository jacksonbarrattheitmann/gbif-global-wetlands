"""
Main Pipeline Orchestration Script

This script orchestrates the raster-based GBIF wetlands analysis pipeline:
1. Prepare wetlands COG (download, mosaic, and convert to Cloud-Optimized GeoTIFF)
2. Process GBIF partitions with raster sampling to build per-species summaries
3. Aggregate partition summaries into a global per-species statistics file
"""

import argparse
import os
import sys
from datetime import datetime
from loguru import logger
import traceback

from utils import load_config, setup_logging, validate_config
import prepare_wetlands_cog
import process_gbif
import generate_outputs


def run_pipeline(config_path: str = "config.yaml",
                 skip_wetland_processing: bool = False,
                 skip_gbif_processing: bool = False,
                 skip_output_generation: bool = False):
    """
    Run the complete analysis pipeline

    Args:
        config_path: Path to configuration file
        skip_wetland_processing: Skip wetlands COG preparation step
        skip_gbif_processing: Skip GBIF processing step
        skip_output_generation: Skip output generation step
    """
    start_time = datetime.now()

    try:
        # Load and validate configuration
        logger.info("Loading configuration...")
        config = load_config(config_path)
        setup_logging(config)

        logger.info("=" * 80)
        logger.info("GBIF GLOBAL WETLANDS ANALYSIS PIPELINE")
        logger.info("=" * 80)
        logger.info(f"Start time: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info(f"Configuration: {config_path}")
        logger.info("=" * 80)

        # Validate configuration
        validate_config(config)

        # Print configuration summary
        logger.info("\nPipeline Configuration:")
        logger.info(f"  Local data root: {config['local_storage']['base_dir']}")
        logger.info(f"  Wetlands tiles: {config['local_storage']['wetlands_tile_dir']}")
        logger.info(f"  Ecoregion COG: {config['local_storage']['ecoregion_cog_path']}")
        logger.info(f"  GBIF source bucket: {config['gbif']['bucket']}")
        logger.info(f"  GBIF snapshot: {config['gbif'].get('snapshot_date')}")
        logger.info(f"  Process all tiles: {config['wetlands']['process_all']}")

        if not config['wetlands']['process_all']:
            tile_folders = config['wetlands'].get('tile_folders', [])
            logger.info(f"  Tile folders to process: {len(tile_folders)} ({', '.join(tile_folders)})")

        logger.info(
            f"  GBIF processing workers: {config['processing']['gbif_processing']['parallel_workers']}"
        )
        logger.info(
            "  Existing partition behavior: "
            f"{config['processing']['gbif_processing'].get('existing_partition_behavior', 'skip')}"
        )
        env_behavior = os.getenv('GBIF_EXISTING_PARTITION_BEHAVIOR')
        if env_behavior:
            logger.info(f"  Existing partition behavior override (env): {env_behavior}")
        logger.info(
            f"  Partition summary format: {config['outputs']['partition_summary_format']}"
        )
        logger.info(
            f"  Final summary format: {config['outputs']['final_format']} (written per year)"
        )

        # Step 1: Prepare wetlands COG
        if not skip_wetland_processing:
            logger.info("\n" + "=" * 80)
            logger.info("STEP 1: WETLAND COG PREPARATION")
            logger.info("=" * 80)

            try:
                prepare_wetlands_cog.main(config_path)
                logger.info("Step 1 completed successfully")
            except Exception as e:
                logger.error(f"Step 1 failed: {str(e)}")
                logger.error(traceback.format_exc())
                raise
        else:
            logger.info("\n" + "=" * 80)
            logger.info("STEP 1: WETLAND COG PREPARATION - SKIPPED")
            logger.info("=" * 80)

        # Step 2: Process GBIF partitions with raster sampling
        if not skip_gbif_processing:
            logger.info("\n" + "=" * 80)
            logger.info("STEP 2: GBIF RASTER SAMPLING")
            logger.info("=" * 80)

            try:
                process_gbif.main(config_path)
                logger.info("Step 2 completed successfully")
            except Exception as e:
                logger.error(f"Step 2 failed: {str(e)}")
                logger.error(traceback.format_exc())
                raise
        else:
            logger.info("\n" + "=" * 80)
            logger.info("STEP 2: GBIF RASTER SAMPLING - SKIPPED")
            logger.info("=" * 80)

        # Step 3: Aggregate global summary
        if not skip_output_generation:
            logger.info("\n" + "=" * 80)
            logger.info("STEP 3: GLOBAL SPECIES SUMMARY")
            logger.info("=" * 80)

            try:
                generate_outputs.main(config_path)
                logger.info("Step 3 completed successfully")
            except Exception as e:
                logger.error(f"Step 3 failed: {str(e)}")
                logger.error(traceback.format_exc())
                raise
        else:
            logger.info("\n" + "=" * 80)
            logger.info("STEP 3: GLOBAL SPECIES SUMMARY - SKIPPED")
            logger.info("=" * 80)

        # Pipeline complete
        end_time = datetime.now()
        duration = end_time - start_time

        logger.info("\n" + "=" * 80)
        logger.info("PIPELINE COMPLETED SUCCESSFULLY")
        logger.info("=" * 80)
        logger.info(f"Start time:    {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info(f"End time:      {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info(f"Duration:      {duration}")
        logger.info("=" * 80)

        return 0

    except Exception as e:
        logger.error("\n" + "=" * 80)
        logger.error("PIPELINE FAILED")
        logger.error("=" * 80)
        logger.error(f"Error: {str(e)}")
        logger.error(traceback.format_exc())

        end_time = datetime.now()
        duration = end_time - start_time
        logger.error(f"Failed after: {duration}")
        logger.error("=" * 80)

        return 1


def main():
    """Main entry point"""
    parser = argparse.ArgumentParser(
        description="GBIF Global Wetlands Analysis Pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Run full pipeline
  python run_pipeline.py --config config.yaml

  # Run with specific steps skipped
  python run_pipeline.py --skip-wetland-processing

  # Run only output generation (assumes prior steps completed)
  python run_pipeline.py --skip-wetland-processing --skip-gbif-processing

  # Run individual steps
  python prepare_wetlands_cog.py --config config.yaml
  python process_gbif.py --config config.yaml
  python generate_outputs.py --config config.yaml
        """
    )

    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to configuration file (default: config.yaml)"
    )

    parser.add_argument(
        "--skip-wetland-processing",
        action="store_true",
        help="Skip wetland COG preparation step (use existing raster)"
    )

    parser.add_argument(
        "--skip-gbif-processing",
        action="store_true",
        help="Skip GBIF processing step (use existing processed data)"
    )

    parser.add_argument(
        "--skip-output-generation",
        action="store_true",
        help="Skip final aggregation step"
    )

    args = parser.parse_args()

    # Run pipeline
    exit_code = run_pipeline(
        config_path=args.config,
        skip_wetland_processing=args.skip_wetland_processing,
        skip_gbif_processing=args.skip_gbif_processing,
        skip_output_generation=args.skip_output_generation
    )

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
