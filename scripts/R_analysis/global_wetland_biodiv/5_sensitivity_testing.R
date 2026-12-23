# sensitivity testing wetland association

library(dplyr)
library(tidyverse)
library(sf)
library(ggplot2)
library(cowplot)
library(ggrepel)
library(patchwork)

species_data_path <- "outputs/rds_exports/clean_species_list_for_all_analyses/all_species_data_cleaned.RDS"
ecoregion_data_path <- "outputs/rds_exports/clean_species_list_for_all_analyses/all_species_ecoregion_data_cleaned.RDS"
annual_data_path <- "outputs/rds_exports/clean_species_list_for_all_analyses/annual_species_eco.RDS"
sensitivity_path <- "outputs/main_gwl_fcs30_2020/species_wetland_sensitivity_counts.csv.gz"
ecoregion_shapefile <- "outputs/additional_external_data/Ecoregions2017/Ecoregions2017.shp"
figure_dir <- "outputs/figures"
dir.create(figure_dir, recursive = TRUE, showWarnings = FALSE)
if (!interactive()) grDevices::pdf(NULL)

species_data <- readRDS(species_data_path)
colab_dat_filt <- species_data %>%
  filter(all_obs > 9)

wet_sens <- readr::read_csv(sensitivity_path, show_col_types = FALSE) %>%
  filter(ecoregion != 0, species %in% colab_dat_filt$species)

all_spp_dat <- wet_sens %>%
  group_by(species) %>%
  summarize(wet_obs_1 = sum(wetland_buffer1),
            wet_obs_3 = sum(wetland_buffer3),
            total_obs = sum(wetland_buffer1 + non_wetland_buffer1),
            prop_buffer1 = wet_obs_1/total_obs,
            prop_buffer3 = wet_obs_3/total_obs)

## now let's join these two dataframes to that we have all the 
## data we need in the same place

dat <- all_spp_dat %>%
  left_join(colab_dat_filt, by = "species")

tax_df_full <- dat %>%
  filter(kingdom %in% c("Animalia", "Plantae"))

## now we need to calculate the wetland_association proportion
## as a single ob, 5% of obs, and 10% of obs
## from each of our 3 wetland sensitivities

#### ALL SPECIES TOGHTHER, ALL WETLAND TYPES, GLOBAL ####

wet_sens_summary <- tax_df_full %>%
  summarize(
    spp_wetland_high_single = n_distinct(species[wet_obs > 0]),
    spp_wetland_high_5pct = n_distinct(species[wet_frac > 0.05]),
    spp_wetland_high_10pct = n_distinct(species[wet_frac > 0.10]),
    spp_wetland_high_15pct = n_distinct(species[wet_frac > 0.15]),
    spp_wetland_med_single = n_distinct(species[wet_obs_1 > 0]),
    spp_wetland_med_5pct = n_distinct(species[prop_buffer1 > 0.05]),
    spp_wetland_med_10pct = n_distinct(species[prop_buffer1 > 0.10]),
    spp_wetland_med_15pct = n_distinct(species[prop_buffer1 > 0.15]),
    spp_wetland_low_single = n_distinct(species[wet_obs_3 > 0]),
    spp_wetland_low_5pct = n_distinct(species[prop_buffer3 > 0.05]),
    spp_wetland_low_10pct = n_distinct(species[prop_buffer3 > 0.10]),
    spp_wetland_low_15pct = n_distinct(species[prop_buffer3 > 0.15]),
    t_spp = n_distinct(species),
    prop_wet_high_single = spp_wetland_high_single/t_spp,
    prop_wet_high_5pct = spp_wetland_high_5pct/t_spp,
    prop_wet_high_10pct = spp_wetland_high_10pct/t_spp,
    prop_wet_high_15pct = spp_wetland_high_15pct/t_spp,
    prop_wet_med_single = spp_wetland_med_single/t_spp,
    prop_wet_med_5pct = spp_wetland_med_5pct/t_spp,
    prop_wet_med_10pct = spp_wetland_med_10pct/t_spp,
    prop_wet_med_15pct = spp_wetland_med_15pct/t_spp,
    prop_wet_low_single = spp_wetland_low_single/t_spp,
    prop_wet_low_5pct = spp_wetland_low_5pct/t_spp,
    prop_wet_low_10pct = spp_wetland_low_10pct/t_spp,
    prop_wet_low_15pct = spp_wetland_low_15pct/t_spp)


