"""Build a local DuckDB and GeoParquet store from raw source files."""

import json
import warnings
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import geopandas as gpd
import gpxpy
import pandas as pd
from shapely.geometry import LineString, Point

from ski_track_vault.files import write_json


@dataclass(frozen=True)
class StorageBuild:
    """Counts and paths from one storage build."""

    activity_count: int
    track_count: int
    run_list_feature_count: int
    derived_dir: Path
    database_path: Path


def build_storage(
    raw_dir: Path,
    areas_dir: Path,
    derived_dir: Path,
    database_path: Path,
    *,
    with_spatial: bool = True,
) -> StorageBuild:
    """Rebuild the derived tables and DuckDB views from local source data."""
    if not (raw_dir / "activities.jsonl").is_file():
        raise FileNotFoundError(
            f"No activity catalog at {raw_dir / 'activities.jsonl'}. "
            "Run 'ski-vault strava sync' first."
        )
    if not areas_dir.is_dir():
        raise FileNotFoundError(f"GeoJSON source directory does not exist: {areas_dir}")

    derived_dir.mkdir(parents=True, exist_ok=True)
    activity_count = build_activities_table(raw_dir, derived_dir)
    track_count = build_tracks_table(raw_dir, derived_dir)
    run_list_feature_count = build_run_lists_table(areas_dir, derived_dir)
    build_database(derived_dir, database_path, with_spatial=with_spatial)

    write_json(
        derived_dir / "build_manifest.json",
        {
            "built_at": datetime.now(UTC).isoformat(),
            "raw_dir": str(raw_dir),
            "areas_dir": str(areas_dir),
            "activity_count": activity_count,
            "track_count": track_count,
            "run_list_feature_count": run_list_feature_count,
            "database_path": str(database_path),
            "duckdb_version": duckdb.__version__,
        },
    )
    return StorageBuild(
        activity_count=activity_count,
        track_count=track_count,
        run_list_feature_count=run_list_feature_count,
        derived_dir=derived_dir,
        database_path=database_path,
    )


def build_activities_table(raw_dir: Path, derived_dir: Path) -> int:
    """Write the flattened activity catalog as Parquet."""
    records = _read_catalog(raw_dir)
    if not records:
        raise ValueError("The activity catalog is empty")
    frame = pd.DataFrame.from_records(records)
    if "start_date" in frame.columns:
        frame["start_date"] = pd.to_datetime(frame["start_date"], utc=True)
    if "start_date_local" in frame.columns:
        frame["start_date_local"] = pd.to_datetime(frame["start_date_local"], utc=True)
    frame.to_parquet(derived_dir / "activities.parquet", index=False)
    return len(frame)


def build_tracks_table(raw_dir: Path, derived_dir: Path) -> int:
    """Write one 2D LineString per activity from the generated GPX files."""
    records = _read_catalog(raw_dir)
    rows: list[dict[str, Any]] = []
    for record in records:
        relative_gpx_path = record.get("gpx_path")
        if not isinstance(relative_gpx_path, str):
            continue
        gpx_path = raw_dir / relative_gpx_path
        with gpx_path.open(encoding="utf-8") as file:
            gpx = gpxpy.parse(file)
        coordinates = [
            (point.longitude, point.latitude)
            for track in gpx.tracks
            for segment in track.segments
            for point in segment.points
            if point.longitude is not None and point.latitude is not None
        ]
        if not coordinates:
            continue
        geometry: LineString | Point
        geometry = Point(coordinates[0]) if len(coordinates) == 1 else LineString(coordinates)
        rows.append(
            {
                "id": record["id"],
                "name": record.get("name"),
                "start_date": record.get("start_date"),
                "distance_m": record.get("distance_m"),
                "total_elevation_gain_m": record.get("total_elevation_gain_m"),
                "source_url": record.get("source_url"),
                "geometry": geometry,
            }
        )

    if not rows:
        raise ValueError("No GPX tracks were found in the raw Strava archive")
    frame = gpd.GeoDataFrame(rows, geometry="geometry", crs="EPSG:4326")
    frame["start_date"] = pd.to_datetime(frame["start_date"], utc=True)
    frame.to_parquet(derived_dir / "tracks.parquet", index=False)
    return len(frame)


