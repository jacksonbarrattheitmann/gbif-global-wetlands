"""
Main pipeline orchestration (revision 2026).

Stages, in order:
  wetland-cog          prepare_wetlands_cog (GWL_FCS30 2020 COG)
  sensitivity-cog      prepare_wetland_sensitivity_cog (only if sensitivity_2020 is enabled)
  ecoregion-fill       prepare_ecoregion_fill: coastal-filled ecoregion raster (D15; no-op when
                       ecoregion.coastal_fill_pixels is 0 or the file exists and rebuild is false)
  gwl-prepare          prepare_gwl_fcs30d (only if annual_gwl_fcs30d is enabled; module optional)
  gbif-pass            gbif_pass: single GBIF read feeding all enabled products (D1)
  pixel-counts         wetland_pixel_counts (2020 COG and GWL_FCS30D per year, by ecoregion)
  ecoregion-wetlands   export_ecoregion_wetlands (only if ecoregion_point_export is enabled; module optional)
  outputs              generate_outputs: aggregate products + run manifests
"""

import argparse
import importlib
import importlib.util
import inspect
import sys
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from loguru import logger

from utils import load_config, product_enabled, setup_logging, validate_config

# Stage name -> (candidate modules in preference order, product that gates the stage or None).
STAGES: Dict[str, Tuple[List[str], Optional[str]]] = {
    'wetland-cog': (['prepare_wetlands_cog'], None),
    'sensitivity-cog': (['prepare_wetland_sensitivity_cog'], 'sensitivity_2020'),
    'ecoregion-fill': (['prepare_ecoregion_fill'], None),
    'gwl-prepare': (['prepare_gwl_fcs30d'], 'annual_gwl_fcs30d'),
    'gbif-pass': (['gbif_pass'], None),
    'pixel-counts': (['wetland_pixel_counts'], None),
    'ecoregion-wetlands': (['export_ecoregion_wetlands'], 'ecoregion_point_export'),
    'outputs': (['generate_outputs'], None),
}


def _resolve_stage_entry(stage: str) -> Optional[Tuple[str, Callable[[str], None]]]:
    """Return (module name, main function) for the first available module of a stage."""
    for module_name in STAGES[stage][0]:
        if importlib.util.find_spec(module_name) is not None:
            return module_name, importlib.import_module(module_name).main
    return None


def _call_stage_main(stage_main: Callable[..., Any], module_name: str, config_path: str) -> None:
    """
    Call a stage's main() with the config path. Supported signatures:
    main(config_path), main(argv) (argparse list) and main() (reads sys.argv).
    A non-zero int return value or SystemExit code fails the stage.
    """
    params = inspect.signature(stage_main).parameters
    argv = ['--config', config_path]
    saved_argv = sys.argv
    try:
        if 'config_path' in params:
            result = stage_main(config_path)
        elif 'argv' in params:
            result = stage_main(argv)
        else:
            sys.argv = [module_name] + argv
            result = stage_main()
    except SystemExit as exc:
        result = exc.code
    finally:
        sys.argv = saved_argv
    if isinstance(result, int) and result != 0:
        raise RuntimeError(f"{module_name}.main returned exit code {result}")
    if isinstance(result, str):
        raise RuntimeError(f"{module_name}.main exited: {result}")


def run_pipeline(config_path: str, stages: List[str]) -> int:
    """
    Run the selected stages in pipeline order.

    Args:
        config_path: Path to configuration file
        stages: Stage names to run (others are skipped)

    Returns:
        Process exit code (0 success, 1 failure)
    """
    start_time = datetime.now()
    config = load_config(config_path)
    setup_logging(config)
    logger.info("=" * 80)
    logger.info(f"GBIF GLOBAL WETLANDS PIPELINE | config={config_path} | snapshot={config['gbif']['snapshot_date']}")
    logger.info("=" * 80)

    try:
        validate_config(config)
        enabled = [name for name in (config.get('products') or {}) if product_enabled(config, name)]
        logger.info(f"Enabled products: {', '.join(enabled) or 'none'}")
        logger.info(f"Stages requested: {', '.join(stages) or 'none'}")

        for stage in STAGES:
            if stage not in stages:
                logger.info(f"[{stage}] skipped (flag)")
                continue
            gate = STAGES[stage][1]
            if gate is not None and not product_enabled(config, gate):
                logger.info(f"[{stage}] skipped ({gate} disabled)")
                continue
            entry = _resolve_stage_entry(stage)
            if entry is None:
                logger.warning(f"[{stage}] not available yet (module {STAGES[stage][0][0]} missing); skipped")
                continue
            module_name, stage_main = entry
            logger.info("=" * 80)
            logger.info(f"[{stage}] running {module_name}.main")
            stage_start = time.monotonic()
            _call_stage_main(stage_main, module_name, config_path)
            logger.info(f"[{stage}] done in {(time.monotonic() - stage_start) / 60:.1f} min")

        logger.info("=" * 80)
        logger.info(f"PIPELINE COMPLETED in {datetime.now() - start_time}")
        return 0
    except Exception:
        logger.exception(f"PIPELINE FAILED after {datetime.now() - start_time}")
        return 1


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(
        description="GBIF Global Wetlands Analysis Pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python src/run_pipeline.py --config config.yaml
  python src/run_pipeline.py --skip-wetland-cog --skip-sensitivity-cog --skip-gwl-prepare
  python src/run_pipeline.py --only outputs
        """,
    )
    parser.add_argument("--config", type=str, default="config.yaml",
                        help="Path to configuration file (default: config.yaml)")
    parser.add_argument("--only", choices=list(STAGES), action="append", default=None,
                        help="Run only this stage (repeatable); overrides --skip-* flags")
    for stage in STAGES:
        parser.add_argument(f"--skip-{stage}", action="store_true", help=f"Skip the {stage} stage")
    args = parser.parse_args()

    if args.only:
        stages = list(args.only)
    else:
        stages = [stage for stage in STAGES if not getattr(args, f"skip_{stage.replace('-', '_')}")]
    sys.exit(run_pipeline(args.config, stages))


if __name__ == "__main__":
    main()
