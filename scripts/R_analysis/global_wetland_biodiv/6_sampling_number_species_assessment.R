library(dplyr)
library(ggplot2)
library(purrr)
library(readr)

species_data_path <- "outputs/rds_exports/clean_species_list_for_all_analyses/all_species_data_cleaned.RDS"
figure_dir <- "outputs/figures"
table_dir <- "outputs/publication_analysis"
dir.create(figure_dir, recursive = TRUE, showWarnings = FALSE)
dir.create(table_dir, recursive = TRUE, showWarnings = FALSE)

species_flags <- readRDS(species_data_path) %>%
  filter(all_obs > 9) %>%
  transmute(wetland_associated = wet_obs > 0)

species_vec <- seq(1000, floor(nrow(species_flags) / 1000) * 1000, by = 1000)

resampling_results <- map_dfr(species_vec, function(number_species) {
  map_dfr(seq_len(10), function(sample_id) {
    sampled_species <- sample(
      species_flags$wetland_associated,
      size = number_species,
      replace = FALSE
    )

    tibble(
      n_species_wetland = sum(sampled_species),
      n_species_tot = number_species,
      prop_wet_global = mean(sampled_species),
      analysis = "All",
      Species_N = number_species,
      sample_id = sample_id
    )
  })
})

write_csv(
  resampling_results,
  file.path(table_dir, "sampling_number_species_assessment.csv")
)

sampling_plot <- ggplot(resampling_results, aes(x = Species_N, y = prop_wet_global)) +
  geom_point() +
  theme_bw() +
  theme(axis.text = element_text(color = "black")) +
  xlab("Number of randomly sampled species") +
  ylab("Proportion of wetland-associated species")

ggsave(
  file.path(figure_dir, "sampling_number_species_assessment.png"),
  sampling_plot,
  width = 7,
  height = 5,
  units = "in",
  dpi = 300
)
