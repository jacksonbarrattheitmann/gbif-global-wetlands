"""
Utility functions for GBIF Global Wetlands Analysis Pipeline
"""

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import boto3
import psutil
import yaml
from loguru import logger

# Repository root (parent of src/). Exposed to config files as ${REPO_DIR}.
REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_BEHAVIORS = {'skip', 'overwrite'}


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
    Load configuration from YAML file and expand ${VAR} / ~ references.

    ${REPO_DIR} is set to the repository root (parent of src/) when the
    environment does not already define it, so outputs can be written into the
    tracked repo `outputs/` tree (D5).

    Args:
        config_path: Path to config YAML file

    Returns:
        Dictionary containing configuration
    """
    os.environ.setdefault('REPO_DIR', str(REPO_ROOT))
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


def log_memory_usage(prefix: str = "") -> None:
    """Log current process and system memory usage for diagnostics."""
    process = psutil.Process(os.getpid())
    mem_mb = process.memory_info().rss / 1024 / 1024
    vm = psutil.virtual_memory()
    message = (
        f"Memory - Process: {mem_mb:.1f} MB ({process.memory_percent():.1f}%), "
        f"System: {vm.used / 1024 ** 3:.1f}/{vm.total / 1024 ** 3:.1f} GB ({vm.percent:.1f}%)"
    )
    logger.info(f"{prefix} {message}".strip())


# D14: default location of the tracked GWL_FCS30 2020 tile footprint table.
DEFAULT_TILE_FOOTPRINTS_CSV = REPO_ROOT / "src" / "resources" / "gwl_fcs30_2020_tile_footprints.csv"
# D15: default coastal fill distance (ecoregion raster pixels, ~1 km each).
DEFAULT_ECOREGION_FILL_PIXELS = 2


def get_ecoregion_fill_pixels(config: Dict[str, Any]) -> int:
    """D15: ecoregion.coastal_fill_pixels (0 disables the coastal fill)."""
    value = (config.get('ecoregion') or {}).get('coastal_fill_pixels', DEFAULT_ECOREGION_FILL_PIXELS)
    return int(value or 0)


def get_ecoregion_filled_path(config: Dict[str, Any], pixels: Optional[int] = None) -> Path:
    """
    D15: path of the coastal-filled ecoregion raster for `pixels` (default: the
    configured distance). local_storage.ecoregion_filled_cog_path may contain a
    `{pixels}` placeholder; when the key is absent the file sits next to the raw raster
    as `<raw stem>_filled_<N>px.tif`.
    """
    pixels = get_ecoregion_fill_pixels(config) if pixels is None else int(pixels)
    storage = config['local_storage']
    template = storage.get('ecoregion_filled_cog_path')
    if template:
        return Path(str(template).replace('{pixels}', str(pixels)))
    raw = Path(storage['ecoregion_cog_path'])
    return raw.with_name(f"{raw.stem}_filled_{pixels}px{raw.suffix}")


def resolve_ecoregion_raster_path(config: Dict[str, Any]) -> Path:
    """
    The ecoregion raster every ecoregion assignment must use (GBIF pass, pixel counts,
    ecoregion wetland clips): the coastal-filled raster when ecoregion.coastal_fill_pixels
    > 0 (D15, built by the ecoregion-fill stage), otherwise the raw RESOLVE raster.
    """
    if get_ecoregion_fill_pixels(config) > 0:
        return get_ecoregion_filled_path(config)
    return Path(config['local_storage']['ecoregion_cog_path'])


def ecoregion_raster_provenance(config: Dict[str, Any]) -> Dict[str, Any]:
    """Manifest record of the ecoregion raster choice (D15); file names only, no local paths."""
    pixels = get_ecoregion_fill_pixels(config)
    path = resolve_ecoregion_raster_path(config)
    record: Dict[str, Any] = {
        'file': path.name,
        'source_file': Path(config['local_storage']['ecoregion_cog_path']).name,
        'coastal_fill_pixels': pixels,
        'fill_method': (
            "value-0 cells within N pixels (Euclidean) of a non-zero cell take the nearest "
            "non-zero ECO_ID (D15)" if pixels > 0 else None
        ),
    }
    sidecar = path.with_name(path.name + '.json')
    if pixels > 0 and sidecar.exists():
        try:
            stats = json.loads(sidecar.read_text())
            record['cells_filled'] = stats.get('cells_filled')
            record['built_utc'] = stats.get('finished_utc')
        except (OSError, ValueError):
            pass
    return record


def resolve_tile_footprints_path(config: Dict[str, Any]) -> Optional[Path]:
    """
    D14: GWL_FCS30 2020 tile footprint CSV (wetlands.tile_footprints_csv). Missing key ->
    the tracked default under src/resources; explicit null -> None (footprint test off).
    """
    wetlands = config.get('wetlands') or {}
    if 'tile_footprints_csv' not in wetlands:
        return DEFAULT_TILE_FOOTPRINTS_CSV
    value = wetlands['tile_footprints_csv']
    return Path(value) if value else None


def get_wetland_classes(config: Dict[str, Any]) -> List[int]:
    """Return the sorted wetland class codes configured in wetlands.wetland_classes."""
    return sorted(int(value) for value in config['wetlands']['wetland_classes'].keys())


def resolve_behavior(configured: Any, env_var: str, setting_name: str, default: str) -> str:
    """
    Resolve a 'skip' / 'overwrite' behavior from an environment override or config value.

    Args:
        configured: Value from the config (may be None)
        env_var: Environment variable that overrides the config when set and non-empty
        setting_name: Dotted config name used in error messages
        default: Behavior used when neither env nor config provide one

    Returns:
        "skip" or "overwrite"
    """
    env_value = os.getenv(env_var)
    if env_value is not None and env_value.strip():
        behavior = env_value.strip().lower()
        logger.info(f"Using {setting_name} override from {env_var}='{behavior}'")
    else:
        behavior = str(configured if configured is not None else default).strip().lower()
    if behavior not in VALID_BEHAVIORS:
        raise ValueError(f"{setting_name} must be 'skip' or 'overwrite' (got '{behavior}')")
    return behavior


def _parse_positive_int_list(values: Any, setting_name: str) -> List[int]:
    """Parse a non-empty list of unique positive integers or raise ValueError."""
    if not isinstance(values, list) or not values:
        raise ValueError(f"{setting_name} must be a non-empty list of positive integers")
    parsed = [int(value) for value in values]
    if any(value <= 0 for value in parsed):
        raise ValueError(f"{setting_name} values must be positive integers")
    if len(set(parsed)) != len(parsed):
        raise ValueError(f"{setting_name} contains duplicate values")
    return parsed


def product_enabled(config: Dict[str, Any], product_name: str) -> bool:
    """Return True when products.<product_name>.enabled is true in the config."""
    product_cfg = (config.get('products') or {}).get(product_name) or {}
    return bool(product_cfg.get('enabled', False))


def validate_config(config: Dict[str, Any]) -> bool:
    """
    Validate configuration has all required fields for the revision-2026 schema.

    Sensitivity-specific keys are only required when products.sensitivity_2020 is
    enabled.

    Args:
        config: Configuration dictionary

    Returns:
        True if valid, raises ValueError if invalid
    """
    required_sections = ['gbif', 'ecoregion', 'wetlands', 'processing', 'outputs',
                         'local_storage', 'products']
    for section in required_sections:
        if section not in config:
            raise ValueError(f"Missing required config section: {section}")

    local_storage = config['local_storage']
    required_local_fields = ['base_dir', 'wetlands_tile_dir', 'wetlands_cog_path',
                             'wetlands_vrt_path', 'ecoregion_cog_path', 'output_root',
                             'intermediate_dir', 'gwl_fcs30d_dir', 'ecoregion_subsets_dir',
                             'log_dir', 'temp_dir']
    for field in required_local_fields:
        if field not in local_storage:
            raise ValueError(f"Missing required local_storage config field: {field}")

    wetlands_config = config['wetlands']
    if not wetlands_config.get('process_all', False) and not wetlands_config.get('tile_folders'):
        raise ValueError("tile_folders must be specified when process_all is False")
    if not wetlands_config.get('wetland_classes'):
        raise ValueError("wetlands.wetland_classes must be a non-empty mapping")

    gbif_cfg = config['gbif']
    for key in ('bucket', 'base_path', 'snapshot_date', 'filters', 'columns', 'sampling'):
        if key not in gbif_cfg:
            raise ValueError(f"Missing required gbif config field: {key}")
    if str(gbif_cfg['snapshot_date']) not in str(gbif_cfg['base_path']):
        raise ValueError("gbif.base_path must contain gbif.snapshot_date")
    filters = gbif_cfg['filters']
    for key in ('year_min', 'year_max', 'kingdoms', 'exclude_basis_of_record'):
        if key not in filters:
            raise ValueError(f"Missing required gbif.filters field: {key}")
    if int(filters['year_min']) > int(filters['year_max']):
        raise ValueError("gbif.filters.year_min must be <= gbif.filters.year_max")
    if int(gbif_cfg['sampling'].get('chunk_size', 0)) <= 0:
        raise ValueError("gbif.sampling.chunk_size must be a positive integer")

    products_cfg = config['products'] or {}
    for name, product_cfg in products_cfg.items():
        if not isinstance(product_cfg, dict):
            raise ValueError(f"products.{name} must be a mapping")
        if not isinstance(product_cfg.get('enabled'), bool):
            raise ValueError(f"products.{name}.enabled must be true or false")
        if not product_cfg.get('output_subdir'):
            raise ValueError(f"products.{name}.output_subdir is required")

    if product_enabled(config, 'sensitivity_2020'):
        if 'wetland_sensitivity_proximity_cog_path' not in local_storage:
            raise ValueError(
                "local_storage.wetland_sensitivity_proximity_cog_path is required when "
                "products.sensitivity_2020 is enabled"
            )
        product_buffers = _parse_positive_int_list(
            products_cfg['sensitivity_2020'].get('buffer_pixels'),
            'products.sensitivity_2020.buffer_pixels',
        )
        sensitivity_cfg = config.get('sensitivity') or {}
        cog_buffers = _parse_positive_int_list(
            sensitivity_cfg.get('buffer_pixels', [1, 3]), 'sensitivity.buffer_pixels'
        )
        # The proximity COG is built with -maxdist max(sensitivity.buffer_pixels); larger
        # product buffers would silently count everything beyond maxdist as non-wetland.
        if max(product_buffers) > max(cog_buffers):
            raise ValueError(
                "products.sensitivity_2020.buffer_pixels exceeds the proximity COG max "
                f"distance (max(sensitivity.buffer_pixels)={max(cog_buffers)})"
            )
        parsed_nodata = int(sensitivity_cfg.get('proximity_nodata_value', 255))
        if parsed_nodata < 0 or parsed_nodata > 255:
            raise ValueError("sensitivity.proximity_nodata_value must be between 0 and 255")

    if product_enabled(config, 'uncertainty_bins'):
        edges = products_cfg['uncertainty_bins'].get('bin_edges_m')
        if not isinstance(edges, list) or len(edges) < 2:
            raise ValueError("products.uncertainty_bins.bin_edges_m must list at least two edges")
        parsed_edges = [float(edge) for edge in edges]
        if parsed_edges[0] < 0 or any(b <= a for a, b in zip(parsed_edges, parsed_edges[1:])):
            raise ValueError(
                "products.uncertainty_bins.bin_edges_m must be non-negative and strictly increasing"
            )

    fill_pixels = (config.get('ecoregion') or {}).get('coastal_fill_pixels', DEFAULT_ECOREGION_FILL_PIXELS)
    if fill_pixels is not None and (not isinstance(fill_pixels, int) or isinstance(fill_pixels, bool)
                                    or fill_pixels < 0 or fill_pixels > 50):
        raise ValueError("ecoregion.coastal_fill_pixels must be an integer between 0 and 50 (0 disables, D15)")

    pass_cfg = config['processing'].get('gbif_pass')
    if not isinstance(pass_cfg, dict):
        raise ValueError("processing.gbif_pass section is required")
    if int(pass_cfg.get('parallel_workers', 1)) <= 0:
        raise ValueError("processing.gbif_pass.parallel_workers must be a positive integer")
    behavior = pass_cfg.get('existing_partition_behavior')
    if behavior is not None and str(behavior).strip().lower() not in VALID_BEHAVIORS:
        raise ValueError(
            "processing.gbif_pass.existing_partition_behavior must be 'skip' or 'overwrite'"
        )
    for key in ('partition_start', 'max_partitions'):
        value = pass_cfg.get(key)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0
                                  or (key == 'partition_start' and value < 1)):
            raise ValueError(f"processing.gbif_pass.{key} must be null or a positive integer")
    if not isinstance(pass_cfg.get('continue_on_partition_error', False), bool):
        raise ValueError("processing.gbif_pass.continue_on_partition_error must be true or false")

    output_behavior = config['outputs'].get('existing_output_behavior')
    if output_behavior is not None and str(output_behavior).strip().lower() not in VALID_BEHAVIORS:
        raise ValueError("outputs.existing_output_behavior must be 'skip' or 'overwrite'")

    logger.info("Configuration validated successfully")
    return True
