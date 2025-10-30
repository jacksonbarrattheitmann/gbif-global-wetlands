"""
Utility functions for GBIF Global Wetlands Analysis Pipeline
"""

import yaml
import boto3
import s3fs
from pathlib import Path
from typing import Dict, List, Any, Optional
from loguru import logger
import sys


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
    return config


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


def get_s3_filesystem(region: str = "ap-southeast-2") -> s3fs.S3FileSystem:
    """
    Create s3fs filesystem object

    Args:
        region: AWS region

    Returns:
        s3fs S3FileSystem object
    """
    return s3fs.S3FileSystem(anon=False, client_kwargs={'region_name': region})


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


def get_wetland_tile_list(config: Dict[str, Any], s3_client=None) -> List[str]:
    """
    Get list of wetland tiles to process based on configuration.
    Tiles are organized in folders within wetlands_data/.

    Args:
        config: Configuration dictionary
        s3_client: boto3 S3 client (optional)

    Returns:
        List of full S3 keys to tile files (e.g., "wetlands_data/folder/tile.tif")
    """
    wetlands_config = config['wetlands']
    process_all = wetlands_config.get('process_all', False)
    bucket = config['s3']['bucket']
    base_prefix = config['s3']['wetland_tiles_raw']

    if s3_client is None:
        s3_client = get_s3_client(config['s3']['region'])

    tile_keys = []

    if process_all:
        # List all folders, then all tiles in all folders
        logger.info(f"Listing all wetland folders from s3://{bucket}/{base_prefix}")

        # Get all .tif files recursively
        all_files = list_s3_files(bucket, base_prefix, suffix='.tif', s3_client=s3_client)
        tile_keys = all_files

        logger.info(f"Found {len(tile_keys)} tiles across all folders")
    else:
        # Use specified folder list from config
        tile_folders = wetlands_config.get('tile_folders', [])
        logger.info(f"Processing tiles from {len(tile_folders)} folder(s): {tile_folders}")

        for folder in tile_folders:
            # List all .tif files in this folder
            folder_prefix = f"{base_prefix}{folder}/"
            logger.info(f"Listing tiles in s3://{bucket}/{folder_prefix}")

            folder_tiles = list_s3_files(bucket, folder_prefix, suffix='.tif', s3_client=s3_client)
            tile_keys.extend(folder_tiles)

            logger.info(f"Found {len(folder_tiles)} tiles in {folder}")

        logger.info(f"Total tiles to process: {len(tile_keys)}")

    if not tile_keys:
        logger.warning("No tiles found to process!")

    return tile_keys


def build_s3_path(bucket: str, *parts: str) -> str:
    """
    Build S3 path from components

    Args:
        bucket: S3 bucket name
        *parts: Path components

    Returns:
        Full S3 path (s3://bucket/path/to/file)
    """
    path = '/'.join(str(p).strip('/') for p in parts if p)
    return f"s3://{bucket}/{path}"


def get_wetland_class_name(wetland_class: int, config: Dict[str, Any]) -> str:
    """
    Get human-readable wetland class name

    Args:
        wetland_class: Wetland class value (0, 180-187)
        config: Configuration dictionary

    Returns:
        Wetland class name
    """
    if wetland_class == 0:
        return "Non-wetland"

    wetland_classes = config['wetlands']['wetland_classes']
    return wetland_classes.get(wetland_class, f"Unknown ({wetland_class})")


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
    required_sections = ['s3', 'gbif', 'wetlands', 'processing', 'outputs']

    for section in required_sections:
        if section not in config:
            raise ValueError(f"Missing required config section: {section}")

    # Validate S3 config
    s3_config = config['s3']
    required_s3_fields = ['bucket', 'region', 'wetland_tiles_raw',
                          'wetland_vectors', 'intermediate', 'outputs']
    for field in required_s3_fields:
        if field not in s3_config:
            raise ValueError(f"Missing required S3 config field: {field}")

    # Validate wetlands config
    wetlands_config = config['wetlands']
    if not wetlands_config.get('process_all', False):
        if not wetlands_config.get('tile_folders'):
            raise ValueError("tile_folders must be specified when process_all is False")

    logger.info("Configuration validated successfully")
    return True
