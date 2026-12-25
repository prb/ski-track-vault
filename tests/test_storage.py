"""Integration tests for the DuckDB and GeoParquet storage build."""

import json
from pathlib import Path
from typing import Any

import duckdb
import geopandas as gpd
import pandas as pd
import pytest

from ski_track_vault.storage import build_storage
from ski_track_vault.tracks import write_activity_gpx


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def _write_raw_activity(raw_dir: Path) -> None:
    activity = {
        "id": 123,
        "name": "Test tour",
        "sport_type": "BackcountrySki",
        "start_date": "2025-01-02T03:04:05Z",
        "description": "A test",
        "distance": 1234.5,
    }
    streams = {
        "latlng": {"data": [[47.0, -121.5], [47.001, -121.501]]},
        "altitude": {"data": [1000, 1050]},
        "time": {"data": [0, 60]},
    }
    activity_dir = raw_dir / "activities" / "123"
    _write_json(activity_dir / "activity.json", activity)
    _write_json(activity_dir / "streams.json", streams)
    write_activity_gpx(activity, streams, activity_dir / "track.gpx")
    catalog_record = {
        "id": 123,
        "name": "Test tour",
        "sport_type": "BackcountrySki",
        "start_date": "2025-01-02T03:04:05Z",
        "description": "A test",
        "distance_m": 1234.5,
        "total_elevation_gain_m": 50.0,
        "source_url": "https://www.strava.com/activities/123",
        "links": ["https://example.com/report"],
        "activity_path": "activities/123/activity.json",
        "streams_path": "activities/123/streams.json",
        "gpx_path": "activities/123/track.gpx",
    }
    (raw_dir / "activities.jsonl").write_text(json.dumps(catalog_record) + "\n")


def _write_areas(areas_dir: Path) -> None:
    areas_dir.mkdir(parents=True)
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "title": "Test run",
                    "class": "Shape",
                    "description": "A run-list entry",
                    "stroke": "#ff0000",
                },
                "geometry": {
                    "type": "LineString",
                    "coordinates": [
                        [-121.5, 47.0, 0, 0],
                        [-121.51, 47.01, 0, 0],
                    ],
                },
            },
            {
                "type": "Feature",
                "properties": {"title": "Folder", "class": "Folder"},
                "geometry": None,
            },
        ],
    }
    (areas_dir / "test_area.json").write_text(json.dumps(payload))


def test_build_storage_creates_parquet_tables_and_duckdb_views(tmp_path: Path) -> None:
    raw_dir = tmp_path / "strava-raw"
    areas_dir = tmp_path / "areas"
    derived_dir = tmp_path / "derived"
    database_path = tmp_path / "ski-tracks.duckdb"
    _write_raw_activity(raw_dir)
    _write_areas(areas_dir)

    result = build_storage(
        raw_dir,
        areas_dir,
        derived_dir,
        database_path,
        with_spatial=False,
    )

    assert result.activity_count == 1
    assert result.track_count == 1
    assert result.run_list_feature_count == 2
    assert (derived_dir / "activities.parquet").is_file()
    assert (derived_dir / "tracks.parquet").is_file()
    assert (derived_dir / "run_lists.parquet").is_file()
    assert (derived_dir / "build_manifest.json").is_file()

    activities = pd.read_parquet(derived_dir / "activities.parquet")
    assert activities["id"].tolist() == [123]
    assert activities["links"].iloc[0] == ["https://example.com/report"]

    tracks = gpd.read_parquet(derived_dir / "tracks.parquet")
    assert tracks["id"].tolist() == [123]
    assert tracks.crs is not None
    assert tracks.crs.to_epsg() == 4326
    assert tracks.geometry.iloc[0].geom_type == "LineString"

    run_lists = gpd.read_parquet(derived_dir / "run_lists.parquet")
    assert len(run_lists) == 2
    assert run_lists["source_file"].tolist() == ["test_area.json", "test_area.json"]
    assert run_lists["title"].tolist() == ["Test run", "Folder"]
    assert run_lists["feature_class"].tolist() == ["Shape", "Folder"]
    assert run_lists.geometry.iloc[0].geom_type == "LineString"
    assert run_lists.geometry.iloc[1] is None
    properties = json.loads(run_lists["properties_json"].iloc[0])
    assert properties["stroke"] == "#ff0000"

    connection = duckdb.connect(str(database_path), read_only=True)
    try:
        for view_name in ("activities", "tracks", "run_lists", "activity_tracks"):
            count = connection.execute(f"SELECT COUNT(*) FROM {view_name}").fetchone()
            assert count is not None
            expected = 2 if view_name == "run_lists" else 1
            assert count[0] == expected
    finally:
        connection.close()


def test_build_storage_requires_a_synced_catalog(tmp_path: Path) -> None:
    areas_dir = tmp_path / "areas"
    areas_dir.mkdir()
    with pytest.raises(FileNotFoundError, match="strava sync"):
        build_storage(
            tmp_path / "missing-raw",
            areas_dir,
            tmp_path / "derived",
            tmp_path / "ski-tracks.duckdb",
            with_spatial=False,
        )
