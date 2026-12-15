library(dplyr)

MIN_OBS_ECOREGION <- 1L
MIN_OBS_SPECIES <- 1L

get_script_path <- function() {
  cmd_args <- commandArgs(trailingOnly = FALSE)
  file_arg <- "--file="
  matches <- grep(file_arg, cmd_args, value = TRUE)
  if (length(matches) == 0) {
    return(NA_character_)
  }
  sub(file_arg, "", matches[1], fixed = TRUE)
}

resolve_yearly_input_dir <- function() {
  script_path <- get_script_path()
  candidates <- c(
    file.path(getwd(), "outputs", "legacy_snapshot_2024-12-01", "species_wetland_counts_2000-2024"),
    file.path(getwd(), "species_wetland_counts_2000-2024")
  )

  if (!is.na(script_path)) {
    script_dir <- dirname(normalizePath(script_path))
    candidates <- c(
      file.path(script_dir, "species_wetland_counts_2000-2024"),
      candidates
    )
  }

  existing <- candidates[dir.exists(candidates)]
  if (length(existing) == 0) {
    stop(
      "Could not find yearly outputs directory. Checked:\n",
      paste(candidates, collapse = "\n")
    )
  }

  normalizePath(existing[1])
}

validate_schema <- function(file_paths, required_cols) {
  headers <- lapply(file_paths, function(path) {
    read.csv(path, nrows = 0, stringsAsFactors = FALSE)
  })

  reference_cols <- names(headers[[1]])
  mismatches <- vapply(headers, function(df) {
    !identical(names(df), reference_cols)
  }, logical(1))

  if (any(mismatches)) {
    bad_files <- basename(file_paths[mismatches])
    stop(
      "Schema mismatch across yearly files. Examples:\n",
      paste(head(bad_files, 10), collapse = "\n")
    )
  }

  missing_required <- setdiff(required_cols, reference_cols)
  if (length(missing_required) > 0) {
    stop(
      "Missing required columns: ",
      paste(missing_required, collapse = ", ")
    )
  }
}

load_yearly_outputs <- function(input_dir) {
  file_paths <- list.files(
    input_dir,
    pattern = "^species_wetland_counts_[0-9]{4}\\.csv$",
    full.names = TRUE
  )
  file_paths <- sort(file_paths)

  if (length(file_paths) == 0) {
    stop("No yearly output CSV files found in ", input_dir)
  }

  required_cols <- c(
    "species", "ecoregion", "year",
    "wetland_observations", "total_observations", "wetland_fraction"
  )
  validate_schema(file_paths, required_cols)

  outputs_raw <- bind_rows(lapply(file_paths, function(path) {
    read.csv(path, header = TRUE, stringsAsFactors = FALSE)
  }))

  outputs_raw$year <- as.integer(outputs_raw$year)
  outputs_raw$ecoregion <- as.integer(outputs_raw$ecoregion)
  outputs_raw$total_observations <- as.numeric(outputs_raw$total_observations)
  outputs_raw$wetland_observations <- as.numeric(outputs_raw$wetland_observations)

  list(
    data = outputs_raw,
    files = file_paths
  )
}

input_dir <- resolve_yearly_input_dir()
loaded <- load_yearly_outputs(input_dir)
outputs_raw <- loaded$data

cat("\n== Data source ==\n")
cat("Input directory:", input_dir, "\n")
cat("Yearly files loaded:", length(loaded$files), "\n")
cat("Year range:", min(outputs_raw$year, na.rm = TRUE), "-", max(outputs_raw$year, na.rm = TRUE), "\n")

cat("\n== Smoke checks ==\n")
cat("Unique species:", n_distinct(outputs_raw$species), "\n")
cat("Unique ecoregions:", n_distinct(outputs_raw$ecoregion), "\n")
cat("Total rows:", nrow(outputs_raw), "\n")

global_total_obs <- sum(outputs_raw$total_observations, na.rm = TRUE)
global_wetland_obs <- sum(outputs_raw$wetland_observations, na.rm = TRUE)
global_wetland_fraction <- ifelse(global_total_obs > 0, global_wetland_obs / global_total_obs, NA_real_)

