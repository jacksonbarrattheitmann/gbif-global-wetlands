# Legacy outputs (GBIF snapshot 2024-12-01, years 2000-2024)

Artefacts of the pipeline run used for the first manuscript submission. Kept for
comparison only; superseded by the December 2026 re-run in the sibling folders.

Known issue: the sensitivity outputs here (`species_wetland_sensitivity_counts.zip`) counted
GBIF records that fall outside the wetland raster extent as "wetland" (proximity raster had no
nodata value, so out-of-extent samples read as distance 0). This inflates buffer counts for
Oceania, Antarctica and other uncovered islands. See `../oceania_investigation/README.md`.