wet_sens_long <- wet_sens_summary %>%
  tidyr::pivot_longer(
    cols = -t_spp,
    names_to = "name",
    values_to = "value"
  )

wet_sens_long <- wet_sens_long %>%
  tidyr::separate(
    name,
    into = c("metric", "wetland", "pixel_sensitivity", "wetlands_assoc"),
    sep = "_",
    remove = TRUE
  )

wet_sens_long_new <- wet_sens_long %>%
  select(metric, pixel_sensitivity, wetlands_assoc, value)

## need to reorder the levels for plotting
wet_sens_long_new <- wet_sens_long_new %>%
  mutate(
    wetlands_assoc = factor(wetlands_assoc,
                            levels = c("single", "5pct", "10pct", "15pct")),
    pixel_sensitivity = factor(pixel_sensitivity,
                               levels = c("low", "med", "high")))


ggplot(data = wet_sens_long_new, aes(x = wetlands_assoc, y = value, 
                                     fill = pixel_sensitivity)) +
  geom_col(position = position_dodge()) +
  facet_wrap(~ metric,
             scales = "free_y",
             labeller = labeller(metric = c(
               spp = "Total Species in Wetlands",
               prop = "Proportion of Species in Wetlands"
             ))) +
  labs(x = "Wetland-association",
       y = "Value") +
  scale_fill_viridis_d()+
  theme_classic()

#### KINGDOM ESTIMATES, GLOBAL, ALL WETLAND TYPES

wet_sens_summary <- tax_df_full %>%
  group_by(kingdom) %>%
  summarize(
    spp_wetland_high_single = n_distinct(species[wet_obs > 0]),
    spp_wetland_high_5pct = n_distinct(species[wet_frac > 0.05]),
    spp_wetland_high_10pct = n_distinct(species[wet_frac > 0.10]),
    spp_wetland_high_15pct = n_distinct(species[wet_frac > 0.15]),
    spp_wetland_med_single = n_distinct(species[wet_obs_1 > 0]),
    spp_wetland_med_5pct = n_distinct(species[prop_buffer1 > 0.05]),
    spp_wetland_med_10pct = n_distinct(species[prop_buffer1 > 0.10]),
    spp_wetland_med_15pct = n_distinct(species[prop_buffer1 > 0.15]),
    spp_wetland_low_single = n_distinct(species[wet_obs_3 > 0]),
    spp_wetland_low_5pct = n_distinct(species[prop_buffer3 > 0.05]),
    spp_wetland_low_10pct = n_distinct(species[prop_buffer3 > 0.10]),
    spp_wetland_low_15pct = n_distinct(species[prop_buffer3 > 0.15]),
    t_spp = n_distinct(species),
    prop_wet_high_single = spp_wetland_high_single/t_spp,
    prop_wet_high_5pct = spp_wetland_high_5pct/t_spp,
    prop_wet_high_10pct = spp_wetland_high_10pct/t_spp,
    prop_wet_high_15pct = spp_wetland_high_15pct/t_spp,
    prop_wet_med_single = spp_wetland_med_single/t_spp,
    prop_wet_med_5pct = spp_wetland_med_5pct/t_spp,
    prop_wet_med_10pct = spp_wetland_med_10pct/t_spp,
    prop_wet_med_15pct = spp_wetland_med_15pct/t_spp,
    prop_wet_low_single = spp_wetland_low_single/t_spp,
    prop_wet_low_5pct = spp_wetland_low_5pct/t_spp,
    prop_wet_low_10pct = spp_wetland_low_10pct/t_spp,
    prop_wet_low_15pct = spp_wetland_low_15pct/t_spp)


wet_sens_long <- wet_sens_summary %>%
  tidyr::pivot_longer(
    cols = -c(kingdom, t_spp),
    names_to = "name",
    values_to = "value"
  )

wet_sens_long <- wet_sens_long %>%
  tidyr::separate(
    name,
    into = c("metric", "wetland", "pixel_sensitivity", "wetlands_assoc"),
    sep = "_",
    remove = TRUE
  ) %>%
  tidyr::drop_na()

