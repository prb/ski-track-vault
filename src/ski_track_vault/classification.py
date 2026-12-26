"""Classify recorded tracks against named runs and tours.

All measurements are made in EPSG:32610 (UTM zone 10N), which is suitable for
the Washington run lists. Coverage is symmetric but not interchangeable:

* run coverage is the fraction of a run's length inside the track buffer;
* track coverage is the fraction of the track's length inside the run buffer.

A 200-foot buffer (60.96 m, approximately 61 m) accounts for GPS error and for
a track that follows a run without lying exactly on its digitized line.
"""

import csv
import json
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from io import StringIO
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

import geopandas as gpd
import gpxpy
import pandas as pd
import shapely
from pyproj import Transformer
from shapely.geometry import LineString, MultiLineString, Point, box
from shapely.geometry.base import BaseGeometry
from shapely.strtree import STRtree

from ski_track_vault.files import write_json, write_text

TARGET_CRS = "EPSG:32610"
FEET_TO_METERS = 0.3048
METERS_TO_FEET = 1 / FEET_TO_METERS
DEFAULT_BUFFER_FEET = 200.0
DEFAULT_REGION_BY_SOURCE = {
    "Crystal_Area_Tours.json": "Crystal",
    "Scott_s_opus__you_will_need_skins.json": "Crystal",
    "Snoqualmie_Area_Tours.json": "Snoqualmie",
}
DISTANCE_SAMPLE_SPACING_M = 25.0
DIRECTION_MAX_GAP_S = 180.0
DIRECTION_MIN_VERTICAL_M = 15.0
DIRECTION_SMOOTHING_POINTS = 15
LINE_GEOMETRY_TYPES = frozenset({"LineString", "MultiLineString"})
WGS84_TO_TARGET = Transformer.from_crs("EPSG:4326", TARGET_CRS, always_xy=True)


@dataclass(frozen=True)
class TrackRecord:
    """One GPS track selected from the derived activity and track tables."""

    activity_id: int
    name: str
    start_date: datetime | None
    local_date: date | None
    geometry: BaseGeometry
    gpx_path: str | None = None


@dataclass(frozen=True)
class TrackPoint:
    """One ordered, projected GPX point used for direction analysis."""

    x: float
    y: float
    elevation_m: float | None
    time: datetime | None


@dataclass(frozen=True)
class TrackPass:
    """One continuous ascent, descent, or flat passage over a run."""

    start_time: datetime | None
    end_time: datetime | None
    duration_s: float | None
    distance_m: float
    elevation_change_m: float | None
    ascent_m: float
    descent_m: float
    direction: str
    run_direction: str
    start_run_position_m: float
    end_run_position_m: float
    point_count: int


@dataclass(frozen=True)
class RunCandidate:
    """A line-shaped run or tour from a source run list."""

    source_file: str
    feature_index: int
    run_title: str | None
    feature_class: str | None
    area: str
    folder: str | None
    geometry: BaseGeometry


@dataclass(frozen=True)
class RunMatch:
    """Coverage and distance measurements for one track/run pair."""

    source_file: str
    feature_index: int
    run_title: str | None
    feature_class: str | None
    area: str
    folder: str | None
    run_length_m: float
    run_coverage: float
    track_coverage: float
    minimum_distance_m: float
    track_to_run_median_m: float
    track_to_run_p95_m: float
    run_to_track_median_m: float
    run_to_track_p95_m: float
    directions: tuple[str, ...] = ()
    passes: tuple[TrackPass, ...] = ()


@dataclass(frozen=True)
class TrackClassification:
    """All run matches for one selected track."""

    activity_id: int
    track_title: str
    start_date: datetime | None
    local_date: date | None
    track_length_m: float
    matches: tuple[RunMatch, ...]


@dataclass(frozen=True)
class ClassificationReport:
    """Serializable result of one classification run."""

    generated_at: datetime
    crs: str
    buffer_feet: float
    buffer_m: float
    min_run_coverage: float
    tracks: tuple[TrackClassification, ...]
    skipped_track_count: int = 0


@dataclass(frozen=True)
class AreaVisit:
    """One track's visit to one resolved area."""

    activity_id: int
    track_title: str
    local_date: date | None
    run_count: int


@dataclass(frozen=True)
class AreaVisitSummary:
    """Visit counts and provenance for one folder or file-level area."""

    area: str
    folder: str | None
    source_files: tuple[str, ...]
    visit_count: int
    run_count: int
    first_local_date: date | None
    last_local_date: date | None
    activities: tuple[AreaVisit, ...]


@dataclass(frozen=True)
class AreaVisitsReport:
    """All folder/area visits found in a classification report."""

    generated_at: datetime
    crs: str
    buffer_feet: float
    buffer_m: float
    min_run_coverage: float
    track_count: int
    tracks_with_matches: int
    total_areas: int
    total_visits: int
    areas: tuple[AreaVisitSummary, ...]
    skipped_track_count: int = 0


@dataclass
class _AreaAccumulator:
    folder: str | None
    area: str
    source_files: set[str] = field(default_factory=set)
    run_ids: set[tuple[str, int]] = field(default_factory=set)
    visits: list[AreaVisit] = field(default_factory=list)


def feet_to_meters(feet: float) -> float:
    """Convert feet to meters using the international foot."""
    return feet * FEET_TO_METERS


def _resolve_buffer_m(buffer_feet: float, buffer_meters: float | None) -> float:
    buffer_m = buffer_meters if buffer_meters is not None else feet_to_meters(buffer_feet)
    if buffer_m <= 0:
        raise ValueError("The classification buffer must be greater than zero")
    return buffer_m


