#### Sensitivity Analysis for Wetland Association ####

library(dplyr)
library(readr)
library(tidyverse)

# Our species list with taxonomy (already filtered for 10 spp in a class)
tax <- readRDS("Data/species_w_tax_10plus_class.RDS")

# Loading in the raw occurence data with habitat counts in
# wetland and non-wetland habitats

occur <- readRDS("Data/GBIF_occur_w_wet_codes.RDS")


occur <- occur$species_habitat_counts %>%
  group_by(species, habitat_type) %>%
  summarize(count = sum(observation_count))

occur <- as.data.frame(occur)

write_excel_csv(occur, "Data/summarized_species_by_habitat_type.csv", delim = ",")

# Now let's filter these to only include 
# species with > 10 obs

occur <- occur %>%
  filter(species %in% tax$species) %>%
  group_by(species) %>%
  mutate(total = sum(count))

occur <- occur %>%
  filter(total > 10)

### Now we can append a data table of plant 
plant_list <- read_csv("Data/wetland_plant_list.csv")

occur_pl <- occur %>%
  inner_join(plant_list, by = "species")

# This is our final dataset for the sensitivity analysis
occur_pl <- occur_pl %>%
  inner_join(tax, by = "species") %>%
  mutate(frac = count/total)

# Need to make a table for expected values
plant_exp <- data.frame(AGCP = c("UPL", "FAC", "FACW", "FACU", "OBL"),
                        high = c(0.01, 0.66, 0.98, 0.33, 1),
                        low = c(0.001, 0.34, 0.67, 0.01, 0.99))

## Now final join this data frame to occur

occur_pl <- occur_pl %>%
  inner_join(plant_exp, by = "AGCP")

##### SENSITIVITY ANALYSIS ######

######### WETLAND-ASSOCAITED (both) #########

# First going to filter out the non-wetland observations
# since we'll analyze evrything with respect to expectations
# for observations in wetlands

both <- occur_pl %>%
  filter(final_habitat == "both" & habitat_type == "wetland") %>%
  mutate(expect = if_else(frac >= low & frac <= high, "Yes", "No"))


# First let's just summarize how many species
# have been correctly identified within expected values
# within the US Army Corps defintions

both_stats <- both %>%
  group_by(expect) %>%
  summarize(count = n()) %>%
  mutate(pct_acur = count/sum(count))

## 30% accuracy

#Plot for this data
ggplot(data = both) +
  geom_histogram(aes(x = frac, fill = expect)) +
  geom_rect(data = plant_exp, aes(xmin = low, xmax = high, ymin = -Inf, ymax = Inf), fill = "blue", alpha = 0.2) +
  facet_wrap(~AGCP) +
  theme_classic() +
  xlab("Proportion of observations in wetlands") +
  ylab("Number of species") +
  labs(fill = "Accurate Proportion 
of Observations")


# Now for our understanding which is just
# FAC, FACW, and FACU

wet_assoc <- both %>%
  group_by(AGCP) %>%
  summarize(count = n())

# Now we relax assumptions from Army Corps
# as long as it's not UPL or WET obligate its fine
wet_assoc_stats <- wet_assoc %>%
  summarize(accur = sum(count[1:3])/sum(count))

# 75% accuracy
# still lots of spp being listed as wetland-associated when they should be either wetland-restricted
# or non-wetland restricted


###### Now lets try and break this up Taxonomically ########
###### and by proportion of obs as 5%, 10%, and 15% #########
###### with all species ###############

occur <- occur %>%
  mutate(frac = count/total) %>%
  inner_join(tax, by = "species")

### Plots for 5%, 10% and 15%
as.data.frame(occur) %>%
  filter(final_habitat == "both") %>%
ggplot() +
  geom_histogram(aes(x = frac), fill = "dodgerblue", bins = 25) +
  geom_rect(data = plant_exp, aes(xmin = 0.05, xmax = 1.0, ymin = -Inf, ymax = Inf), fill = "lightblue", alpha = 0.2) +
  theme_minimal() +
  scale_x_continuous(limits = c(0, 1)) +
  xlab("Proportion of observations in wetlands") +
  ylab("Number of species") +
  labs(fill = "Accurate Proportion 
of Observations")


#########For 5% lets make a new plot of the species, and the species lost #######
spp_5 <- occur %>%
  filter(frac > 0.05 & final_habitat == "both") %>%
  mutate(sens_hab = "wetland-associated-5")


### How many species lost
lost_5 <- occur %>%
  filter(species %in% spp_5)




spp_10 <- occur %>%
  filter(frac > 0.10 & final_habitat == "both") %>%
  mutate(sens_hab = "wetland-associated-10")

spp_15 <- occur %>%
  filter(frac > 0.15 & final_habitat == "both") %>%
  mutate(sens_hab = "wetland-associated-15")