wet_sens_long_new <- wet_sens_long %>%
  select(kingdom, metric, pixel_sensitivity, wetlands_assoc, value)

## need to reorder the levels for plotting
wet_sens_long_new <- wet_sens_long_new %>%
  mutate(
    wetlands_assoc = factor(wetlands_assoc,
                            levels = c("15pct", "10pct", "5pct", "single")),
    pixel_sensitivity = factor(pixel_sensitivity,
                               levels = c("high", "med", "low")))


ggplot(data = wet_sens_long_new, aes(x = value, y = wetlands_assoc, 
                                     fill = pixel_sensitivity)) +
  geom_col(position = position_dodge()) +
  facet_wrap(kingdom ~ metric,
             scales = "free_x",
             labeller = labeller(metric = c(
               spp = "Total Species in Wetlands",
               prop = "Proportion of Species in Wetlands"
             ))) +
  labs(x = "Value",
       y = "Wetland-association by Proportion of Observations") +
  scale_fill_viridis_d()+
  theme_classic()

#### BIOGEOGRAPHIC REALM ESTIMATES, GLOBAL, ALL SPECIES ####

### here we need to re-calculate all the buffer data 
### by species x biogeographic realm
### so we need to join the Ecoregion2017 data
wet_sens <- readr::read_csv(sensitivity_path, show_col_types = FALSE)

eco_shp_cols_2 <- read_sf(ecoregion_shapefile, quiet = TRUE) %>%
  st_make_valid() %>%
  st_transform(6933) %>%
  mutate(area_m2 = as.numeric(st_area(geometry))) %>%
  select(ECO_NAME, BIOME_NUM, BIOME_NAME, ECO_ID, SHAPE_AREA, REALM, area_m2) %>%
  st_drop_geometry() %>%
  mutate(ecoregion = as.character(ECO_ID)) %>%
  select(-ECO_ID)

wet_sens_geo <- wet_sens %>%
  mutate(ecoregion = as.character(ecoregion)) %>%
  left_join(eco_shp_cols_2, by = "ecoregion")

all_spp_dat <- wet_sens_geo %>%
  filter(ecoregion != "0") %>%
  group_by(species, REALM) %>%
  summarize(wet_obs_1 = sum(wetland_buffer1),
            wet_obs_3 = sum(wetland_buffer3),
            total_obs = sum(wetland_buffer1 + non_wetland_buffer1),
            prop_buffer1 = wet_obs_1/total_obs,
            prop_buffer3 = wet_obs_3/total_obs)

## now let's join these two dataframes to that we have all the 
## data we need in the same place
colab_dat <- readRDS(ecoregion_data_path) %>%
  mutate(ecoregion = as.character(ecoregion))

colab_dat <- colab_dat %>%
  left_join(eco_shp_cols_2, by = "ecoregion")

colab_dat <- colab_dat %>%
  filter(ecoregion != "0") %>%
  group_by(species, REALM) %>%
  summarize(wet_obs = sum(wetland_observations),
            all_obs = sum(total_observations),
            wet_frac = wet_obs/all_obs,
            perm_water = sum(class_180),
            swamp = sum(class_181),
            marsh = sum(class_182),
            flooded_flat = sum(class_183),
            mangrove_forest = sum(class_185),
            salt_marsh = sum(class_186),
            tidal_flat = sum(class_187))

colab_dat_filt <- colab_dat %>%
  # let's make sure we have at least 10 observations
  filter(all_obs > 9)

## now filter but first we have to make a combined column of species-REALM
## to do this
colab_dat_filt <- colab_dat_filt %>%
  mutate(key = paste(species, REALM, sep = "_"))

all_spp_dat <- all_spp_dat %>%
  mutate(key = paste(species, REALM, sep = "_"))


all_spp_dat <- all_spp_dat %>%
  filter(key %in% colab_dat_filt$key)

## main dataframe now
dat <- all_spp_dat %>%
  left_join(colab_dat_filt, by = c("key", "species", "REALM"))

tax_df_full <- dat %>%
  filter(REALM != "Antarctica")