cat("\n== Overall stats ==\n")
cat(sprintf("Total GBIF observations: %.3f million\n", global_total_obs / 1e6))
cat(sprintf("Total GBIF in-wetland observations: %.3f million\n", global_wetland_obs / 1e6))
cat(sprintf("Global wetland fraction: %.4f\n", global_wetland_fraction))

yearly_summary <- outputs_raw %>%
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

cat("\n== Per-year stats ==\n")
print(yearly_summary, n = nrow(yearly_summary))

ecoregion_summary <- outputs_raw %>%
  group_by(ecoregion) %>%
  summarize(
    total_wetland_obs = sum(wetland_observations, na.rm = TRUE),
    total_obs = sum(total_observations, na.rm = TRUE),
    wetland_fraction = ifelse(total_obs > 0, total_wetland_obs / total_obs, NA_real_),
    years_with_obs = n_distinct(year),
    species_count = n_distinct(species),
    .groups = "drop"
  )

ecoregion_ranked <- ecoregion_summary %>%
  filter(total_obs >= MIN_OBS_ECOREGION) %>%
  arrange(desc(wetland_fraction), desc(total_obs))

cat("\n== Per-ecoregion stats ==\n")
cat("Minimum total observations for ranked view:", MIN_OBS_ECOREGION, "\n")
print(head(ecoregion_ranked, 25), n = 25)

species_summary <- outputs_raw %>%
  group_by(species) %>%
  summarize(
    total_wetland_obs = sum(wetland_observations, na.rm = TRUE),
    total_obs = sum(total_observations, na.rm = TRUE),
    wetland_fraction = ifelse(total_obs > 0, total_wetland_obs / total_obs, NA_real_),
    ecoregion_count = n_distinct(ecoregion),
    years_with_obs = n_distinct(year),
    .groups = "drop"
  )

species_ranked_fraction <- species_summary %>%
  filter(total_obs >= MIN_OBS_SPECIES) %>%
  arrange(desc(wetland_fraction), desc(total_obs))

species_ranked_volume <- species_summary %>%
  arrange(desc(total_wetland_obs))

cat("\n== Species quicklook ==\n")
cat("Minimum total observations for wetland-fraction ranking:", MIN_OBS_SPECIES, "\n")
cat("\nTop species by wetland fraction (filtered):\n")
print(head(species_ranked_fraction, 25), n = 25)
cat("\nTop species by wetland observation volume:\n")
print(head(species_ranked_volume, 25), n = 25)

VALIDATION_YEARS <- c(2020L, 2021L, 2022L)
class_cols <- sort(grep("^class_[0-9]+$", names(outputs_raw), value = TRUE))

legacy_like_2020_2022 <- outputs_raw %>%
  filter(year %in% VALIDATION_YEARS) %>%
  group_by(species, ecoregion) %>%
  summarize(
    across(all_of(class_cols), ~sum(.x, na.rm = TRUE)),
    wetland_observations = sum(wetland_observations, na.rm = TRUE),
    total_observations = sum(total_observations, na.rm = TRUE),
    .groups = "drop"
  ) %>%
  mutate(
    wetland_fraction = ifelse(
      total_observations > 0,
      wetland_observations / total_observations,
      NA_real_
    )
  ) %>%
  arrange(species, ecoregion)

legacy_like_2020_2022_summary <- legacy_like_2020_2022 %>%
  summarize(
    rows = n(),
    unique_species = n_distinct(species),
    unique_ecoregions = n_distinct(ecoregion),
    total_wetland_obs = sum(wetland_observations, na.rm = TRUE),
    total_obs = sum(total_observations, na.rm = TRUE),
    global_wetland_fraction = ifelse(total_obs > 0, total_wetland_obs / total_obs, NA_real_)
  )

cat("\n== Legacy-compatible 2020-2022 object ==\n")
cat("Object name: legacy_like_2020_2022\n")
cat("Years aggregated:", paste(VALIDATION_YEARS, collapse = ", "), "\n")
cat("Columns:\n")
print(names(legacy_like_2020_2022))
cat("\nSummary:\n")
print(legacy_like_2020_2022_summary)
