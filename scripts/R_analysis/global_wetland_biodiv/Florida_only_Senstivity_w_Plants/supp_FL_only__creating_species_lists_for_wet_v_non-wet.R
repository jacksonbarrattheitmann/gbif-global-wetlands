# testing to try and get all the species data for 
# just Florida

library(terra)
library(sf)
library(tigris)
library(dplyr)

# Eventually I think we'll need national boundaries or something
# 1. Load Florida boundary as sf, in WGS84
florida_sf <- states(cb = TRUE) %>%
  filter(NAME == "Florida") %>%
  st_transform(4326)

# this if the workflow we want from here, basically load the tiles,
# and maybe try to download the GBIF data as well in the same quadrants, if possible.
# 2. List all tile files
tile_dir <- "7340516/GWL_FCS30_2020_W65_W90/"
tile_files <- list.files(tile_dir, pattern = "\\.tif$", full.names = TRUE)

# 3. Helper function to check intersection
intersects_florida <- function(tile_path, florida_sf) {
  tryCatch({
    r <- rast(tile_path)
    
    # Get raster CRS
    r_crs <- crs(r, proj=TRUE)
    
    # Convert raster extent to sf polygon
    r_extent_vect <- terra::as.polygons(ext(r))
    r_extent_sf <- sf::st_as_sf(r_extent_vect)
    
    # Set CRS on r_extent_sf explicitly, because sometimes it can be lost
    st_crs(r_extent_sf) <- r_crs
    
    # Transform Florida boundary to raster CRS (use exact proj string)
    florida_proj <- st_transform(florida_sf, crs = r_crs)
    
    # Double-check CRS match
    stopifnot(st_crs(r_extent_sf) == st_crs(florida_proj))
    
    # Now do intersection test
    intersects <- st_intersects(r_extent_sf, florida_proj, sparse = FALSE)
    
    any(intersects)
  }, error = function(e) {
    message("Error with ", tile_path, ": ", e$message)
    FALSE
  })
}



# 4. Apply the function to all tiles
florida_tiles <- tile_files[sapply(tile_files, intersects_florida, florida_sf)]

cat("✅ Florida tiles found:", length(florida_tiles), "\n")
print(basename(florida_tiles))

# list of all the GBIF files
gbif_dir <- "gbif_chunks/"
gbif_files <- list.files(gbif_dir, pattern = "\\.csv$", full.names = TRUE)

gbif_less <- gbif_files[1:25]


process_wetland_species <- function(raster_files, gbif_files) {
  # 1. Load and prepare Florida polygon (do once)
  florida_sf <- states(cb = TRUE) %>%
    filter(NAME == "Florida") %>%
    st_transform(4326)
  
  # Storage for final species groups
  wetland_only_all <- character()
  nonwetland_only_all <- character()
  shared_species_all <- character()
  
  for (raster_path in raster_files) {
    cat("📦 Processing raster:", basename(raster_path), "\n")
    wetland_raster <- rast(raster_path)
    
    # Project Florida polygon to raster CRS
    florida_vect <- vect(st_transform(florida_sf, crs(wetland_raster)))
    
    # Crop and mask raster to Florida
    r_crop <- crop(wetland_raster, florida_vect)
    r_mask <- mask(r_crop, florida_vect)
    
    for (gbif_path in gbif_files) {
      cat("   🔄 Processing GBIF file:", basename(gbif_path), "\n")
      
      # Load GBIF chunk
      gbif <- read.csv(gbif_path)
      gbif_sf <- st_as_sf(gbif, coords = c("decimalLongitude", "decimalLatitude"), crs = 4326)
      gbif_sf <- st_transform(gbif_sf, crs(r_mask))
      
      # Extract wetland class at points
      gbif_sf$wetland_class <- terra::extract(r_mask, vect(gbif_sf))[,2]
      gbif_sf <- gbif_sf %>% filter(!is.na(wetland_class))
      
      # Classify habitat
      wetland_codes <- 180:187
      gbif_sf <- gbif_sf %>%
        mutate(
          habitat_type = case_when(
            wetland_class %in% wetland_codes ~ "wetland",
            TRUE ~ "non-wetland"
          )
        )
      
      # Pull species by group
      wetland_species <- gbif_sf %>%
        filter(habitat_type == "wetland") %>%
        pull(species) %>%
        unique()
      
      nonwetland_species <- gbif_sf %>%
        filter(habitat_type == "non-wetland") %>%
        pull(species) %>%
        unique()
      
      shared_species <- intersect(wetland_species, nonwetland_species)
      wetland_only <- setdiff(wetland_species, nonwetland_species)
      nonwetland_only <- setdiff(nonwetland_species, wetland_species)
      
      # Append to cumulative lists
      wetland_only_all <- union(wetland_only_all, wetland_only)
      nonwetland_only_all <- union(nonwetland_only_all, nonwetland_only)
      shared_species_all <- union(shared_species_all, shared_species)
    }
  }
  
  # Build output tables
  wetland_only_df <- data.frame(species = sort(wetland_only_all), habitat = "wetland only")
  nonwetland_only_df <- data.frame(species = sort(nonwetland_only_all), habitat = "non-wetland only")
  shared_df <- data.frame(species = sort(shared_species_all), habitat = "both")
  
  final_output <- bind_rows(wetland_only_df, nonwetland_only_df, shared_df)
  
  cat("\n✅ Processing complete!\n")
  cat(" - Wetland-only species:", nrow(wetland_only_df), "\n")
  cat(" - Non-wetland-only species:", nrow(nonwetland_only_df), "\n")
  cat(" - Shared species:", nrow(shared_df), "\n")
  
  return(list(
    wetland_only = wetland_only_df,
    nonwetland_only = nonwetland_only_df,
    shared_species = shared_df,
    combined = final_output
  ))
}

results <- process_wetland_species(florida_tiles, gbif_files)

saveRDS(results, "results_1.R")

# Now we need to clean this data for export #
# Step 1: Split into 3 habitat groups
wetland_species <- all_spp %>%
  filter(habitat == "wetland only") %>%
  pull(species) %>%
  unique()

nonwetland_species <- all_spp %>%
  filter(habitat == "non-wetland only") %>%
  pull(species) %>%
  unique()

both_species <- all_spp %>%
  filter(habitat == "both") %>%
  pull(species) %>%
  unique()

# Step 2: Identify species truly in each category

# A. Species found in more than one category
species_in_multiple <- union(
  intersect(wetland_species, nonwetland_species),
  union(
    intersect(wetland_species, both_species),
    intersect(nonwetland_species, both_species)
  )
)

# B. Final classification
final_classification <- tibble(
  species = unique(all_spp$species),
  final_habitat = case_when(
    species %in% species_in_multiple | species %in% both_species ~ "both",
    species %in% wetland_species ~ "wetland only",
    species %in% nonwetland_species ~ "non-wetland only",
    TRUE ~ "unknown"
  )
)


saveRDS(final_classification, "Data/species_lists_wet_non_wet_both.RDS")
