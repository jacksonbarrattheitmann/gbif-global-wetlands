#!/usr/bin/env python3
"""Check run manifests before publishing outputs (architecture spec section 10, D5/D6).

Manifest format (src/generate_outputs.py): <outputs>/<output_subdir>/run_manifest.json with a
top-level "status" ("complete" | "incomplete") and "products": {<name>: {"complete": bool, ...}}.

Passes only when
  * every ENABLED product in the config (products.<name>.enabled) has an entry in
    <outputs>/<output_subdir>/run_manifest.json with complete == true, and
  * every other outputs/*/run_manifest.json reports status "complete" (or "success").
--allow-incomplete (smoke tests: max_partitions set) accepts complete == false, but the
manifest and the product entry must still exist and must not report a failed status.

Usage: check_manifests.py --config config.yaml --outputs-dir outputs [--allow-incomplete]
Exit code 0 = OK, 1 = refuse, 2 = usage/config error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

OK_STATUSES = {"complete", "success"}
FAILED_STATUSES = {"failed", "error"}


def evaluate(manifest: dict, product: str | None, allow_incomplete: bool) -> tuple[bool, str]:
    products = manifest.get("products")
    if product is not None and isinstance(products, dict):
        entry = products.get(product)
        if not isinstance(entry, dict):
            return False, "no entry for product in manifest"
        status = entry.get("status")
        if status in FAILED_STATUSES:
            return False, f"status={status}"
        complete = entry.get("complete")
        if complete is True:
            return True, "complete"
        if complete is False:
            return allow_incomplete, "incomplete" + (" (allowed)" if allow_incomplete else "")
    status = manifest.get("status")
    if status in OK_STATUSES:
        return True, str(status)
    if status == "incomplete" and allow_incomplete:
        return True, "incomplete (allowed)"
    return False, f"status={status}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    repo = Path(__file__).resolve().parents[2]
    ap.add_argument("--config", default=str(repo / "config.yaml"),
                    help="pipeline config (default: <repo>/config.yaml)")
    ap.add_argument("--outputs-dir", default=str(repo / "outputs"),
                    help="outputs directory to check (default: <repo>/outputs)")
    ap.add_argument("--allow-incomplete", action="store_true")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text()) or {}
    products = cfg.get("products")
    if not isinstance(products, dict) or not products:
        print(f"ERROR: no 'products' section in {args.config}", file=sys.stderr)
        return 2

    outputs = Path(args.outputs_dir)
    failures: list[str] = []
    checked: set[Path] = set()

    print(f"{'product':<26}{'enabled':<9}{'manifest':<46}result")
    for name, pcfg in products.items():
        pcfg = pcfg or {}
        subdir = pcfg.get("output_subdir") or name
        manifest_path = outputs / subdir / "run_manifest.json"
        rel = f"{subdir}/run_manifest.json"
        if not pcfg.get("enabled", False):
            print(f"{name:<26}{'no':<9}{rel:<46}(skipped)")
            continue
        checked.add(manifest_path)
        if not manifest_path.is_file():
            print(f"{name:<26}{'yes':<9}{rel:<46}MISSING")
            failures.append(f"{name}: missing {manifest_path}")
            continue
        try:
            manifest = json.loads(manifest_path.read_text())
        except Exception as exc:  # noqa: BLE001
            print(f"{name:<26}{'yes':<9}{rel:<46}UNREADABLE")
            failures.append(f"{name}: unreadable {manifest_path}: {exc}")
            continue
        ok, desc = evaluate(manifest, name, args.allow_incomplete)
        print(f"{name:<26}{'yes':<9}{rel:<46}{'OK ' if ok else 'BAD '}{desc}")
        if not ok:
            failures.append(f"{name}: {desc} ({manifest_path})")

    for manifest_path in sorted(outputs.glob("*/run_manifest.json")):
        if manifest_path in checked:
            continue
        rel = f"{manifest_path.parent.name}/run_manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text())
        except Exception as exc:  # noqa: BLE001
            failures.append(f"unreadable {manifest_path}: {exc}")
            continue
        ok, desc = evaluate(manifest, None, args.allow_incomplete)
        print(f"{'(not an enabled product)':<26}{'-':<9}{rel:<46}{'OK ' if ok else 'BAD '}{desc}")
        if not ok:
            failures.append(f"{rel}: {desc}")

    if failures:
        print("\nNOT OK:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\nAll manifests OK.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
