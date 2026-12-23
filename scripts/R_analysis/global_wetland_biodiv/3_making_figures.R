# Making final figures using Mitch's 
# end pipeline data from GBIF and Zhang et al. 2023 wetland file
# Main analysis figures also have been filtered with previous scripts
# 1a and 1b to remove marine species and those with fewer than 10 obs on GBIF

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
library(ggrepel)
library(data.tree)
library(ape)
library(BiocManager)
library(ggtree)
library(rotl)
library(geomtextpath)
library(ggtreeExtra)

#BiocManager::install("ggtree")
#BiocManager::install("ggtreeExtra")

####### Data ##########
#### GBIF data with wetland harmonization ###
colab_dat <- readRDS("outputs/rds_exports/clean_species_list_for_all_analyses/all_species_data_cleaned.RDS") 

# OVERALL GLOABL ESTIMATES
global_wet <- colab_dat %>%
  summarize(total_spp = nrow(colab_dat),
            total_obs = sum(all_obs),
            wet_assoc = sum(wet_obs > 0),
            wet_restrict = sum(wet_frac > 0.99),
            prop_wet_assoc = wet_assoc/total_spp,
            prop_wet_restrict = wet_restrict/total_spp)

### TAXONOMIC DATA ########


# order

order_dat <- colab_dat %>%
  group_by(order) %>%
  summarize(class = unique(class),
            phylum = unique(phylum), 
            kingdom = unique(kingdom),
    spp_total = length(unique(species)),
         wetland_all = sum(wet_obs > 0, na.rm = TRUE),
         wetland_restrict_spp = sum(wet_frac >0.99, na.rm = TRUE),
         true_wet_assoc = wetland_all - wetland_restrict_spp,
         wetland_assoc_pct = true_wet_assoc / spp_total,
         wetland_restrict_pct = wetland_restrict_spp / spp_total,
         non_wetland_pct = 1 - (wetland_assoc_pct + wetland_restrict_pct),
         wet_assoc_5 = sum(wet_frac > 0.049, na.rm = TRUE),
         wet_assoc_5_pct = wet_assoc_5 / spp_total,
         wet_assoc_10 = sum(wet_frac > 0.099, na.rm = TRUE),
         wet_assoc_10_pct = wet_assoc_10 / spp_total,
         wet_assoc_15 = sum(wet_frac > 0.149, na.rm = TRUE),
         wet_assoc_15_pct = wet_assoc_15 / spp_total)


# class
class_dat <- colab_dat %>%
  filter(
    kingdom %in% c("Animalia", "Plantae"),
    !is.na(phylum),
    !is.na(class),
    !toupper(trimws(class)) %in% c("", "NA", "N/A")
  ) %>%
  group_by(class) %>%
  summarize(phylum = first(phylum), 
            kingdom = first(kingdom),
            spp_total = length(unique(species)),
            wetland_all = sum(wet_obs > 0, na.rm = TRUE),
            wetland_restrict_spp = sum(wet_frac >0.99, na.rm = TRUE),
            true_wet_assoc = wetland_all - wetland_restrict_spp,
            wetland_assoc_pct = true_wet_assoc / spp_total,
            wetland_restrict_pct = wetland_restrict_spp / spp_total,
            non_wetland_pct = 1 - (wetland_assoc_pct + wetland_restrict_pct),
            wet_assoc_5 = sum(wet_frac > 0.049, na.rm = TRUE),
            wet_assoc_5_pct = wet_assoc_5 / spp_total,
            wet_assoc_10 = sum(wet_frac > 0.099, na.rm = TRUE),
            wet_assoc_10_pct = wet_assoc_10 / spp_total,
            wet_assoc_15 = sum(wet_frac > 0.149, na.rm = TRUE),
            wet_assoc_15_pct = wet_assoc_15 / spp_total)

class_summary <- class_dat %>%
select(class, phylum, kingdom, spp_total, wetland_assoc_pct) %>%
  mutate(richness_log = log10(spp_total + 1))

### making the phylogentic plot

# Build the tree
tax_df <- class_dat %>%
  select(kingdom, phylum, class) %>%
  distinct() %>%
  mutate(pathString = paste("Life", kingdom, phylum, class, sep = "/"))

tax_tree <- as.Node(tax_df, pathName = "pathString")
phy <- as.phylo(tax_tree)

# Get kingdom names directly from your data
kingdoms <- unique(class_dat$kingdom)

