# Ski Track Vault

A local-first Python workspace for exploring Strava backcountry ski outings alongside GeoJSON run lists. Raw exports remain the source of truth; DuckDB and GeoParquet provide a fast, personal query layer.

## What gets downloaded

Strava's public API does **not** provide a GPX export endpoint for activities. It only documents GPX export for routes. This project uses:

1. `GET /athlete/activities` to discover activities and filter for `sport_type` or legacy `type` equal to `BackcountrySki`.
2. `GET /activities/{id}` to preserve the full metadata, including the narrative `description`.
3. `GET /activities/{id}/streams` to preserve GPS, elevation, time, and sensor streams.
4. `gpxpy` to generate a GPX 1.1 track from the `latlng`, `altitude`, and `time` streams.

The raw JSON is retained alongside each GPX so generating a GPX never discards source data.

## Setup

Install Python 3.15 and [uv](https://docs.astral.sh/uv/), then:

```bash
uv sync --extra dev
```

For notebooks and plotting, also install the optional exploration tools:

```bash
uv sync --extra dev --extra explore
```

Register a Strava API application at <https://www.strava.com/settings/api>. Set its **Authorization Callback Domain** to `127.0.0.1`. Put the credentials in your environment, a gitignored `.env` file, or a gitignored `STRAVA_CONFIG.secret` file:

```bash
STRAVA_CLIENT_ID=your-client-id
STRAVA_CLIENT_SECRET=your-client-secret
STRAVA_REDIRECT_URI=http://127.0.0.1:8765/callback
```

All `*.secret` files are gitignored so credentials stay local. The OAuth flow requests `activity:read_all`, which is needed to include activities marked **Only You**. Tokens are stored in `scratch/strava/tokens.json` with owner-only permissions and are never committed.

## Commands

Authorize this machine and download activities:

```bash
uv run ski-vault strava auth
uv run ski-vault strava sync
```

Try a small first download, or limit the date range:

```bash
uv run ski-vault strava sync --limit 5
uv run ski-vault strava sync --after 2024-01-01 --before 2025-01-01
```

Downloads are resumable. Existing complete activity directories are skipped unless `--force` is supplied. If Strava returns a rate-limit response, the command stops after saving completed activities; rerun it after the limit window resets.

Build the local database after syncing or changing run lists:

```bash
uv run ski-vault storage build
uv run ski-vault storage info
```

`storage build` writes GeoParquet tables and creates a DuckDB database. It also installs or loads DuckDB's spatial extension; use `--no-spatial` when working offline.

Summarize the local GeoJSON run lists and check their geometries:

```bash
uv run ski-vault areas summarize
```

This writes `scratch/area_summary.json` and prints feature counts, geometry types, bounds, line lengths, invalid geometries, and feature classes for each file.

The starter files contain some positions with four ordinates, such as `[longitude, latitude, 0, 0]`. Strict GeoJSON permits only two or three. The summary reports these positions and normalizes copies in memory for Shapely and PyProj; the source files remain unchanged. GeoPandas/pyogrio can read the same files, ignoring the extra ordinates with a warning.

## Local layout

```text
data/
├── areas/                       # source GeoJSON run lists
├── strava-raw/                  # immutable Strava archive
│   ├── activities.jsonl         # one metadata record per activity
│   └── activities/
│       └── 123456789/
│           ├── activity.json    # complete DetailedActivity response
│           ├── streams.json     # complete raw streams response
│           ├── metadata.json    # normalized metadata and narrative links
│           └── track.gpx        # generated from streams
├── derived/
│   ├── activities.parquet       # one row per activity
│   ├── tracks.parquet           # one 2D LineString per activity
│   ├── run_lists.parquet        # one row per source GeoJSON feature
│   └── build_manifest.json
└── ski-tracks.duckdb

scratch/
├── strava/tokens.json           # OAuth credentials, owner-only permissions
└── area_summary.json
```

The `tracks` table uses 2D LineStrings for spatial intersections. Elevation and sensor data remain in the raw GPX and streams. `run_lists` keeps its source filename and the complete source properties as JSON so overlapping run-list files remain distinguishable.

The DuckDB database provides these views:

- `activities`: flattened Strava metadata
- `tracks`: activity LineStrings
- `run_lists`: run-list features and properties
- `activity_tracks`: activity metadata joined to track geometry

## Query example

Open the database with Python and load the spatial extension for spatial functions:

```bash
uv run python - <<'PY'
import duckdb

connection = duckdb.connect("data/ski-tracks.duckdb", read_only=True)
connection.execute("LOAD spatial")

print(connection.execute("""
    SELECT COUNT(*) AS activities, SUM(distance_m) / 1000 AS distance_km
    FROM activities
""").fetchdf())

print(connection.execute("""
    SELECT tracks.name, run_lists.source_file, run_lists.title
    FROM tracks
    JOIN run_lists
      ON ST_Intersects(tracks.geometry, run_lists.geometry)
    LIMIT 20
""").fetchdf())
PY
```

All data directories are gitignored. Keep a separate backup of `data/strava-raw/`, `data/derived/`, and `data/ski-tracks.duckdb`; none of them are versioned.

## Library choices

See [docs/library-selection.md](docs/library-selection.md) for the comparison. The short version:

| Need | Choice | Reason |
| --- | --- | --- |
| Strava HTTP | `httpx` | Explicit timeouts, simple request control, easy mocked transport tests |
| GPX | `gpxpy` | Reads and writes GPX 1.1, including track-point elevation and time |
| GeoJSON | `geojson` + standard `json` | Typed GeoJSON objects while preserving all source properties |
| Geometry | `shapely` | Validity checks, bounds, and spatial operations |
| Coordinates and lengths | `pyproj` | Geodesic measurements and explicit CRS transformations |
| Local storage | `duckdb` + GeoParquet | SQL, columnar scans, and spatial queries without a database server |
| Geospatial I/O | `geopandas`, `pyogrio`, `pyarrow` | GeoParquet round trips and dataframe exploration |

GeoJSON and GPX coordinates are WGS84 longitude/latitude. Lengths in the area summary use geodesic calculations rather than treating degrees as planar units.

## Checks

```bash
uv run --extra dev pytest
uv run --extra dev ruff format --check
uv run --extra dev ruff check
uv run --extra dev mypy
```

No private track data belongs in commits, issues, or pull requests.
