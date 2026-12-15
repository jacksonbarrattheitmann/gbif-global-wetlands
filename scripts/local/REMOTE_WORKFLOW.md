# Remote workflow on the workstation (revision 2026)

End-to-end steps for running the pipeline on the analysis workstation (`<workstation>`:
Ubuntu, 32 cores, 256 GB RAM, Docker). Design decisions D5, D11, D12, D14-D16 and spec
sections 9-10 are in `helpers/revision_2026_architecture.md`.

Order: **build image -> preflight -> ecoregion-fill + gwl-prepare (detached) -> smoke ->
full run -> publish.**

Layout on the workstation (all scripts derive these paths from their own location; override
with `REPO_DIR=` / `DATA_DIR=` if needed):

```
$HOME/gbif_global_wetlands/gbif-global-wetlands   # this repo (REPO_DIR)
$HOME/gbif_global_wetlands/data                   # data root (DATA_DIR), mirrors the S3 bucket layout
```

How a run works: the Docker image (`gbif-wetlands`) is the software environment only. Every
run bind-mounts the repo checkout read-only at its host path, the repo `outputs/` read-write
(D5: final outputs land in the repo), and `DATA_DIR` read-write, and runs as your own uid so
nothing ends up root-owned. A tmpfs is mounted at `/tmp` inside the container (default 8 GB,
`--tmpfs-size`) and used as `TMPDIR`: the worker pool needs a writable temp dir that supports
unix sockets, and neither the image layer (as a non-root uid on some hosts) nor a Docker Desktop
bind mount guarantees one. Large temporary files (staged COGs) go to `local_storage.temp_dir`
in the data dir, not to `/tmp`. Rebuild the image only when `Dockerfile` or `requirements.txt`
change; code and config changes are picked up from the checkout.

## 0. Manual checklist (user, on the workstation)

- [ ] `cd $HOME/gbif_global_wetlands/gbif-global-wetlands && git pull --ff-only`
- [ ] AWS credentials for the project bucket (only needed for `sync_data_from_s3.sh` and
      `publish_outputs.sh`; GBIF and GWL_FCS30D are read anonymously):
      `aws sso login` (or `aws configure`), then `aws sts get-caller-identity`.
- [ ] Docker usable without sudo: `docker info`. If not: `sudo usermod -aG docker $USER`,
      log out and back in.
- [ ] If earlier (legacy) container runs left root-owned files, fix ownership once:
      `sudo chown -R $(id -u):$(id -g) $HOME/gbif_global_wetlands/data/logs $HOME/gbif_global_wetlands/data/intermediate`
      (`remote_preflight.sh` reports such paths).
- [ ] Optional, for remote verification by the orchestrator: authorise the dev Mac's SSH
      public key on `<workstation>` (`~/.ssh/authorized_keys`).

Status 2026-12-15: public-key SSH auth from the dev Mac to `<workstation>` was refused (key
not yet authorised), so nothing on the workstation has been verified remotely. Run
`scripts/local/remote_preflight.sh` there and share its output.

## 1. Build the image

```bash
cd $HOME/gbif_global_wetlands/gbif-global-wetlands
docker build -t gbif-wetlands .          # ~5 min: rasterio is compiled against the image GDAL
```

Base image `ghcr.io/osgeo/gdal:ubuntu-small-3.11.5` (GDAL 3.11.5 with ZSTD).

If the build fails with `Temporary failure resolving 'archive.ubuntu.com'` while
`docker run --rm <image> getent hosts archive.ubuntu.com` works, the cause is Docker >= 29
mounting `/etc/resolv.conf` as mode 0640 so apt's unprivileged `_apt` user cannot read it. The
Dockerfile runs apt's sandbox as root (`APT::Sandbox::User=root`) for that reason; keep it.
Pipeline containers run as the calling user, whom Docker's ACL on the file covers, so runtime
S3 reads are unaffected. `DOCKER_NETWORK=host` (or `run_detached.sh --network host`) remains
available for hosts where bridge-network DNS is genuinely broken; `remote_preflight.sh` checks
container DNS.

