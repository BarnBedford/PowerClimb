#install.packages('gdal')
#install.packages('terra')
#install.packages('tidyterra')
#install.packages('rStrava')
library(rStrava)
library(dplyr)
library(ggplot2)
# for mapping
library(leaflet)
library(htmlwidgets)
library(googleway)
library(mapview)
 
# create authentication token
# requires user created app name, id, and secret from Strava website
# initial setup ####
# Strava key
app_name <- "PeeblesKOM"
app_client_id <- "175413"
app_secret <- "959f8eda8ffc52dba1de3f529e3d929293771a79"
 
stoken <- httr::config(token = strava_oauth(app_name,
                                            app_client_id,
                                            app_secret,
                                            app_scope = "activity:read_all",
                                            cache = TRUE
))
# refresh stale token using the command below
# stoken <- httr::config(token = readRDS('.httr-oauth')[[1]])



# define bottom-left and top-right corners of a 10 x 10 array of bounding boxes
# using 0.00906 increments for lat and 0.02728 for long
# starting at 52.2970, -1.7326
# ending at 52.3876, -1.4598
lats <- seq(55.6170 , 55.695777, 0.00906)
longs <- seq(-3.2475, -3.1541061, 0.02728)
 
# create a list of bounding boxes
bnds <- lapply(lats, function(x) {
  lapply(longs, function(y) {
    paste0(x, ",", y, ",", x + 0.00906, ",", y + 0.02728)
  })
}) %>% unlist()
 
# for each element in bnds, get the explore data
all_segments <- data.frame()
for (i in seq_along(bnds)) {
  data <- get_explore(stoken, bnds[i], activity_type = "Run")
  data$segments %>%
    lapply(function(x) x$id) %>%
    unlist() -> segments
  if(length(segments) == 0) next
  df <- data.frame(bnds = bnds[i], segments = segments)
  all_segments <- rbind(all_segments, df)
}
 
# unique values in all_segments
all_segments_list <- unique(all_segments$segments)



# columns of interest
keepcols <- c(
  "activity_type", "athlete_count",
  "athlete_segment_stats.effort_count", "average_grade",
  "created_at", "distance", "effort_count", "elevation_high",
  "elevation_low", "elevation_profile", "elevation_profiles.dark_url",
  "elevation_profiles.light_url", "end_latlng1", "end_latlng2", "hazardous",
  "id", "map.id", "map.polyline", "map.resource_state",
  "maximum_grade", "name", "private", "resource_state", "star_count",
  "starred", "start_latlng1", "start_latlng2", 
  "total_elevation_gain", "updated_at", "xoms.destination.href",
  "xoms.destination.name", "xoms.destination.type",
  "xoms.kom", "xoms.overall"
)
all_segment_data <- data.frame()

for (seg in all_segments_list) {
  # wait for 9.5 seconds
  Sys.sleep(9.5)
  data <- get_segment(stoken, id = seg)
  data %>% compile_segment() -> data2
  if (!is.null(data2) & nrow(data2) > 0) {
    # filter the list of columns to keep only the ones that exist in data2
    # The intersect() function finds the common elements between two vectors.
    existing_cols <- intersect(keepcols, names(data2))
    
    # now subset data2 using only the columns that are present
    data2 <- data2[, existing_cols]
    
    all_segment_data <- rbind(all_segment_data, data2)
  }
}



# in the column xoms.kom, the time is written as a string
# it is either in the format "00:00:00", "00:00", "00s"
# convert to seconds
all_segment_data$overall_time <- sapply(all_segment_data$xoms.kom, function(x) {
  if (grepl("s", x)) {
    as.numeric(gsub("s", "", x))
  } else {
    # determine if it is in the format "00:00:00" or "00:00" by counting the number of ":"
    if (nchar(x) - nchar(gsub(":", "", x)) == 1) {
      x <- paste0("00:", x)
    }
    as.numeric(strsplit(x, ":")[[1]][1]) * 60 * 60 + as.numeric(strsplit(x, ":")[[1]][2]) * 60 + as.numeric(strsplit(x, ":")[[1]][3])
  }
})
# convert distance from character to numeric
all_segment_data$distance <- as.numeric(all_segment_data$distance)
# calculate pace in minutes per km
all_segment_data$pace <- (all_segment_data$overall_time / 60) / (all_segment_data$distance / 1000)
# pace is in decimal minutes, convert it to a string that is in mm:ss format
all_segment_data$pace <- format(as.POSIXct(all_segment_data$pace * 60, origin = "1970-01-01"), format = "%M:%S")
# order by pace
all_segment_data %>% arrange(pace) -> final_data
 
# save final_data
saveRDS(final_data, "C:/Temp/Strava/Data/segments.rds")
saveRDS(all_segments, "C:/Temp/Strava/Data/all_segments.rds")




ggplot(final_data, aes(x = distance, y = overall_time)) +
  geom_point() +
  geom_smooth(method = "lm") +
  theme_bw() +
  labs(x = "Distance (m)",
       y = "Overall Time (s)")
ggsave("C:/Temp/Strava/Plots/distance_vs_time.png", width = 1200, height = 900, units = "px")
 
final_data %>% filter(distance < 1500) %>% ggplot(aes(x = distance, y = overall_time)) +
  geom_point() +
  geom_smooth(method = "lm") +
  theme_bw() +
  labs(x = "Distance (m)",
       y = "Overall Time (s)")
ggsave("C:/Temp/Strava/Plots/distance_vs_time_1500.png", width = 1200, height = 900, units = "px")
 
final_data %>% filter(distance < 1500) %>%
  ggplot(aes(x = distance, y = as.POSIXct(pace, format="%M:%S"))) +
  geom_point() +
  geom_smooth(method = "lm") +
  theme_bw() +
  scale_y_datetime(date_labels = "%M:%S") +
  labs(x = "Distance (m)",
       y = "Pace (mm:ss/km)")
ggsave("C:/Temp/Strava/Plots/distance_vs_pace.png", width = 1200, height = 900, units = "px")
 
# faster than Usain Bolt
nrow(final_data[final_data$pace < "01:40",]) / nrow(final_data) * 100
#[1] 6.431535
 
# histogram of pace
final_data %>% ggplot(aes(x = as.POSIXct(pace, format="%M:%S"))) +
  geom_histogram(bins = 100) +
  theme_bw() +
  scale_x_datetime(date_labels = "%M:%S") +
  labs(x = "Pace (mm:ss/km)",
       y = "Frequency")
ggsave("C:/Temp/Strava/Plots/pace_histogram.png", width = 1200, height = 900, units = "px")
 
## Mapping ----
## map boundaries
lats.range <- c(55.6170 , 55.695777)
lons.range <- c(-3.2475, -3.1541061)
# make map
map <- leaflet(options = leafletOptions(zoomControl = FALSE)) %>%
  addProviderTiles('CartoDB.Positron',
                   options = providerTileOptions(noWrap = T, minZoom=12, maxZoom=12)) %>%
  fitBounds(lng1 = min(lons.range), lat1 = max(lats.range), lng2 <- max(lons.range), lat2 = min(lats.range))
# overlay each segment
for (i in 1:nrow(final_data)) {
  activity <- final_data[i,]
  #  if (activity$pace < "04:00") next
  coords   <- googleway::decode_pl(activity$map.polyline)
  map      <- addPolylines(map, lng = coords$lon, lat = coords$lat,
                           color = 'blue', opacity = 1/2, weight = 2)
}
map