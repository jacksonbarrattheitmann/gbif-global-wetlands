# Cleaning data from Mitch
library(dplyr)
library(tidyverse)
library(sf)
library(tigris)
library(ggforce)
library(ggplot2)
library(ggpattern)
library(plotly)
library(rgbif)
library(png)
library(grid)
library(cowplot)
library(forcats)
library(rgbif)
library(ggrepel)
library(finch)

####### Data ##########

#### GBIF data with wetland harmonization ###
colab_dat <- readRDS("outputs/rds_exports/main_gwl_fcs30_2020/main_species_summary.RDS")

# first let's get rid of species that don't have at least 10 observations
colab_dat <- colab_dat %>%
  filter(total_observations >= 10)

# higher order taxonomy data
tax_dat <- readRDS("outputs/rds_exports/taxonomy_data/taxonomy_species_counts.RDS")

####### SPECIES SUMMARY GLOBAL #########

all_spp_dat <- colab_dat %>%
  group_by(species) %>%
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

###### TAXONOMIC SUMMARY ##########

all_spp_dat_tax <- all_spp_dat %>%
  left_join(tax_dat, by = "species")

all_spp_dat_tax_filt <- all_spp_dat_tax %>%
  filter(!is.na(order))

## Let's remove marine organisms

## WoRMs database
dwca <- dwca_read("outputs/additional_external_data/WoRMS_marine_dat/", read = TRUE)

names(dwca$data)

marine_taxon <- dwca$data$taxon.txt

taxonomy_clean <- marine_taxon %>%
  filter(
    tolower(taxonRank) %in% c("species", "subspecies"),
    kingdom %in% c("Animalia", "Plantae")
  ) %>%
  select(scientificName, acceptedNameUsage) %>%
  pivot_longer(everything(), values_to = "species") %>%
  filter(!is.na(species), trimws(species) != "") %>%
  distinct(species)

# These classes are entirely marine, including species missing from WoRMS.
marine_classes <- c(
  "Anthozoa", "Asteroidea", "Cephalopoda", "Echinoidea", "Hexactinellida",
  "Holothuroidea", "Scaphopoda", "Scyphozoa"
)

all_spp_filt <- all_spp_dat_tax_filt %>%
  filter(
    !tolower(trimws(species)) %in% tolower(trimws(taxonomy_clean$species)),
    !toupper(trimws(class)) %in% toupper(marine_classes)
  ) %>%
  filter(kingdom == "Animalia" | kingdom == "Plantae")

## Let's see how many total species have been observed in wetlands
spp_summary <- all_spp_filt %>%
  summarize(n_species_wetland = n_distinct(species[wet_obs > 0]),
            n_species_tot = n_distinct(species),
            prop_wet_global = n_species_wetland/n_species_tot)

## now let's save this table

saveRDS(all_spp_filt, "outputs/rds_exports/clean_species_list_for_all_analyses/all_species_data_cleaned.RDS")

## Additionally, let's load our other datasets eith ecoregion, and the supplemental by year
## and filter to this final species list, so it's all nice and cleaned


eco_dat <- readRDS("outputs/rds_exports/main_gwl_fcs30_2020/main_species_ecoregion_year.RDS")

eco_dat_filt  <- eco_dat %>%
  filter(ecoregion != "0",
    species %in% all_spp_filt$species
  )

saveRDS(eco_dat_filt, "outputs/rds_exports/clean_species_list_for_all_analyses/all_species_ecoregion_data_cleaned.RDS")

## now the annual summaries with ecoregion data
year_dat <- readRDS("outputs/rds_exports/annual_gwl_fcs30d/annual_species_ecoregion_year.RDS")

year_dat_filt <- year_dat %>%
  filter(ecoregion != "0",
    species %in% all_spp_filt$species
  )

saveRDS(year_dat_filt, "outputs/rds_exports/clean_species_list_for_all_analyses/annual_species_eco.RDS")