wet_sens_summary <- tax_df_full %>%
  group_by(REALM) %>%
  summarize(
    spp_wetland_high_single = n_distinct(species[wet_obs > 0]),
    spp_wetland_high_5pct = n_distinct(species[wet_frac > 0.05]),
    spp_wetland_high_10pct = n_distinct(species[wet_frac > 0.10]),
    spp_wetland_high_15pct = n_distinct(species[wet_frac > 0.15]),
    spp_wetland_med_single = n_distinct(species[wet_obs_1 > 0]),
    spp_wetland_med_5pct = n_distinct(species[prop_buffer1 > 0.05]),
    spp_wetland_med_10pct = n_distinct(species[prop_buffer1 > 0.10]),
    spp_wetland_med_15pct = n_distinct(species[prop_buffer1 > 0.15]),
    spp_wetland_low_single = n_distinct(species[wet_obs_3 > 0]),
    spp_wetland_low_5pct = n_distinct(species[prop_buffer3 > 0.05]),
    spp_wetland_low_10pct = n_distinct(species[prop_buffer3 > 0.10]),
    spp_wetland_low_15pct = n_distinct(species[prop_buffer3 > 0.15]),
    t_spp = n_distinct(species),
    prop_wet_high_single = spp_wetland_high_single/t_spp,
    prop_wet_high_5pct = spp_wetland_high_5pct/t_spp,
    prop_wet_high_10pct = spp_wetland_high_10pct/t_spp,
    prop_wet_high_15pct = spp_wetland_high_15pct/t_spp,
    prop_wet_med_single = spp_wetland_med_single/t_spp,
    prop_wet_med_5pct = spp_wetland_med_5pct/t_spp,
    prop_wet_med_10pct = spp_wetland_med_10pct/t_spp,
    prop_wet_med_15pct = spp_wetland_med_15pct/t_spp,
    prop_wet_low_single = spp_wetland_low_single/t_spp,
    prop_wet_low_5pct = spp_wetland_low_5pct/t_spp,
    prop_wet_low_10pct = spp_wetland_low_10pct/t_spp,
    prop_wet_low_15pct = spp_wetland_low_15pct/t_spp)


wet_sens_long <- wet_sens_summary %>%
  tidyr::pivot_longer(
    cols = -c(REALM, t_spp),
    names_to = "name",
    values_to = "value"
  )

wet_sens_long <- wet_sens_long %>%
  tidyr::separate(
    name,
    into = c("metric", "wetland", "pixel_sensitivity", "wetlands_assoc"),
    sep = "_",
    remove = TRUE
  ) %>%
  tidyr::drop_na()

wet_sens_long_new <- wet_sens_long %>%
  select(REALM, metric, pixel_sensitivity, wetlands_assoc, value)

## need to reorder the levels for plotting
wet_sens_long_new <- wet_sens_long_new %>%
  mutate(
    wetlands_assoc = factor(wetlands_assoc,
                            levels = c("single", "5pct", "10pct", "15pct")),
    pixel_sensitivity = factor(pixel_sensitivity,
                               levels = c("low", "med", "high")))


ggplot(data = wet_sens_long_new, aes(x = wetlands_assoc, y = value, 
                                     fill = pixel_sensitivity)) +
  geom_col(position = position_dodge()) +
  facet_wrap(REALM ~ metric,
             scales = "free_y",
             labeller = labeller(metric = c(
               spp = "Total Species in Wetlands",
               prop = "Percent of Species in Wetlands"
             ))) +
  labs(x = "Value",
       y = "Wetland-association by Percent of Observations") +
  scale_fill_viridis_d()+
  theme_classic()

#### BIOGEOGRAPHIC REALM, ALL Species, INLAND v COASTAL, 7 WETLAND TYPES

colab_dat_bio <- readRDS(ecoregion_data_path) %>%
  mutate(ecoregion = as.character(ecoregion)) %>%
  left_join(eco_shp_cols_2, by = "ecoregion")

