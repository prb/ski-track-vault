"""Tests for activity filtering, link extraction, and GPX round trips."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import gpxpy
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ski_track_vault.tracks import (
    activity_matches_sport,
    activity_url,
    extract_links,
    write_activity_gpx,
)


def _activity() -> dict[str, Any]:
    return {
        "id": 123456,
        "name": "Kaleetan powder",
        "sport_type": "BackcountrySki",
        "description": "A fine day",
        "start_date": "2025-01-02T03:04:05Z",
    }


def test_activity_matches_modern_and_legacy_sport_fields() -> None:
    assert activity_matches_sport({"sport_type": "BackcountrySki"}, ["BackcountrySki"])
    assert activity_matches_sport({"type": "BackcountrySki"}, ["BackcountrySki"])
    assert activity_matches_sport({"sport_type": "backcountryski"}, ["BackcountrySki"])
    assert not activity_matches_sport({"sport_type": "NordicSki"}, ["BackcountrySki"])


def test_extract_links_deduplicates_and_strips_sentence_punctuation() -> None:
    text = (
        "Report: https://example.com/trip."
        " Route: [map](https://example.com/map),"
        " repeated: https://example.com/trip"
    )
    assert extract_links(text) == [
        "https://example.com/trip",
        "https://example.com/map",
    ]


def test_activity_url_uses_public_id() -> None:
    assert activity_url(123456) == "https://www.strava.com/activities/123456"


def test_write_activity_gpx_round_trips_elevation_and_time(tmp_path: Path) -> None:
    path = tmp_path / "track.gpx"
    streams = {
        "latlng": {"data": [[47.0, -121.5], [47.001, -121.501]]},
        "altitude": {"data": [1000.5, 1050.0]},
        "time": {"data": [0, 60]},
    }

    assert write_activity_gpx(_activity(), streams, path) is True

    with path.open(encoding="utf-8") as file:
        parsed = gpxpy.parse(file)
    assert parsed.name == "Kaleetan powder"
    assert parsed.description == "A fine day"
    assert parsed.link == "https://www.strava.com/activities/123456"
    track = parsed.tracks[0]
    assert track.name == "Kaleetan powder"
    assert track.type == "BackcountrySki"
    assert track.source == "Strava"
    points = track.segments[0].points
    assert len(points) == 2
    assert points[0].latitude == pytest.approx(47.0)
    assert points[0].longitude == pytest.approx(-121.5)
    assert points[0].elevation == pytest.approx(1000.5)
    assert points[0].time == datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert points[1].time == datetime(2025, 1, 2, 3, 5, 5, tzinfo=UTC)


def test_write_activity_gpx_without_gps_does_not_create_file(tmp_path: Path) -> None:
    path = tmp_path / "track.gpx"
    assert write_activity_gpx(_activity(), {}, path) is False
    assert not path.exists()


def test_write_activity_gpx_rejects_invalid_coordinates(tmp_path: Path) -> None:
    streams = {"latlng": {"data": [[91.0, -121.5]]}}
    with pytest.raises(ValueError, match="Out-of-range"):
        write_activity_gpx(_activity(), streams, tmp_path / "track.gpx")


@given(
    coordinates=st.lists(
        st.tuples(
            st.floats(min_value=-90, max_value=90, allow_nan=False, allow_infinity=False),
            st.floats(min_value=-180, max_value=180, allow_nan=False, allow_infinity=False),
        ),
        min_size=1,
        max_size=15,
    )
)
@settings(max_examples=20, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_gpx_coordinate_round_trip(
    tmp_path: Path,
    coordinates: list[tuple[float, float]],
) -> None:
    """Every valid WGS84 coordinate survives GPX serialization."""
    path = tmp_path / "property.gpx"
    streams = {
        "latlng": {"data": [[lat, lon] for lat, lon in coordinates]},
        "altitude": {"data": [1000 + index for index in range(len(coordinates))]},
        "time": {"data": [index * 10 for index in range(len(coordinates))]},
    }
    assert write_activity_gpx(_activity(), streams, path)
    with path.open(encoding="utf-8") as file:
        parsed = gpxpy.parse(file)
    points = parsed.tracks[0].segments[0].points
    assert len(points) == len(coordinates)
    for point, (latitude, longitude) in zip(points, coordinates, strict=True):
        assert point.latitude == pytest.approx(latitude, abs=1e-7)
        assert point.longitude == pytest.approx(longitude, abs=1e-7)
