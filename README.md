# Ski Track Vault

A local-first Python workspace for exploring Strava backcountry ski outings alongside GeoJSON run lists. The first goal is to get clean, inspectable source data; the database choice comes after that.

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

The default output is:

```text
scratch/strava/
├── tokens.json
├── activities.jsonl          # flattened metadata for pandas or other tools
└── activities/
    └── 123456789/
        ├── activity.json     # complete DetailedActivity response
        ├── streams.json      # complete raw streams response
        ├── metadata.json     # normalized metadata, Strava URL, links, local paths
        └── track.gpx         # generated from streams when GPS data exists
```

Downloads are resumable. Existing complete activity directories are skipped unless `--force` is supplied. If Strava returns a rate-limit response, the command stops after saving completed activities; rerun it after the limit window resets.

Summarize the local GeoJSON run lists and check their geometries:

```bash
uv run ski-vault areas summarize
```

This writes `scratch/area_summary.json` and prints feature counts, geometry types, bounds, line lengths, invalid geometries, and feature classes for each file.

The starter files contain some positions with four ordinates, such as `[longitude, latitude, 0, 0]`. Strict GeoJSON permits only two or three. The summary reports these positions and normalizes copies in memory for Shapely and PyProj; the source files remain unchanged.

## Library choices

See [docs/library-selection.md](docs/library-selection.md) for the comparison. The short version:

| Need | Choice | Reason |
| --- | --- | --- |
| Strava HTTP | `httpx` | Explicit timeouts, simple request control, easy mocked transport tests |
| GPX | `gpxpy` | Reads and writes GPX 1.1, including track-point elevation and time |
| GeoJSON | `geojson` + standard `json` | Typed GeoJSON objects while preserving all source properties |
| Geometry | `shapely` | Validity checks, bounds, and later intersections/deduplication |
| Coordinates and lengths | `pyproj` | Geodesic measurements and explicit CRS transformations |
| Dataframe exploration | `geopandas`, `pyogrio`, `pandas` | Optional `explore` extra, not required for ingestion |

GeoJSON and GPX coordinates are WGS84 longitude/latitude. Lengths in the area summary use geodesic calculations rather than treating degrees as planar units.

## Checks

```bash
uv run --extra dev pytest
uv run --extra dev ruff format --check
uv run --extra dev ruff check
uv run --extra dev mypy
```

Downloaded activities and the starter files under `data/` are gitignored. No private track data belongs in commits, issues, or pull requests.
