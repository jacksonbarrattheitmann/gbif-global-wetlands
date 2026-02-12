"""
Utility functions for GBIF Global Wetlands Analysis Pipeline
"""

import os
import yaml
import boto3
from pathlib import Path
from typing import Dict, List, Any
from loguru import logger
import sys


def _expand_env_vars(value: Any) -> Any:
    """
    Recursively expand environment variables and '~' in config string values.
    """
    if isinstance(value, dict):
        return {k: _expand_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env_vars(v) for v in value]
    if isinstance(value, str):
        return os.path.expanduser(os.path.expandvars(value))
    return value


def load_config(config_path: str = "config.yaml") -> Dict[str, Any]:
    """
    Load configuration from YAML file

    Args:
        config_path: Path to config YAML file

    Returns:
        Dictionary containing configuration
    """
    with open(config_path, 'r') as f:
        config = yaml.safe_load(f)
    return _expand_env_vars(config)


def setup_logging(config: Dict[str, Any]) -> None:
    """
    Setup logging configuration using loguru

    Args:
        config: Configuration dictionary
    """
    log_config = config.get('logging', {})
    level = log_config.get('level', 'INFO')
    log_format = log_config.get('format', '{time} | {level} | {message}')
    log_to_file = log_config.get('log_to_file', False)
    log_file = log_config.get('log_file', 'pipeline.log')

    # Remove default logger
    logger.remove()

    # Add console logger
    logger.add(
        sys.stderr,
        format=log_format,
        level=level,
        colorize=True
    )

    # Add file logger if enabled
    if log_to_file:
        ensure_parent_directory(log_file)
        logger.add(
            log_file,
            format=log_format,
            level=level,
            rotation="100 MB",
            compression="zip"
        )

    logger.info(f"Logging initialized at level: {level}")


def get_s3_client(region: str = "ap-southeast-2"):
    """
    Create boto3 S3 client

    Args:
        region: AWS region

    Returns:
        boto3 S3 client
    """
    return boto3.client('s3', region_name=region)


def list_s3_files(bucket: str, prefix: str, suffix: str = "",
                  s3_client=None) -> List[str]:
    """
    List files in S3 bucket with optional prefix and suffix filtering

    Args:
        bucket: S3 bucket name
        prefix: Key prefix to filter
        suffix: File suffix to filter (e.g., '.tif')
        s3_client: boto3 S3 client (optional)

    Returns:
        List of S3 keys
    """
    if s3_client is None:
        s3_client = get_s3_client()

    paginator = s3_client.get_paginator('list_objects_v2')
    pages = paginator.paginate(Bucket=bucket, Prefix=prefix)

    files = []
    for page in pages:
        if 'Contents' not in page:
            continue
        for obj in page['Contents']:
            key = obj['Key']
            if suffix and not key.endswith(suffix):
                continue
            files.append(key)

    return files


def upload_to_s3(local_path: str, bucket: str, s3_key: str,
                 s3_client=None, verbose: bool = True) -> None:
    """
    Upload file to S3

    Args:
        local_path: Local file path
        bucket: S3 bucket name
        s3_key: S3 key (path in bucket)
        s3_client: boto3 S3 client (optional)
        verbose: Log upload messages (default True)
    """
    if s3_client is None:
        s3_client = get_s3_client()

    if verbose:
        logger.info(f"Uploading {local_path} to s3://{bucket}/{s3_key}")
    s3_client.upload_file(local_path, bucket, s3_key)
    if verbose:
        logger.info("Upload complete")


def download_from_s3(bucket: str, s3_key: str, local_path: str,
                     s3_client=None, verbose: bool = True) -> None:
    """
    Download file from S3

    Args:
        bucket: S3 bucket name
        s3_key: S3 key (path in bucket)
        local_path: Local file path to save to
        s3_client: boto3 S3 client (optional)
        verbose: Log download messages (default True)
    """
    if s3_client is None:
        s3_client = get_s3_client()

    if verbose:
        logger.info(f"Downloading s3://{bucket}/{s3_key} to {local_path}")
    Path(local_path).parent.mkdir(parents=True, exist_ok=True)
    s3_client.download_file(bucket, s3_key, local_path)
    if verbose:
        logger.info("Download complete")


