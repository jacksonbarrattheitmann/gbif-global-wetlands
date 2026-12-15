#!/usr/bin/env python3
"""Write a smoke-test config (config.smoke.yaml, gitignored) from config.yaml + overrides.

Architecture spec section 9. Comments of the base config are not preserved.

Presets:
  --preset mac          max_partitions 2, 4 workers, sensitivity_2020 disabled, annual years
                        2020-2021, GWL tile bbox 140,-40,155,-25 (eastern Australia),
                        pixel counts capped (2 GWL tiles per year, 200 2020-COG windows),
                        existing_partition_behavior overwrite
  --preset workstation  max_partitions 5, all products as configured, pixel counts capped
                        (4 tiles per year, 2000 windows), overwrite
--partition-start N starts the partition window at partition N (1-based), e.g. 5000 to hit
a populous partition. Explicit options override the preset. With --smoke-root, temp_dir also moves under it
(<smoke-root>/tmp) unless --temp-dir is given.

Examples:
  python3 scripts/local/make_smoke_config.py --preset mac --data-root ../data \\
      --smoke-root ../data/smoke --ecoregions 186 187
  python3 scripts/local/make_smoke_config.py --preset workstation \\
      --smoke-root "$HOME/gbif_global_wetlands/data/smoke" --out -   # print to stdout
  python3 scripts/local/make_smoke_config.py --set processing.gbif_pass.start_method=spawn
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DATA_PREFIX = "${HOME}/gbif_global_wetlands/data"
REPO_OUTPUTS_PREFIX = "${REPO_DIR}/outputs"

PRESETS: dict[str, dict[str, Any]] = {
    "mac": {
        "max_partitions": 2,
        "workers": 4,
        "disable": ["sensitivity_2020"],
        "years": [2020, 2021],
        "bbox": [140.0, -40.0, 155.0, -25.0],
        "max_tiles": 2,
        "max_windows": 200,
        "existing_partition_behavior": "overwrite",
    },
    "workstation": {
        "max_partitions": 5,
        "max_tiles": 4,
        "max_windows": 2000,
        "existing_partition_behavior": "overwrite",
    },
}


def set_dotted(cfg: dict, dotted: str, value: Any, create: bool = True) -> None:
    node = cfg
    parts = dotted.split(".")
    for key in parts[:-1]:
        if key not in node or node[key] is None:
            if not create:
                raise KeyError(dotted)
            node[key] = {}
        node = node[key]
        if not isinstance(node, dict):
            raise TypeError(f"{dotted}: '{key}' is not a mapping")
    node[parts[-1]] = value


def replace_prefix(value: Any, old: str, new: str) -> Any:
    if isinstance(value, dict):
        return {k: replace_prefix(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [replace_prefix(v, old, new) for v in value]
    if isinstance(value, str) and value.startswith(old):
        return new + value[len(old):]
    return value


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default=str(REPO_DIR / "config.yaml"), help="base config (default: repo config.yaml)")
    ap.add_argument("--out", default=str(REPO_DIR / "config.smoke.yaml"), help="output path, '-' for stdout")
    ap.add_argument("--preset", choices=sorted(PRESETS))
    ap.add_argument("--data-root", help=f"replace the '{DEFAULT_DATA_PREFIX}' prefix of all paths")
    ap.add_argument("--smoke-root", help="redirect output_root (and every ${REPO_DIR}/outputs path), "
                                         "intermediate_dir, ecoregion_subsets_dir, log_dir and log file "
                                         "under this directory (keeps smoke results out of the "
                                         "repo outputs/ and the real intermediates)")
    ap.add_argument("--output-root", help="local_storage.output_root")
    ap.add_argument("--intermediate-dir", help="local_storage.intermediate_dir")
    ap.add_argument("--log-file", help="logging.log_file")
    ap.add_argument("--temp-dir", help="local_storage.temp_dir (default with --smoke-root: <smoke-root>/tmp)")
    ap.add_argument("--max-partitions", type=int)
    ap.add_argument("--partition-start", type=int,
                    help="processing.gbif_pass.partition_start (1-based first partition, e.g. 5000 "
                         "for a populous one; intermediates keep the true partition index)")
    ap.add_argument("--workers", type=int, help="processing.gbif_pass.parallel_workers")
    ap.add_argument("--existing-partition-behavior", choices=["overwrite", "skip"])
    ap.add_argument("--max-tiles", type=int,
                    help="processing.pixel_counts.max_tiles (GWL_FCS30D tiles per year; 0 = no cap)")
    ap.add_argument("--max-windows", type=int,
                    help="processing.pixel_counts.max_windows (2020 COG block windows; 0 = no cap)")
    ap.add_argument("--disable", action="append", default=[], metavar="PRODUCT")
    ap.add_argument("--enable", action="append", default=[], metavar="PRODUCT")
    ap.add_argument("--years", type=int, nargs="+", help="annual product / GWL_FCS30D years")
    ap.add_argument("--bbox", type=float, nargs=4, metavar=("MINX", "MINY", "MAXX", "MAXY"),
                    help="gwl_fcs30d.tile_filter_bbox")
    ap.add_argument("--ecoregions", type=int, nargs="+", help="products.ecoregion_point_export.ecoregions")
    ap.add_argument("--set", action="append", default=[], metavar="DOTTED.KEY=YAML_VALUE",
                    help="generic override, value parsed as YAML (repeatable)")
    return ap.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    preset = PRESETS.get(args.preset or "", {})

    def opt(name: str):
        value = getattr(args, name)
        if value in (None, []):
            return preset.get(name)
        return value

    cfg = yaml.safe_load(Path(args.base).read_text())
    if not isinstance(cfg, dict):
        print(f"ERROR: {args.base} is not a YAML mapping", file=sys.stderr)
        return 2

    if args.data_root:
        cfg = replace_prefix(cfg, DEFAULT_DATA_PREFIX, os.path.abspath(os.path.expanduser(args.data_root)))

    if args.smoke_root:
        root = os.path.abspath(os.path.expanduser(args.smoke_root))
        # Every path under the repo outputs/ tree (output_root and legacy output_dir) moves.
        cfg = replace_prefix(cfg, REPO_OUTPUTS_PREFIX, f"{root}/outputs")
        set_dotted(cfg, "local_storage.output_root", f"{root}/outputs")
        set_dotted(cfg, "local_storage.log_dir", f"{root}/logs")
        set_dotted(cfg, "local_storage.intermediate_dir", f"{root}/intermediate")
        set_dotted(cfg, "local_storage.ecoregion_subsets_dir", f"{root}/ecoregion_subsets")
        set_dotted(cfg, "logging.log_file", f"{root}/logs/pipeline_smoke.log")
        set_dotted(cfg, "local_storage.temp_dir", f"{root}/tmp")
    if args.temp_dir:
        set_dotted(cfg, "local_storage.temp_dir", os.path.abspath(os.path.expanduser(args.temp_dir)))
    if args.output_root:
        cfg = replace_prefix(cfg, REPO_OUTPUTS_PREFIX, args.output_root)
        set_dotted(cfg, "local_storage.output_root", args.output_root)
    if args.intermediate_dir:
        set_dotted(cfg, "local_storage.intermediate_dir", args.intermediate_dir)
    if args.log_file:
        set_dotted(cfg, "logging.log_file", args.log_file)

    if opt("max_partitions") is not None:
        set_dotted(cfg, "processing.gbif_pass.max_partitions", opt("max_partitions"))
    if args.partition_start is not None:
        if args.partition_start < 1:
            print("ERROR: --partition-start is 1-based (>= 1)", file=sys.stderr)
            return 2
        set_dotted(cfg, "processing.gbif_pass.partition_start", args.partition_start)
    if opt("workers") is not None:
        set_dotted(cfg, "processing.gbif_pass.parallel_workers", opt("workers"))
    for name, key in (("max_tiles", "processing.pixel_counts.max_tiles"),
                      ("max_windows", "processing.pixel_counts.max_windows")):
        if opt(name) is not None:
            set_dotted(cfg, key, opt(name) or None)   # 0 = no cap
    if opt("existing_partition_behavior"):
        set_dotted(cfg, "processing.gbif_pass.existing_partition_behavior", opt("existing_partition_behavior"))

    products = cfg.get("products") or {}
    disable = list(preset.get("disable", [])) + list(args.disable)
    for name, enabled in [(n, False) for n in disable] + [(n, True) for n in args.enable]:
        if name not in products:
            print(f"ERROR: unknown product '{name}' (known: {', '.join(products) or 'none'})", file=sys.stderr)
            return 2
        products[name]["enabled"] = enabled

    years = opt("years")
    if years:
        years = sorted(set(years))
        set_dotted(cfg, "gwl_fcs30d.years", years)
        cfg["gwl_fcs30d"].pop("year_min", None)
        cfg["gwl_fcs30d"].pop("year_max", None)
        if "annual_gwl_fcs30d" in products:
            products["annual_gwl_fcs30d"]["year_min"] = years[0]
            products["annual_gwl_fcs30d"]["year_max"] = years[-1]
            if "years" in products["annual_gwl_fcs30d"]:
                products["annual_gwl_fcs30d"]["years"] = years
    bbox = opt("bbox")
    if bbox:
        set_dotted(cfg, "gwl_fcs30d.tile_filter_bbox", [float(v) for v in bbox])
    if args.ecoregions:
        if "ecoregion_point_export" not in products:
            print("ERROR: --ecoregions given but products.ecoregion_point_export missing", file=sys.stderr)
            return 2
        products["ecoregion_point_export"]["ecoregions"] = args.ecoregions

    for item in args.set:
        if "=" not in item:
            print(f"ERROR: --set expects KEY=VALUE, got '{item}'", file=sys.stderr)
            return 2
        key, raw = item.split("=", 1)
        set_dotted(cfg, key.strip(), yaml.safe_load(raw))

    header = (
        "# GENERATED by scripts/local/make_smoke_config.py - do not edit, do not commit.\n"
        f"# base: {args.base}\n# args: {' '.join(argv)}\n"
    )
    text = header + yaml.safe_dump(cfg, sort_keys=False, default_flow_style=False)
    if args.out == "-":
        sys.stdout.write(text)
    else:
        Path(args.out).write_text(text)
        print(f"wrote {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
