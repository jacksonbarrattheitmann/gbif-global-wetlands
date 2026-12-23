library(tidyverse)
library(readr)
library(xml2)
library(XML)
library(data.table)

library(data.table)
library(dplyr)
library(readr)

# File path
filepath <- "GBIF_FL_2000_2025/occurrence.txt"

# First, read the header only to get column names
col_names <- names(fread(filepath, nrows = 0, sep = "\t", quote = ""))

# Define chunk size
chunk_size <- 500000

# Set up variables
start_row <- 0
chunk_num <- 1
repeat {
  # Read chunk
  chunk <- fread(filepath, 
                 skip = start_row + 1,   # +1 to skip header line on first iteration
                 nrows = chunk_size, 
                 sep = "\t", 
                 quote = "", 
                 header = FALSE,
                 col.names = col_names,
                 stringsAsFactors = FALSE,
                 showProgress = TRUE)
  
  # Break if no rows read (end of file)
  if (nrow(chunk) == 0) break
  
  # Filter columns
  chunk_filt <- chunk %>%
    select(decimalLatitude, decimalLongitude, species, genus, family, superfamily, order, class, phylum, kingdom)
  
  # Write to CSV
  out_file <- sprintf("test_gbif_chunk_%05d.csv", chunk_num)
  write_csv(chunk_filt, out_file)
  
  # Update counters
  start_row <- start_row + chunk_size
  chunk_num <- chunk_num + 1
}




library(data.table)

con <- file("GBIF_FL_2000_2025/occurrence.txt", open = "r")

# Read and write header
header <- readLines(con, n = 1)
header_cols <- strsplit(header, "\t")[[1]]
taxonRank_col <- which(header_cols == "taxonRank")

chunk_size <- 1e6
i <- 1

repeat {
  lines <- readLines(con, n = chunk_size)
  if (length(lines) == 0) break
  
  # Only keep lines with "species" or "genus" in the taxonRank column
  lines_filtered <- lines[grepl("\tspecies\t|\tgenus\t", lines)]
  
  # Write to separate filtered files
  writeLines(c(header, lines_filtered), paste0("filtered_chunk_", i, ".txt"))
  i <- i + 1
}

close(con)

