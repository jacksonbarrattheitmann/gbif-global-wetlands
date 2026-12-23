# Download life-stage-annotated iNaturalist observations for ecoregion 396.

library(dplyr)
library(httr2)
library(purrr)
library(readr)
library(sf)
library(tibble)

api_base <- "https://api.inaturalist.org/v1"
api_pause_seconds <- 1
page_size <- 200L
max_results_per_bbox <- 9000L
max_bbox_depth <- 12L
life_stage_term_id <- 1L
ecoregion_id <- 396L

ecoregion_shapefile <- file.path(
  "outputs",
  "additional_external_data",
  "Ecoregions2017",
  "Ecoregions2017.shp"
)


ecoregion_396 <- read_sf(ecoregion_shapefile, quiet = TRUE) %>%
  filter(ECO_ID == ecoregion_id) %>%
  st_make_valid() %>%
  st_transform(4326)

ecoregion_bbox <- st_bbox(ecoregion_396)
bbox <- list(
  swlng = unname(ecoregion_bbox["xmin"]),
  swlat = unname(ecoregion_bbox["ymin"]),
  nelng = unname(ecoregion_bbox["xmax"]),
  nelat = unname(ecoregion_bbox["ymax"])
)

taxa <- tibble(
  query_order = c("Odonata", "Lepidoptera"),
  taxon_id = c(47792L, 47157L)
)

api_get <- function(endpoint, query = list()) {
  Sys.sleep(api_pause_seconds)

  request <- httr2::request(paste0(api_base, endpoint)) %>%
    httr2::req_user_agent("gbif-global-wetlands R data collection") %>%
    httr2::req_timeout(60)

  request <- do.call(
    httr2::req_url_query,
    c(list(request), query)
  )

  response <- httr2::req_perform(request)
  httr2::resp_check_status(response)
  httr2::resp_body_json(response, simplifyVector = FALSE)
}

controlled_terms <- api_get("/controlled_terms", list(per_page = 30L))
life_stage_term <- Filter(
  function(term) as.integer(term$id) == life_stage_term_id,
  controlled_terms$results
)

if (length(life_stage_term) != 1L) {
  stop("Could not find iNaturalist's Life Stage annotation term")
}

life_stage_values <- life_stage_term[[1]]$values
life_stage_labels <- setNames(
  vapply(life_stage_values, function(value) as.character(value$label), character(1)),
  vapply(life_stage_values, function(value) as.character(value$id), character(1))
)

observation_to_row <- function(observation, query_order) {
  annotations <- observation$annotations
  if (is.null(annotations)) {
    annotations <- list()
  }

  stage_annotations <- Filter(
    function(annotation) {
      !is.null(annotation$controlled_attribute_id) &&
        as.integer(annotation$controlled_attribute_id) == life_stage_term_id
    },
    annotations
  )
  stage_value_ids <- unique(vapply(
    stage_annotations,
    function(annotation) {
      if (is.null(annotation$controlled_value_id)) {
        NA_character_
      } else {
        as.character(annotation$controlled_value_id)
      }
    },
    character(1)
  ))
  stage_value_ids <- stage_value_ids[!is.na(stage_value_ids)]
  stage_labels <- unname(life_stage_labels[stage_value_ids])
  stage_labels[is.na(stage_labels)] <- paste0(
    "Unmapped value ID ",
    stage_value_ids[is.na(stage_labels)]
  )

  location_parts <- if (is.null(observation$location)) {
    character()
  } else {
    strsplit(as.character(observation$location), ",", fixed = TRUE)[[1]]
  }
  coordinates <- c(longitude = NA_real_, latitude = NA_real_)
  if (length(location_parts) == 2L) {
    coordinates <- c(
      longitude = as.numeric(location_parts[[2]]),
      latitude = as.numeric(location_parts[[1]])
    )
  }

  taxon <- observation$taxon

  tibble(
    query_order = query_order,
    observation_id = as.character(observation$id),
    taxon_id = if (is.null(taxon$id)) NA_integer_ else as.integer(taxon$id),
    taxon_name = if (is.null(taxon$name)) NA_character_ else as.character(taxon$name),
    species_guess = if (is.null(observation$species_guess)) {
      NA_character_
    } else {
      as.character(observation$species_guess)
    },
    observed_on = if (is.null(observation$observed_on)) {
      NA_character_
    } else {
      as.character(observation$observed_on)
    },
    quality_grade = if (is.null(observation$quality_grade)) {
      NA_character_
    } else {
      as.character(observation$quality_grade)
    },
    life_stage_value_ids = if (length(stage_value_ids)) {
      paste(stage_value_ids, collapse = ";")
    } else {
      NA_character_
    },
    life_stage = if (length(stage_labels)) {
      paste(stage_labels, collapse = "; ")
    } else {
      NA_character_
    },
    longitude = unname(coordinates["longitude"]),
    latitude = unname(coordinates["latitude"]),
    obscured = if (is.null(observation$obscured)) {
      NA
    } else {
      as.logical(observation$obscured)
    },
    inat_url = if (is.null(observation$uri)) NA_character_ else as.character(observation$uri)
  )
}

