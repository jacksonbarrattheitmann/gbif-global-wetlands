## Matching script and plots for species annotations

library(arrow)
library(dplyr)

iNat <- readRDS("outputs/iNaturalist_annotations/inat_annotations_life_stage.RDS")

## Read the ecoregion 396 GBIF subset, as in script 9.
gbif <- arrow::read_parquet(
  "outputs/rds_exports/supp_ecoregion_data/ecoregion_subsets/points/gbif_points_eco_396.parquet",
  col_select = c("species", "decimallongitude", "decimallatitude", "wetland_class", "year")
) |>
  as.data.frame()

inat_for_match <- iNat |>
  mutate(year = as.integer(substr(observed_on, 1, 4))) |>
  rename(species = taxon_name)

gbif_for_match <- gbif |>
  rename(
    longitude = decimallongitude,
    latitude = decimallatitude
  )

match_keys <- c("species", "year", "longitude", "latitude")

matched_keys <- inner_join(
  inat_for_match |> distinct(across(all_of(match_keys))),
  gbif_for_match |> distinct(across(all_of(match_keys))),
  by = match_keys
)

gbif_wetland_lookup <- gbif_for_match |>
  select(all_of(match_keys), wetland_class) |>
  distinct()

iNat <- left_join(
  inat_for_match,
  gbif_wetland_lookup,
  by = match_keys
) |>
  rename(taxon_name = species)

inat_matched <- semi_join(
  iNat,
  matched_keys,
  by = c("taxon_name" = "species", "year", "longitude", "latitude")
)
gbif_matched <- semi_join(gbif_for_match, matched_keys, by = match_keys)

### now we can finally try and make a quick plot

