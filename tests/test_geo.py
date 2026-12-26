"""Tests for non-destructive GeoJSON quality summaries."""

import json
from pathlib import Path
from typing import Any

import pytest

from ski_track_vault.geo import summarize_area_directory, summarize_area_file


def _feature(
    title: str,
    feature_class: str,
    geometry: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "type": "Feature",
        "properties": {"title": title, "class": feature_class},
        "geometry": geometry,
    }


def test_summary_normalizes_four_ordinate_positions_without_editing_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "area.json"
    payload = {
        "type": "FeatureCollection",
        "features": [
            _feature(
                "Four-dimensional point",
                "Marker",
                {"type": "Point", "coordinates": [-121.5, 47.0, 0, 0]},
            ),
            _feature(
                "Four-dimensional line",
                "Shape",
                {
                    "type": "LineString",
                    "coordinates": [
                        [-121.5, 47.0, 0, 0],
                        [-121.51, 47.01, 0, 0],
                    ],
                },
            ),
            _feature("Folder", "Folder", None),
        ],
    }
    path.write_text(json.dumps(payload))

    summary = summarize_area_file(path)

    assert summary.feature_count == 3
    assert summary.geometry_count == 2
    assert summary.null_geometry_count == 1
    assert summary.geometry_types == {"LineString": 1, "Point": 1}
    assert summary.feature_classes == {"Folder": 1, "Marker": 1, "Shape": 1}
    assert summary.normalized_position_count == 3
    assert summary.geojson_error_count == 2
    assert summary.invalid_geometry_titles == []
    assert summary.line_length_km > 1
    assert summary.bounds is not None
    assert json.loads(path.read_text()) == payload


def test_summary_reports_topologically_invalid_geometry(tmp_path: Path) -> None:
    path = tmp_path / "invalid.json"
    payload = {
        "type": "FeatureCollection",
        "features": [
            _feature(
                "Bowtie polygon",
                "Shape",
                {
                    "type": "Polygon",
                    "coordinates": [
                        [[0, 0], [1, 1], [1, 0], [0, 1], [0, 0]],
                    ],
                },
            )
        ],
    }
    path.write_text(json.dumps(payload))

    summary = summarize_area_file(path)

    assert summary.geojson_error_count == 0
    assert summary.geometry_count == 0
    assert summary.invalid_geometry_titles == ["Bowtie polygon"]


def test_summarize_area_directory_writes_combined_report(tmp_path: Path) -> None:
    input_dir = tmp_path / "areas"
    input_dir.mkdir()
    payload = {
        "type": "FeatureCollection",
        "features": [
            _feature(
                "Summit",
                "Marker",
                {"type": "Point", "coordinates": [-121.5, 47.0]},
            )
        ],
    }
    (input_dir / "one.json").write_text(json.dumps(payload))
    output = tmp_path / "report" / "summary.json"

    summaries = summarize_area_directory(input_dir, output)

    assert len(summaries) == 1
    report = json.loads(output.read_text())
    assert report[0]["source_file"] == "one.json"
    assert report[0]["geojson_error_count"] == 0


def test_areas_summarize_uses_settings_areas_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from ski_track_vault.cli import app

    areas = tmp_path / "custom-areas"
    areas.mkdir()
    (areas / "area.json").write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"title": "Point", "class": "Marker"},
                        "geometry": {"type": "Point", "coordinates": [-121.5, 47.0]},
                    }
                ],
            }
        )
    )
    monkeypatch.setenv("AREAS_DIR", str(areas))
    output = tmp_path / "summary.json"

    result = CliRunner().invoke(
        app,
        ["areas", "summarize", "--output", str(output)],
    )

    assert result.exit_code == 0, result.output
    report = json.loads(output.read_text())
    assert report[0]["source_file"] == "area.json"
    assert report[0]["feature_count"] == 1
