#!/usr/bin/env bash
# Publish pipeline outputs (architecture spec section 10, decision D5).
#
#   0. refuse unless every enabled product's run_manifest.json reports status "complete"
#   0b. back up data/outputs -> data/outputs_previous_<YYYYMMDD_HHMMSS>/ (--no-backup). Only the
#       most recent backup is kept: older data/outputs_previous_* folders are removed after it.
#   1. rsync <repo>/outputs/ -> data/outputs/ --delete
#   1b. (--s3-backup) aws s3 sync s3://<bucket>/outputs/ s3://<bucket>/outputs_previous_<YYYYMMDD_HHMMSS>/
#       (no delete; earlier S3 backups are kept)
#   2. aws s3 sync data/outputs/ s3://<bucket>/outputs/ --delete
#   3. aws s3 sync data/ecoregion_subsets/ s3://<bucket>/ecoregion_subsets/   (no delete)
#
# DRY RUN BY DEFAULT: nothing is copied and AWS is never called unless --yes is given.
set -euo pipefail
# Never abort silently: name the failing line (set -e exits without a message otherwise).
trap 'echo "ERROR: publish_outputs.sh aborted at line ${LINENO} (exit $?)" >&2' ERR
# shellcheck source=scripts/local/_common.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

CONFIG="${REPO_DIR}/config.yaml"
EXECUTE=false
BACKUP=true
S3_BACKUP=false
ALLOW_S3_DELETE=false
SKIP_MANIFEST_CHECK=false
AWS_REGION="${AWS_REGION:-ap-southeast-2}"
STAMP="$(date '+%Y%m%d_%H%M%S')"   # backup folder suffix (local + S3)
EXCLUDES=(.DS_Store .Rhistory)

usage() {
  cat <<USAGE
Usage: $(basename "$0") [--dry-run | --yes] [options]

  --dry-run              Show what would happen (default). Local only, never calls AWS.
  --yes                  Actually execute (backup, rsync, S3 sync).
  --no-backup            Do not copy data/outputs to data/outputs_previous_${STAMP}/ first
                         (otherwise only this newest local backup is kept; older
                         data/outputs_previous_* folders are removed).
  --s3-backup            Before step 2, copy s3://${S3_BUCKET}/outputs/ to
                         s3://${S3_BUCKET}/outputs_previous_${STAMP}/ (aws s3 sync, no delete;
                         server-side copy, previous S3 backups are kept).
  --allow-s3-delete      Permit step 2 to delete objects under s3://${S3_BUCKET}/outputs/
                         (with --yes the deletions are previewed first and the script stops
                         if there are any, unless this flag is given).
  --skip-manifest-check  Publish even if manifests are missing/failed (not recommended).
  --config FILE          Config used to find enabled products (default: repo config.yaml).

Environment: REPO_DIR=${REPO_DIR}
             DATA_DIR=${DATA_DIR}
             S3_BUCKET=${S3_BUCKET}  AWS_REGION=${AWS_REGION}
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) EXECUTE=false; shift ;;
    --yes) EXECUTE=true; shift ;;
    --no-backup) BACKUP=false; shift ;;
    --s3-backup) S3_BACKUP=true; shift ;;
    --allow-s3-delete) ALLOW_S3_DELETE=true; shift ;;
    --skip-manifest-check) SKIP_MANIFEST_CHECK=true; shift ;;
    --config) CONFIG="${2:?}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1 (see --help)" ;;
  esac
done

SRC="${REPO_DIR}/outputs"
DEST="${DATA_DIR}/outputs"
SUBSETS="${DATA_DIR}/ecoregion_subsets"
BACKUP_DIR="${DATA_DIR}/outputs_previous_${STAMP}"
S3_OUTPUTS="s3://${S3_BUCKET}/outputs/"
S3_SUBSETS="s3://${S3_BUCKET}/ecoregion_subsets/"
S3_BACKUP_PREFIX="s3://${S3_BUCKET}/outputs_previous_${STAMP}/"

RSYNC_EXCLUDES=()
S3_EXCLUDES=()
for e in "${EXCLUDES[@]}"; do
  RSYNC_EXCLUDES+=(--exclude "${e}")
  S3_EXCLUDES+=(--exclude "*${e}")
done

# Run a command, or only print it in dry-run mode.
run() {
  if [ "${EXECUTE}" = true ]; then
    printf '+ '; print_cmd "$@"
    "$@"
  else
    printf '[dry-run] '; print_cmd "$@"
  fi
}

sizes() {
  local label="$1" p
  echo "--- sizes (${label}) ---"
  for p in "${SRC}" "${DEST}" "${SUBSETS}"; do
    if [ -d "${p}" ]; then
      printf '%10s  %s (%s files)\n' "$(du -sh "${p}" | cut -f1)" "${p}" "$(find "${p}" -type f | wc -l | tr -d ' ')"
    else
      printf '%10s  %s\n' "-" "${p} (missing)"
    fi
  done
  if [ "${EXECUTE}" = true ]; then
    for p in "${S3_OUTPUTS}" "${S3_SUBSETS}"; do
      printf '%s: ' "${p}"
      # aws s3 ls exits 1 on an empty prefix; under pipefail that must not abort the script.
      { aws s3 ls "${p}" --recursive --summarize --region "${AWS_REGION}" 2>/dev/null || true; } \
        | awk '/Total Objects/{o=$3} /Total Size/{s=$3} END{printf "%s objects, %.2f GB\n", o+0, s/1e9}'
    done
  fi
}