def ensure_directory(path: str) -> Path:
    """
    Ensure a directory exists locally, creating it if necessary.

    Args:
        path: Directory path

    Returns:
        Path object pointing to the directory
    """
    directory = Path(path)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def ensure_parent_directory(path: str) -> Path:
    """
    Ensure the parent directory of the given file path exists.

    Args:
        path: File path whose parent directory should exist

    Returns:
        Path object pointing to the parent directory
    """
    parent_dir = Path(path).parent
    parent_dir.mkdir(parents=True, exist_ok=True)
    return parent_dir


def s3_object_exists(bucket: str, key: str, s3_client=None) -> bool:
    """
    Check whether an object exists in S3.

    Args:
        bucket: Bucket name
        key: Object key
        s3_client: Optional boto3 client reuse

    Returns:
        True if the object exists, otherwise False
    """
    if s3_client is None:
        s3_client = get_s3_client()

    try:
        s3_client.head_object(Bucket=bucket, Key=key)
        return True
    except Exception:
        return False


def delete_local_file(path: str) -> None:
    """
    Delete a local file if it exists.

    Args:
        path: File path to delete
    """
    file_path = Path(path)
    if file_path.exists():
        file_path.unlink()


def get_wetland_tile_list(config: Dict[str, Any]) -> List[str]:
    """
    Get local wetland tile paths to process based on configuration.

    Args:
        config: Configuration dictionary

    Returns:
        List of local tile file paths.
    """
    wetlands_config = config['wetlands']
    process_all = wetlands_config.get('process_all', False)
    tile_root = Path(config['local_storage']['wetlands_tile_dir'])

    tile_keys = []

    if process_all:
        logger.info(f"Listing all wetland tiles under {tile_root}")
        tile_keys = [str(path) for path in sorted(tile_root.rglob("*.tif"))]
        logger.info(f"Found {len(tile_keys)} tiles across all folders")
    else:
        tile_folders = wetlands_config.get('tile_folders', [])
        logger.info(f"Processing tiles from {len(tile_folders)} folder(s): {tile_folders}")

        for folder in tile_folders:
            folder_path = tile_root / folder
            logger.info(f"Listing tiles in {folder_path}")
            folder_tiles = [str(path) for path in sorted(folder_path.rglob("*.tif"))]
            tile_keys.extend(folder_tiles)

            logger.info(f"Found {len(folder_tiles)} tiles in {folder}")

        logger.info(f"Total tiles to process: {len(tile_keys)}")

    if not tile_keys:
        logger.warning("No tiles found to process!")

    return tile_keys


def get_wetland_class_name(wetland_class: int, config: Dict[str, Any]) -> str:
    """
    Get human-readable wetland class name

    Args:
        wetland_class: Wetland class value (0, 180-187)
        config: Configuration dictionary

    Returns:
        Wetland class name
    """
    wetland_classes = config['wetlands']['wetland_classes']
    if wetland_class in wetland_classes:
        return wetland_classes[wetland_class]
    if wetland_class == 0:
        return "Non-wetland"
    return f"Unknown ({wetland_class})"


def format_bytes(bytes_size: int) -> str:
    """
    Format bytes to human-readable string

    Args:
        bytes_size: Size in bytes

    Returns:
        Formatted string (e.g., "1.5 GB")
    """
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if bytes_size < 1024.0:
            return f"{bytes_size:.2f} {unit}"
        bytes_size /= 1024.0
    return f"{bytes_size:.2f} PB"


