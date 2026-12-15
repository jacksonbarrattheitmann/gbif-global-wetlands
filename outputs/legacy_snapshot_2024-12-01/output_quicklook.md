## Output Quicklook (Yearly Outputs: 2000-2024)

This notebook-style quicklook updates the old single-file checks to use yearly outputs in:

`outputs/legacy_snapshot_2024-12-01/species_wetland_counts_2000-2024/`

It keeps the original sanity checks and adds year-aware summaries.

### Setup

```r
library(dplyr)

MIN_OBS_ECOREGION <- 1000L
MIN_OBS_SPECIES <- 500L

input_dir <- "outputs/legacy_snapshot_2024-12-01/species_wetland_counts_2000-2024"
file_paths <- sort(list.files(
  input_dir,
  pattern = "^species_wetland_counts_[0-9]{4}\\.csv$",
  full.names = TRUE
))

stopifnot(length(file_paths) > 0)
```

### Schema Check

```r
headers <- lapply(file_paths, function(path) {
  read.csv(path, nrows = 0, stringsAsFactors = FALSE)
})

reference_cols <- names(headers[[1]])
schema_mismatch <- vapply(headers, function(df) {
  !identical(names(df), reference_cols)
}, logical(1))

if (any(schema_mismatch)) {
  stop("Schema mismatch in files: ", paste(basename(file_paths[schema_mismatch]), collapse = ", "))
}

required_cols <- c(
  "species", "ecoregion", "year",
  "wetland_observations", "total_observations", "wetland_fraction"
)

missing_required <- setdiff(required_cols, reference_cols)
if (length(missing_required) > 0) {
  stop("Missing required columns: ", paste(missing_required, collapse = ", "))
}

reference_cols
```

### Load Data

```r
outputs_raw <- bind_rows(lapply(file_paths, function(path) {
  read.csv(path, header = TRUE, stringsAsFactors = FALSE)
}))

outputs_raw$year <- as.integer(outputs_raw$year)
outputs_raw$ecoregion <- as.integer(outputs_raw$ecoregion)
outputs_raw$total_observations <- as.numeric(outputs_raw$total_observations)
outputs_raw$wetland_observations <- as.numeric(outputs_raw$wetland_observations)
```

### Smoke Check

```r
list(
  yearly_files_loaded = length(file_paths),
  min_year = min(outputs_raw$year, na.rm = TRUE),
  max_year = max(outputs_raw$year, na.rm = TRUE),
  unique_species = n_distinct(outputs_raw$species),
  unique_ecoregions = n_distinct(outputs_raw$ecoregion),
  total_rows = nrow(outputs_raw)
)
```

### Overall Stats

```r
total_obs <- sum(outputs_raw$total_observations, na.rm = TRUE)
total_wetland_obs <- sum(outputs_raw$wetland_observations, na.rm = TRUE)
wetland_fraction <- total_wetland_obs / total_obs

list(
  total_gbif_observations_million = total_obs / 1e6,
  total_wetland_observations_million = total_wetland_obs / 1e6,
  global_wetland_fraction = wetland_fraction
)
```

### Per-Year Stats

```r
summary_per_year <- outputs_raw %>%
  group_by(year) %>%
  summarize(
    total_wetland_obs = sum(wetland_observations, na.rm = TRUE),
    total_obs = sum(total_observations, na.rm = TRUE),
    wetland_fraction = ifelse(total_obs > 0, total_wetland_obs / total_obs, NA_real_),
    unique_species = n_distinct(species),
    unique_ecoregions = n_distinct(ecoregion),
    .groups = "drop"
  ) %>%
  arrange(year)

summary_per_year
```

### Per-Ecoregion Stats

```r
summary_per_ecoregion <- outputs_raw %>%
  group_by(ecoregion) %>%
  summarize(
    total_wetland_obs = sum(wetland_observations, na.rm = TRUE),
    total_obs = sum(total_observations, na.rm = TRUE),
    wetland_fraction = ifelse(total_obs > 0, total_wetland_obs / total_obs, NA_real_),
    years_with_obs = n_distinct(year),
    species_count = n_distinct(species),
    .groups = "drop"
  )

summary_per_ecoregion %>%
  filter(total_obs >= MIN_OBS_ECOREGION) %>%
  arrange(desc(wetland_fraction), desc(total_obs)) %>%
  head(30)
```

### Species Quicklook

```r
summary_per_species <- outputs_raw %>%
  group_by(species) %>%
  summarize(
    total_wetland_obs = sum(wetland_observations, na.rm = TRUE),
    total_obs = sum(total_observations, na.rm = TRUE),
    wetland_fraction = ifelse(total_obs > 0, total_wetland_obs / total_obs, NA_real_),
    years_with_obs = n_distinct(year),
    ecoregion_count = n_distinct(ecoregion),
    .groups = "drop"
  )

top_species_by_fraction <- summary_per_species %>%
  filter(total_obs >= MIN_OBS_SPECIES) %>%
  arrange(desc(wetland_fraction), desc(total_obs)) %>%
  head(30)

top_species_by_wetland_volume <- summary_per_species %>%
  arrange(desc(total_wetland_obs)) %>%
  head(30)

top_species_by_fraction
top_species_by_wetland_volume
```

### Notes

- This quicklook intentionally ignores `outputs/species_wetland_counts_2020-2022.csv` (old format).
- Fraction rankings can be unstable for tiny sample sizes; use `MIN_OBS_ECOREGION` and `MIN_OBS_SPECIES`.
