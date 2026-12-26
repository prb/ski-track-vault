"""Tests for yearly outing and vertical-gain reports."""

import json
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString
from typer.testing import CliRunner

from ski_track_vault.classification import region_for_source_file
from ski_track_vault.cli import app
from ski_track_vault.report import (
    build_outing_report,
    outing_report_dict,
    write_outing_report,
)
from ski_track_vault.storage import build_run_lists_table


def _write_outings(derived_dir: Path) -> None:
    derived_dir.mkdir(parents=True, exist_ok=True)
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
            {
                "id": 4,
                "name": "No Vertical Recorded",
                "start_date": "2025-01-02T16:00:00Z",
                "start_date_local": "2025-01-02T08:00:00Z",
                "total_elevation_gain_m": None,
            },
            {
                "id": 5,
                "name": "No GPS Track",
                "start_date": "2026-01-01T16:00:00Z",
                "start_date_local": "2026-01-01T08:00:00Z",
                "total_elevation_gain_m": 200.0,
            },
            {
                "id": 6,
                "name": "Missing Local Date",
                "start_date": None,
                "start_date_local": None,
                "total_elevation_gain_m": 999.0,
            },
        ]
    )
    for column in ("start_date", "start_date_local"):
        activities[column] = pd.to_datetime(activities[column], utc=True)
    activities.to_parquet(derived_dir / "activities.parquet", index=False)

    tracks = gpd.GeoDataFrame(
        {"id": [1, 2, 3, 4]},
        geometry=[
            LineString([[-121.50, 47.00], [-121.49, 47.00]]),
            LineString([[-121.60, 47.10], [-121.59, 47.10]]),
            LineString([[-121.50, 47.00], [-121.49, 47.00]]),
            LineString([[-121.50, 47.00], [-121.49, 47.00]]),
        ],
        crs="EPSG:4326",
    )
    tracks.to_parquet(derived_dir / "tracks.parquet", index=False)


def _write_areas(areas_dir: Path) -> None:
    areas_dir.mkdir(parents=True)
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": "folder-1",
                "properties": {"class": "Folder", "title": "Lake Basin"},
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
    (areas_dir / "Crystal_Area_Tours.json").write_text(json.dumps(payload))


def _build_inputs(tmp_path: Path) -> tuple[Path, Path]:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    _write_outings(derived)
    _write_areas(areas)
    build_run_lists_table(areas, derived)
    return derived, areas


def test_region_for_source_file_uses_default_mapping_and_fallback() -> None:
    assert region_for_source_file("Crystal_Area_Tours.json") == "Crystal"
    assert region_for_source_file("Scott_s_opus__you_will_need_skins.json") == "Crystal"
    assert region_for_source_file("Snoqualmie_Area_Tours.json") == "Snoqualmie"
    assert region_for_source_file("Custom_Area_Tours.json") == "Custom"


def test_build_outing_report_counts_by_year_and_area(tmp_path: Path) -> None:
    derived, areas = _build_inputs(tmp_path)

    report = build_outing_report(derived, areas)

    assert report.total_outings == 5
    assert report.total_vertical_gain_m == pytest.approx(2450.0)
    assert [area.area for area in report.areas] == ["Crystal", "Snoqualmie"]
    crystal = report.areas[0]
    assert crystal.outing_count == 3
    assert crystal.vertical_gain_m == pytest.approx(1750.0)
    assert report.areas[1].outing_count == 0
    assert report.unmatched_outing_count == 2
    assert report.unmatched_vertical_gain_m == pytest.approx(700.0)

    assert [year.year for year in report.years] == [2024, 2025, 2026]
    year_2026 = report.years[2]
    assert year_2026.outing_count == 3
    assert year_2026.vertical_gain_m == pytest.approx(1700.0)
    assert year_2026.areas[0].area == "Crystal"
    assert year_2026.areas[0].outing_count == 1
    assert year_2026.areas[0].vertical_gain_m == pytest.approx(1000.0)
    assert year_2026.unmatched_outing_count == 2
    assert year_2026.unmatched_vertical_gain_m == pytest.approx(700.0)

    year_2025 = report.years[1]
    assert year_2025.outing_count == 1
    assert year_2025.vertical_gain_m == 0.0
    assert year_2025.areas[0].outing_count == 1


def test_outing_report_writes_json_and_csv(tmp_path: Path) -> None:
    derived, areas = _build_inputs(tmp_path)
    report = build_outing_report(derived, areas)

    payload = outing_report_dict(report)
    assert payload["total_outings"] == 5
    assert payload["total_vertical_gain_m"] == 2450.0
    assert payload["total_vertical_gain_ft"] == pytest.approx(8038.1)
    assert payload["years"][2]["areas"][0]["area"] == "Crystal"

    json_path = tmp_path / "outings.json"
    csv_path = tmp_path / "outings.csv"
    write_outing_report(report, json_path)
    write_outing_report(report, csv_path)
    assert json.loads(json_path.read_text())["total_outings"] == 5
    csv_text = csv_path.read_text()
    assert "Crystal_outings" in csv_text
    assert "Snoqualmie_vertical_gain_ft" in csv_text
    assert "total" in csv_text
    with pytest.raises(ValueError, match=r"must end in \.json or \.csv"):
        write_outing_report(report, tmp_path / "outings.txt")


def test_cli_report_writes_yearly_area_summary(tmp_path: Path) -> None:
    derived, areas = _build_inputs(tmp_path)
    output = tmp_path / "report.json"

    result = CliRunner().invoke(
        app,
        [
            "tracks",
            "report",
            "--derived-dir",
            str(derived),
            "--areas-dir",
            str(areas),
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "5 outings" in result.output
    assert "2026" in result.output
    payload = json.loads(output.read_text())
    assert payload["total_outings"] == 5
    assert payload["years"][2]["outing_count"] == 3
    assert payload["years"][2]["areas"][0]["outing_count"] == 1
