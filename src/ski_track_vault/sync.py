"""Resumable local downloads of Strava activity data."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ski_track_vault.client import StravaAPIError, StravaClient
from ski_track_vault.files import write_json, write_jsonl
from ski_track_vault.models import ActivityMetadata
from ski_track_vault.tracks import (
    activity_matches_sport,
    activity_url,
    extract_links,
    write_activity_gpx,
)


@dataclass(frozen=True)
class SyncReport:
    """Counts from one sync invocation."""

    matched: int
    downloaded: int
    skipped: int
    without_gps: int
    output_dir: Path
    rate_limits: dict[str, str] = field(default_factory=dict)


def sync_activities(
    client: StravaClient,
    output_dir: Path,
    *,
    sport_types: tuple[str, ...] = ("BackcountrySki",),
    before: int | None = None,
    after: int | None = None,
    limit: int | None = None,
    force: bool = False,
) -> SyncReport:
    """Download matching activities, retaining raw JSON and a generated GPX."""
    output_dir.mkdir(parents=True, exist_ok=True)
    matched = 0
    downloaded = 0
    skipped = 0
    without_gps = 0

    try:
        for summary in client.iter_activities(before=before, after=after):
            if not activity_matches_sport(summary, sport_types):
                continue
            if limit is not None and matched >= limit:
                break
            matched += 1

            activity_id = int(summary["id"])
            activity_dir = output_dir / "activities" / str(activity_id)
            metadata_path = activity_dir / "metadata.json"
            if not force and _is_complete(output_dir, metadata_path):
                skipped += 1
                continue

            activity = client.get_activity(activity_id)
            try:
                streams = client.get_activity_streams(activity_id)
            except StravaAPIError as error:
                if error.status_code != 404:
                    raise
                streams = {}

            relative_activity_path = f"activities/{activity_id}/activity.json"
            relative_streams_path = f"activities/{activity_id}/streams.json"
            relative_gpx_path = f"activities/{activity_id}/track.gpx"

            write_json(activity_dir / "activity.json", activity)
            write_json(activity_dir / "streams.json", streams)
            has_gps = write_activity_gpx(
                activity,
                streams,
                activity_dir / "track.gpx",
            )
            if has_gps:
                downloaded += 1
            else:
                without_gps += 1

            description = activity.get("description")
            metadata = ActivityMetadata.from_activity(
                activity,
                source_url=activity_url(activity_id),
                links=extract_links(description if isinstance(description, str) else None),
                activity_path=relative_activity_path,
                streams_path=relative_streams_path,
                gpx_path=relative_gpx_path if has_gps else None,
            )
            write_json(metadata_path, metadata.model_dump(mode="json", exclude_none=True))
    finally:
        # Keep the consolidated index useful even when a rate limit stops the run.
        write_catalog(output_dir)
    return SyncReport(
        matched=matched,
        downloaded=downloaded,
        skipped=skipped,
        without_gps=without_gps,
        output_dir=output_dir,
        rate_limits=dict(client.rate_limits),
    )


def write_catalog(output_dir: Path) -> list[dict[str, Any]]:
    """Rebuild activities.jsonl from all locally complete metadata records."""
    records: list[tuple[datetime, int, dict[str, Any]]] = []
    for metadata_path in (output_dir / "activities").glob("*/metadata.json"):
        try:
            with metadata_path.open(encoding="utf-8") as file:
                metadata = ActivityMetadata.model_validate(json.load(file))
        except OSError, ValueError, ValidationError:
            continue
        sort_time = metadata.start_date or datetime.min.replace(tzinfo=UTC)
        records.append(
            (
                sort_time,
                metadata.id,
                metadata.model_dump(mode="json", exclude_none=True),
            )
        )
    records.sort(key=lambda record: (record[0], record[1]))
    catalog = [record[2] for record in records]
    write_jsonl(output_dir / "activities.jsonl", catalog)
    return catalog


def _is_complete(output_dir: Path, metadata_path: Path) -> bool:
    if not metadata_path.exists():
        return False
    try:
        with metadata_path.open(encoding="utf-8") as file:
            metadata = ActivityMetadata.model_validate(json.load(file))
    except OSError, ValueError, ValidationError:
        return False

    required_paths = [output_dir / metadata.activity_path]
    if metadata.streams_path is not None:
        required_paths.append(output_dir / metadata.streams_path)
    if metadata.gpx_path is not None:
        required_paths.append(output_dir / metadata.gpx_path)
    return all(path.is_file() for path in required_paths)
