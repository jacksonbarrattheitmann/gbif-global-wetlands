# Florida specific code

library(dplyr)
library(tidyverse)
library(sf)
library(tigris)
library(ggforce)
library(ggplot2)
library(ggpattern)
library(ggpattern)
library(plotly)
library(rgbif)
library(png)
library(grid)
library(cowplot)
library(forcats)
library(rgbif)

final_classification <- readRDS("Data/species_lists_wet_non_wet_both.RDS")

# First a basic plot of Florida (or other ROI, eventually)
# with a pie chart of the proportion of species per habitat (wet, non-wet, shared)

habitat_counts <- final_classification %>%
  count(final_habitat) %>%
  mutate(
    fraction = n / sum(n),
    ymax = cumsum(fraction),
    ymin = lag(ymax, default = 0),
    label = paste0(round(fraction * 100), "%")
  )


# Load and prepare Florida geometry
florida_sf <- states(cb = TRUE) %>%
  filter(NAME == "Florida") %>%
  st_transform(4326)

# Get the centroid of Florida for pie chart location
fl_center <- st_centroid(st_geometry(florida_sf)) %>%
  st_coordinates()

# Add center + angle for label position
habitat_counts <- habitat_counts %>%
  mutate(
    x0 = fl_center[1],
    y0 = fl_center[2],
    angle = pi * (ymin + ymax),  # middle angle of slice
    x = x0 + 1.1 * sin(angle),
    y = y0 + 1.1 * cos(angle)
  )

# Add pie chart position
habitat_counts$x0 <- fl_center[1]
habitat_counts$y0 <- fl_center[2]

# Plot the map and pie chart
habitat_counts <- habitat_counts %>%
  mutate(
    x0 = fl_center[1],
    y0 = fl_center[2],
    angle = pi * (ymin + ymax),  # middle angle of slice
    x = x0 + 1.1 * sin(angle),
    y = y0 + 1.1 * cos(angle)
  )

# Plot
ggplot() +
  geom_sf(data = florida_sf, fill = "white", color = "black") +
  geom_arc_bar(
    data = habitat_counts,
    aes(
      x0 = x0, y0 = y0, r0 = 0, r = 1.5,
      start = 2 * pi * ymin,
      end = 2 * pi * ymax,
      fill = final_habitat
    ),
    color = "black"
  ) +
  geom_text(
    data = habitat_counts,
    aes(x = x, y = y, label = label),
    size = 4,
    fontface = "bold"
  ) +
  scale_fill_manual(values = c(
    "wetland only" = "dodgerblue",
    "non-wetland only" = "darkorange",
    "both" = "lightblue"),
    labels = c(
      "wetland only" = "Wetland-restriced",
      "non-wetland only" = "Non-Wetland restricted",
      "both" = "Wetland-associated")
  )+
  coord_sf() +
  labs(
    fill = "Habitat Type",
    title = "Species Proportions by Habitat in Florida"
  ) +
  theme_bw() +
  theme(legend.position = "bottom")

# now I need to figure out how to get the other taxonomic info from 
# the GBIF data, to make some taxa figures

unique_species <- final_classification$species %>% unique()  # Or from your master list

# Lookup taxonomy
lookup_taxonomy <- function(name) {
  tryCatch({
    res <- name_backbone(name)
    tibble::tibble(
      species = name,
      genus = res$genus,
      family = res$family,
      order = res$order,
      class = res$class,
      phylum = res$phylum,
      kingdom = res$kingdom
    )
  }, error = function(e) {
    tibble::tibble(species = name, genus = NA, family = NA, order = NA,
                   class = NA, phylum = NA, kingdom = NA)
  })
}

# Loop with progress
tax_lookup_tbl <- purrr::map_dfr(unique_species, lookup_taxonomy)

# Now we can append this table to our big one

all_spp_tax <- final_classification %>%
  left_join(tax_lookup_tbl, by = "species") %>%
  filter(!is.na(class))


all_spp_tax <- all_spp_tax %>%
  filter(class %in% spp_sum$class)

saveRDS(all_spp_tax, "Data/species_w_tax_10plus_class.RDS")

all_spp_tax <- readRDS("Data/species_w_tax_10plus_class.RDS")
### NEED TO FILTER OUT CLASSES with <10 species ####

# Now we can summarize this data by CLASS

spp_class <- all_spp_tax %>%
  group_by(class) %>%
  count(final_habitat) %>%
  mutate(
    fraction = n / sum(n),
    ymax = cumsum(fraction),
    ymin = lag(ymax, default = 0),
    label = paste0(round(fraction * 100), "%"),
    mid = (ymin + ymax) / 2
  )


spp_sum <- spp_class %>%
  group_by(class) %>%
  summarize(total_spp = sum(n)) %>%
  filter(total_spp > 10)

## Now we can filter out the classes ###

spp_class <- spp_class %>%
  filter(class %in% spp_sum$class)

# plot pie chart
ggplot(spp_class, aes(ymax = ymax, ymin = ymin, xmax = 1, xmin = 0, fill = final_habitat)) +
  geom_rect(color = "white") +
  geom_text(aes(x = 0.58, y = mid, label = label), size = 1.5) +
  scale_fill_manual(
    values = c("wetland only" = "dodgerblue",
               "non-wetland only" = "darkorange",
               "both" = "gray60")) +
  coord_polar(theta = "y") +
  facet_wrap(~spp_class$class) +
  theme_void() +
  labs(fill = "Habitat", title = "Habitat Distribution by Class") +
  theme(
    strip.text = element_text(size = 5),
    plot.margin = margin(10, 10, 10, 10)
  )



