"""Tests for resumable local activity downloads."""

import json
from pathlib import Path
from typing import Any, cast

import pytest

from ski_track_vault.client import StravaClient, StravaError
from ski_track_vault.sync import sync_activities


class FakeStravaClient:
    """A deterministic stand-in for the network client."""

    def __init__(
        self,
        summaries: list[dict[str, Any]],
        activities: dict[int, dict[str, Any]],
        streams: dict[int, dict[str, Any]],
    ) -> None:
        self.summaries = summaries
        self.activities = activities
        self.streams = streams
        self.rate_limits = {"X-ReadRateLimit-Usage": "2,10"}
        self.activity_requests: list[int] = []

    def iter_activities(
        self,
        *,
        before: int | None = None,
        after: int | None = None,
        per_page: int = 200,
    ) -> Any:
        yield from self.summaries

    def get_activity(self, activity_id: int) -> dict[str, Any]:
        self.activity_requests.append(activity_id)
        return self.activities[activity_id]

    def get_activity_streams(self, activity_id: int) -> dict[str, Any]:
        return self.streams[activity_id]


def _summary(activity_id: int, sport_type: str = "BackcountrySki") -> dict[str, Any]:
    return {"id": activity_id, "sport_type": sport_type}


def _activity(activity_id: int, description: str) -> dict[str, Any]:
    return {
        "id": activity_id,
        "name": f"Tour {activity_id}",
        "sport_type": "BackcountrySki",
        "start_date": "2025-01-02T03:04:05Z",
        "description": description,
        "distance": 5000.0,
        "moving_time": 3600,
        "total_elevation_gain": 800.0,
    }


def _streams() -> dict[str, Any]:
    return {
        "latlng": {"data": [[47.0, -121.5], [47.001, -121.501]]},
        "altitude": {"data": [1000, 1050]},
        "time": {"data": [0, 60]},
    }


def test_sync_downloads_raw_metadata_gpx_and_catalog(tmp_path: Path) -> None:
    fake = FakeStravaClient(
        [_summary(101)],
        {101: _activity(101, "Trip report: https://example.com/report.")},
        {101: _streams()},
    )
    client = cast(StravaClient, fake)

    report = sync_activities(client, tmp_path)

    assert report.matched == 1
    assert report.downloaded == 1
    assert report.without_gps == 0
    activity_dir = tmp_path / "activities" / "101"
    assert (activity_dir / "activity.json").is_file()
    assert (activity_dir / "streams.json").is_file()
    assert (activity_dir / "track.gpx").is_file()
    metadata = json.loads((activity_dir / "metadata.json").read_text())
    assert metadata["source_url"] == "https://www.strava.com/activities/101"
    assert metadata["links"] == ["https://example.com/report"]
    assert metadata["description"] == "Trip report: https://example.com/report."
    catalog = [
        json.loads(line) for line in (tmp_path / "activities.jsonl").read_text().splitlines()
    ]
    assert [record["id"] for record in catalog] == [101]
    assert catalog[0]["gpx_path"] == "activities/101/track.gpx"


def test_sync_skips_complete_activities_and_filters_sports(tmp_path: Path) -> None:
    fake = FakeStravaClient(
        [_summary(101), _summary(202, "NordicSki")],
        {101: _activity(101, "First")},
        {101: _streams()},
    )
    client = cast(StravaClient, fake)
    sync_activities(client, tmp_path)
    assert fake.activity_requests == [101]

    second_report = sync_activities(client, tmp_path)

    assert second_report.matched == 1
    assert second_report.skipped == 1
    assert second_report.downloaded == 0
    assert fake.activity_requests == [101]


def test_sync_retains_metadata_when_activity_has_no_gps(tmp_path: Path) -> None:
    fake = FakeStravaClient(
        [_summary(303)],
        {303: _activity(303, "No GPS")},
        {303: {}},
    )
    report = sync_activities(cast(StravaClient, fake), tmp_path)

    assert report.matched == 1
    assert report.without_gps == 1
    activity_dir = tmp_path / "activities" / "303"
    assert (activity_dir / "activity.json").is_file()
    assert (activity_dir / "streams.json").is_file()
    assert not (activity_dir / "track.gpx").exists()
    metadata = json.loads((activity_dir / "metadata.json").read_text())
    assert "gpx_path" not in metadata


def test_sync_limit_stops_before_fetching_extra_activities(tmp_path: Path) -> None:
    fake = FakeStravaClient(
        [_summary(1), _summary(2)],
        {
            1: _activity(1, "One"),
            2: _activity(2, "Two"),
        },
        {1: _streams(), 2: _streams()},
    )
    report = sync_activities(cast(StravaClient, fake), tmp_path, limit=1)

    assert report.matched == 1
    assert fake.activity_requests == [1]


class FailingSecondActivityClient(FakeStravaClient):
    """Fail after one complete activity to simulate an interrupted run."""

    def get_activity(self, activity_id: int) -> dict[str, Any]:
        if activity_id == 2:
            raise StravaError("simulated interruption")
        return super().get_activity(activity_id)


def test_interrupted_sync_still_writes_catalog_for_completed_activities(
    tmp_path: Path,
) -> None:
    fake = FailingSecondActivityClient(
        [_summary(1), _summary(2)],
        {
            1: _activity(1, "One"),
            2: _activity(2, "Two"),
        },
        {1: _streams(), 2: _streams()},
    )

    with pytest.raises(StravaError, match="simulated interruption"):
        sync_activities(cast(StravaClient, fake), tmp_path)

    catalog = [
        json.loads(line) for line in (tmp_path / "activities.jsonl").read_text().splitlines()
    ]
    assert [record["id"] for record in catalog] == [1]