def validate_config(config: Dict[str, Any]) -> bool:
    """
    Validate configuration has all required fields

    Args:
        config: Configuration dictionary

    Returns:
        True if valid, raises ValueError if invalid
    """
    required_sections = ['gbif', 'ecoregion', 'wetlands', 'processing', 'outputs', 'local_storage']

    for section in required_sections:
        if section not in config:
            raise ValueError(f"Missing required config section: {section}")

    # Validate local storage config
    local_storage = config['local_storage']
    required_local_fields = ['base_dir', 'wetlands_tile_dir', 'wetlands_cog_path',
                             'wetlands_vrt_path', 'ecoregion_cog_path', 'gbif_summary_dir',
                             'output_dir', 'log_dir', 'temp_dir']
    for field in required_local_fields:
        if field not in local_storage:
            raise ValueError(f"Missing required local_storage config field: {field}")

    # Validate wetlands config
    wetlands_config = config['wetlands']
    if not wetlands_config.get('process_all', False):
        if not wetlands_config.get('tile_folders'):
            raise ValueError("tile_folders must be specified when process_all is False")

    # Validate ecoregion config
    ecoregion_config = config['ecoregion']
    if 'enabled' not in ecoregion_config:
        raise ValueError("Ecoregion configuration must include 'enabled'")

    # Validate sensitivity config (optional section, enabled by default)
    sensitivity_config = config.get('sensitivity', {})
    sensitivity_enabled = sensitivity_config.get('enabled', True)
    if sensitivity_enabled:
        for sensitivity_path_field in (
            'wetland_sensitivity_proximity_cog_path',
            'gbif_sensitivity_summary_dir',
        ):
            if sensitivity_path_field not in local_storage:
                raise ValueError(
                    "Missing required local_storage config field for sensitivity analysis: "
                    f"{sensitivity_path_field}"
                )

        buffer_pixels = sensitivity_config.get('buffer_pixels', [1, 3])
        if not isinstance(buffer_pixels, list) or not buffer_pixels:
            raise ValueError("sensitivity.buffer_pixels must be a non-empty list of positive integers")
        parsed_buffer_pixels = []
        for value in buffer_pixels:
            parsed = int(value)
            if parsed <= 0:
                raise ValueError("sensitivity.buffer_pixels values must be positive integers")
            parsed_buffer_pixels.append(parsed)
        if len(set(parsed_buffer_pixels)) != len(parsed_buffer_pixels):
            raise ValueError("sensitivity.buffer_pixels contains duplicate values")

        proximity_nodata_value = sensitivity_config.get('proximity_nodata_value', 255)
        parsed_nodata = int(proximity_nodata_value)
        if parsed_nodata < 0 or parsed_nodata > 255:
            raise ValueError("sensitivity.proximity_nodata_value must be between 0 and 255")

        processing_cfg = config.get('processing', {})
        if 'wetland_sensitivity_cog' not in processing_cfg:
            raise ValueError("processing.wetland_sensitivity_cog is required when sensitivity is enabled")
        if 'gbif_sensitivity_processing' not in processing_cfg:
            raise ValueError("processing.gbif_sensitivity_processing is required when sensitivity is enabled")

        outputs_cfg = config.get('outputs', {})
        for output_key in (
            'sensitivity_partition_summary_format',
            'sensitivity_partition_summary_prefix',
            'sensitivity_final_summary',
        ):
            if output_key not in outputs_cfg:
                raise ValueError(
                    f"outputs.{output_key} is required when sensitivity is enabled"
                )

    # Validate GBIF partition behavior config (if provided)
    gbif_processing_cfg = config['processing'].get('gbif_processing', {})
    existing_behavior = gbif_processing_cfg.get('existing_partition_behavior')
    if existing_behavior is not None:
        behavior = str(existing_behavior).strip().lower()
        if behavior not in {'skip', 'overwrite'}:
            raise ValueError(
                "processing.gbif_processing.existing_partition_behavior must be "
                "'skip' or 'overwrite'"
            )

    gbif_sensitivity_cfg = config['processing'].get('gbif_sensitivity_processing', {})
    sensitivity_existing_behavior = gbif_sensitivity_cfg.get('existing_partition_behavior')
    if sensitivity_existing_behavior is not None:
        behavior = str(sensitivity_existing_behavior).strip().lower()
        if behavior not in {'skip', 'overwrite'}:
            raise ValueError(
                "processing.gbif_sensitivity_processing.existing_partition_behavior must be "
                "'skip' or 'overwrite'"
            )

    # Validate output overwrite behavior knobs (if provided)
    outputs_cfg = config['outputs']
    for key in ('existing_output_behavior_main', 'existing_output_behavior_sensitivity'):
        output_behavior = outputs_cfg.get(key)
        if output_behavior is None:
            continue
        parsed_behavior = str(output_behavior).strip().lower()
        if parsed_behavior not in {'skip', 'overwrite'}:
            raise ValueError(f"outputs.{key} must be 'skip' or 'overwrite'")

    logger.info("Configuration validated successfully")
    return True