# plot stacked bar chart

spp_class <- spp_class %>%
  group_by(class) %>%
  mutate(wetland_fraction = sum(fraction[final_habitat == "wetland only"], na.rm = TRUE)) %>%
  ungroup() %>%
  arrange(desc(wetland_fraction)) %>%
  mutate(class = factor(class, levels = rev(unique(class))))   # lock in the order

## need a seperate object to summarize total species

label_class <- spp_class %>%
  group_by(class) %>%
  summarise(total_species = sum(n, na.rm = TRUE))


# Plot: Stacked bar chart
ggplot(spp_class, aes(x = fraction, y = class, fill = final_habitat)) +
  geom_col(position = "stack", width = 0.7) +
  geom_text(data = label_class,
            aes(x = 1.02, y = class, label = total_species),
            inherit.aes = FALSE,
            hjust = 0,
            size = 3) +
  scale_fill_manual(
    values = c(
      "wetland only" = "dodgerblue",
      "non-wetland only" = "darkorange",
      "both" = "lightblue"),
    labels = c(
      "wetland only" = "Wetland-restriced",
      "non-wetland only" = "Non-Wetland restricted",
      "both" = "Wetland-associated"
    )
  ) +
  labs(
    x = "Proportion of Species",
    y = "Class",
    fill = "Habitat"
  ) +
  theme_minimal(base_size = 10) +
  theme(
    axis.text.y = element_text(size = 9),
    legend.position = "top",
    panel.grid = element_blank()
  )


ggsave("spp_class_bar.png", width = 8, height = 10, dpi = 300)

# KINGDOM
spp_kingdom <- all_spp_tax %>%
  filter(class %in% spp_sum$class) %>%
  group_by(kingdom) %>%
  count(final_habitat) %>%
  mutate(
    fraction = n / sum(n),
    ymax = cumsum(fraction),
    ymin = lag(ymax, default = 0),
    label = paste0(round(fraction * 100), "%"),
    mid = (ymin + ymax) / 2
  )

# plot
ggplot(spp_kingdom, aes(ymax = ymax, ymin = ymin, xmax = 1, xmin = 0, fill = final_habitat)) +
  geom_rect(color = "white") +
  geom_text(aes(x = 0.58, y = mid, label = label), size = 4) +
  scale_fill_manual(
    values = c("wetland only" = "dodgerblue",
               "non-wetland only" = "darkorange",
               "both" = "lightblue"),
    labels = c("wetland only" = "Wetland-restriced",
               "non-wetland only" = "Non-Wetland restricted",
               "both" = "Wetland-associated")
  ) +
  coord_polar(theta = "y") +
  facet_wrap(~kingdom, ncol = 2) +
  theme_void() +
  labs(fill = "Habitat")

ggsave("spp_king_pie.png", width = 6, height = 6, dpi = 300)


# ORDER - Insecta only
spp_ord_ins <- all_spp_tax %>%
  filter(class == "Insecta") %>%
  group_by(order) %>%
  count(final_habitat) %>%
  mutate(
    fraction = n / sum(n),
    ymax = cumsum(fraction),
    ymin = lag(ymax, default = 0),
    label = paste0(round(fraction * 100), "%"),
    mid = (ymin + ymax) / 2
  )

ggplot(spp_ord_ins, aes(ymax = ymax, ymin = ymin, xmax = 1, xmin = 0, fill = final_habitat)) +
  geom_rect(color = "white") +
  geom_text(aes(x = 0.58, y = mid, label = label), size = 3) +
  scale_fill_manual(
    values = c("wetland only" = "dodgerblue",
               "non-wetland only" = "darkorange",
               "both" = "gray60")
  ) +
  coord_polar(theta = "y") +
  facet_wrap(~order) +
  theme_void() +
  labs(fill = "Habitat")



# stacked bar chart
# plot stacked bar chart

spp_ord_ins <- spp_ord_ins %>%
  group_by(order) %>%
  mutate(wetland_fraction = sum(fraction[final_habitat == "wetland only"], na.rm = TRUE)) %>%
  ungroup() %>%
  arrange(desc(wetland_fraction)) %>%
  mutate(order = factor(order, levels = rev(unique(order))))   # lock in the order

# Plot: Stacked bar chart
## need a seperate object to summarize total species

label_ord <- spp_ord_ins %>%
  group_by(order) %>%
  summarise(total_species = sum(n, na.rm = TRUE))


# Plot: Stacked bar chart
ggplot(spp_ord_ins, aes(x = fraction, y = order, fill = final_habitat)) +
  geom_col(position = "stack", width = 0.7) +
  geom_text(data = label_ord,
            aes(x = 1.02, y = order, label = total_species),
            inherit.aes = FALSE,
            hjust = 0,
            size = 3) +
  scale_fill_manual(
    values = c(
      "wetland only" = "dodgerblue",
      "non-wetland only" = "darkorange",
      "both" = "lightblue"),
    labels = c(
      "wetland only" = "Wetland-restriced",
      "non-wetland only" = "Non-Wetland restricted",
      "both" = "Wetland-associated"
    )
  ) +
  labs(
    x = "Proportion of Species",
    y = "Order",
    fill = "Habitat"
  ) +
  theme_minimal(base_size = 10) +
  theme(
    axis.text.y = element_text(size = 9),
    legend.position = "top",
    panel.grid = element_blank()
  )

ggsave("spp_ins_bar.png", width = 6, height = 6, dpi = 300)