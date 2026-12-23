library(arrow)
library(dplyr)
library(ggplot2)
library(terra)

# Setting some of the base objects for the script
subset_dir <- "outputs/ecoregion_subsets"
if (!dir.exists(file.path(subset_dir, "points"))) {
  subset_dir <- file.path(
    "..",
    "global_wetland_biodiv",
    "Data",
    "supp_ecoregion_data",
    "ecoregion_subsets"
  )
}
point_dir <- file.path(subset_dir, "points")
wetland_dir <- file.path(subset_dir, "wetlands")
output_dir <- "outputs/figures/ecoregion_point_overlays"
dir.create(output_dir, recursive = TRUE, showWarnings = FALSE)
wetland_codes <- 180:187
max_raster_cells <- 250000
max_points_to_plot <- 100000

# list all the files 
point_files <- list.files(point_dir, pattern = "\\.parquet$", full.names = TRUE)
stopifnot(length(point_files) > 0)

for (point_file in point_files) {
  ecoregion <- sub("^gbif_points_eco_(.*)\\.parquet$", "\\1", basename(point_file))
  raster_file <- file.path(
    wetland_dir,
    paste0("wetlands_gwl_fcs30_2020_eco_", ecoregion, "_cog.tif")
  )
# We need to take the parquet files, read them, and convert to a
# usable data frame in R.
  points <- arrow::read_parquet(
    point_file,
    col_select = c("decimallongitude", "decimallatitude", "wetland_class")
  ) |>
    as.data.frame() |>
    filter(
      between(decimallongitude, -180, 180),
      between(decimallatitude, -90, 90),
      !is.na(wetland_class)
    ) |>
    mutate(
      habitat = factor(
        if_else(wetland_class %in% wetland_codes, "Wetland pixel", "Non-wetland pixel"),
        levels = c("Wetland pixel", "Non-wetland pixel")
      )
    )

  total_points <- nrow(points)
  # We need to set a seed
  # Because the number of points is way too large to plot.
  # So we'll subsample a random set and plot them instead. 
  set.seed(71)
  n_points <- min(total_points, max_points_to_plot)
  if (total_points > n_points) {
    points <- points[sample.int(total_points, n_points), ]
  }

  wetland_raster <- terra::rast(raster_file)
  raster_factor <- max(
    1,
    ceiling(sqrt(terra::ncell(wetland_raster) / max_raster_cells))
  )
  raster_template <- terra::rast(
    terra::ext(wetland_raster),
    nrows = ceiling(terra::nrow(wetland_raster) / raster_factor),
    ncols = ceiling(terra::ncol(wetland_raster) / raster_factor),
    crs = terra::crs(wetland_raster)
  )
  raster_preview <- terra::resample(wetland_raster, raster_template, method = "near")
  names(raster_preview) <- "wetland_class"

  raster_data <- as.data.frame(raster_preview, xy = TRUE, na.rm = TRUE) |>
    mutate(
      habitat = factor(
        if_else(wetland_class %in% wetland_codes, "Wetland pixel", "Non-wetland pixel"),
        levels = c("Wetland pixel", "Non-wetland pixel")
      )
    )

# The plot for each of the ecoregions with GBIF observations as points.
  map <- ggplot() +
    geom_tile(
      data = raster_data,
      aes(x = x, y = y, fill = habitat),
      width = terra::res(raster_preview)[1],
      height = terra::res(raster_preview)[2]
    ) +
    geom_point(
      data = points,
      aes(x = decimallongitude, y = decimallatitude, color = habitat),
      size = 0.45,
      alpha = 0.65
    ) +
    scale_fill_manual(
      values = c("Wetland pixel" = "#A8D5BA", "Non-wetland pixel" = "#F0F0F0"),
      guide = "none"
    ) +
    scale_color_manual(
      name = "Point pixel class",
      values = c("Wetland pixel" = "#0072B2", "Non-wetland pixel" = "#D55E00")
    ) +
    coord_sf(expand = FALSE) +
    labs(
      x = "Longitude",
      y = "Latitude"
    ) +
    theme_bw() +
    theme(
      panel.grid = element_blank(),
      legend.position = "bottom"
    )

  output_file <- file.path(output_dir, paste0("ecoregion_", ecoregion, "_points.png"))
  ggsave(output_file, map, width = 9, height = 7, dpi = 300)
  message("Saved ", output_file)
}