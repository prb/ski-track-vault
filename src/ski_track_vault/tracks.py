"""Strava activity filtering, link extraction, and GPX generation."""

import re
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from gpxpy.gpx import GPX, GPXTrack, GPXTrackPoint, GPXTrackSegment

from ski_track_vault.files import write_text

STRAVA_ACTIVITY_URL = "https://www.strava.com/activities/{activity_id}"
_URL_PATTERN = re.compile(r"https?://[^\s<>'\"]+")
_TRAILING_PUNCTUATION = ".,;:!?)]}"


def activity_url(activity_id: int) -> str:
    """Return the public web URL for an activity."""
    return STRAVA_ACTIVITY_URL.format(activity_id=activity_id)


def activity_matches_sport(
    activity: Mapping[str, Any],
    sport_types: Collection[str],
) -> bool:
    """Match both modern sport_type and Strava's deprecated type field."""
    wanted = {sport_type.casefold() for sport_type in sport_types}
    return any(
        isinstance(activity.get(field), str) and activity[field].casefold() in wanted
        for field in ("sport_type", "type")
    )


def extract_links(text: str | None) -> list[str]:
    """Extract unique HTTP(S) links from a narrative in their original order."""
    if not text:
        return []
    links: list[str] = []
    seen: set[str] = set()
    for match in _URL_PATTERN.finditer(text):
        link = match.group(0).rstrip(_TRAILING_PUNCTUATION)
        if link and link not in seen:
            links.append(link)
            seen.add(link)
    return links


def write_activity_gpx(
    activity: Mapping[str, Any],
    streams: Mapping[str, Any],
    path: Path,
) -> bool:
    """Generate a GPX track from raw Strava streams; return False without GPS data."""
    latlng_values = _stream_data(streams, "latlng")
    if not latlng_values:
        return False

    altitude_values = _stream_data(streams, "altitude")
    time_values = _stream_data(streams, "time")
    start_time = _parse_datetime(activity.get("start_date"))
    activity_id = int(activity["id"])
    name = str(activity.get("name") or f"Strava activity {activity_id}")
    source_url = activity_url(activity_id)

    gpx = GPX()
    gpx.name = name
    gpx.description = _optional_string(activity.get("description"))
    gpx.link = source_url
    gpx.time = start_time

    track = GPXTrack()
    track.name = name
    sport_type = _optional_string(activity.get("sport_type"))
    if sport_type is not None:
        # gpxpy initializes these dynamic attributes to None without annotations.
        cast(Any, track).type = sport_type
    cast(Any, track).source = "Strava"
    track.link = source_url
    segment = GPXTrackSegment()
    track.segments.append(segment)
    gpx.tracks.append(track)

    for index, coordinate in enumerate(latlng_values):
        if not isinstance(coordinate, (list, tuple)) or len(coordinate) < 2:
            raise ValueError(f"Invalid latlng stream value at index {index}: {coordinate!r}")
        latitude = float(coordinate[0])
        longitude = float(coordinate[1])
        if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            raise ValueError(f"Out-of-range latlng stream value at index {index}: {coordinate!r}")

        elevation = _float_at(altitude_values, index)
        elapsed_seconds = _float_at(time_values, index)
        point_time = (
            start_time + timedelta(seconds=elapsed_seconds)
            if start_time is not None and elapsed_seconds is not None
            else None
        )
        segment.points.append(
            GPXTrackPoint(
                latitude=latitude,
                longitude=longitude,
                elevation=elevation,
                time=point_time,
            )
        )

    write_text(path, gpx.to_xml())
    return True


def _stream_data(streams: Mapping[str, Any], key: str) -> list[Any]:
    stream = streams.get(key)
    if not isinstance(stream, Mapping):
        return []
    data = stream.get("data")
    return data if isinstance(data, list) else []


def _float_at(values: list[Any], index: int) -> float | None:
    if index >= len(values) or values[index] is None:
        return None
    return float(values[index])


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None