# Base tree
p <- ggtree(phy, layout = "circular")

# Modify tree data
tree_data <- p$data

tree_data <- tree_data %>%
  mutate(isPhylum = !isTip & !(label %in% kingdoms))

# Add kingdom info for tips
tree_data <- tree_data %>%
  left_join(
    class_summary %>% select(class, kingdom),
    by = c("label" = "class")
  )

# Put modified data back
p$data <- tree_data

######### TAXONOMIC PLOT ###########

# Plot with class labels (tips) and kingdom labels (internal nodes)
p +
  geom_tree(aes(color = kingdom), size = 0.5) +
  scale_color_manual(
    name = "Kingdom",
    values = c("Animalia" = "lightblue", "Plantae" = "darkorange"),
    na.value = "grey50",
    breaks = c("Animalia", "Plantae"),
    guide = "none"
  ) +
  geom_tiplab(size = 4.8, offset = 22) +
  geom_label2(aes(label = label, subset = label %in% c("Animalia", "Plantae")),
              size = 3.6,
              fontface = "bold",
              fill = c("Animalia" = "lightblue", "Plantae" = "darkorange")) +
  geom_fruit(
    data = class_summary,
    geom = geom_col,
    mapping = aes(
      y = class,
      x = richness_log,     # <-- use log-transformed values
      fill = wetland_assoc_pct
    ),
    orientation = "y",
    width = 0.8,            # thicker ring
    offset = 0.01            # push it further out
  ) +
  scale_fill_viridis_c(option = "C", guide = "none") +
  scale_x_continuous(expand = expansion(mult = c(0, 0.2))) +
  theme_bw() +
  theme(legend.position = "bottom")

ggsave2("fig_2_phylo_class_plot.png", path = "outputs/figures/", width = 11, height = 12, units = "in",
        dpi = 300)

## phylum data

phylum_dat <- colab_dat %>%
  group_by(phylum) %>%
  summarize(spp_total = length(unique(species)),
            wetland_all = sum(wet_obs > 0, na.rm = TRUE),
            wetland_restrict_spp = sum(wet_frac >0.99, na.rm = TRUE),
            true_wet_assoc = wetland_all - wetland_restrict_spp,
            wetland_assoc_pct = true_wet_assoc / spp_total,
            wetland_restrict_pct = wetland_restrict_spp / spp_total,
            non_wetland_pct = 1 - (wetland_assoc_pct + wetland_restrict_pct),
            wet_assoc_5 = sum(wet_frac > 0.049, na.rm = TRUE),
            wet_assoc_5_pct = wet_assoc_5 / spp_total,
            wet_assoc_10 = sum(wet_frac > 0.099, na.rm = TRUE),
            wet_assoc_10_pct = wet_assoc_10 / spp_total,
            wet_assoc_15 = sum(wet_frac > 0.149, na.rm = TRUE),
            wet_assoc_15_pct = wet_assoc_15 / spp_total)



# kingdom
kingdom_dat <- colab_dat  %>%
  group_by(kingdom) %>%
  summarize(spp_total = length(unique(species)),
            wetland_all = sum(wet_obs > 0, na.rm = TRUE),
            wetland_restrict_spp = sum(wet_frac >0.99, na.rm = TRUE),
            true_wet_assoc = wetland_all - wetland_restrict_spp,
            wetland_assoc_pct = true_wet_assoc / spp_total,
            wetland_restrict_pct = wetland_restrict_spp / spp_total,
            non_wetland_pct = 1 - (wetland_assoc_pct + wetland_restrict_pct),
            wet_assoc_5 = sum(wet_frac > 0.049, na.rm = TRUE),
            wet_assoc_5_pct = wet_assoc_5 / spp_total,
            wet_assoc_10 = sum(wet_frac > 0.099, na.rm = TRUE),
            wet_assoc_10_pct = wet_assoc_10 / spp_total,
            wet_assoc_15 = sum(wet_frac > 0.149, na.rm = TRUE),
            wet_assoc_15_pct = wet_assoc_15 / spp_total)




####### GEOGRAPHIC SUMMARY ##########

# let's load in the ecoregion data
year_dat <- readRDS("outputs/rds_exports/clean_species_list_for_all_analyses/all_species_ecoregion_data_cleaned.RDS")

#### need to load a separate file for ecoregion level data
### then make sure we do the species %in% the colab dat object

