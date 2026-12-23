### Creating a null model for wetland observations
### within each ecoregion
### trying to keep observation density and species observations constant

library(dplyr)
library(ggplot2)
library(purrr)
library(readr)
library(sf)

species_ecoregion_path <- "outputs/rds_exports/clean_species_list_for_all_analyses/all_species_ecoregion_data_cleaned.RDS"
wetland_pixels_path <- "outputs/main_gwl_fcs30_2020/wetland_pixel_count.csv"
ecoregion_shapefile_path <- "outputs/additional_external_data/Ecoregions2017/Ecoregions2017.shp"
figure_dir <- "outputs/figures"
table_dir <- "outputs/publication_analysis"
dir.create(figure_dir, recursive = TRUE, showWarnings = FALSE)
dir.create(table_dir, recursive = TRUE, showWarnings = FALSE)

sens_dat <- readRDS(species_ecoregion_path)

sens_summary <- sens_dat %>%
  filter(ecoregion > 0) %>%
  mutate(ecoregion = as.character(ecoregion)) %>%
  group_by(species, ecoregion) %>%
  summarize(total_observations = sum(total_observations),
            wetland_observations = sum(wetland_observations),
            prop_wet = wetland_observations/total_observations,
            .groups = "drop") %>%
  filter(total_observations > 0)

#### here are the env variable dfs
#### that have all of our wetland cover and ecoregion area data
wet_pixels <- readr::read_csv(wetland_pixels_path, show_col_types = FALSE) %>%
  mutate(ecoregion = as.character(ecoregion))

eco_areas <- read_sf(ecoregion_shapefile_path, quiet = TRUE) %>%
  st_make_valid() %>%
  st_transform(6933) %>%
  mutate(area_m2 = as.numeric(st_area(geometry)),
         ecoregion = as.character(ECO_ID)) %>%
  st_drop_geometry() %>%
  select(ecoregion, ECO_NAME, area_m2)

dat_eco_join <- eco_areas %>%
  left_join(wet_pixels, by = "ecoregion") %>%
  mutate(
    total_wetland_pixels = coalesce(total_wetland_pixels, 0),
    total_pixels = area_m2 / 900,
    wetland_prop = total_wetland_pixels / total_pixels
  ) %>%
  filter(ecoregion != "0")

invalid_probabilities <- dat_eco_join %>%
  filter(!is.finite(wetland_prop) | wetland_prop < 0)
if (nrow(invalid_probabilities) > 0) {
  stop("Invalid wetland-area probabilities for ecoregions: ",
       paste(invalid_probabilities$ecoregion, collapse = ", "))
}

overfull_ecoregions <- dat_eco_join %>%
  filter(wetland_prop > 1)
if (nrow(overfull_ecoregions) > 0) {
  warning(
    "Pixel-area estimate exceeds polygon area for ecoregion(s) ",
    paste(overfull_ecoregions$ecoregion, collapse = ", "),
    "; bounding their null probability at 1."
  )
  dat_eco_join <- dat_eco_join %>%
    mutate(wetland_prop = pmin(wetland_prop, 1))
}

##### now we can join this to the sensitivity dataframe

null_input <- sens_summary %>%
  left_join(dat_eco_join, by = "ecoregion") %>%
  filter(!is.na(wetland_prop))

## need a number of simulations to start at
n_sims <- 100

## this assumes that equal effort / opportunity to sample can be made, based on
## the expected wetland area in an ecoregion
null_sims <- map_dfr(seq_len(n_sims), function(i) {
  null_input %>%
    group_by(ecoregion) %>%
    mutate(
      shuffled_species = sample(species),
      null_wetland_observations = rbinom(
        n = n(),
        size = total_observations,
        prob = wetland_prop
      ),
      sim = i
    ) %>%
    ungroup() %>%
    group_by(sim, ecoregion, shuffled_species) %>%
    summarise(
      null_wetland_observations = sum(null_wetland_observations, na.rm = TRUE),
      null_total_observations = sum(total_observations, na.rm = TRUE),
      .groups = "drop"
    ) %>%
    rename(species = shuffled_species)
})

# here is our observed proportion of wetland-associated species 
# per ecoregion 
observed <- sens_summary %>%
  group_by(ecoregion) %>%
  summarise(
    observed_wetland_species = sum(wetland_observations > 0, na.rm = TRUE),
    observed_total_species = sum(total_observations > 0, na.rm = TRUE),
    wetland_assoc = observed_wetland_species / observed_total_species,
    .groups = "drop"
  )

# here is the null distribution
# with the summary statistics of wetland-associatedness
null_wetland_richness <- null_sims %>%
  group_by(sim, ecoregion) %>%
  summarise(
    null_wetland_species = sum(null_wetland_observations > 0, na.rm = TRUE),
    null_total_species = sum(null_total_observations > 0, na.rm = TRUE),
    null_wetland_assoc = null_wetland_species / null_total_species,
    .groups = "drop"
  )

plot_df <- null_wetland_richness %>%
  group_by(ecoregion) %>%
  summarise(
    null_mean = mean(null_wetland_assoc, na.rm = TRUE),
    null_lower = quantile(null_wetland_assoc, 0.025, na.rm = TRUE),
    null_upper = quantile(null_wetland_assoc, 0.975, na.rm = TRUE),
    .groups = "drop"
  ) %>%
  left_join(observed, by = "ecoregion") %>%
  mutate(
    departure = wetland_assoc - null_mean,
    sig_direction = case_when(
      wetland_assoc > null_upper ~ "Higher than null",
      wetland_assoc < null_lower ~ "Lower than null",
      TRUE ~ "Within null"
    )
  ) %>%
  arrange(departure) %>%
  mutate(ecoregion_rank = row_number())


null_model_plot <- ggplot(plot_df, aes(x = ecoregion_rank)) +
  geom_linerange(
    aes(ymin = null_lower, ymax = null_upper),
    color = "grey75",
    linewidth = 0.4
  ) +
  geom_point(
    aes(y = null_mean),
    color = "grey35",
    size = 0.8,
    alpha = 0.7
  ) +
  geom_point(
    aes(y = wetland_assoc, color = sig_direction),
    size = 1.3,
    alpha = 0.9
  ) +
  scale_color_manual(
    values = c(
      "Higher than null" = "#D73027",
      "Lower than null" = "#4575B4",
      "Within null" = "grey40"
    )
  ) +
  labs(
    x = "Ecoregions ranked by observed - null mean",
    y = "Wetland association",
    color = NULL
  ) +
  theme_bw()

readr::write_csv(
  plot_df,
  file.path(table_dir, "ecoregion_null_model_comparison.csv")
)

ggsave(
  file.path(figure_dir, "ecoregion_null_model_comparison.png"),
  null_model_plot,
  width = 10,
  height = 6,
  units = "in",
  dpi = 300
)

## we need some sort of plot that takes the sampling effort and plots on the 
## x-axis and the diff in the null - observed on the y
## in theory this shoudl show that it's conservative. 
