"""Tests for static track visualization."""

import json
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString
from typer.testing import CliRunner

from ski_track_vault.cli import app
from ski_track_vault.storage import build_run_lists_table
from ski_track_vault.visualize import load_area_tracks, render_track_map


def _write_inputs(tmp_path: Path) -> tuple[Path, Path]:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    derived.mkdir(parents=True)
    areas.mkdir()

    activities = pd.DataFrame(
        [
            {
                "id": 1,
                "name": "Example Tour",
                "start_date": "2026-12-23T16:00:00Z",
                "start_date_local": "2026-12-23T08:00:00Z",
                "total_elevation_gain_m": 1000.0,
            },
            {
                "id": 2,
                "name": "Elsewhere",
                "start_date": "2026-12-22T16:00:00Z",
                "start_date_local": "2026-12-22T08:00:00Z",
                "total_elevation_gain_m": 500.0,
            },
            {
                "id": 3,
                "name": "Older Example Tour",
                "start_date": "2024-01-06T16:00:00Z",
                "start_date_local": "2024-01-06T08:00:00Z",
                "total_elevation_gain_m": 750.0,
            },
        ]
    )
    for column in ("start_date", "start_date_local"):
        activities[column] = pd.to_datetime(activities[column], utc=True)
    activities.to_parquet(derived / "activities.parquet", index=False)

    tracks = gpd.GeoDataFrame(
        {"id": [1, 2, 3], "name": ["Example Tour", "Elsewhere", "Older Example Tour"]},
        geometry=[
            LineString([[-121.50, 47.00], [-121.49, 47.00]]),
            LineString([[-121.60, 47.10], [-121.59, 47.10]]),
            LineString([[-121.50, 47.00], [-121.49, 47.00]]),
        ],
        crs="EPSG:4326",
    )
    tracks.to_parquet(derived / "tracks.parquet", index=False)

    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": "folder-1",
                "properties": {"class": "Folder", "title": "Test Folder"},
                "geometry": None,
            },
            {
                "type": "Feature",
                "id": "run-1",
                "properties": {
                    "class": "Shape",
                    "title": "Test Run",
                    "folderId": "folder-1",
                },
                "geometry": {
                    "type": "LineString",
                    "coordinates": [
                        [-121.50, 47.00],
                        [-121.49, 47.00],
                    ],
                },
            },
        ],
    }
    (areas / "Crystal_Area_Tours.json").write_text(json.dumps(payload))
    build_run_lists_table(areas, derived)
    return derived, areas


def test_load_area_tracks_filters_by_area_and_year(tmp_path: Path) -> None:
    derived, areas = _write_inputs(tmp_path)

    tracks = load_area_tracks(derived, areas, "Crystal")

    assert set(tracks["activity_id"]) == {1, 3}
    assert tracks.crs is not None
    assert tracks.crs.to_epsg() == 3857

    year_tracks = load_area_tracks(derived, areas, "Crystal", year=2026)
    assert year_tracks["activity_id"].tolist() == [1]


def test_load_area_tracks_rejects_unknown_or_empty_area(tmp_path: Path) -> None:
    derived, areas = _write_inputs(tmp_path)

    with pytest.raises(ValueError, match="No outings found"):
        load_area_tracks(derived, areas, "Snoqualmie")


@pytest.mark.parametrize("suffix", [".png", ".pdf", ".svg"])
def test_render_track_map_writes_static_outputs(
    tmp_path: Path,
    suffix: str,
) -> None:
    tracks = gpd.GeoDataFrame(
        {"activity_id": [1]},
        geometry=[LineString([(0, 0), (1000, 1000)])],
        crs="EPSG:3857",
    )
    output = tmp_path / f"map{suffix}"

    result = render_track_map(
        tracks,
        output,
        title="Test map",
        density=True,
        basemap=False,
        width_inches=4,
        height_inches=3,
        dpi=100,
        density_width=300,
    )

    assert result.track_count == 1
    assert result.density is True
    assert result.basemap is False
    assert output.is_file()
    assert output.stat().st_size > 0


def test_render_track_map_rejects_bad_output_suffix(tmp_path: Path) -> None:
    tracks = gpd.GeoDataFrame(
        geometry=[LineString([(0, 0), (1000, 1000)])],
        crs="EPSG:3857",
    )

    with pytest.raises(ValueError, match=r"must end in \.png, \.pdf, or \.svg"):
        render_track_map(tracks, tmp_path / "map.txt", basemap=False)


def test_cli_visualize_writes_map(tmp_path: Path) -> None:
    derived, areas = _write_inputs(tmp_path)
    output = tmp_path / "cli-map.png"

    result = CliRunner().invoke(
        app,
        [
            "tracks",
            "visualize",
            "--area",
            "Crystal",
            "--no-basemap",
            "--density-width",
            "300",
            "--derived-dir",
            str(derived),
            "--areas-dir",
            str(areas),
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Rendered 2 outings" in result.output
    assert output.is_file()
    assert output.stat().st_size > 0
