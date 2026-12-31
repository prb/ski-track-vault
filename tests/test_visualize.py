"""Tests for static track visualization."""

import json
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString, Point, Polygon
from typer.testing import CliRunner

from ski_track_vault.cli import app
from ski_track_vault.storage import build_run_lists_table
from ski_track_vault.visualize import (
    _arrow_positions,
    load_activity_track,
    load_area_tracks,
    load_overlay_features,
    render_track_map,
    trim_overlay_to_track,
)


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


def test_load_activity_track_and_overlay_features(tmp_path: Path) -> None:
    derived, _areas = _write_inputs(tmp_path)

    track = load_activity_track(derived, 1)
    file_overlay = load_overlay_features(
        derived,
        files=["Crystal_Area_Tours.json"],
    )
    area_overlay = load_overlay_features(derived, area="Crystal")

    assert track["activity_id"].tolist() == [1]
    assert track.iloc[0]["track_title"] == "Example Tour"
    assert len(file_overlay) == 1
    assert file_overlay.iloc[0]["title"] == "Test Run"
    assert len(area_overlay) == 1

    with pytest.raises(ValueError, match="not found"):
        load_overlay_features(derived, files=["missing.json"])


def test_render_track_map_with_run_list_overlay(tmp_path: Path) -> None:
    tracks = gpd.GeoDataFrame(
        {"activity_id": [1]},
        geometry=[LineString([(0, 0), (1000, 1000)])],
        crs="EPSG:3857",
    )
    overlay = gpd.GeoDataFrame(
        {"title": ["Run", "Peak", "Zone"]},
        geometry=[
            LineString([(100, 0), (900, 900)]),
            Point(500, 500),
            Polygon([(200, 200), (800, 200), (800, 800), (200, 200)]),
        ],
        crs="EPSG:3857",
    )
    output = tmp_path / "overlay.png"

    result = render_track_map(
        tracks,
        output,
        title="Overlay test",
        density=False,
        basemap=False,
        width_inches=4,
        height_inches=3,
        dpi=100,
        overlay=overlay,
        overlay_labels=True,
        arrow_spacing_m=250.0,
    )

    assert result.overlay_count == 3
    assert output.is_file()
    assert output.stat().st_size > 0


def test_cli_visualize_single_activity_with_overlay(tmp_path: Path) -> None:
    derived, areas = _write_inputs(tmp_path)
    output = tmp_path / "activity.png"

    result = CliRunner().invoke(
        app,
        [
            "tracks",
            "visualize",
            "--activity-id",
            "1",
            "--overlay-file",
            "Crystal_Area_Tours.json",
            "--labels",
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
    assert "Rendered 1 outing" in result.output
    assert "run-list features" in result.output
    assert output.is_file()
    assert output.stat().st_size > 0


def test_cli_visualize_activity_requires_overlay(tmp_path: Path) -> None:
    derived, areas = _write_inputs(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "tracks",
            "visualize",
            "--activity-id",
            "1",
            "--no-basemap",
            "--derived-dir",
            str(derived),
            "--areas-dir",
            str(areas),
            "--output",
            str(tmp_path / "activity.png"),
        ],
    )

    assert result.exit_code == 1
    assert "Choose --overlay-area or --overlay-file" in result.output


def test_trim_overlay_to_track_filters_by_overlap_fraction() -> None:
    track = gpd.GeoDataFrame(
        geometry=[LineString([(0, 0), (1000, 0)])],
        crs="EPSG:3857",
    )
    overlay = gpd.GeoDataFrame(
        {"title": ["full", "half", "far", "inside point", "outside point"]},
        geometry=[
            LineString([(0, 0), (1000, 0)]),
            LineString([(500, 0), (1500, 0)]),
            LineString([(5000, 0), (6000, 0)]),
            Point(250, 0),
            Point(5000, 0),
        ],
        crs="EPSG:3857",
    )

    trimmed = trim_overlay_to_track(
        overlay,
        track,
        buffer_m=10.0,
        overlap_threshold=0.25,
    )
    strict = trim_overlay_to_track(
        overlay,
        track,
        buffer_m=10.0,
        overlap_threshold=0.75,
    )

    assert trimmed["title"].tolist() == ["full", "half", "inside point"]
    assert strict["title"].tolist() == ["full", "inside point"]


def test_arrow_positions_support_sparse_and_dense_rates() -> None:
    assert _arrow_positions(1000.0, 250.0) == [250.0, 500.0, 750.0, 1000.0]
    assert _arrow_positions(1000.0, 1000.0) == [1000.0]
    assert _arrow_positions(100.0, 250.0) == [100.0]
    assert _arrow_positions(1050.0, 250.0) == [250.0, 500.0, 750.0, 1050.0]
