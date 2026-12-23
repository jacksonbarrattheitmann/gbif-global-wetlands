library(dplyr)
library(readr)
library(stringr)
library(taxadb)

species_input <- readRDS("outputs/rds_exports/main_gwl_fcs30_2020/main_species_summary.RDS") %>%
  distinct(species)

db <- td_connect("gbif")

species_lookup <- filter_name(
  species_input$species, provider = "gbif", db = db, collect = TRUE
) %>%
  select(scientificName, taxonomicStatus, taxonRank,
         genus, family, order, class, phylum, kingdom) %>%
  rename(matched_scientific_name = scientificName) %>%
  mutate(species = matched_scientific_name) %>%
  arrange(species, desc(taxonomicStatus == "accepted"),
          desc(taxonRank == "species")) %>%
  distinct(species, .keep_all = TRUE)

species_taxonomy <- species_input %>%
  left_join(species_lookup, by = "species") %>%
  mutate(
    taxonomy_match_level = case_when(
      is.na(taxonomicStatus) ~ "unmatched",
      taxonomicStatus == "accepted" ~ "species_accepted",
      TRUE ~ "species_nonaccepted"
    )
  )

unmatched_species <- species_taxonomy %>%
  filter(taxonomy_match_level == "unmatched") %>%
  transmute(species, genus_query = word(species, 1L))

genus_lookup <- filter_name(
  unique(unmatched_species$genus_query), provider = "gbif", db = db, collect = TRUE
) %>%
  filter(tolower(taxonRank) == "genus") %>%
  select(scientificName, taxonomicStatus, taxonRank,
         genus, family, order, class, phylum, kingdom) %>%
  rename(matched_scientific_name = scientificName) %>%
  mutate(genus_query = matched_scientific_name) %>%
  arrange(genus_query, desc(taxonomicStatus == "accepted")) %>%
  distinct(genus_query, .keep_all = TRUE)

genus_taxonomy <- unmatched_species %>%
  left_join(genus_lookup, by = "genus_query") %>%
  mutate(
    taxonomy_match_level = if_else(
      is.na(taxonomicStatus), "unmatched", "genus_fallback"
    )
  ) %>%
  select(species, matched_scientific_name, taxonomicStatus, taxonRank,
         genus, family, order, class, phylum, kingdom, taxonomy_match_level)

taxonomy_data <- species_taxonomy %>%
  filter(taxonomy_match_level != "unmatched") %>%
  bind_rows(genus_taxonomy) %>%
  arrange(species)

genus_fallback_species <- taxonomy_data %>%
  filter(taxonomy_match_level == "genus_fallback") %>%
  select(species, matched_scientific_name, genus, family, order, class, phylum, kingdom)
unmatched_species <- taxonomy_data %>%
  filter(taxonomy_match_level == "unmatched") %>%
  select(species)
lookup_summary <- taxonomy_data %>%
  count(taxonomy_match_level, name = "n_species")

dir.create("outputs/rds_exports/taxonomy_data", recursive = TRUE, showWarnings = FALSE)
saveRDS(
  taxonomy_data,
  "outputs/rds_exports/taxonomy_data/taxonomy_species_counts.RDS",
  compress = "gzip"
)
write_csv(
  genus_fallback_species,
  "outputs/rds_exports/taxonomy_data/taxonomy_species_genus_fallback.csv"
)
write_csv(
  unmatched_species,
  "outputs/rds_exports/taxonomy_data/taxonomy_species_unmatched.csv"
)
write_csv(
  lookup_summary,
  "outputs/rds_exports/taxonomy_data/taxonomy_lookup_summary.csv"
)