eco_shp_cols <- read_sf("outputs/additional_external_data/Ecoregions2017/Ecoregions2017.shp") %>%
  select(ECO_NAME, BIOME_NUM, BIOME_NAME, ECO_ID, SHAPE_AREA, REALM, geometry) %>%
  rename(ecoregion = ECO_ID)

eco_shp_cols_2 <- as.data.frame(eco_shp_cols)
eco_shp_cols_2 <- eco_shp_cols_2[, 1:6]

year_dat$ecoregion <- as.factor(year_dat$ecoregion)

eco_shp_cols_2$ecoregion <- as.factor(eco_shp_cols_2$ecoregion)

## first maybe we should summarize this data by ecoregion
## so we can get the number of wetland-restricted / wetland-associated species
## per ecoregion

ecoregion_sum <- year_dat %>%
  group_by(ecoregion) %>%
  mutate(spp_total = length(unique(species)),
         wetland_spp_all = sum(wetland_observations > 0, na.rm = TRUE),
         wetland_only_spp = sum(wetland_fraction >0.99, na.rm = TRUE),
         true_wet_assoc = wetland_spp_all - wetland_only_spp,
         total_obs = sum(total_observations),
         wet_obs = sum(wetland_observations),
         wet_obs_prop = wetland_observations/total_observations,
         wet_assoc_5_pct = sum(wetland_fraction > 0.049, na.rm = TRUE),
         wet_assoc_10_pct = sum(wetland_fraction > 0.099, na.rm = TRUE),
         wet_assoc_15_pct = sum(wetland_fraction > 0.149, na.rm = TRUE))


#just need those distinct columns for actual visualization

eco_summary <- ecoregion_sum %>%
  select(ecoregion, wetland_spp_all, spp_total, wetland_only_spp, true_wet_assoc, wet_assoc_5_pct,
         wet_assoc_10_pct, wet_assoc_15_pct) %>%
  distinct()

eco_summary <- eco_summary %>%
  group_by(ecoregion) %>%
  mutate(pct_wet_spp_all = wetland_spp_all / spp_total,
         pct_wet_only = wetland_only_spp / spp_total,
         pct_wet_assoc = true_wet_assoc / spp_total)



## now we can combine these with an inner_join, might be a huge object though

# Summary statistics by Biome #

colab_dat_bio <- year_dat %>%
  left_join(eco_shp_cols_2, by = "ecoregion")

all_spp_dat_biome <- colab_dat_bio %>%
  group_by(species, BIOME_NAME) %>%
  summarize(wet_obs = sum(wetland_observations),
            all_obs = sum(total_observations),
            wet_frac = wet_obs/all_obs)

colab_dat_bio$BIOME_NAME <- as.factor(colab_dat_bio$BIOME_NAME)

biome_sum <- all_spp_dat_biome %>%
  group_by(BIOME_NAME) %>%
  summarize(spp_total = length(unique(species)),
         wetland_spp_all = sum(wet_obs > 0, na.rm = TRUE),
         wetland_only_spp = sum(wet_frac >0.99, na.rm = TRUE),
         true_wet_assoc = wetland_spp_all - wetland_only_spp,
         wet_assoc = true_wet_assoc/spp_total,
         wet_restrict = wetland_only_spp/spp_total,
         total_obs = sum(all_obs),
         wet_obs = sum(wet_obs),
         wet_obs_prop = wet_obs/total_obs,
         wet_assoc_5_pct = sum(wet_frac > 0.049, na.rm = TRUE),
         wet_assoc_10_pct = sum(wet_frac > 0.099, na.rm = TRUE),
         wet_assoc_15_pct = sum(wet_frac > 0.149, na.rm = TRUE))


# BIOMES PLOT #
ggplot(data = biome_sum) +
  geom_point(aes(x = wet_obs_prop, y = wet_assoc, color = BIOME_NAME, size = true_wet_assoc)) +
  geom_text_repel(aes(x = wet_obs_prop, y = wet_assoc, color = BIOME_NAME, label = BIOME_NAME)) +
  annotate("segment", x = 0, xend = 1, y = 0, yend = 1,
           linetype = "dashed", linewidth = 0.7) +
  theme_bw() +
  theme(legend.position = "none") +
  xlab("% of observations in wetlands") +
  ylab("% of wetland-associated species")


#Biogeographic realms

all_spp_dat_realm <- colab_dat_bio %>%
  group_by(species, REALM) %>%
  summarize(wet_obs = sum(wetland_observations),
            all_obs = sum(total_observations),
            wet_frac = wet_obs/all_obs)