def region_for_source_file(
    source_file: str,
    region_by_source: Mapping[str, str] | None = None,
) -> str:
    """Resolve a broad area name for a run-list source file."""
    if region_by_source is not None and source_file in region_by_source:
        return region_by_source[source_file]
    if source_file in DEFAULT_REGION_BY_SOURCE:
        return DEFAULT_REGION_BY_SOURCE[source_file]
    stem = Path(source_file).stem
    for suffix in ("_Area_Tours", "_Area"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem.replace("_", " ")


def select_tracks(
    derived_dir: Path,
    *,
    activity_id: int | None = None,
    local_date: date | None = None,
    title: str | None = None,
    all_tracks: bool = False,
    allow_missing_tracks: bool = False,
) -> list[TrackRecord]:
    """Select tracks by activity ID, Strava local date, or exact title.

    Filters are combined with AND. Title matching is case-insensitive. At
    least one selector is required unless ``all_tracks`` is true.
    """
    if not all_tracks and activity_id is None and local_date is None and title is None:
        raise ValueError("Select a track with --activity-id, --local-date, or --title.")

    activities_path = derived_dir / "activities.parquet"
    tracks_path = derived_dir / "tracks.parquet"
    if not activities_path.is_file() or not tracks_path.is_file():
        raise FileNotFoundError(
            f"Derived activity or track table is missing in {derived_dir}. "
            "Run 'ski-vault storage build' first."
        )

    activities = pd.read_parquet(activities_path)
    required_activity_columns = {"id", "name", "start_date", "start_date_local"}
    missing_activity_columns = required_activity_columns.difference(activities.columns)
    if missing_activity_columns:
        missing = ", ".join(sorted(missing_activity_columns))
        raise ValueError(f"{activities_path} is missing columns: {missing}")
    has_gpx_path = "gpx_path" in activities.columns
    activity_columns = ["id", "name", "start_date", "start_date_local"]
    if has_gpx_path:
        activity_columns.append("gpx_path")
    activities = activities[activity_columns]
    tracks = gpd.read_parquet(tracks_path)
    if tracks.crs is None:
        raise ValueError(f"{tracks_path} has no coordinate reference system")
    if "id" not in tracks.columns:
        raise ValueError(f"{tracks_path} has no activity id column")
    tracks = tracks.to_crs(TARGET_CRS)

    activities["start_date"] = pd.to_datetime(activities["start_date"], utc=True)
    activities["start_date_local"] = pd.to_datetime(
        activities["start_date_local"],
        utc=True,
    )
    activities["local_date"] = activities["start_date_local"].dt.date

    mask = pd.Series(True, index=activities.index)
    if activity_id is not None:
        mask &= activities["id"] == activity_id
    if local_date is not None:
        mask &= activities["local_date"] == local_date
    if title is not None:
        wanted_title = title.strip().casefold()
        names = activities["name"].fillna("").astype(str).str.strip().str.casefold()
        mask &= names == wanted_title

    selected = activities.loc[mask].sort_values(["start_date", "id"])
    if selected.empty:
        raise ValueError(_no_track_message(activities, activity_id, local_date, title))

    track_geometries: dict[int, BaseGeometry] = {}
    for row in tracks.itertuples(index=False):
        geometry = _optional_geometry(row.geometry)
        if geometry is not None:
            track_geometries[_required_int(row.id)] = shapely.force_2d(geometry)
    records: list[TrackRecord] = []
    for row in selected.itertuples(index=False):
        selected_id = _required_int(row.id)
        geometry = track_geometries.get(selected_id)
        if geometry is None:
            if allow_missing_tracks:
                continue
            raise ValueError(
                f"Activity {selected_id} ({row.name}) has no GPS track in {tracks_path}"
            )
        records.append(
            TrackRecord(
                activity_id=selected_id,
                name=_optional_string(row.name) or f"Activity {selected_id}",
                start_date=_optional_datetime(row.start_date),
                local_date=_optional_date(row.local_date),
                geometry=geometry,
                gpx_path=_optional_string(row.gpx_path) if has_gpx_path else None,
            )
        )
    return records


def load_run_candidates(derived_dir: Path, areas_dir: Path) -> list[RunCandidate]:
    """Load line-shaped run-list features and resolve their source folders."""
    run_lists_path = derived_dir / "run_lists.parquet"
    if not run_lists_path.is_file():
        raise FileNotFoundError(
            f"Derived run-list table is missing: {run_lists_path}. "
            "Run 'ski-vault storage build' first."
        )
    if not areas_dir.is_dir():
        raise FileNotFoundError(f"GeoJSON source directory does not exist: {areas_dir}")

    run_lists = gpd.read_parquet(run_lists_path)
    if run_lists.crs is None:
        raise ValueError(f"{run_lists_path} has no coordinate reference system")
    required_columns = {
        "source_file",
        "feature_index",
        "title",
        "feature_class",
        "properties_json",
        "geometry",
    }
    missing_columns = required_columns.difference(run_lists.columns)
    if missing_columns:
        missing = ", ".join(sorted(missing_columns))
        raise ValueError(f"{run_lists_path} is missing columns: {missing}")
    run_lists = run_lists.to_crs(TARGET_CRS)
    folder_titles = _folder_titles_by_source(areas_dir)

    candidates: list[RunCandidate] = []
    for row in run_lists.itertuples(index=False):
        geometry = _optional_geometry(row.geometry)
        if geometry is None or geometry.geom_type not in LINE_GEOMETRY_TYPES:
            continue
        geometry = shapely.force_2d(geometry)
        source_file = str(row.source_file)
        properties = _json_object(row.properties_json)
        folder_id = properties.get("folderId")
        folder = None
        if isinstance(folder_id, str):
            folder = folder_titles.get(source_file, {}).get(folder_id)
        title = _optional_string(row.title)
        candidates.append(
            RunCandidate(
                source_file=source_file,
                feature_index=_required_int(row.feature_index),
                run_title=title,
                feature_class=_optional_string(row.feature_class),
                area=Path(source_file).stem,
                folder=folder,
                geometry=geometry,
            )
        )
    return candidates


def classify_tracks(
    derived_dir: Path,
    areas_dir: Path,
    *,
    activity_id: int | None = None,
    local_date: date | None = None,
    title: str | None = None,
    all_tracks: bool = False,
    buffer_feet: float = DEFAULT_BUFFER_FEET,
    buffer_meters: float | None = None,
    min_run_coverage: float = 0.0,
    include_direction: bool = False,
    raw_dir: Path | None = None,
) -> ClassificationReport:
    """Select tracks, compare them with run lists, and return a full report.

    When ``include_direction`` is true, the ordered GPX tracks under
    ``raw_dir`` are post-processed to split each match into ascent/descent
    passes.
    """
    if not 0.0 <= min_run_coverage <= 1.0:
        raise ValueError("Minimum run coverage must be between 0 and 1")
    if include_direction and raw_dir is None:
        raise ValueError("Direction analysis requires --raw-dir")
    buffer_m = _resolve_buffer_m(buffer_feet, buffer_meters)

    tracks = select_tracks(
        derived_dir,
        activity_id=activity_id,
        local_date=local_date,
        title=title,
        all_tracks=all_tracks,
        allow_missing_tracks=all_tracks,
    )
    candidates = load_run_candidates(derived_dir, areas_dir)
    tree = STRtree([candidate.geometry for candidate in candidates]) if candidates else None
    classifications: list[TrackClassification] = []
    processed_tracks: list[TrackRecord] = []
    skipped_track_count = 0
    for track in tracks:
        if all_tracks and (
            track.geometry.is_empty or track.geometry.geom_type not in LINE_GEOMETRY_TYPES
        ):
            skipped_track_count += 1
            continue
        processed_tracks.append(track)
        classifications.append(
            _classify_track(track, candidates, buffer_m, min_run_coverage, tree=tree)
        )
    if include_direction:
        assert raw_dir is not None
        candidates_by_id = {
            (candidate.source_file, candidate.feature_index): candidate for candidate in candidates
        }
        classifications = [
            _add_track_direction(
                track,
                classification,
                candidates_by_id,
                raw_dir,
                buffer_m,
            )
            for track, classification in zip(
                processed_tracks,
                classifications,
                strict=True,
            )
        ]
    return ClassificationReport(
        generated_at=datetime.now(UTC),
        crs=TARGET_CRS,
        buffer_feet=buffer_m / FEET_TO_METERS,
        buffer_m=buffer_m,
        min_run_coverage=min_run_coverage,
        tracks=tuple(classifications),
        skipped_track_count=skipped_track_count,
    )


def write_classification_report(report: ClassificationReport, output_path: Path) -> None:
    """Write a report as JSON or CSV, selected by the output suffix."""
    suffix = output_path.suffix.lower()
    if suffix == ".json":
        write_json(output_path, classification_report_dict(report))
    elif suffix == ".csv":
        write_text(output_path, _classification_csv(report))
    else:
        raise ValueError("Classification output must end in .json or .csv")


def classification_report_dict(report: ClassificationReport) -> dict[str, Any]:
    """Convert a report to JSON-compatible values."""
    return {
        "generated_at": report.generated_at.isoformat(),
        "crs": report.crs,
        "buffer_feet": round(report.buffer_feet, 3),
        "buffer_m": round(report.buffer_m, 3),
        "min_run_coverage": report.min_run_coverage,
        "distance_sample_spacing_m": DISTANCE_SAMPLE_SPACING_M,
        "track_count": len(report.tracks),
        "skipped_track_count": report.skipped_track_count,
        "match_count": sum(len(track.matches) for track in report.tracks),
        "tracks": [
            {
                "activity_id": track.activity_id,
                "track_title": track.track_title,
                "start_date": track.start_date.isoformat() if track.start_date else None,
                "local_date": track.local_date.isoformat() if track.local_date else None,
                "track_length_m": round(track.track_length_m, 3),
                "match_count": len(track.matches),
                "matches": [_match_dict(match) for match in track.matches],
            }
            for track in report.tracks
        ],
    }


def classify_area_visits(
    derived_dir: Path,
    areas_dir: Path,
    *,
    activity_id: int | None = None,
    local_date: date | None = None,
    title: str | None = None,
    buffer_feet: float = DEFAULT_BUFFER_FEET,
    buffer_meters: float | None = None,
    min_run_coverage: float = 0.0,
    region_by_source: Mapping[str, str] | None = None,
) -> AreaVisitsReport:
    """Classify tracks and aggregate visits without distance calculations.

    This is the fast path behind ``tracks areas``. With the default zero
    coverage threshold, an STRtree ``dwithin`` query is enough to decide
    whether a track visits a run's area. Higher thresholds compute only run
    coverage, skipping the per-run buffers and distance samples needed by
    ``tracks classify``.
    """
    if not 0.0 <= min_run_coverage <= 1.0:
        raise ValueError("Minimum run coverage must be between 0 and 1")
    buffer_m = _resolve_buffer_m(buffer_feet, buffer_meters)
    tracks = select_tracks(
        derived_dir,
        activity_id=activity_id,
        local_date=local_date,
        title=title,
        all_tracks=True,
        allow_missing_tracks=True,
    )
    candidates = load_run_candidates(derived_dir, areas_dir)
    tree = STRtree([candidate.geometry for candidate in candidates]) if candidates else None

    accumulators: dict[tuple[str | None, str], _AreaAccumulator] = {}
    tracks_with_matches = 0
    skipped_track_count = 0
    for track in tracks:
        geometry = track.geometry
        if geometry.is_empty or geometry.geom_type not in LINE_GEOMETRY_TYPES:
            skipped_track_count += 1
            continue
        if tree is None:
            continue

        candidate_indices = tree.query(
            geometry,
            predicate="dwithin",
            distance=buffer_m,
        )
        track_buffer = geometry.buffer(buffer_m) if min_run_coverage > 0.0 else None
        runs_by_area: dict[tuple[str | None, str], set[tuple[str, int]]] = {}
        for index in candidate_indices:
            candidate = candidates[int(index)]
            if track_buffer is not None:
                run_coverage = _coverage_fraction(candidate.geometry, track_buffer)
                if run_coverage < min_run_coverage:
                    continue
            if region_by_source is not None:
                area_name = region_for_source_file(
                    candidate.source_file,
                    region_by_source,
                )
                key: tuple[str | None, str] = (None, area_name)
            else:
                area_name = candidate.folder if candidate.folder is not None else candidate.area
                key = (candidate.folder, area_name)
            runs_by_area.setdefault(key, set()).add(
                (candidate.source_file, candidate.feature_index)
            )

        if runs_by_area:
            tracks_with_matches += 1
            _record_area_visits(
                accumulators,
                activity_id=track.activity_id,
                track_title=track.name,
                local_date=track.local_date,
                runs_by_area=runs_by_area,
            )

    return _build_area_visits_report(
        accumulators,
        generated_at=datetime.now(UTC),
        buffer_feet=buffer_m / FEET_TO_METERS,
        buffer_m=buffer_m,
        min_run_coverage=min_run_coverage,
        track_count=len(tracks),
        tracks_with_matches=tracks_with_matches,
        skipped_track_count=skipped_track_count,
    )


def summarize_area_visits(report: ClassificationReport) -> AreaVisitsReport:
    """Count each track once per GeoJSON folder/area.

    A folder with several matched runs still counts as one visit for a track.
    Tracks with no run matches are retained in ``track_count`` but do not
    produce an area visit.
    """
    accumulators: dict[tuple[str | None, str], _AreaAccumulator] = {}
    tracks_with_matches = 0

    for track in report.tracks:
        if not track.matches:
            continue
        tracks_with_matches += 1
        runs_by_area: dict[tuple[str | None, str], set[tuple[str, int]]] = {}
        for match in track.matches:
            area_name = match.folder if match.folder is not None else match.area
            key = (match.folder, area_name)
            runs_by_area.setdefault(key, set()).add((match.source_file, match.feature_index))
        _record_area_visits(
            accumulators,
            activity_id=track.activity_id,
            track_title=track.track_title,
            local_date=track.local_date,
            runs_by_area=runs_by_area,
        )

    return _build_area_visits_report(
        accumulators,
        generated_at=report.generated_at,
        buffer_feet=report.buffer_feet,
        buffer_m=report.buffer_m,
        min_run_coverage=report.min_run_coverage,
        track_count=len(report.tracks),
        tracks_with_matches=tracks_with_matches,
        skipped_track_count=0,
    )


def _record_area_visits(
    accumulators: dict[tuple[str | None, str], _AreaAccumulator],
    *,
    activity_id: int,
    track_title: str,
    local_date: date | None,
    runs_by_area: dict[tuple[str | None, str], set[tuple[str, int]]],
) -> None:
    for (folder, area_name), run_ids in runs_by_area.items():
        accumulator = accumulators.setdefault(
            (folder, area_name),
            _AreaAccumulator(folder=folder, area=area_name),
        )
        accumulator.source_files.update(source_file for source_file, _ in run_ids)
        accumulator.run_ids.update(run_ids)
        accumulator.visits.append(
            AreaVisit(
                activity_id=activity_id,
                track_title=track_title,
                local_date=local_date,
                run_count=len(run_ids),
            )
        )


def _build_area_visits_report(
    accumulators: dict[tuple[str | None, str], _AreaAccumulator],
    *,
    generated_at: datetime,
    buffer_feet: float,
    buffer_m: float,
    min_run_coverage: float,
    track_count: int,
    tracks_with_matches: int,
    skipped_track_count: int,
) -> AreaVisitsReport:
    summaries: list[AreaVisitSummary] = []
    for accumulator in accumulators.values():
        visits = tuple(
            sorted(
                accumulator.visits,
                key=lambda visit: (visit.local_date or date.min, visit.activity_id),
            )
        )
        local_dates = [visit.local_date for visit in visits if visit.local_date is not None]
        summaries.append(
            AreaVisitSummary(
                area=accumulator.area,
                folder=accumulator.folder,
                source_files=tuple(sorted(accumulator.source_files)),
                visit_count=len(visits),
                run_count=len(accumulator.run_ids),
                first_local_date=min(local_dates) if local_dates else None,
                last_local_date=max(local_dates) if local_dates else None,
                activities=visits,
            )
        )

    summaries.sort(
        key=lambda summary: (
            -summary.visit_count,
            summary.area.casefold(),
            summary.folder or "",
        )
    )
    return AreaVisitsReport(
        generated_at=generated_at,
        crs=TARGET_CRS,
        buffer_feet=buffer_feet,
        buffer_m=buffer_m,
        min_run_coverage=min_run_coverage,
        track_count=track_count,
        tracks_with_matches=tracks_with_matches,
        total_areas=len(summaries),
        total_visits=sum(summary.visit_count for summary in summaries),
        areas=tuple(summaries),
        skipped_track_count=skipped_track_count,
    )


def write_area_visits_report(report: AreaVisitsReport, output_path: Path) -> None:
    """Write an area-visit report as JSON or CSV."""
    suffix = output_path.suffix.lower()
    if suffix == ".json":
        write_json(output_path, area_visits_report_dict(report))
    elif suffix == ".csv":
        write_text(output_path, _area_visits_csv(report))
    else:
        raise ValueError("Area visit output must end in .json or .csv")


def area_visits_report_dict(report: AreaVisitsReport) -> dict[str, Any]:
    """Convert an area-visit report to JSON-compatible values."""
    return {
        "generated_at": report.generated_at.isoformat(),
        "crs": report.crs,
        "buffer_feet": round(report.buffer_feet, 3),
        "buffer_m": round(report.buffer_m, 3),
        "min_run_coverage": report.min_run_coverage,
        "track_count": report.track_count,
        "tracks_with_matches": report.tracks_with_matches,
        "total_areas": report.total_areas,
        "total_visits": report.total_visits,
        "skipped_track_count": report.skipped_track_count,
        "areas": [
            {
                "area": summary.area,
                "folder": summary.folder,
                "source_files": list(summary.source_files),
                "visit_count": summary.visit_count,
                "run_count": summary.run_count,
                "first_local_date": (
                    summary.first_local_date.isoformat() if summary.first_local_date else None
                ),
                "last_local_date": (
                    summary.last_local_date.isoformat() if summary.last_local_date else None
                ),
                "activities": [
                    {
                        "activity_id": visit.activity_id,
                        "track_title": visit.track_title,
                        "local_date": (visit.local_date.isoformat() if visit.local_date else None),
                        "run_count": visit.run_count,
                    }
                    for visit in summary.activities
                ],
            }
            for summary in report.areas
        ],
    }


def _area_visits_csv(report: AreaVisitsReport) -> str:
    fieldnames = [
        "area",
        "folder",
        "source_files",
        "visit_count",
        "run_count",
        "first_local_date",
        "last_local_date",
        "activity_ids",
        "activity_titles",
        "activity_dates",
        "activity_run_counts",
    ]
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for summary in report.areas:
        writer.writerow(
            {
                "area": summary.area,
                "folder": summary.folder or "",
                "source_files": ";".join(summary.source_files),
                "visit_count": summary.visit_count,
                "run_count": summary.run_count,
                "first_local_date": (
                    summary.first_local_date.isoformat() if summary.first_local_date else ""
                ),
                "last_local_date": (
                    summary.last_local_date.isoformat() if summary.last_local_date else ""
                ),
                "activity_ids": ";".join(str(visit.activity_id) for visit in summary.activities),
                "activity_titles": ";".join(visit.track_title for visit in summary.activities),
                "activity_dates": ";".join(
                    visit.local_date.isoformat() if visit.local_date else ""
                    for visit in summary.activities
                ),
                "activity_run_counts": ";".join(
                    str(visit.run_count) for visit in summary.activities
                ),
            }
        )
    return output.getvalue()


def _classify_track(
    track: TrackRecord,
    candidates: Sequence[RunCandidate],
    buffer_m: float,
    min_run_coverage: float,
    *,
    tree: STRtree | None = None,
) -> TrackClassification:
    geometry = track.geometry
    if geometry.is_empty:
        raise ValueError(f"Track {track.activity_id} has empty geometry")
    if geometry.geom_type not in LINE_GEOMETRY_TYPES:
        raise ValueError(f"Track {track.activity_id} is a {geometry.geom_type}, not a line")

    track_length = geometry.length
    if not candidates:
        return TrackClassification(
            activity_id=track.activity_id,
            track_title=track.name,
            start_date=track.start_date,
            local_date=track.local_date,
            track_length_m=round(track_length, 3),
            matches=(),
        )
    if tree is None:
        tree = STRtree([candidate.geometry for candidate in candidates])
    min_x, min_y, max_x, max_y = geometry.bounds
    search_box = box(
        min_x - buffer_m,
        min_y - buffer_m,
        max_x + buffer_m,
        max_y + buffer_m,
    )
    candidate_indices = tree.query(search_box)
    track_buffer = geometry.buffer(buffer_m)
    track_points = _sample_points(geometry, DISTANCE_SAMPLE_SPACING_M)

    matches: list[RunMatch] = []
    for index in candidate_indices:
        candidate = candidates[int(index)]
        run_geometry = candidate.geometry
        run_length = run_geometry.length
        if run_length == 0:
            continue
        minimum_distance = float(geometry.distance(run_geometry))
        if minimum_distance > buffer_m:
            continue

        run_coverage = _coverage_fraction(run_geometry, track_buffer)
        if run_coverage < min_run_coverage:
            continue
        run_buffer = run_geometry.buffer(buffer_m)
        track_coverage = _coverage_fraction(geometry, run_buffer)
        if track_coverage == 0.0:
            continue

        track_distances = _distances_to(track_points, run_geometry)
        run_distances = _distances_to(
            _sample_points(run_geometry, DISTANCE_SAMPLE_SPACING_M),
            geometry,
        )
        matches.append(
            RunMatch(
                source_file=candidate.source_file,
                feature_index=candidate.feature_index,
                run_title=candidate.run_title,
                feature_class=candidate.feature_class,
                area=candidate.area,
                folder=candidate.folder,
                run_length_m=round(run_length, 3),
                run_coverage=round(run_coverage, 6),
                track_coverage=round(track_coverage, 6),
                minimum_distance_m=round(minimum_distance, 3),
                track_to_run_median_m=round(statistics.median(track_distances), 3),
                track_to_run_p95_m=round(_percentile(track_distances, 0.95), 3),
                run_to_track_median_m=round(statistics.median(run_distances), 3),
                run_to_track_p95_m=round(_percentile(run_distances, 0.95), 3),
            )
        )

    matches.sort(
        key=lambda match: (
            -match.run_coverage,
            -match.track_coverage,
            match.track_to_run_median_m,
            match.source_file,
            match.feature_index,
        )
    )
    return TrackClassification(
        activity_id=track.activity_id,
        track_title=track.name,
        start_date=track.start_date,
        local_date=track.local_date,
        track_length_m=round(track_length, 3),
        matches=tuple(matches),
    )


def _add_track_direction(
    track: TrackRecord,
    classification: TrackClassification,
    candidates_by_id: dict[tuple[str, int], RunCandidate],
    raw_dir: Path,
    buffer_m: float,
) -> TrackClassification:
    relative_gpx_path = track.gpx_path or f"activities/{track.activity_id}/track.gpx"
    points = _read_gpx_track_points(raw_dir / relative_gpx_path)
    if not points:
        return classification

    matches: list[RunMatch] = []
    for match in classification.matches:
        candidate = candidates_by_id.get((match.source_file, match.feature_index))
        if candidate is None:
            matches.append(match)
            continue
        passes = _track_passes(points, candidate.geometry, buffer_m)
        matches.append(
            replace(
                match,
                directions=_pass_directions(passes),
                passes=passes,
            )
        )
    return replace(classification, matches=tuple(matches))


def _read_gpx_track_points(path: Path) -> list[TrackPoint]:
    if not path.is_file():
        raise FileNotFoundError(f"Raw GPX track is missing: {path}")
    with path.open(encoding="utf-8") as file:
        gpx = gpxpy.parse(file)

    points: list[TrackPoint] = []
    for track in gpx.tracks:
        for segment in track.segments:
            for point in segment.points:
                if point.latitude is None or point.longitude is None:
                    continue
                x, y = WGS84_TO_TARGET.transform(point.longitude, point.latitude)
                points.append(
                    TrackPoint(
                        x=float(x),
                        y=float(y),
                        elevation_m=(
                            float(point.elevation)
                            if point.elevation is not None and math.isfinite(float(point.elevation))
                            else None
                        ),
                        time=point.time,
                    )
                )
    return points


def _track_passes(
    points: Sequence[TrackPoint],
    run_geometry: BaseGeometry,
    buffer_m: float,
) -> tuple[TrackPass, ...]:
    """Split a track into elevation-direction passes over one run."""
    if len(points) < 2 or run_geometry.is_empty:
        return ()
    point_array = shapely.points([(point.x, point.y) for point in points])
    distances = cast(
        Sequence[float],
        shapely.distance(point_array, run_geometry),
    )
    inside = [bool(distance <= buffer_m) for distance in distances]

    passes: list[TrackPass] = []
    for start, end in _inside_groups(points, inside):
        group = list(points[start : end + 1])
        for segment_start, segment_end, direction in _elevation_segments(
            [point.elevation_m for point in group]
        ):
            segment = group[segment_start : segment_end + 1]
            if len(segment) < 2:
                continue
            passes.append(_make_track_pass(segment, run_geometry, direction))
    return tuple(passes)


def _inside_groups(
    points: Sequence[TrackPoint],
    inside: Sequence[bool],
) -> list[tuple[int, int]]:
    """Group inside-buffer points, bridging short GPS gaps."""
    groups: list[tuple[int, int]] = []
    start: int | None = None
    end: int | None = None
    for index, is_inside in enumerate(inside):
        if not is_inside:
            continue
        if start is None or end is None:
            start = index
            end = index
            continue

        gap_seconds: float | None = None
        current_time = points[index].time
        previous_time = points[end].time
        if current_time is not None and previous_time is not None:
            gap_seconds = (current_time - previous_time).total_seconds()
        if gap_seconds is None:
            should_merge = index - end <= DIRECTION_MAX_GAP_S
        else:
            should_merge = gap_seconds <= DIRECTION_MAX_GAP_S
        if should_merge:
            end = index
        else:
            groups.append((start, end))
            start = index
            end = index
    if start is not None and end is not None:
        groups.append((start, end))
    return groups


def _elevation_segments(
    elevations: Sequence[float | None],
) -> list[tuple[int, int, str]]:
    """Split a pass at significant elevation reversals."""
    point_count = len(elevations)
    if point_count < 2:
        return [(0, max(0, point_count - 1), "unknown")]
    valid = [value for value in elevations if value is not None]
    if len(valid) < 2:
        return [(0, point_count - 1, "unknown")]

    filled = _interpolate_missing(elevations)
    smoothed = _moving_average(filled, DIRECTION_SMOOTHING_POINTS)
    threshold = DIRECTION_MIN_VERTICAL_M
    segments: list[tuple[int, int, str]] = []
    direction = 0
    segment_start = 0
    extreme = 0
    min_index = 0
    max_index = 0

    for index in range(1, point_count):
        if direction == 0:
            if smoothed[index] < smoothed[min_index]:
                min_index = index
            if smoothed[index] > smoothed[max_index]:
                max_index = index
            if smoothed[index] >= smoothed[min_index] + threshold:
                direction = 1
                extreme = max_index
            elif smoothed[index] <= smoothed[max_index] - threshold:
                direction = -1
                extreme = min_index
        elif direction == 1:
            if smoothed[index] >= smoothed[extreme]:
                extreme = index
            elif smoothed[index] <= smoothed[extreme] - threshold:
                segments.append((segment_start, extreme, "ascending"))
                segment_start = extreme
                direction = -1
                extreme = index
        else:
            if smoothed[index] <= smoothed[extreme]:
                extreme = index
            elif smoothed[index] >= smoothed[extreme] + threshold:
                segments.append((segment_start, extreme, "descending"))
                segment_start = extreme
                direction = 1
                extreme = index

    final_direction = {1: "ascending", -1: "descending", 0: "flat"}[direction]
    segments.append((segment_start, point_count - 1, final_direction))
    return [segment for segment in segments if segment[1] > segment[0]] or [
        (0, point_count - 1, final_direction)
    ]


def _interpolate_missing(values: Sequence[float | None]) -> list[float]:
    valid_indices = [index for index, value in enumerate(values) if value is not None]
    if not valid_indices:
        return [0.0] * len(values)

    filled = [0.0] * len(values)
    for position, index in enumerate(valid_indices):
        value = values[index]
        if value is None:
            continue
        filled[index] = value
        if position + 1 >= len(valid_indices):
            continue
        next_index = valid_indices[position + 1]
        next_value = values[next_index]
        if next_value is None:
            continue
        for missing_index in range(index + 1, next_index):
            fraction = (missing_index - index) / (next_index - index)
            filled[missing_index] = value + (next_value - value) * fraction

    first = valid_indices[0]
    for index in range(first):
        filled[index] = filled[first]
    last = valid_indices[-1]
    for index in range(last + 1, len(values)):
        filled[index] = filled[last]
    return filled


def _moving_average(values: Sequence[float], window: int) -> list[float]:
    if not values:
        return []
    width = max(1, min(window, len(values)))
    half = width // 2
    prefix = [0.0]
    for value in values:
        prefix.append(prefix[-1] + value)
    averaged: list[float] = []
    for index in range(len(values)):
        start = max(0, index - half)
        end = min(len(values), index + half + 1)
        averaged.append((prefix[end] - prefix[start]) / (end - start))
    return averaged


def _make_track_pass(
    points: Sequence[TrackPoint],
    run_geometry: BaseGeometry,
    direction: str,
) -> TrackPass:
    elevations = [point.elevation_m for point in points]
    if any(value is not None for value in elevations):
        filled = _interpolate_missing(elevations)
        elevation_change = filled[-1] - filled[0]
        ascent = max(0.0, elevation_change) if direction == "ascending" else 0.0
        descent = max(0.0, -elevation_change) if direction == "descending" else 0.0
    else:
        elevation_change = None
        ascent = 0.0
        descent = 0.0

    times = [point.time for point in points]
    start_time = times[0]
    end_time = times[-1]
    duration_s = (
        (end_time - start_time).total_seconds()
        if start_time is not None and end_time is not None
        else None
    )
    distance_m = sum(
        math.hypot(current.x - previous.x, current.y - previous.y)
        for previous, current in pairwise(points)
    )
    run_positions = [run_geometry.project(Point(point.x, point.y)) for point in points]
    edge_count = max(1, min(5, len(run_positions) // 2))
    start_position = statistics.median(run_positions[:edge_count])
    end_position = statistics.median(run_positions[-edge_count:])
    position_change = end_position - start_position
    if position_change > 5.0:
        run_direction = "with_run"
    elif position_change < -5.0:
        run_direction = "against_run"
    else:
        run_direction = "unknown"

    return TrackPass(
        start_time=start_time,
        end_time=end_time,
        duration_s=round(duration_s, 3) if duration_s is not None else None,
        distance_m=round(distance_m, 3),
        elevation_change_m=(round(elevation_change, 3) if elevation_change is not None else None),
        ascent_m=round(ascent, 3),
        descent_m=round(descent, 3),
        direction=direction,
        run_direction=run_direction,
        start_run_position_m=round(start_position, 3),
        end_run_position_m=round(end_position, 3),
        point_count=len(points),
    )


def _pass_directions(passes: Sequence[TrackPass]) -> tuple[str, ...]:
    directions: list[str] = []
    for pass_ in passes:
        if pass_.direction in {"ascending", "descending"} and pass_.direction not in directions:
            directions.append(pass_.direction)
    if directions:
        return tuple(directions)
    for pass_ in passes:
        if pass_.direction not in directions:
            directions.append(pass_.direction)
    return tuple(directions)


def _coverage_fraction(geometry: BaseGeometry, covering_geometry: BaseGeometry) -> float:
    """Return the fraction of a geometry's length inside another geometry."""
    length = geometry.length
    if length == 0:
        return 0.0
    return min(1.0, max(0.0, geometry.intersection(covering_geometry).length / length))


def _sample_points(geometry: BaseGeometry, spacing_m: float) -> list[Point]:
    """Sample a line at roughly even spacing, including both endpoints."""
    points: list[Point] = []
    for line in _line_parts(geometry):
        length = line.length
        intervals = max(1, math.ceil(length / spacing_m))
        for index in range(intervals + 1):
            points.append(line.interpolate(length * index / intervals))
    return points


def _line_parts(geometry: BaseGeometry) -> list[LineString]:
    if isinstance(geometry, LineString):
        return [geometry]
    if isinstance(geometry, MultiLineString):
        return list(geometry.geoms)
    raise ValueError(f"Expected a line geometry, got {geometry.geom_type}")


def _distances_to(points: Sequence[Point], geometry: BaseGeometry) -> list[float]:
    if not points:
        return [0.0]
    distances = shapely.distance(list(points), geometry)
    return [float(distance) for distance in distances]


def _percentile(values: Sequence[float], fraction: float) -> float:
    """Linearly interpolated percentile for a non-empty sequence."""
    if not values:
        raise ValueError("Cannot calculate a percentile of no values")
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _folder_titles_by_source(areas_dir: Path) -> dict[str, dict[str, str]]:
    """Map Gaia folder IDs to their titles for each source GeoJSON file."""
    titles: dict[str, dict[str, str]] = {}
    for path in sorted(areas_dir.glob("*.json")):
        with path.open(encoding="utf-8") as file:
            payload = json.load(file)
        features = payload.get("features") if isinstance(payload, dict) else None
        if not isinstance(features, list):
            continue
        source_titles: dict[str, str] = {}
        for feature in features:
            if not isinstance(feature, dict):
                continue
            properties = feature.get("properties")
            if not isinstance(properties, dict) or properties.get("class") != "Folder":
                continue
            folder_id = feature.get("id")
            title = properties.get("title")
            if isinstance(folder_id, str) and isinstance(title, str) and title:
                source_titles[folder_id] = title
        titles[path.name] = source_titles
    return titles


def _match_dict(match: RunMatch) -> dict[str, Any]:
    return {
        "source_file": match.source_file,
        "feature_index": match.feature_index,
        "run_title": match.run_title,
        "feature_class": match.feature_class,
        "area": match.area,
        "folder": match.folder,
        "run_length_m": match.run_length_m,
        "run_coverage": match.run_coverage,
        "track_coverage": match.track_coverage,
        "minimum_distance_m": match.minimum_distance_m,
        "track_to_run_median_m": match.track_to_run_median_m,
        "track_to_run_p95_m": match.track_to_run_p95_m,
        "run_to_track_median_m": match.run_to_track_median_m,
        "run_to_track_p95_m": match.run_to_track_p95_m,
        "directions": list(match.directions),
        "pass_count": len(match.passes),
        "passes": [_pass_dict(pass_) for pass_ in match.passes],
    }


def _pass_dict(pass_: TrackPass) -> dict[str, Any]:
    return {
        "start_time": pass_.start_time.isoformat() if pass_.start_time else None,
        "end_time": pass_.end_time.isoformat() if pass_.end_time else None,
        "duration_s": pass_.duration_s,
        "distance_m": pass_.distance_m,
        "elevation_change_m": pass_.elevation_change_m,
        "ascent_m": pass_.ascent_m,
        "descent_m": pass_.descent_m,
        "direction": pass_.direction,
        "run_direction": pass_.run_direction,
        "start_run_position_m": pass_.start_run_position_m,
        "end_run_position_m": pass_.end_run_position_m,
        "point_count": pass_.point_count,
    }


def _classification_csv(report: ClassificationReport) -> str:
    fieldnames = [
        "activity_id",
        "track_title",
        "local_date",
        "source_file",
        "area",
        "folder",
        "feature_index",
        "run_title",
        "feature_class",
        "run_length_m",
        "run_coverage",
        "track_coverage",
        "minimum_distance_m",
        "track_to_run_median_m",
        "track_to_run_p95_m",
        "run_to_track_median_m",
        "run_to_track_p95_m",
        "directions",
        "pass_count",
    ]
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for track in report.tracks:
        for match in track.matches:
            writer.writerow(
                {
                    "activity_id": track.activity_id,
                    "track_title": track.track_title,
                    "local_date": track.local_date.isoformat() if track.local_date else "",
                    "source_file": match.source_file,
                    "area": match.area,
                    "folder": match.folder or "",
                    "feature_index": match.feature_index,
                    "run_title": match.run_title or "",
                    "feature_class": match.feature_class or "",
                    "run_length_m": match.run_length_m,
                    "run_coverage": match.run_coverage,
                    "track_coverage": match.track_coverage,
                    "minimum_distance_m": match.minimum_distance_m,
                    "track_to_run_median_m": match.track_to_run_median_m,
                    "track_to_run_p95_m": match.track_to_run_p95_m,
                    "run_to_track_median_m": match.run_to_track_median_m,
                    "run_to_track_p95_m": match.run_to_track_p95_m,
                    "directions": ";".join(match.directions),
                    "pass_count": len(match.passes),
                }
            )
    return output.getvalue()


def _no_track_message(
    activities: pd.DataFrame,
    activity_id: int | None,
    local_date: date | None,
    title: str | None,
) -> str:
    criteria = []
    if activity_id is not None:
        criteria.append(f"activity ID {activity_id}")
    if local_date is not None:
        criteria.append(f"local date {local_date.isoformat()}")
    if title is not None:
        criteria.append(f"title {title!r}")
    message = f"No activity matches {', '.join(criteria)}."
    dated = activities.dropna(subset=["local_date"]).sort_values("start_date")
    if not dated.empty:
        latest = dated.iloc[-1]
        message += (
            f" Latest activity: {latest['name']} on "
            f"{latest['local_date'].isoformat()} (ID {latest['id']})."
        )
    return message


def _json_object(value: object) -> dict[str, Any]:
    if not isinstance(value, str):
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _optional_string(value: object) -> str | None:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(value)
    return text if text else None


def _optional_datetime(value: object) -> datetime | None:
    if value is None or value is pd.NaT:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _optional_date(value: object) -> date | None:
    if value is None or value is pd.NaT:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _optional_geometry(value: object) -> BaseGeometry | None:
    return value if isinstance(value, BaseGeometry) else None


def _required_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError(f"Expected an integer identifier, got {value!r}")
    return int(value)