fetch_page <- function(taxon_id, bbox, page) {
  api_get(
    "/observations",
    c(
      list(
        taxon_id = taxon_id,
        term_id = life_stage_term_id,
        quality_grade = "any",
        per_page = page_size,
        page = page
      ),
      bbox
    )
  )
}

split_bbox <- function(bbox) {
  mid_lng <- (bbox$swlng + bbox$nelng) / 2
  mid_lat <- (bbox$swlat + bbox$nelat) / 2

  list(
    list(swlng = bbox$swlng, swlat = bbox$swlat, nelng = mid_lng, nelat = mid_lat),
    list(swlng = mid_lng, swlat = bbox$swlat, nelng = bbox$nelng, nelat = mid_lat),
    list(swlng = bbox$swlng, swlat = mid_lat, nelng = mid_lng, nelat = bbox$nelat),
    list(swlng = mid_lng, swlat = mid_lat, nelng = bbox$nelng, nelat = bbox$nelat)
  )
}

fetch_bbox <- function(taxon_id, query_order, bbox, depth = 0L) {
  first_page <- fetch_page(taxon_id, bbox, page = 1L)
  total_results <- as.integer(first_page$total_results)

  if (is.na(total_results)) {
    stop("iNaturalist returned no total_results for ", query_order)
  }

  if (total_results > max_results_per_bbox) {
    if (depth >= max_bbox_depth) {
      stop("Too many results after ", max_bbox_depth, " spatial splits for ", query_order)
    }

    message(
      query_order,
      ": ",
      format(total_results, big.mark = ","),
      " results in bbox; splitting into smaller areas"
    )

    return(bind_rows(lapply(
      split_bbox(bbox),
      function(child_bbox) {
        fetch_bbox(taxon_id, query_order, child_bbox, depth + 1L)
      }
    )))
  }

  page_results <- first_page$results
  page_count <- ceiling(total_results / page_size)

  if (page_count > 1L) {
    for (page in seq.int(2L, page_count)) {
      page_results <- c(page_results, fetch_page(taxon_id, bbox, page)$results)
    }
  }

  if (length(page_results) != total_results) {
    warning(
      query_order,
      ": expected ",
      total_results,
      " results but received ",
      length(page_results),
      " from this bbox"
    )
  }

  map_dfr(
    page_results,
    observation_to_row,
    query_order = query_order
  )
}

observations_by_order <- map2(
  taxa$taxon_id,
  taxa$query_order,
  function(taxon_id, query_order) {
    message("Requesting ", query_order, " observations with Life Stage annotations")
    fetch_bbox(taxon_id, query_order, bbox)
  }
)

observations <- bind_rows(observations_by_order)
if (!nrow(observations)) {
  stop("No life-stage-annotated observations were returned by iNaturalist")
}

duplicate_count <- nrow(observations) - nrow(distinct(observations, observation_id))
observations <- distinct(observations, observation_id, .keep_all = TRUE)

records_before_filtering <- nrow(observations)
observations <- observations %>%
  filter(
    !is.na(life_stage_value_ids),
    !is.na(longitude),
    !is.na(latitude),
    !is.na(obscured),
    !obscured
  )

message(
  "Removed ",
  records_before_filtering - nrow(observations),
  " records without a life-stage annotation or exact public coordinates; ",
  duplicate_count,
  " duplicates came from shared tile boundaries"
)

if (!nrow(observations)) {
  stop("No un-obscured observations with life-stage annotations remain")
}

observation_points <- st_as_sf(
  observations,
  coords = c("longitude", "latitude"),
  crs = 4326,
  remove = FALSE
)
inside_ecoregion <- lengths(st_intersects(observation_points, ecoregion_396)) > 0L
observations <- observations[inside_ecoregion, ] %>%
  mutate(
    ecoregion_id = ecoregion_id,
    ecoregion_name = ecoregion_396$ECO_NAME[[1]]
  ) %>%
  select(
    ecoregion_id,
    ecoregion_name,
    query_order,
    observation_id,
    taxon_id,
    taxon_name,
    species_guess,
    observed_on,
    quality_grade,
    life_stage,
    life_stage_value_ids,
    longitude,
    latitude,
    obscured,
    inat_url
  )

# lastly we need to only take research grade observations
observations <- observations %>%
  filter(quality_grade == "research")

message(
  "Retained ",
  nrow(observations),
  " observations inside ecoregion ",
  ecoregion_id,
  " (",
  ecoregion_396$ECO_NAME[[1]],
  ")"
)

if (!nrow(observations)) {
  stop("No observations fell inside ecoregion ", ecoregion_id)
}

saveRDS(observations, "outputs/iNaturalist_annotations/inat_annotations_life_stage.RDS")

