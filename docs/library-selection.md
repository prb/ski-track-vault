# GPX and GeoJSON library selection

## GPX: gpxpy

`gpxpy` is the core GPX dependency. It parses GPX XML into tracks, segments, and points and can serialize a new GPX document. That fits both directions we need: validating files we generate and reading GPX files exported elsewhere.

Strava's activity streams are the authoritative input for now. The generated GPX contains coordinates, elevation, timestamps, activity name, sport type, and a source link. Heart rate and other sensor streams remain in `streams.json`; adding GPX extensions is a later decision because extension support varies between mapping applications.

The Strava route endpoint `/routes/{id}/export_gpx` is not an activity export endpoint. Browser-only activity exports are not part of this automated workflow.

## GeoJSON: geojson plus json

The `geojson` package provides GeoJSON object types and validation helpers. The standard library `json` module remains the file reader and writer so source properties such as `class`, `folderId`, styling, and timestamps are not lost or prematurely forced into a schema.

The starter files contain `FeatureCollection` objects with points, lines, polygons, and some folder-like features whose geometry is null. The exploration code accepts those features and counts them separately instead of treating every row as a mappable geometry.

Many positions in the starter files have four ordinates, such as `[longitude, latitude, 0, 0]`. Strict GeoJSON permits only two or three, and Shapely rejects the extra ordinate. The summary command trims those positions to three values on an in-memory copy, counts the changes, and leaves the source files untouched.

## Geometry: Shapely

Shapely handles the operations that plain GeoJSON objects do not: geometry validity, emptiness, bounds, and eventually intersections and overlap checks. Those operations will matter when comparing duplicate run-list entries with recorded tracks.

The GeoJSON package alone is not enough for that work, and a full dataframe stack is unnecessary for every command.

## Coordinates and measurement: PyProj

GPX and GeoJSON conventionally use WGS84 longitude/latitude. PyProj supplies two things we need as the data grows:

- geodesic lengths without choosing a local projected coordinate system;
- explicit transformations when a later map or database requires a projected CRS.

No coordinates are reprojected in the initial ingestion output.

## Dataframe exploration: GeoPandas, pyogrio, pandas

These are optional dependencies in the `explore` extra:

```bash
uv sync --extra explore
```

GeoPandas is useful for spatial joins, maps, and comparing many tracks in a dataframe. `pyogrio` is the preferred vector I/O backend because it uses GDAL/OGR in bulk. They are not required for authentication, downloads, GPX generation, or the basic GeoJSON quality report, so keeping them optional keeps the ingestion environment smaller.

Fiona is the older GeoPandas I/O option; it is not needed in a new project unless a format or workflow specifically requires it.

## HTTP: httpx rather than a generated Strava client

The required Strava surface is small: OAuth token requests, paginated activity listing, activity details, and streams. `httpx` keeps those calls explicit, supports timeouts, and provides `MockTransport` for tests without live credentials.

`stravalib` is the main Python alternative. It can be convenient for a larger application, but its model layer is not needed while we are preserving complete raw responses and the response shapes may evolve. A generated Swagger client would add still more surface area and generated-code churn.

## What remains open

This selection does not choose a data store. Once downloads and GeoJSON summaries are available, the next comparison can use actual sizes and query needs: plain files plus DuckDB/Parquet, SQLite/SpatiaLite, local Postgres/PostGIS, or a managed cloud database.