## 2. Preflight (go/no-go)

```bash
scripts/local/remote_preflight.sh        # read-only; PASS/WARN/FAIL per check, non-zero exit on FAIL
scripts/local/verify_setup.sh            # optional quick check incl. a write test as the container user
```

Checks: docker and group, image GDAL/ZSTD and tools, repo commit/upstream/dirty state,
AWS identity, GBIF snapshot 2026-12-01 and GWL_FCS30D index reachable, free disk
(>= 400 GB recommended, `MIN_FREE_GB`), input rasters, the proximity COG (FAIL if missing;
WARN if its declared nodata is not none/255, which `sensitivity_2020` would refuse),
GWL_FCS30D years present, at least 150 GB free while the GWL_FCS30D download is incomplete
(FAIL otherwise; `GWL_MIN_FREE_GB`), file ownership.

If inputs are missing: `scripts/local/sync_data_from_s3.sh` (creates the data layout, does not
sync outputs unless `--with-outputs`). The proximity COG
(`data/wetlands_data/cog/wetlands_sensitivity_proximity_px3_cog.tif`) is not in S3; it already
exists on the workstation.

## 3. Prepare inputs: ecoregion coastal fill + GWL_FCS30D download (detached)

```bash
scripts/local/run_detached.sh --name gbif-run-prepare -- --only ecoregion-fill --only gwl-prepare
scripts/local/run_status.sh              # or: docker logs -f --tail 100 gbif-run-prepare
```

- `ecoregion-fill` (D15, ~20 s, ~4 GB RAM) writes
  `data/ecoregion_data/resolve_ecoregion_2017_filled_2px.tif` (+ `.json` stats sidecar);
  skipped when the file exists (`processing.ecoregion_fill.rebuild: true` or
  `python src/prepare_ecoregion_fill.py --rebuild` to rebuild). `ecoregion.coastal_fill_pixels: 0`
  disables it and every stage then uses the raw raster.
- `gwl-prepare` downloads ~83 GB for 2000-2022. Re-running the same command resumes (already
  downloaded tiles are kept). Per-year VRTs are written to `data/wetlands_data/GWL_FCS30D/vrt/`.

## 4. Smoke test (5 partitions, all products, detached)

```bash
scripts/local/smoke_test_pipeline.sh --detach
# when gbif-run-smoke-* has exited (run_status.sh):
scripts/local/smoke_test_pipeline.sh --check-only
```

Smoke results go to `data/smoke/` (outputs, intermediates, temp, logs), never into the repo
`outputs/` or the real intermediates. The script regenerates `config.smoke.yaml` (gitignored)
on every run; nothing is edited by hand. It refuses a `--smoke-root` that is, or contains,
`$HOME`, the repo or `DATA_DIR` (it clears `outputs/`, `intermediate/`, `ecoregion_subsets/`
and `tmp/` under the smoke root).
The smoke run skips only `wetland-cog` and `sensitivity-cog`; `ecoregion-fill` and `gwl-prepare`
are no-ops after step 3, and `pixel-counts` is capped (`processing.pixel_counts.max_tiles` /
`max_windows` from the preset) so it does not scan the globe.

The first GBIF partitions are small and sparse. To exercise every product (incl. the ecoregion
point export) with real data, start the window at a populous partition with
`--partition-start` (`processing.gbif_pass.partition_start`, 1-based; intermediates keep the
true partition index, e.g. `..._05000.parquet`):

```bash
scripts/local/smoke_test_pipeline.sh --detach -- --partition-start 5000 --max-partitions 5
```

## 5. Full run (detached; survives SSH disconnect)

```bash
scripts/local/run_detached.sh --name gbif-run-full --memory 230g
```

