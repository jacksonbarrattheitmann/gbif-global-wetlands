# R publication analysis migration

The root project file [`gbif-global-wetlands.Rproj`](../../gbif-global-wetlands.Rproj) is
the RStudio project for this repository. Open it before running analyses so the working
directory is the repository root; the adapted scripts use paths relative to that root.

The R analysis scripts are consolidated in [`global_wetland_biodiv/`](./global_wetland_biodiv/).
This includes the migrated workflow and Florida supplement scripts. The two older
project-adapted scripts are retained there with a `_legacy` suffix.

Run the RDS exporter first:

```sh
Rscript scripts/R_cleaning/data_cleaning_and_merging.R
```

The active scripts use the cleaned exports and current outputs:

| Script | Inputs | Outputs |
|---|---|---|
| `5_sensitivity_testing.R` | Cleaned species/ecoregion exports and 1-/3-pixel sensitivity counts | Figures in `outputs/figures/` |
| `6_sampling_number_species_assessment.R` | Cleaned one-row-per-species export | CSV in `outputs/publication_analysis/`; PNG in `outputs/figures/` |
| `5_sensitivity_testing_legacy.R` | Earlier main species summary and 1-/3-pixel sensitivity CSV.GZ | `outputs/publication_analysis/wetland_sensitivity_summary.csv` and PNG |
| `6_sampling_number_species_assessment_legacy.R` | Earlier main one-row-per-species summary | CSV and PNG in `outputs/publication_analysis/` |
| `1a_taxonomy_lookup_for_species.R` | Main one-row-per-species summary and the taxadb GBIF database | Taxonomy RDS, lookup summary, and unmatched-species CSV in `outputs/rds_exports/taxonomy_data/` |
| `10_inaturalist_life_stage_ecoregion_396.R` | iNaturalist Odonata and Lepidoptera observations with Life Stage annotations in ECO_ID 396 | CSV and RDS in `outputs/ecoregion_subsets/inaturalist/` |

Run either from the repository root with `Rscript` or from the open RStudio project. Both need
`dplyr`, `readr`, `purrr`, `tidyr`, and `ggplot2` as applicable.

The taxonomy script keeps every input species with a left join, prefers accepted GBIF
matches when multiple results are returned, and retains nonaccepted matches rather than
discarding them. If a species name has no lookup match, it retries using the first word as
the genus and accepts only genus-rank matches. `taxonomy_match_level` identifies accepted
species matches, nonaccepted species matches, genus fallbacks, and names still unmatched.
The output includes `taxonomy_species_genus_fallback.csv`,
`taxonomy_species_unmatched.csv`, and `taxonomy_lookup_summary.csv` with counts by match
level.

The `_legacy` scripts preserve earlier analysis versions and path conventions. Other
migrated scripts are retained as source references, not represented as fully adapted or
reproducible yet. In particular:

- The main figure script expects an ecoregion shapefile and taxonomy data.
- The legacy null model expects per-ecoregion total land area; the current tracked pixel
  table only contains wetland-class counts.
- The Florida-only supplement scripts expect Florida occurrence exports and plant lists
  that are not present in this repository.
- `9_sensitivty_maps_ecoregions.R` expects point GeoParquet and wetland rasters from external data
  storage, not tracked output files.
- `4_creating_species_lists_by_wetland_type.R` is empty in the source repository.

These remaining scripts need their missing inputs and analysis-specific paths resolved
before they can be run for publication.

`10_inaturalist_life_stage_ecoregion_396.R` queries iNaturalist taxon IDs 47792
(Odonata) and 47157 (Lepidoptera), requires the controlled Life Stage annotation
(term ID 1), and filters results to the exact Ecoregions2017 polygon with
`ECO_ID == 396`. It uses the shapefile at
`outputs/additional_external_data/Ecoregions2017/Ecoregions2017.shp`; run it from
the repository root. The script excludes obscured or missing coordinates and splits
dense bounding-box queries to stay within the API result limit. It requires `dplyr`,
`httr2`, `purrr`, `readr`, `sf`, and `tibble`.
