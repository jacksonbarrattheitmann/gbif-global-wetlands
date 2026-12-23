# Code generated in part with VS Code Copilot
# Model selection used gpt-luna 6.0

library(dplyr)
library(readr)
library(purrr)

if (!file.exists("gbif-global-wetlands.Rproj")) {
  stop("Open the gbif-global-wetlands.Rproj project or run this script from the project root.")
}

# Let's set some standard export locations for all of our files

output_root <- file.path("outputs")
export_root <- file.path(output_root, "rds_exports")

main_dir <- file.path(output_root, "main_gwl_fcs30_2020")
annual_dir <- file.path(output_root, "annual_gwl_fcs30d")
main_export_dir <- file.path(export_root, "main_gwl_fcs30_2020")
annual_export_dir <- file.path(export_root, "annual_gwl_fcs30d")

dir.create(main_export_dir, recursive = TRUE, showWarnings = FALSE)
dir.create(annual_export_dir, recursive = TRUE, showWarnings = FALSE)

read_year_files <- function(input_dir, pattern, product_name) {
  files <- sort(list.files(input_dir, pattern = pattern, full.names = TRUE))
  if (!length(files)) {
    stop("No ", product_name, " CSV.GZ files found in ", input_dir)
  }

  purrr::map_dfr(files, function(path) {
    message("Reading ", basename(path))
    data <- readr::read_csv(path, show_col_types = FALSE, progress = interactive())
    required <- c("species", "ecoregion", "year", "wetland_observations",
                  "total_observations", "wetland_fraction")
    missing <- setdiff(required, names(data))
    if (length(missing)) {
      stop("Missing required columns in ", path, ": ", paste(missing, collapse = ", "))
    }

    data <- data %>%
      dplyr::mutate(
        ecoregion = as.integer(ecoregion),
        year = as.integer(year)
      )
    if (anyNA(data$ecoregion) || anyNA(data$year) || anyNA(data$species)) {
      stop("Missing species, ecoregion, or year values in ", path)
    }
    duplicate_key <- data %>%
      dplyr::count(species, ecoregion, year, name = "n") %>%
      dplyr::filter(n > 1L) %>%
      dplyr::slice_head(n = 1L)
    if (nrow(duplicate_key) > 0L) {
      stop("Duplicate species/ecoregion/year keys in ", path)
    }
    data
  })
}

# this is going to actually create the files
# for the main analysis

main <- read_year_files(
  main_dir,
  "^species_wetland_counts_[0-9]{4}\\.csv\\.gz$",
  "main-analysis"
)

duplicate_main_key <- main %>%
  dplyr::count(species, ecoregion, year, name = "n") %>%
  dplyr::filter(n > 1L) %>%
  dplyr::slice_head(n = 1L)
if (nrow(duplicate_main_key) > 0L) {
  stop("Duplicate species/ecoregion/year keys found across main-analysis files.")
}

# here is the supplementary files for the year-by-year analysis for the supplement
# this does all the years and applies the 2022 layer to 2023-2026

main_output <- file.path(main_export_dir, "main_species_ecoregion_year.RDS")
saveRDS(main, main_output, compress = "gzip")
message("Wrote ", main_output, " (", format(nrow(main), big.mark = ","), " rows)")

species_summary <- main %>%
  dplyr::filter(ecoregion != 0L) %>%
  dplyr::group_by(species) %>%
  dplyr::summarise(
    dplyr::across(
      -c(ecoregion, year, wetland_fraction),
      ~ sum(.x, na.rm = TRUE)
    ),
    .groups = "drop"
  ) %>%
  dplyr::mutate(
    wetland_fraction = dplyr::if_else(
      total_observations > 0,
      wetland_observations / total_observations,
      0
    )
  ) %>%
  dplyr::arrange(species)

summary_output <- file.path(main_export_dir, "main_species_summary.RDS")
saveRDS(species_summary, summary_output, compress = "gzip")
message("Wrote ", summary_output, " (", format(nrow(species_summary), big.mark = ","),
        " species; ecoregion 0 excluded)")

rm(main, species_summary)
invisible(gc())

annual <- read_year_files(
  annual_dir,
  "^species_wetland_counts_annual_[0-9]{4}\\.csv\\.gz$",
  "annual-layer"
)

duplicate_annual_key <- annual %>%
  dplyr::count(species, ecoregion, year, name = "n") %>%
  dplyr::filter(n > 1L) %>%
  dplyr::slice_head(n = 1L)
if (nrow(duplicate_annual_key) > 0L) {
  stop("Duplicate species/ecoregion/year keys found across annual-layer files.")
}

annual_output <- file.path(annual_export_dir, "annual_species_ecoregion_year.RDS")
saveRDS(annual, annual_output, compress = "gzip")
message("Wrote ", annual_output, " (", format(nrow(annual), big.mark = ","), " rows)")

annual %>%
  dplyr::group_by(year) %>%
  dplyr::group_walk(~ {
    current_year <- .y$year[[1]]
    year_data <- .x %>%
      dplyr::mutate(year = as.integer(current_year))
    year_output <- file.path(
      annual_export_dir,
      sprintf("species_wetland_counts_annual_%d.RDS", current_year)
    )
    saveRDS(year_data, year_output, compress = "gzip")
    message("Wrote ", year_output, " (", format(nrow(year_data), big.mark = ","), " rows)")
  })

message("RDS export complete: ", export_root)