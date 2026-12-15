# Project instructions

## Background
This project analyses global biodiversity patterns in wetlands by intersecting GBIF occurrence
data with the GWL_FCS30 2020 global wetland map (and, for an annual supplementary analysis, the
GWL_FCS30D 2000-2022 maps) and RESOLVE 2017 terrestrial ecoregions. The goal is to identify
which species observations fall in wetland habitats and to summarise species' wetland vs
non-wetland habitat use by ecoregion and year. The current work is the rebuild for the latest
journal submission of the manuscript.

## Documentation structure

1. **helpers/revision_2026_architecture.md** - spec of record for the 2026 rebuild: verified
   facts, review tasks T1-T5, decisions D1-D16, output layout, schemas, config keys, smoke and
   publish workflow. Code comments reference its D-numbers. If it is wrong, report back rather
   than silently diverging.
2. **helpers/project_plan.md** - status, data sources and caveats, workflow, decisions
   summary, resource estimates, guardrails, next steps.
3. **README.md** - user-facing setup and run guide: architecture, host layout, setup, stages
   and flags, smoke test, detached runs, publish, configuration reference, methodological
   notes, troubleshooting, citations.
4. **outputs/README.md** - catalog of the `outputs/` tree: provenance, column schemas,
   manifests, where large files live, how to read the tables in R, legacy outputs.
5. **scripts/local/REMOTE_WORKFLOW.md** - step-by-step workstation runbook (build, preflight,
   prepare, smoke, full run, monitoring, publish).
6. **helpers/gwl_fcs30d_notes.md** - GWL_FCS30D dataset facts, 2020 vs 2020D comparison,
   sampling exactness and benchmark.
7. **helpers/fresh_instructions.md** - this file (session context for AI assistants).

## Familiarization
Before solving problems or implementing changes:
1. Read `helpers/revision_2026_architecture.md` (design and decisions).
2. Read `helpers/project_plan.md` (status and next steps).
3. Read `README.md` (how to set up and run) and `outputs/README.md` (what the outputs mean).
4. For workstation operations read `scripts/local/REMOTE_WORKFLOW.md`.
5. Then the code: `src/run_pipeline.py`, `src/gbif_pass.py`, `src/products/`, `config.yaml`.

## Rules
- Never write the workstation's hostname, IPs, usernames or SSH commands into tracked files;
  use `<workstation>` placeholders.
- Do not run git commands that change state unless the user asks.
- Keep smoke runs and temp files outside OneDrive on the Mac.

## How to wrap up a session or new feature
When asked to "wrap up", update the key documentation with relevant new information:
- **Design decisions or changes to them** -> `helpers/revision_2026_architecture.md`
- **Major features, architecture changes, status, estimates** -> `helpers/project_plan.md`
- **Setup, configuration, commands, troubleshooting** -> `README.md`
- **New or changed output files or columns** -> `outputs/README.md`
- **Workstation procedure changes** -> `scripts/local/REMOTE_WORKFLOW.md`
- Do not update for minor function changes or aesthetic tweaks.

## Current state (December 2026)
- Revision pipeline implemented: one GBIF pass (snapshot 2026-12-01, years 2000-2026) feeding
  five products, GWL_FCS30D annual product (2000-2022), unmapped coverage handling (D14),
  ecoregion coastal fill (D15), ecoregion subsets and uncertainty bins.
- Oceania investigation done (`outputs/oceania_investigation/`); legacy outputs moved to
  `outputs/legacy_snapshot_2024-12-01/`.
- Review fixes in place: partition window (`processing.gbif_pass.partition_start`), worker
  recycling by fresh pools per batch (CPython gh-115634), pass stats written at pass start and
  end, annual intermediates tagged with layer years and sampling mode, atomic outputs, ECO_ID
  name table, pixel-count manifests, preflight disk/nodata checks, smoke-root guard. The venv
  smoke test (`smoke_test_pipeline.sh --runner venv --preset mac -- --partition-start 5000
  --max-partitions 1 --workers 2 --ecoregions 664`) passes in ~40 s.
- Pending: workstation preflight, GWL_FCS30D download (~83 GB), smoke and full run, commit of
  the outputs, publish to S3, then manuscript updates with the lead author.