if [ "${EXECUTE}" = true ]; then
  log "MODE: EXECUTE (--yes)"
else
  log "MODE: DRY RUN (nothing will be changed; AWS is not called). Re-run with --yes to publish."
fi
[ -d "${SRC}" ] || die "repo outputs not found: ${SRC}"
[ -d "${DATA_DIR}" ] || die "DATA_DIR not found: ${DATA_DIR}"
[ -f "${CONFIG}" ] || die "config not found: ${CONFIG}"

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  ACTIVE="$(docker ps --filter "name=^${RUN_PREFIX}-" --format '{{.Names}}')"
  [ -z "${ACTIVE}" ] || die "a pipeline run is still active (${ACTIVE//$'\n'/, }); publish after it finished"
fi

if [ "${EXECUTE}" = true ]; then
  command -v aws >/dev/null || die "aws CLI not found"
  aws sts get-caller-identity --query Arn --output text >/dev/null \
    || die "AWS credentials not valid (aws sso login / aws configure)"
fi

sizes "before"

log "Step 0: manifest check (${CONFIG})"
if ! run_yaml_python "${COMMON_DIR}/check_manifests.py" --config "${CONFIG}" --outputs-dir "${SRC}"; then
  if [ "${SKIP_MANIFEST_CHECK}" = true ]; then
    warn "manifest check failed but --skip-manifest-check was given; continuing"
  else
    die "manifest check failed; fix the run (or pass --skip-manifest-check deliberately)"
  fi
fi

if [ "${EXECUTE}" = true ]; then
  log "Previewing S3 deletions under ${S3_OUTPUTS} (read-only --dryrun)"
  DELETES="$(aws s3 sync "${SRC}/" "${S3_OUTPUTS}" --delete --dryrun --region "${AWS_REGION}" "${S3_EXCLUDES[@]}" \
             | grep '^(dryrun) delete:' || true)"
  N_DELETES="$(printf '%s' "${DELETES}" | grep -c . || true)"
  if [ "${N_DELETES}" -gt 0 ]; then
    printf '%s\n' "${DELETES}" | head -n 50
    [ "${N_DELETES}" -le 50 ] || echo "... (${N_DELETES} total)"
    [ "${ALLOW_S3_DELETE}" = true ] \
      || die "${N_DELETES} S3 objects would be deleted; re-run with --allow-s3-delete if intended"
  fi
fi

log "Step 0b: backup ${DEST} -> ${BACKUP_DIR}"
if [ "${BACKUP}" = false ]; then
  echo "skipped (--no-backup)"
elif [ -d "${DEST}" ] && [ -n "$(ls -A "${DEST}")" ]; then
  run rsync -a --delete "${DEST}/" "${BACKUP_DIR}/"
  # Keep only the most recent previous backup (the one just written).
  for old in "${DATA_DIR}"/outputs_previous_*; do
    [ -d "${old}" ] || continue
    [ "${old}" = "${BACKUP_DIR}" ] && continue
    run rm -rf "${old}"
  done
else
  echo "nothing to back up (${DEST} missing or empty)"
fi

log "Step 1: rsync ${SRC}/ -> ${DEST}/ (--delete)"
if [ "${EXECUTE}" = true ]; then
  mkdir -p "${DEST}"
  run rsync -a --delete --itemize-changes "${RSYNC_EXCLUDES[@]}" "${SRC}/" "${DEST}/"
else
  printf '[dry-run] '; print_cmd rsync -a --delete "${RSYNC_EXCLUDES[@]}" "${SRC}/" "${DEST}/"
  echo "local preview of changes (rsync -n):"
  if [ -d "${DEST}" ]; then
    rsync -an --delete --itemize-changes "${RSYNC_EXCLUDES[@]}" "${SRC}/" "${DEST}/" | head -n 100
  else
    echo "(${DEST} does not exist yet: everything would be copied)"
  fi
fi

log "Step 1b: S3 backup ${S3_OUTPUTS} -> ${S3_BACKUP_PREFIX} (no delete)"
if [ "${S3_BACKUP}" = true ]; then
  run aws s3 sync "${S3_OUTPUTS}" "${S3_BACKUP_PREFIX}" --region "${AWS_REGION}" --no-progress
else
  echo "skipped (pass --s3-backup to keep a copy of the current S3 outputs)"
fi

log "Step 2: S3 sync ${DEST}/ -> ${S3_OUTPUTS} (--delete)"
run aws s3 sync "${DEST}/" "${S3_OUTPUTS}" --delete --region "${AWS_REGION}" --no-progress "${S3_EXCLUDES[@]}"

log "Step 3: S3 sync ${SUBSETS}/ -> ${S3_SUBSETS} (no delete)"
if [ -d "${SUBSETS}" ]; then
  run aws s3 sync "${SUBSETS}/" "${S3_SUBSETS}" --region "${AWS_REGION}" --no-progress "${S3_EXCLUDES[@]}"
else
  echo "skipped: ${SUBSETS} does not exist"
fi

sizes "after"
if [ "${EXECUTE}" = true ]; then
  log "Publish complete."
else
  log "Dry run complete. Nothing was changed. Re-run with --yes to publish."
fi
