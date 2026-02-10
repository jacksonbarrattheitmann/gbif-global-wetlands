library(dplyr)

outputs_raw <- read.csv("species_wetland_counts.csv", header = T, stringsAsFactors = F)

## Output quicklook
### Smoke check
length(unique(outputs_raw$species))
length(unique(outputs_raw$ecoregion))
### Overall stats
print(paste("Total GBIF observations:", sum(outputs_raw$total_observations)/1e6, "million"))
print(paste("Total GBIF 'in-wetland' observations:", sum(outputs_raw$wetland_observations)/1e6, "million"))
print(paste("Proportion of GBIF observations in wetlands:", sum(outputs_raw$wetland_observations)/sum(outputs_raw$total_observations), "%"))
### Per ecoregion stats
output_per_ecoregion <- outputs_raw %>%
  group_by(ecoregion) %>%
  summarize(
    total_wetland_obs = sum(wetland_observations, na.rm = TRUE),
    total_obs = sum(total_observations, na.rm = TRUE),
    wetland_fraction = total_wetland_obs / total_obs,
    .groups = 'drop'
  ) %>%
  arrange(-wetland_fraction)
print(output_per_ecoregion, n=1000)
