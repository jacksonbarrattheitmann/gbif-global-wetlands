#!/usr/bin/env bash
# Show the state of detached pipeline runs (decision D12): containers, recent log lines,
# per-product intermediate partition counts, disk space and the latest run manifests.
# Read-only: safe to run at any time, including while a run is active.
set -euo pipefail
# shellcheck source=scripts/local/_common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

LINES=25
INTERMEDIATE_DIR="${INTERMEDIATE_DIR:-${DATA_DIR}/intermediate}"
LOG_FILE="${LOG_FILE:-${DATA_DIR}/logs/pipeline.log}"
# Partition count of the GBIF snapshot (2026-12-01: 10,139 files). Used only when no
# pass-stats json is found. With max_partitions set, the stats json is authoritative.
TOTAL_PARTITIONS_FALLBACK="${TOTAL_PARTITIONS:-10139}"

usage() {
  cat <<USAGE
Usage: $(basename "$0") [--lines N] [--log FILE]

Environment: DATA_DIR=${DATA_DIR}
             REPO_DIR=${REPO_DIR}
             INTERMEDIATE_DIR=${INTERMEDIATE_DIR}
             TOTAL_PARTITIONS (fallback when no pass stats json exists; default 10139)
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --lines|-n) LINES="${2:?}"; shift 2 ;;
    --log) LOG_FILE="${2:?}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

section() { printf '\n=== %s ===\n' "$*"; }

section "Containers (${RUN_PREFIX}-*)"
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  docker ps -a --filter "name=^${RUN_PREFIX}-" \
    --format 'table {{.Names}}\t{{.Status}}\t{{.RunningFor}}\t{{.Image}}'
  RUNNING="$(docker ps --filter "name=^${RUN_PREFIX}-" --format '{{.Names}}')"
  if [ -n "${RUNNING}" ]; then
    echo
    # shellcheck disable=SC2086
    docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.PIDs}}' ${RUNNING}
  fi
  for c in $(docker ps -a --filter "name=^${RUN_PREFIX}-" --filter status=exited --format '{{.Names}}'); do
    code="$(docker inspect -f '{{.State.ExitCode}}' "${c}")"
    finished="$(docker inspect -f '{{.State.FinishedAt}}' "${c}")"
    echo "exited: ${c} exit_code=${code} finished=${finished}"
  done
else
  echo "docker not available or daemon not reachable"
fi

section "Log tail: ${LOG_FILE}"
if [ -f "${LOG_FILE}" ]; then
  tail -n "${LINES}" "${LOG_FILE}"
  echo "(last modified: $(date -r "${LOG_FILE}" '+%Y-%m-%d %H:%M:%S'))"
else
  echo "not found"
fi

section "Intermediate partitions: ${INTERMEDIATE_DIR}"
if command -v python3 >/dev/null 2>&1; then
  python3 - "${INTERMEDIATE_DIR}" "${TOTAL_PARTITIONS_FALLBACK}" <<'PYEOF'
import json, sys, time
from pathlib import Path

root = Path(sys.argv[1])
fallback = int(sys.argv[2])
if not root.is_dir():
    print(f"not found: {root}")
    sys.exit(0)

# Totals come from <product>/_pass_stats.json (written by src/gbif_pass.py at the START of
# each pass with status "running" and again at the end); while a pass is running the
# parquet count is the live progress.
print(f"{'product':<26}{'files':>8}{'total':>8}{'pct':>8}{'size':>10}  last write           last pass")
for d in sorted(p for p in root.iterdir() if p.is_dir()):
    files = [f for f in d.iterdir() if f.is_file() and f.suffix == ".parquet"]
    size = sum(f.stat().st_size for f in files)
    last = max((f.stat().st_mtime for f in files), default=None)
    last_s = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last)) if last else "-"
    total, last_pass = fallback, "no _pass_stats.json"
    stats_path = d / "_pass_stats.json"
    if stats_path.is_file():
        try:
            st = json.loads(stats_path.read_text())
            total = int(st.get("max_partitions") or st.get("total_partitions") or fallback)
            run = (st.get("runs") or [{}])[-1]
            cov = st.get("coverage") or {}
            when = run.get('finished_at') or f"started {run.get('started_at')}"
            last_pass = (f"{st.get('status', run.get('status'))} {str(when)[:27]} "
                         f"missing={cov.get('missing_count')} failed={len(run.get('partitions_failed') or [])}")
        except Exception as exc:
            last_pass = f"unreadable stats ({exc})"
    pct = f"{100 * len(files) / total:.1f}%" if total else "-"
    print(f"{d.name:<26}{len(files):>8}{total:>8}{pct:>8}{size / 1e9:>8.2f}GB  {last_s:<20} {last_pass}")
PYEOF
else
  for d in "${INTERMEDIATE_DIR}"/*/; do
    [ -d "${d}" ] || continue
    printf '%-26s %8s\n' "$(basename "${d}")" "$(find "${d}" -maxdepth 1 -name '*.parquet' | wc -l | tr -d ' ')"
  done
fi
failed_file="${DATA_DIR}/logs/failed_partitions.txt"
if [ -f "${failed_file}" ]; then
  echo "failed partitions listed in ${failed_file}: $(($(wc -l < "${failed_file}") - 1))"
fi

section "Disk"
df -h "${DATA_DIR}" "${REPO_DIR}" 2>/dev/null | awk 'NR==1 || !seen[$0]++'

section "Run manifests: ${REPO_DIR}/outputs/*/run_manifest.json"
if command -v python3 >/dev/null 2>&1; then
  python3 - "${REPO_DIR}/outputs" <<'PYEOF'
import json, sys
from pathlib import Path
found = False
for m in sorted(Path(sys.argv[1]).glob("*/run_manifest.json")):
    found = True
    try:
        d = json.loads(m.read_text())
    except Exception as exc:
        print(f"{m.parent.name:<28} UNREADABLE ({exc})")
        continue
    get = lambda *ks: next((d[k] for k in ks if k in d), "-")
    prods = d.get("products") or {}
    per = ", ".join(f"{k}:{'complete' if v.get('complete') else 'incomplete'}" for k, v in prods.items())
    print(f"{m.parent.name:<28} status={get('status')} generated={get('generated_at')} "
          f"commit={str(get('git_commit'))[:10]} dirty={get('git_dirty')} "
          f"snapshot={(d.get('gbif') or {}).get('snapshot_date', '-')}")
    if per:
        print(f"{'':<28} {per}")
if not found:
    print("none found")
PYEOF
else
  ls -l "${REPO_DIR}"/outputs/*/run_manifest.json 2>/dev/null || echo "none found"
fi

section "Recent run records: ${DATA_DIR}/logs/runs"
if ls "${DATA_DIR}"/logs/runs/*.txt >/dev/null 2>&1; then
  # shellcheck disable=SC2012
  ls -t "${DATA_DIR}"/logs/runs/*.txt | head -n 3 | while read -r f; do
    grep -E '^(name|started|git_commit|config)=' "${f}" | tr '\n' ' '
    echo
  done
else
  echo "none"
fi