All stages run in order (`wetland-cog`, `sensitivity-cog`, `ecoregion-fill`, `gwl-prepare`,
`gbif-pass`, `pixel-counts`, `ecoregion-wetlands`, `outputs`); stages whose inputs already exist are
no-ops (`rebuild: false`). Arguments after `--` go to `src/run_pipeline.py`, e.g.
`-- --skip-gwl-prepare` or `-- --only outputs`. Environment overrides are forwarded when set,
e.g. `GBIF_EXISTING_PARTITION_BEHAVIOR=overwrite scripts/local/run_detached.sh ...`.

Resume after a crash or stop: run the same command again (`existing_partition_behavior: skip`
re-uses finished partitions). Each product's `_pass_stats.json` is written when the pass starts
(`status: running`) and when it ends, so even a killed first run leaves the settings that the
resume is checked against (snapshot, filters, uncertainty cap, ecoregion raster, coverage).
Only one `gbif-run-*` container may run at a time unless `--allow-concurrent`. Worker memory is
bounded by recycling: every `parallel_workers x max_tasks_per_worker` partitions (16 x 200) the
pass starts a fresh worker pool.

## 6. Monitoring

```bash
scripts/local/run_status.sh                  # containers, CPU/mem, log tail, partitions per product, disk, manifests
docker logs -f --tail 100 gbif-run-full      # Ctrl-C detaches only
tail -f $HOME/gbif_global_wetlands/data/logs/pipeline.log
docker wait gbif-run-full                    # blocks; prints the exit code
scripts/local/stop_run.sh gbif-run-full      # graceful stop (SIGTERM, SIGKILL after 120 s)
```

Run records (docker command, git commit, image id) are written to `data/logs/runs/<name>.txt`.
Failed partitions, if any, are listed in `data/logs/failed_partitions.txt`.

## 7. Review, commit, publish

1. Check `outputs/*/run_manifest.json`: `status` must be `complete` for every product dir.
2. Commit the small outputs (`*.csv.gz`, `*.csv`, `run_manifest.json`, catalogs); large files
   are gitignored and live in `data/`.
3. Publish (dry run is the default and never calls AWS):

```bash
scripts/local/publish_outputs.sh                     # dry run: manifest check + local rsync preview
scripts/local/publish_outputs.sh --yes               # backup data/outputs, rsync, S3 sync
scripts/local/publish_outputs.sh --yes --s3-backup   # also copy S3 outputs/ to outputs_previous_<YYYYMMDD_HHMMSS>/ first
scripts/local/publish_outputs.sh --yes --allow-s3-delete   # if the preview lists S3 deletions you accept
```

With `--yes` the script previews S3 deletions under `s3://csdr-gbif-global-wetlands/outputs/`
first and stops if there are any, unless `--allow-s3-delete`. `data/outputs` is copied to
`data/outputs_previous_<YYYYMMDD_HHMMSS>/` first and older `data/outputs_previous_*` folders
are then removed, so only the most recent backup is kept (`--no-backup` to skip).

## Dev Mac notes

- Smoke tests on the Mac use the venv (spec section 9):
  `scripts/local/smoke_test_pipeline.sh --runner venv --preset mac -- --ecoregions 186 187`,
  or, starting at a populous partition (~40 s):
  `scripts/local/smoke_test_pipeline.sh --runner venv --preset mac -- --partition-start 5000 --max-partitions 1 --workers 2 --ecoregions 664`.
  With `--preset mac` the smoke root defaults to `${TMPDIR:-/tmp}/gbif_wetlands_smoke` (the
  OneDrive-backed data folder is unreliable for incremental writes); `--runner docker` mounts it
  into the container (`run_detached.sh --mount`).
- Docker Desktop works for the pipeline, but writes to the log file on the OneDrive-backed
  bind mount fail intermittently with `OSError: [Errno 35] Resource deadlock avoided`
  (loguru reports and continues). Not an issue on the Linux workstation.