def build_run_lists_table(areas_dir: Path, derived_dir: Path) -> int:
    """Write one row per source GeoJSON feature, retaining its source properties."""
    paths = sorted(areas_dir.glob("*.json"))
    if not paths:
        raise FileNotFoundError(f"No GeoJSON files found in {areas_dir}")

    frames: list[gpd.GeoDataFrame] = []
    for path in paths:
        with path.open(encoding="utf-8") as file:
            payload = json.load(file)
        features = payload.get("features")
        if not isinstance(features, list):
            raise ValueError(f"{path} is not a GeoJSON FeatureCollection")
        properties_list = [
            feature.get("properties") or {} for feature in features if isinstance(feature, dict)
        ]
        with warnings.catch_warnings():
            # pyogrio warns about four-ordinate positions already reported by areas summarize.
            warnings.simplefilter("ignore", RuntimeWarning)
            source_frame = gpd.read_file(path)
        if len(source_frame) != len(properties_list):
            raise ValueError(f"Could not align features and properties in {path}")
        if source_frame.crs is None:
            source_frame = source_frame.set_crs("EPSG:4326")
        elif source_frame.crs.to_epsg() != 4326:
            source_frame = source_frame.to_crs("EPSG:4326")

        frame = gpd.GeoDataFrame(
            {
                "source_file": path.name,
                "feature_index": range(len(source_frame)),
                "title": [
                    _optional_string(properties.get("title")) for properties in properties_list
                ],
                "feature_class": [
                    _optional_string(properties.get("class")) for properties in properties_list
                ],
                "description": [
                    _optional_string(properties.get("description"))
                    for properties in properties_list
                ],
                "properties_json": [
                    json.dumps(properties, ensure_ascii=False, sort_keys=True)
                    for properties in properties_list
                ],
                "geometry": source_frame.geometry.to_numpy(),
            },
            geometry="geometry",
            crs=source_frame.crs or "EPSG:4326",
        )
        frames.append(frame)

    combined = gpd.GeoDataFrame(
        pd.concat(frames, ignore_index=True),
        geometry="geometry",
        crs="EPSG:4326",
    )
    combined.to_parquet(derived_dir / "run_lists.parquet", index=False)
    return len(combined)


def build_database(
    derived_dir: Path,
    database_path: Path,
    *,
    with_spatial: bool = True,
) -> None:
    """Create a DuckDB file with stable views over the derived Parquet files."""
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = duckdb.connect(str(database_path))
    try:
        if with_spatial:
            try:
                connection.execute("LOAD spatial")
            except duckdb.Error:
                connection.execute("INSTALL spatial")
                connection.execute("LOAD spatial")

        for view_name, filename in (
            ("activities", "activities.parquet"),
            ("tracks", "tracks.parquet"),
            ("run_lists", "run_lists.parquet"),
        ):
            parquet_path = (derived_dir / filename).resolve()
            if not parquet_path.is_file():
                raise FileNotFoundError(f"Derived table is missing: {parquet_path}")
            connection.execute(
                f"CREATE OR REPLACE VIEW {view_name} AS "
                f"SELECT * FROM read_parquet({_sql_string(parquet_path)})"
            )
        connection.execute(
            "CREATE OR REPLACE VIEW activity_tracks AS "
            "SELECT activities.*, tracks.geometry "
            "FROM activities JOIN tracks USING (id)"
        )
    finally:
        connection.close()


def _read_catalog(raw_dir: Path) -> list[dict[str, Any]]:
    catalog_path = raw_dir / "activities.jsonl"
    records: list[dict[str, Any]] = []
    with catalog_path.open(encoding="utf-8") as file:
        for line_number, line in enumerate(file, start=1):
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError(f"{catalog_path}:{line_number} is not a JSON object")
            records.append(record)
    return records


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _sql_string(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"
