### Sensitivity-testing for plant species in only the Atlantic Gulf Coast Plain
### to see if pixel sensitivity is working as we expect
### based on the Army Corps. Definitions

library(dplyr)
library(tidyverse)


### let's just filter for a single ecoregion in the Southeastern US
### combination of 4 ecoregions (within "Atlantic Coastal Plain" for Army Corps)
### that way we can compare the observations in wetlands versus non-wetlands
### and the reported proportions of those plants

colab_dat <- readRDS("Data/outputs/all_years_species.RDS") %>%
  dplyr::filter(ecoregion == c(399, 393))

### Here is the plant list from the Army Corps. for only the AGCP

plant_list <- read_csv("Data/FL_only_plant_sensitivity/wetland_plant_list.csv")

### Sensitivity data for each species within each ecoregion

wet_sens <- read.csv("Data/outputs/species_wetland_sensitivity_counts.csv") %>%
  filter(ecoregion == c(399, 393))

### let's join wet_sens and colab_dat since they are the same length
### then summarize come columsn adn clean up the df

colab_dat_sens <- colab_dat %>%
  left_join(wet_sens, by = c("species", "ecoregion", "year"))

### Now filtering to down to only the plants
colab_dat_SE <- colab_dat_sens %>%
  select(species, ecoregion, year, wetland_observations, total_observations, wetland_fraction,
         wetland_buffer1, non_wetland_buffer1, wetland_buffer3, non_wetland_buffer3) %>%
  filter(species %in% plant_list$species)

### let's summarize the data now, before joining the codes
colab_dat_final <- colab_dat_SE %>%
  group_by(species) %>%
  summarize(wet_obs = sum(wetland_observations),
            all_obs = sum(total_observations),
            wet_frac = wet_obs/all_obs,
            wet_obs_1 = sum(wetland_buffer1),
            wet_obs_3 = sum(wetland_buffer3),
            total_obs = sum(wetland_buffer1 + non_wetland_buffer1),
            prop_buffer1 = wet_obs_1/total_obs,
            prop_buffer3 = wet_obs_3/total_obs)

### Now let's do an inner_join
### so we have the plant codes

colab_dat_plants <- colab_dat_final %>%
  inner_join(plant_list, by = "species")


# Need to make a table for expected values
plant_exp <- data.frame(AGCP = c("UPL", "FAC", "FACW", "FACU", "OBL"),
                        high = c(0.05, 0.66, 0.98, 0.33, 1),
                        low = c(0.001, 0.34, 0.67, 0.01, 0.95))

### now let's make a plot of each of the distributions of the proportions
### depending on the sensitivity level

### let's tidy the data
plant_long <- colab_dat_plants %>%
  pivot_longer(
    cols = c(wet_frac, prop_buffer1, prop_buffer3),
    names_to = "proportion",
    values_to = "value_prop"
  )

agcp_levels <- c("UPL", "FACU", "FAC", "FACW", "OBL")

pix_levels <- c("prop_buffer3", "prop_buffer1", "wet_frac")

plant_long <- plant_long %>%
  mutate(
    AGCP = factor(AGCP, levels = agcp_levels),
    proportion = factor(proportion, levels = pix_levels)
  )

plant_exp <- plant_exp %>%
  mutate(
    AGCP = factor(AGCP, levels = agcp_levels)
  )


#Plot for this data
ggplot(data = plant_long) +
  geom_density(aes(x = value_prop, fill = proportion), alpha = 0.35) +
  geom_rect(
    data = plant_exp,
    aes(xmin = low, xmax = high, ymin = -Inf, ymax = Inf),
    fill = "blue",
    alpha = 0.1
  ) +
  facet_grid(
    proportion ~ AGCP,
    scales = "free_y",
    labeller = labeller(
      proportion = c(
        wet_frac = "high",
        prop_buffer1 = "med",
        prop_buffer3 = "low"
      )
    )
  ) +
  theme_classic() +
  scale_x_continuous(
    breaks = c(0, 0.5, 1),
    labels = c("0", "0.5", "1")
  ) +
  xlab("Proportion of observations in wetlands") +
  ylab("Density") +
  labs(fill = "Pixel Sensitivity") +
  scale_fill_viridis_d(
    labels = c(
      wet_frac = "high",
      prop_buffer1 = "med",
      prop_buffer3 = "low"
    )
  )

