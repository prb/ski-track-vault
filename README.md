# Ski Track Vault

![CI](https://github.com/prb/ski-track-vault/actions/workflows/ci.yml/badge.svg)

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

For static track maps, install the visualization tools:

```bash
uv sync --extra viz
```

Register a Strava API application at <https://www.strava.com/settings/api>. Set its **Authorization Callback Domain** to `127.0.0.1`. Put the credentials in your environment, a gitignored `.env` file, or a gitignored `STRAVA_CONFIG.secret` file:

```bash
STRAVA_CLIENT_ID=your-client-id
STRAVA_CLIENT_SECRET=your-client-secret
STRAVA_REDIRECT_URI=http://127.0.0.1:8765/callback
```

All `*.secret` files are gitignored so credentials stay local. The OAuth flow requests `activity:read_all`, which is needed to include activities marked **Only You**. Tokens are stored in `scratch/strava/tokens.json` with owner-only permissions and are never committed.

## Workflow

Refresh the local vault and rebuild the reports after new tours or run-list changes:

```bash
uv run ski-vault strava auth       # once per machine, or when tokens expire
uv run ski-vault strava sync       # resumable download of activities and GPX
uv run ski-vault caltopo auth      # once per machine for private CalTopo maps
uv run ski-vault areas sync        # refresh GeoJSON from metadata.md links
uv run ski-vault storage build     # rebuild Parquet tables and DuckDB views
uv run ski-vault tracks classify --local-date 2025-01-02 --direction
uv run ski-vault tracks areas
uv run ski-vault tracks report
uv run ski-vault tracks visualize --area Crystal --output scratch/crystal.png
```

`strava sync` defaults to `BackcountrySki`; repeat `--sport-type` for other sports. It writes raw activity JSON, streams, and generated GPX under `data/strava-raw`. Run `storage build` after syncing so the classification and report commands see the new tracks.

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

### CalTopo map sync

`data/areas/metadata.md` maps local GeoJSON filenames to CalTopo maps:

```markdown
- [`Crystal_Area_Tours.json`](https://caltopo.com/m/EXAMPLE1/SHAREKEY)
- [`Scott_s_opus__you_will_need_skins.json`](https://caltopo.com/m/EXAMPLE2)
```

Public maps can be downloaded anonymously. For private maps, run `caltopo auth` once per machine:

```bash
uv run ski-vault caltopo auth
```

The browser opens CalTopo's offline activation page. Sign in, enter a device name, check the box, and click **Sync Account**. In browser developer tools, find the `finish-activate` request and copy its `code` query parameter into the prompt. The command stores the resulting account ID, credential ID, and key in `scratch/caltopo/credentials.json` with owner-only permissions. The key is never printed. `CALTOPO_CREDENTIAL_ID`, `CALTOPO_CREDENTIAL_KEY`, and `CALTOPO_ACCOUNT_ID` environment variables can override the file.

This personal-account flow uses CalTopo's offline activation mechanism, which is not a documented public OAuth API and may change. Treat the credential file as a secret.

Refresh the GeoJSON files after editing the links or maps:

```bash
uv run ski-vault areas sync --dry-run
uv run ski-vault areas sync
uv run ski-vault storage build
```

`areas sync` reads every `.json` link in `metadata.md`, downloads each map's GeoJSON state, and validates it. It fetches all maps before writing anything, so an inaccessible map or invalid response leaves existing files untouched. `--dry-run` reports changes without writing. After a successful sync, run `storage build` to refresh the derived tables.

Build the local database after syncing or changing run lists:

```bash
uv run ski-vault storage build
uv run ski-vault storage info
```

`storage build` writes GeoParquet tables and creates a DuckDB database. It also installs or loads DuckDB's spatial extension; use `--no-spatial` when working offline.

Classify a stored track against the runs and tours in the GeoJSON run lists:

```bash
uv run ski-vault tracks classify --local-date 2025-01-02
uv run ski-vault tracks classify --activity-id 123456789 --output scratch/track_classification.csv
uv run ski-vault tracks classify --title "Tour title" --buffer-meters 61
```

`--local-date` uses Strava's `start_date_local`, not the UTC start date. `--title` is an exact case-insensitive match; duplicate titles on different dates are all selected unless `--local-date` or `--activity-id` narrows the selection. With no selector, the command requires `--all`.

Classification projects tracks and run lists to EPSG:32610 and uses an STRtree bounding-box prefilter before exact geometry operations. Only line-shaped run-list features are classified; markers, folders, and polygons are skipped. The default match buffer is 200 feet (60.96 m, approximately 61 m). Use `--buffer-feet` or `--buffer-meters` to change it.

For each run the report contains:

- `run_coverage`: run length inside the track buffer divided by total run length.
- `track_coverage`: track length inside the run buffer divided by total track length.
- `track_to_run_*` and `run_to_track_*`: median and 95th-percentile nearest distances in meters. Each geometry is sampled every 25 m; the percentile uses linear interpolation.
- `source_file`, `feature_index`, `run_title`, `area` (the source filename), and `folder` (resolved from the GeoJSON `folderId`).

The default JSON report goes to `scratch/track_classification.json`. Use a `.csv` output suffix for a flat CSV with the same match fields. The table prints the highest-coverage runs first; `--min-run-coverage` filters small matches and `--limit` controls only the displayed row count.

Add `--direction` to post-process each match with the ordered raw GPX track:

```bash
uv run ski-vault tracks classify --local-date 2025-01-02 --direction
uv run ski-vault tracks classify --activity-id 123456789 --direction --raw-dir data/strava-raw
```

The spatial match still comes from the derived Parquet tables. Direction analysis then reads the GPX from `--raw-dir` (default `data/strava-raw`), splits the track into passes through the run buffer, and bridges gaps of up to 3 minutes. Elevation reversals of at least 15 m split separate ascent and descent passes; 15-point smoothing reduces GPS elevation noise.

Each pass reports start/end times, duration, distance, signed elevation change, net ascent/descent, point count, and its position along the run. `direction` is `ascending`, `descending`, `flat`, or `unknown`. `run_direction` is `with_run` or `against_run` relative to the GeoJSON coordinate order, which is only meaningful if the run list was digitized in a consistent direction. The match-level `directions` field lists the distinct non-flat pass directions; coverage remains a whole-match geometric measurement.

Summarize every area visited by the stored tracks, using the GeoJSON folder names:

```bash
uv run ski-vault tracks areas
uv run ski-vault tracks areas --output scratch/track_areas.csv
uv run ski-vault tracks areas --local-date 2025-01-02
```

`tracks areas` includes every track by default; `--activity-id`, `--local-date`, and `--title` narrow the set. Each track counts once per area, regardless of how many runs it matches there. Areas use the GeoJSON folder title resolved through `folderId`; run-list files without folders fall back to their source filename. The report includes total distinct areas, visits per area, unique matched runs, source files, first/last visit dates, and the individual activities behind each count. `--min-run-coverage`, `--buffer-feet`, and `--buffer-meters` use the same definitions as `tracks classify`.

Report outings and vertical gain by local calendar year and broad area:

```bash
uv run ski-vault tracks report
uv run ski-vault tracks report --output scratch/outing_report.csv
```

Total outings come from `activities.parquet`, including activities without a GPS track. The year comes from Strava's local start date. Vertical gain comes from Strava's `total_elevation_gain_m`; missing values count as zero. The report includes both meters and feet.

Area outings use the same fast spatial match as `tracks areas`, grouped into broad areas. `Crystal_Area_Tours.json` and `Scott_s_opus__you_will_need_skins.json` map to **Crystal**, and `Snoqualmie_Area_Tours.json` maps to **Snoqualmie**. Other files fall back to their filename. Each outing counts once in the yearly total and once per area, so an outing matching multiple areas appears in each; unmatched outings and their vertical gain are shown separately.

Render a static map of an area's outings:

```bash
uv run ski-vault tracks visualize --area Crystal --output scratch/crystal.png
uv run ski-vault tracks visualize --area Crystal --year 2025 --output scratch/crystal_2025.pdf
uv run ski-vault tracks visualize --area Snoqualmie --no-basemap --no-density --output scratch/snoqualmie.svg
```

The map uses the same area assignment as `tracks report`. `--year` filters by Strava local calendar year. The default output includes a Datashader density layer over the track lines; use `--no-density` for lines only. `--density-width` controls raster resolution, and `--density-opacity` and `--track-alpha` control the overlay.

To map a single activity with runs, markers, and polygons from the run lists:

```bash
uv run ski-vault tracks visualize --activity-id 123456789 --overlay-area Crystal --no-density --arrows dense --output scratch/activity.png
uv run ski-vault tracks visualize --activity-id 123456789 --overlay-file Crystal_Area_Tours.json --labels --output scratch/activity_labeled.pdf
```

`--overlay-area` includes every run-list file assigned to that broad area; `--overlay-file` selects an exact source filename and can be repeated. The overlay draws lines, polygons, and markers, with `--labels` adding feature titles. Activity maps require at least one overlay option.

Overlay features are trimmed to the activity's buffered corridor. `--overlay-overlap` sets the minimum percentage of each line or polygon that must fall inside the corridor (default 10%); use 0 to keep any intersecting feature. Points are kept when they fall inside. `--buffer-feet` and `--buffer-meters` set the corridor width, defaulting to 200 feet/60.96 m. The activity is drawn as a 2-point black line, and run-list features are blue. `--arrows` places direction arrowheads along the activity: `sparse` every 1000 m (the default for activity maps), `dense` every 250 m, or `off`.

A topo basemap is fetched from OpenTopoMap by default, so rendering needs network access and the output carries OpenTopoMap/OpenStreetMap attribution. Use `--no-basemap` for offline rendering. Output can be PNG, PDF, or SVG; `--dpi` controls raster resolution. Keep generated maps in `scratch/`, since they contain private track data.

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
├── strava/tokens.json           # Strava OAuth credentials, owner-only permissions
├── caltopo/credentials.json     # CalTopo API credentials, owner-only permissions
├── area_summary.json
├── track_classification.json
├── track_areas.json
├── outing_report.json
└── track_map.png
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

GitHub Actions runs the same checks on every push and pull request to `main` using Python 3.15 and the locked uv environment.

```bash
uv run --extra dev pytest
uv run --extra dev ruff format --check
uv run --extra dev ruff check
uv run --extra dev mypy
```

No private track data belongs in commits, issues, or pull requests.