### THIS IS THE SPECIES DATA BY REALM
realm_sum <- all_spp_dat_realm %>%
  filter(!is.na(REALM)) %>%
  group_by(REALM) %>%
  summarize(spp_total = length(unique(species)),
            wetland_spp_all = sum(wet_obs > 0, na.rm = TRUE),
            wetland_only_spp = sum(wet_frac >0.99, na.rm = TRUE),
            true_wet_assoc = wetland_spp_all - wetland_only_spp,
            wet_assoc = true_wet_assoc/spp_total,
            wet_restrict = wetland_only_spp/spp_total,
            total_obs = sum(all_obs),
            wet_obs = sum(wet_obs),
            wet_obs_prop = wet_obs/total_obs,
            wet_assoc_5_pct = sum(wet_frac > 0.049, na.rm = TRUE),
            wet_assoc_10_pct = sum(wet_frac > 0.099, na.rm = TRUE),
            wet_assoc_15_pct = sum(wet_frac > 0.149, na.rm = TRUE))

## now let's do something a bit more complicated, let's group by 
## REALM + WETLAND TYPE + TAXA
## to see if we can make a cool plot


## WETLAND TYPES #####

# just total wetland pixel data

wet_pixels <- read.csv("Data/outputs/wetland_pixel_count.csv")

wet_pixels$ecoregion <- as.factor(wet_pixels$ecoregion) 

wet_pixels <- wet_pixels %>%
  left_join(eco_shp_cols_2, by = "ecoregion")

## this is just the pixel summary data by realm
wet_pixels_realm <- wet_pixels %>%
  group_by(REALM) %>%
  summarize(wet_pixels = sum(total_wetland_pixels),
perm_water = sum(class_180),
swamp = sum(class_181),
marsh = sum(class_182),
flooded_flat = sum(class_183),
mangrove_forest = sum(class_185),
salt_marsh = sum(class_186),
tidal_flat = sum(class_187)) %>%
  ungroup()
  



# now let's just do global estimates of species by each wetland type within REALMS
wet_assoc_realm <- colab_dat_bio %>%
  filter(!ecoregion == 0) %>%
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
  ungroup()

## need to join the taxonomic data so we can create a big dataframe by realm

wet_assoc_realm_w_tax <- wet_assoc_realm %>%
  left_join(tax_dat, by = "species")


## summary statistics
wet_assoc_by_wet_type <- wet_assoc_realm %>%
  summarize(total_spp = length(unique(species)),
    perm_water = sum(perm_water > 0),
            swamp = sum(swamp > 0),
            marsh = sum(marsh > 0),
            flooded_flat = sum(flooded_flat > 0),
            mangrove_forest = sum(mangrove_forest > 0),
            salt_marsh = sum(salt_marsh > 0),
            tidal_flat = sum(tidal_flat > 0))



wet_type_global <- wet_assoc_by_wet_type %>%
  mutate(prop_perm_water = (perm_water/total_spp),
            prop_swamp = (swamp/total_spp),
            prop_marsh = (marsh/total_spp),
            prop_flooded_flat = (flooded_flat/total_spp),
            prop_mangrove_forest = (mangrove_forest/total_spp),
            prop_salt_marsh = (salt_marsh/total_spp),
            prop_tidal_flat = (tidal_flat/total_spp))

# let's get the summary stats by coastal v inland wetlands globally
# now let's get some summary data
global_wet_2_type <- wet_assoc_realm %>%
  group_by(species) %>%
  summarize(inland_wetland = sum(perm_water + swamp + marsh + flooded_flat),
            coastal_wetland = sum(mangrove_forest + salt_marsh + tidal_flat),
            wet_obs = wet_obs,
            total_obs = all_obs)


global_wet_2_summary <- global_wet_2_type %>%
  summarize(tot_inland_spp = sum(inland_wetland > 0),
            tot_inland_prop = tot_inland_spp / length(unique(global_wet_2_type$species)),
            tot_inland_prop_all = tot_inland_spp / length(unique(all_spp_dat_tax_filt$species)),
            tot_coastal_spp = sum(coastal_wetland > 0),
            tot_coastal_prop = tot_coastal_spp / length(unique(global_wet_2_type$species)),
            tot_coastal_prop_all = tot_coastal_prop / length(unique(all_spp_dat_tax_filt$species)))