wet_assoc_realm <- colab_dat_bio %>%
  filter(ecoregion != "0", REALM != "Antarctica", REALM != "Oceania") %>%
  group_by(species, REALM) %>%
  summarize(wet_obs = sum(wetland_observations),
            all_obs = sum(total_observations),
            wet_frac = wet_obs/all_obs,
            perm_water = sum(class_180),
            swamp = sum(class_181),
            marsh = sum(class_182),
            flooded_flat = sum(class_183),
            mangrove_forest = sum(class_185),
            salt_marsh = sum(class_186),
            tidal_flat = sum(class_187)) %>%
  ungroup() %>%
  filter(all_obs > 9)

wet_assoc_by_wet_type <- wet_assoc_realm %>%
  group_by(REALM) %>%
  summarize(total_spp = length(unique(species)),
            wetland_spp_total = sum(wet_obs > 0, na.rm = TRUE),
            perm_water = sum(perm_water > 0),
            swamp = sum(swamp > 0),
            marsh = sum(marsh > 0),
            flooded_flat = sum(flooded_flat > 0),
            mangrove_forest = sum(mangrove_forest > 0),
            salt_marsh = sum(salt_marsh > 0),
            tidal_flat = sum(tidal_flat > 0))

#### Now we need to calculate the percentages
#### within each wetland_type
#### then do a coastal v inland calculation

wet_assoc_realm_wet_type <- wet_assoc_by_wet_type %>%
  group_by(REALM) %>%
  summarize(prop_perm_water = (perm_water/total_spp),
         prop_swamp = (swamp/total_spp),
         prop_marsh = (marsh/total_spp),
         prop_flooded_flat = (flooded_flat/total_spp),
         prop_mangrove_forest = (mangrove_forest/total_spp),
         prop_salt_marsh = (salt_marsh/total_spp),
         prop_tidal_flat = (tidal_flat/total_spp))

## now we can plot for the Supplement
wet_sens_long <- wet_assoc_realm_wet_type %>%
  tidyr::pivot_longer(
    cols = where(is.numeric),
    names_to = "name",
    values_to = "value"
  )


ggplot(data = wet_sens_long, aes(x = REALM, y = value, fill = name)) +
  geom_col(position = position_dodge()) +
  labs(x = "Biogeographic Realm",
       y = "Proportion of Total Species 
that are Wetland-associated") +
  scale_fill_viridis_d(name = "Wetland Type",
                       labels = c("prop_flooded_flat" = "Flooded Flat",
                                  "prop_mangrove_forest" = "Mangrove",
                                  "prop_marsh" = "Inland Marsh",
                                  "prop_perm_water" = "Permanent Water",
                                  "prop_salt_marsh" = "Salt Marsh",
                                  "prop_swamp" = "Swamps",
                                  "prop_tidal_flat" = "Tidal Flat")) +
  theme_classic()

##### now the inland v coastal

global_wet_2_type <- wet_assoc_realm %>%
  group_by(species, REALM) %>%
  summarize(inland_wetland = sum(perm_water + swamp + marsh + flooded_flat),
            coastal_wetland = sum(mangrove_forest + salt_marsh + tidal_flat),
            wet_obs = wet_obs,
            total_obs = all_obs)

global_wet_realm <- global_wet_2_type %>%
  group_by(REALM) %>%
  summarize(total_spp = length(unique(species)),
            inland_spp = sum(inland_wetland > 0, na.rm = TRUE),
            coastal_spp = sum(coastal_wetland > 0, na.rm = TRUE),
            inland_assoc = inland_spp / total_spp,
            coastal_assoc = coastal_spp / total_spp)

global_wet_realm <- global_wet_realm %>%
  select(REALM, inland_assoc, coastal_assoc) %>%
  tidyr::pivot_longer(
    cols = where(is.numeric),
    names_to = "name",
    values_to = "value"
  )
  
## plot
## let's join the two data frames to visualize simultaneously

ggplot(data = global_wet_realm, aes(x = REALM, y = value, fill = name)) +
  geom_col(position = position_dodge()) +
  labs(x = "Biogeographic Realm",
       y = "Proportion of Total Species 
that are Wetland-associated") +
  scale_fill_viridis_d(name = "Wetland Type",
                       labels = c("inland_assoc" = "Inland (Freshwater)",
                                  "coastal_assoc" = "Coastal (Brackish & Saltwater)")) +
  theme_classic()


##### Finally, now we can make a temporal count figure of wetland-associated
##### globally, by year from 2000-2025, to see if there is any change through
##### time that we need to either identify, or be concerned about

colab_dat <- readRDS(annual_data_path)

colab_dat_year <- colab_dat %>%
  group_by(species, year) %>%
  summarize(total_obs = sum(total_observations),
            wetland_obs = sum(wetland_observations),
            wetland_frac = wetland_obs /total_obs)

colab_dat_year %>%
  filter(wetland_frac > 0) %>%
ggplot() +
  geom_histogram(aes(x = wetland_frac), fill = "#6ce5e8", colour = "black") +
  theme_classic()


### summary of wetland-associated species by year

dat_yr_summary <- colab_dat_year %>%
  group_by(year) %>%
  summarize(total_spp = length(unique(species)),
            wetland_assoc = sum(wetland_obs > 0 , na.rm = TRUE),
            wetland_restrict = sum(wetland_frac > 0.9, na.rm = TRUE),
            wetland_prop = wetland_assoc/total_spp,
            wetland_res_prop = wetland_restrict/total_spp)

ggplot(data = dat_yr_summary) +
  geom_point(aes(x = year, y = wetland_prop), colour = "#6ce5e8", size = 4) +
  geom_line(aes(x = year, y = wetland_prop)) +
  geom_point(aes(x = year, y = wetland_res_prop), colour  = "#2d8bba", size = 4) +
  geom_line(aes(x = year, y = wetland_res_prop)) +
  labs(x = "Year",
       y = "Proportion of Total Species") +
  theme_bw() +
  theme(axis.title.x = element_text(size = 15),  
        axis.title.y = element_text(size = 15),  
        axis.text.x  = element_text(size = 15),  
        axis.text.y  = element_text(size = 15)) +
  scale_x_continuous(limits = c(2000, 2023))

ggsave2("yearly_wetland_assoc_global.png", path = figure_dir, width = 5, height = 3.5, units = "in",
        dpi = 300)

## summary of wetland-associated species by ecoregion

wet_pixels <- readr::read_csv("outputs/main_gwl_fcs30_2020/wetland_pixel_count.csv",
                              show_col_types = FALSE) %>%
  mutate(ecoregion = as.character(ecoregion))

eco_areas <- eco_shp_cols_2 %>%
  select(ecoregion, ECO_NAME, area_m2)

wet_pixels <- eco_areas %>%
  left_join(wet_pixels, by = "ecoregion") %>%
  mutate(total_wetland_pixels = coalesce(total_wetland_pixels, 0))

colab_dat <- readRDS(ecoregion_data_path) %>%
  mutate(ecoregion = as.character(ecoregion))

colab_dat_ecoregion <- colab_dat %>%
  filter(ecoregion != "0") %>%
  group_by(species, ecoregion) %>%
  summarize(total_obs = sum(total_observations),
            wetland_obs = sum(wetland_observations),
            wetland_frac = wetland_obs /total_obs)
  
dat_eco_summary <- colab_dat_ecoregion %>%
    group_by(ecoregion) %>%
    summarize(total_obs = sum(total_obs),
              wetland_obs = sum(wetland_obs),
              total_spp = length(unique(species)),
              wetland_assoc = sum(wetland_frac > 0 , na.rm = TRUE),
              wetland_restrict = sum(wetland_frac > 0.9, na.rm = TRUE),
              wetland_prop = wetland_assoc/total_spp,
              wetland_res_prop = wetland_restrict/total_spp)

## Now let's see if we can join the ecoregion summary data with
## the wetland pixel sensitivty stuff

dat_eco <- dat_eco_summary %>%
  left_join(wet_pixels, by = "ecoregion") 

dat_eco <- dat_eco %>%
  mutate(prop_eco_area_wet = (total_wetland_pixels * 900) / area_m2)

supplement_ecoregions <- c("9", "231", "396", "488", "749")

dat_eco_lab <- dat_eco %>%
  mutate(
    label = case_when(
      ecoregion == "488" ~ "Orinoco Delta\nswamp forests",
      ecoregion %in% supplement_ecoregions ~ ECO_NAME,
      TRUE ~ NA_character_
    )
  )

# plot this
ggplot(data = dat_eco_lab, aes(x = prop_eco_area_wet, y = wetland_prop)) +
  geom_point(aes(size = total_spp, colour = total_spp)) +
  geom_label_repel(
    aes(label = label),
    na.rm = TRUE,
    size = 3.3,
    box.padding = 0.6,
    point.padding = 0.8,
    force = 2,
    force_pull = 0.2,
    max.overlaps = 5,
    min.segment.length = 0,
    segment.color = "black",
    segment.size = 0.5
  ) +
  theme_classic()


##### trying a patchwork style design for the plot

main_dat <- dat_eco_lab %>%
  filter(prop_eco_area_wet <= 0.1, total_obs >= 10)

mid_dat <- dat_eco_lab %>%
  filter(prop_eco_area_wet > 0.1, prop_eco_area_wet <= 0.4)

high_dat <- dat_eco_lab %>%
  filter(prop_eco_area_wet > 0.4)

p_main <- ggplot(main_dat, aes(x = prop_eco_area_wet, y = wetland_prop)) +
  geom_point(aes(size = total_spp, colour = total_spp)) +
  geom_label_repel(
    data = filter(main_dat, !is.na(label)),
    aes(label = label),
    size = 3.3,
    box.padding = 0.6,
    point.padding = 0.8,
    force = 2,
    force_pull = 0.2,
    max.overlaps = Inf,
    min.segment.length = 0,
    segment.color = "black",
    segment.size = 0.5,
    seed = 1
  ) +
  scale_x_continuous(labels = scales::label_number(accuracy = 0.01, trim = FALSE)) +
  coord_cartesian(xlim = c(0, 0.1)) +
  theme_bw() +
  theme(axis.text.y = element_text(size = 13)) +
  labs(x = "Proportion of ecoregion area that is wetland", y = "Proportion of Wetland-associated Species")

p_mid <- ggplot(mid_dat, aes(x = prop_eco_area_wet, y = wetland_prop)) +
  geom_point(aes(size = total_spp, colour = total_spp)) +
  geom_label_repel(
    data = filter(mid_dat, !is.na(label)),
    aes(label = label),
    size = 3.3,
    box.padding = 0.6,
    point.padding = 0.8,
    force = 2,
    force_pull = 0.2,
    max.overlaps = Inf,
    min.segment.length = 0,
    segment.color = "black",
    segment.size = 0.5,
    seed = 1
  ) +
  scale_x_continuous(
    breaks = c(0.30, 0.40),
    labels = scales::label_number(accuracy = 0.01, trim = FALSE)
  ) +
  coord_cartesian(xlim = c(0.25, 0.45)) +
  theme_bw() +
  labs(x = NULL, y = NULL) +
  theme(
    axis.title = element_blank(),
    axis.text.y = element_blank(),
    axis.ticks.y = element_blank()
  )

p_high <- ggplot(high_dat, aes(x = prop_eco_area_wet, y = wetland_prop)) +
  geom_point(aes(size = total_spp, colour = total_spp)) +
  geom_label_repel(
    data = filter(high_dat, !is.na(label)),
    aes(label = label),
    size = 3.3,
    box.padding = 0.6,
    point.padding = 0.8,
    force = 2,
    force_pull = 0.2,
    max.overlaps = Inf,
    min.segment.length = 0,
    segment.color = "black",
    segment.size = 0.5,
    seed = 1
  ) +
  scale_x_continuous(
    breaks = c(0.60, 0.70),
    labels = scales::label_number(accuracy = 0.01, trim = FALSE)
  ) +
  coord_cartesian(xlim = c(0.55, 0.75)) +
  theme_bw() +
  labs(x = NULL, y = NULL) +
  theme(
    axis.title = element_blank(),
    axis.text.y = element_blank(),
    axis.ticks.y = element_blank()
  )

(p_main | p_mid | p_high) +
  plot_layout(widths = c(6, 1.5, 1.5), guides = "collect") &
  theme(legend.position = "none",
        axis.title.x = element_text(size = 16),
        axis.text.x = element_text(size = 13),
        axis.title.y = element_text(size = 16))


ggsave2("supp_ecoregion_wetland_area_wetland_associated_spp.png", path = figure_dir, width = 11, height = 6, units = "in",
        dpi = 300)

if (!interactive()) grDevices::dev.off()

