"""Tests for track-to-run coverage classification."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from shapely.geometry import LineString, Point, Polygon
from typer.testing import CliRunner

from ski_track_vault.classification import (
    ClassificationReport,
    RunCandidate,
    RunMatch,
    TrackClassification,
    TrackPoint,
    TrackRecord,
    _classify_track,
    _coverage_fraction,
    _elevation_segments,
    _pass_directions,
    _percentile,
    _track_passes,
    area_visits_report_dict,
    classification_report_dict,
    classify_area_visits,
    classify_tracks,
    feet_to_meters,
    load_run_candidates,
    select_tracks,
    summarize_area_visits,
    write_area_visits_report,
    write_classification_report,
)
from ski_track_vault.cli import app
from ski_track_vault.storage import build_run_lists_table
from ski_track_vault.tracks import write_activity_gpx


def _track(geometry: LineString, *, activity_id: int = 1) -> TrackRecord:
    return TrackRecord(
        activity_id=activity_id,
        name="Test tour",
        start_date=datetime(2026, 12, 23, 16, 0, tzinfo=UTC),
        local_date=date(2026, 12, 22),
        geometry=geometry,
    )


def _run(
    geometry: LineString,
    *,
    title: str | None = "Test run",
    source_file: str = "test_area.json",
    feature_index: int = 0,
) -> RunCandidate:
    return RunCandidate(
        source_file=source_file,
        feature_index=feature_index,
        run_title=title,
        feature_class="Shape",
        area="test_area",
        folder="Test folder",
        geometry=geometry,
    )


def _match(
    *,
    folder: str | None,
    area: str = "test_area",
    source_file: str = "test_area.json",
    feature_index: int = 0,
) -> RunMatch:
    return RunMatch(
        source_file=source_file,
        feature_index=feature_index,
        run_title=f"Run {feature_index}",
        feature_class="Shape",
        area=area,
        folder=folder,
        run_length_m=100.0,
        run_coverage=1.0,
        track_coverage=0.1,
        minimum_distance_m=0.0,
        track_to_run_median_m=5.0,
        track_to_run_p95_m=10.0,
        run_to_track_median_m=5.0,
        run_to_track_p95_m=10.0,
    )


def _classified_track(
    activity_id: int,
    *,
    local_date: date,
    matches: tuple[RunMatch, ...],
) -> TrackClassification:
    return TrackClassification(
        activity_id=activity_id,
        track_title=f"Tour {activity_id}",
        start_date=datetime(2026, 12, 23, 16, 0, tzinfo=UTC),
        local_date=local_date,
        track_length_m=1000.0,
        matches=matches,
    )


def test_feet_to_meters_uses_exact_international_foot() -> None:
    assert feet_to_meters(200) == pytest.approx(60.96)


def test_coverage_fraction_measures_length_inside_covering_geometry() -> None:
    track = LineString([(0, 0), (1000, 0)])
    covering = Polygon([(0, -10), (500, -10), (500, 10), (0, 10)])
    assert _coverage_fraction(track, covering) == pytest.approx(0.5)
    assert _coverage_fraction(LineString([(0, 0), (0, 0)]), covering) == 0.0


def test_percentile_interpolates_and_handles_single_value() -> None:
    assert _percentile([30, 0, 20, 10], 0.95) == pytest.approx(28.5)
    assert _percentile([7], 0.95) == 7
    with pytest.raises(ValueError, match="no values"):
        _percentile([], 0.95)


def test_classify_track_reports_both_coverages_and_distance_stats() -> None:
    track = _track(LineString([(0, 0), (1000, 0)]))
    run = _run(LineString([(0, 10), (500, 10)]))

    result = _classify_track(track, [run], 60.96, 0.0)

    assert len(result.matches) == 1
    match = result.matches[0]
    assert match.run_title == "Test run"
    assert match.source_file == "test_area.json"
    assert match.folder == "Test folder"
    assert match.area == "test_area"
    assert match.run_coverage == pytest.approx(1.0)
    # The run's round end cap adds 60.96 m to the covered portion of the track.
    assert match.track_coverage == pytest.approx(0.5601, abs=0.001)
    assert match.run_to_track_median_m == pytest.approx(10.0)
    assert match.run_to_track_p95_m == pytest.approx(10.0)
    assert match.minimum_distance_m == pytest.approx(10.0)
    assert match.track_to_run_median_m >= match.run_to_track_median_m
    assert match.track_to_run_p95_m > match.run_to_track_p95_m


def test_classify_track_prefilters_distant_runs() -> None:
    track = _track(LineString([(0, 0), (1000, 0)]))
    near = _run(LineString([(400, 20), (600, 20)]), title="Near")
    far = _run(
        LineString([(0, 5000), (1000, 5000)]),
        title="Far",
        feature_index=1,
    )

    result = _classify_track(track, [near, far], 60.96, 0.0)

    assert [match.run_title for match in result.matches] == ["Near"]


def test_min_run_coverage_filters_partial_matches() -> None:
    track = _track(LineString([(0, 0), (100, 0)]))
    run = _run(LineString([(0, 10), (1000, 10)]))

    assert _classify_track(track, [run], 60.96, 0.1).matches
    assert not _classify_track(track, [run], 60.96, 0.9).matches


@given(
    track_length=st.floats(min_value=10, max_value=5000),
    run_start=st.floats(min_value=-1000, max_value=4000),
    run_length=st.floats(min_value=1, max_value=2000),
)
@settings(max_examples=25, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_coverage_metrics_stay_bounded(
    track_length: float,
    run_start: float,
    run_length: float,
) -> None:
    track = _track(LineString([(0, 0), (track_length, 0)]))
    run = _run(LineString([(run_start, 10), (run_start + run_length, 10)]))

    result = _classify_track(track, [run], 60.96, 0.0)

    for match in result.matches:
        assert 0.0 <= match.run_coverage <= 1.0
        assert 0.0 <= match.track_coverage <= 1.0
        assert match.track_to_run_median_m >= 0.0
        assert match.track_to_run_p95_m >= match.track_to_run_median_m


def _write_activity_tables(derived_dir: Path) -> None:
    derived_dir.mkdir(parents=True, exist_ok=True)
    activities = pd.DataFrame(
        [
            {
                "id": 1,
                "name": "Example Tour",
                "start_date": "2026-12-23T16:00:00Z",
                "start_date_local": "2026-12-23T08:00:00Z",
            },
            {
                "id": 2,
                "name": "Overnight Tour",
                "start_date": "2026-12-23T02:00:00Z",
                "start_date_local": "2026-12-22T18:00:00Z",
            },
            {
                "id": 3,
                "name": "Example Tour",
                "start_date": "2024-01-06T17:16:00Z",
                "start_date_local": "2024-01-06T09:16:00Z",
            },
        ]
    )
    for column in ("start_date", "start_date_local"):
        activities[column] = pd.to_datetime(activities[column], utc=True)
    activities["gpx_path"] = [
        f"activities/{activity_id}/track.gpx" for activity_id in activities["id"]
    ]
    activities.to_parquet(derived_dir / "activities.parquet", index=False)

    tracks = gpd.GeoDataFrame(
        {
            "id": [1, 2, 3],
            "name": ["Example Tour", "Overnight Tour", "Example Tour"],
        },
        geometry=[
            LineString([[-121.50, 47.00], [-121.49, 47.00]]),
            LineString([[-121.60, 47.10], [-121.59, 47.10]]),
            LineString([[-121.70, 47.20], [-121.69, 47.20]]),
        ],
        crs="EPSG:4326",
    )
    tracks.to_parquet(derived_dir / "tracks.parquet", index=False)


def test_select_tracks_uses_local_date_not_utc_date(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    _write_activity_tables(derived)

    selected = select_tracks(derived, local_date=date(2026, 12, 22))

    assert [track.activity_id for track in selected] == [2]
    assert selected[0].local_date == date(2026, 12, 22)
    assert selected[0].start_date == datetime(2026, 12, 23, 2, 0, tzinfo=UTC)
    assert selected[0].geometry.geom_type == "LineString"
    assert selected[0].gpx_path == "activities/2/track.gpx"


def test_select_tracks_title_is_case_insensitive_and_can_return_multiple(
    tmp_path: Path,
) -> None:
    derived = tmp_path / "derived"
    _write_activity_tables(derived)

    selected = select_tracks(derived, title="  example tour ")

    assert [track.activity_id for track in selected] == [3, 1]


def test_select_tracks_combines_filters_and_reports_missing_date(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    _write_activity_tables(derived)

    selected = select_tracks(
        derived,
        title="Example Tour",
        local_date=date(2024, 1, 6),
    )
    assert [track.activity_id for track in selected] == [3]

    with pytest.raises(ValueError, match="Latest activity: Example Tour on 2026-12-23"):
        select_tracks(derived, local_date=date(2025, 12, 22))


def test_select_tracks_requires_a_selector(tmp_path: Path) -> None:
    _write_activity_tables(tmp_path / "derived")
    with pytest.raises(ValueError, match="Select a track"):
        select_tracks(tmp_path / "derived")


def _write_run_areas(areas_dir: Path) -> None:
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
                    "title": "Three-dimensional run",
                    "folderId": "folder-1",
                },
                "geometry": {
                    "type": "LineString",
                    "coordinates": [
                        [-121.50, 47.00, 0, 0],
                        [-121.49, 47.00, 0, 0],
                    ],
                },
            },
            {
                "type": "Feature",
                "id": "marker-1",
                "properties": {"class": "Marker", "title": "Summit"},
                "geometry": {"type": "Point", "coordinates": [-121.49, 47.00]},
            },
            {
                "type": "Feature",
                "id": "polygon-1",
                "properties": {"class": "Shape", "title": "Closure"},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [-121.50, 47.00],
                            [-121.49, 47.00],
                            [-121.49, 47.01],
                            [-121.50, 47.00],
                        ]
                    ],
                },
            },
        ],
    }
    (areas_dir / "lake_area.json").write_text(json.dumps(payload))


def _build_run_lists(areas_dir: Path, derived_dir: Path) -> None:
    derived_dir.mkdir(parents=True, exist_ok=True)
    build_run_lists_table(areas_dir, derived_dir)


def test_load_run_candidates_resolves_folder_and_forces_2d(tmp_path: Path) -> None:
    areas = tmp_path / "areas"
    derived = tmp_path / "derived"
    _write_run_areas(areas)
    _build_run_lists(areas, derived)

    candidates = load_run_candidates(derived, areas)

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.run_title == "Three-dimensional run"
    assert candidate.feature_class == "Shape"
    assert candidate.source_file == "lake_area.json"
    assert candidate.area == "lake_area"
    assert candidate.folder == "Lake Basin"
    assert candidate.geometry.geom_type == "LineString"
    assert not candidate.geometry.has_z


def test_classify_tracks_writes_json_and_csv_with_provenance(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    _write_activity_tables(derived)
    _write_run_areas(areas)
    _build_run_lists(areas, derived)

    report = classify_tracks(
        derived,
        areas,
        local_date=date(2026, 12, 22),
        buffer_meters=61.0,
    )
    payload = classification_report_dict(report)

    assert payload["crs"] == "EPSG:32610"
    assert payload["buffer_m"] == 61.0
    assert payload["min_run_coverage"] == 0.0
    assert payload["track_count"] == 1
    track = payload["tracks"][0]
    assert track["activity_id"] == 2
    assert track["local_date"] == "2026-12-22"
    assert track["match_count"] == 0

    json_path = tmp_path / "report.json"
    csv_path = tmp_path / "report.csv"
    write_classification_report(report, json_path)
    write_classification_report(report, csv_path)
    assert json.loads(json_path.read_text())["track_count"] == 1
    assert "activity_id,track_title,local_date" in csv_path.read_text()
    with pytest.raises(ValueError, match=r"must end in \.json or \.csv"):
        write_classification_report(report, tmp_path / "report.txt")


def test_classify_tracks_matches_run_in_wgs84_inputs(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    _write_activity_tables(derived)
    _write_run_areas(areas)
    _build_run_lists(areas, derived)

    report = classify_tracks(derived, areas, activity_id=1)

    assert len(report.tracks) == 1
    assert report.buffer_m == pytest.approx(60.96)
    assert len(report.tracks[0].matches) == 1
    match = report.tracks[0].matches[0]
    assert match.run_title == "Three-dimensional run"
    assert match.run_coverage == pytest.approx(1.0)
    assert match.track_coverage == pytest.approx(1.0, abs=0.01)
    assert match.track_to_run_median_m >= 0.0
    assert match.track_to_run_p95_m >= match.track_to_run_median_m

    json_path = tmp_path / "matched.json"
    csv_path = tmp_path / "matched.csv"
    write_classification_report(report, json_path)
    write_classification_report(report, csv_path)
    json_match = json.loads(json_path.read_text())["tracks"][0]["matches"][0]
    assert json_match["source_file"] == "lake_area.json"
    assert json_match["area"] == "lake_area"
    assert json_match["folder"] == "Lake Basin"
    assert json_match["run_title"] == "Three-dimensional run"
    assert "track_to_run_median_m" in json_match
    csv_text = csv_path.read_text()
    assert "Three-dimensional run" in csv_text
    assert "Lake Basin" in csv_text
    assert "lake_area.json" in csv_text


def test_cli_classify_writes_report(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    output = tmp_path / "classification.json"
    _write_activity_tables(derived)
    _write_run_areas(areas)
    _build_run_lists(areas, derived)

    result = CliRunner().invoke(
        app,
        [
            "tracks",
            "classify",
            "--local-date",
            "2026-12-22",
            "--derived-dir",
            str(derived),
            "--areas-dir",
            str(areas),
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Classified 1 track(s)" in result.output
    payload = json.loads(output.read_text())
    assert payload["tracks"][0]["activity_id"] == 2
    assert payload["tracks"][0]["match_count"] == 0


def test_cli_classify_requires_a_selector(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app,
        [
            "tracks",
            "classify",
            "--derived-dir",
            str(tmp_path),
            "--areas-dir",
            str(tmp_path),
            "--output",
            str(tmp_path / "report.json"),
        ],
    )

    assert result.exit_code == 1
    assert "Select a track" in result.output


def _area_classification_report() -> ClassificationReport:
    return ClassificationReport(
        generated_at=datetime(2026, 12, 25, tzinfo=UTC),
        crs="EPSG:32610",
        buffer_feet=200.0,
        buffer_m=60.96,
        min_run_coverage=0.25,
        tracks=(
            _classified_track(
                1,
                local_date=date(2026, 12, 22),
                matches=(
                    _match(folder="Lake Basin", feature_index=0),
                    _match(folder="Lake Basin", feature_index=1),
                    _match(folder="Bullion South", feature_index=2),
                ),
            ),
            _classified_track(
                2,
                local_date=date(2026, 12, 23),
                matches=(_match(folder="Lake Basin", feature_index=0),),
            ),
            _classified_track(
                3,
                local_date=date(2026, 12, 24),
                matches=(_match(folder=None, area="Scott_s_opus", feature_index=3),),
            ),
            _classified_track(4, local_date=date(2026, 12, 25), matches=()),
        ),
    )


def test_summarize_area_visits_counts_each_track_once_per_folder() -> None:
    report = summarize_area_visits(_area_classification_report())

    assert report.total_areas == 3
    assert report.total_visits == 4
    assert report.track_count == 4
    assert report.tracks_with_matches == 3
    assert [summary.area for summary in report.areas] == [
        "Lake Basin",
        "Bullion South",
        "Scott_s_opus",
    ]

    lake = report.areas[0]
    assert lake.folder == "Lake Basin"
    assert lake.visit_count == 2
    assert lake.run_count == 2
    assert lake.source_files == ("test_area.json",)
    assert lake.first_local_date == date(2026, 12, 22)
    assert lake.last_local_date == date(2026, 12, 23)
    assert [visit.activity_id for visit in lake.activities] == [1, 2]
    assert [visit.run_count for visit in lake.activities] == [2, 1]

    file_area = report.areas[2]
    assert file_area.folder is None
    assert file_area.area == "Scott_s_opus"
    assert file_area.visit_count == 1


def test_area_visits_report_writes_json_and_csv(tmp_path: Path) -> None:
    report = summarize_area_visits(_area_classification_report())
    payload = area_visits_report_dict(report)

    assert payload["min_run_coverage"] == 0.25
    assert payload["total_areas"] == 3
    assert payload["total_visits"] == 4
    assert payload["areas"][0]["visit_count"] == 2
    assert [visit["activity_id"] for visit in payload["areas"][0]["activities"]] == [1, 2]

    json_path = tmp_path / "areas.json"
    csv_path = tmp_path / "areas.csv"
    write_area_visits_report(report, json_path)
    write_area_visits_report(report, csv_path)
    assert json.loads(json_path.read_text())["total_areas"] == 3
    csv_text = csv_path.read_text()
    assert "area,folder,source_files,visit_count" in csv_text
    assert "Lake Basin" in csv_text
    assert "1;2" in csv_text
    with pytest.raises(ValueError, match=r"must end in \.json or \.csv"):
        write_area_visits_report(report, tmp_path / "areas.txt")


def test_classify_area_visits_matches_full_classification(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    _write_activity_tables(derived)
    _write_run_areas(areas)
    _build_run_lists(areas, derived)

    full = summarize_area_visits(classify_tracks(derived, areas, activity_id=1))
    fast = classify_area_visits(derived, areas, activity_id=1)

    assert fast.total_areas == full.total_areas
    assert fast.total_visits == full.total_visits
    assert fast.tracks_with_matches == full.tracks_with_matches
    assert [area.area for area in fast.areas] == [area.area for area in full.areas]
    assert [area.visit_count for area in fast.areas] == [area.visit_count for area in full.areas]
    assert fast.skipped_track_count == 0

    strict = classify_area_visits(derived, areas, activity_id=1, min_run_coverage=0.5)
    assert strict.total_areas == 1
    assert strict.total_visits == 1


def test_cli_areas_summarizes_all_tracks_by_folder(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    output = tmp_path / "areas.json"
    _write_activity_tables(derived)
    _write_run_areas(areas)
    _build_run_lists(areas, derived)

    result = CliRunner().invoke(
        app,
        [
            "tracks",
            "areas",
            "--derived-dir",
            str(derived),
            "--areas-dir",
            str(areas),
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "1 area(s), 1 area visit(s)" in result.output
    assert "Lake Basin" in result.output
    payload = json.loads(output.read_text())
    assert payload["track_count"] == 3
    assert payload["tracks_with_matches"] == 1
    assert payload["total_areas"] == 1
    assert payload["total_visits"] == 1
    assert payload["areas"][0]["area"] == "Lake Basin"
    assert payload["areas"][0]["folder"] == "Lake Basin"
    assert payload["areas"][0]["visit_count"] == 1
    assert payload["areas"][0]["activities"][0]["activity_id"] == 1


def test_track_passes_split_ascent_and_descent() -> None:
    run = LineString([(0, 0), (1000, 0)])
    start = datetime(2026, 1, 1, tzinfo=UTC)
    points = [
        TrackPoint(
            x=index * 25.0,
            y=0.0,
            elevation_m=1000.0 + index * 5.0,
            time=start + timedelta(seconds=index * 10),
        )
        for index in range(21)
    ]
    points.extend(
        TrackPoint(
            x=500.0 - step * 25.0,
            y=0.0,
            elevation_m=1100.0 - step * 5.0,
            time=start + timedelta(seconds=(20 + step) * 10),
        )
        for step in range(1, 21)
    )

    passes = _track_passes(points, run, 60.96)

    assert [pass_.direction for pass_ in passes] == ["ascending", "descending"]
    assert passes[0].run_direction == "with_run"
    assert passes[1].run_direction == "against_run"
    assert passes[0].elevation_change_m is not None
    assert passes[0].elevation_change_m > 0
    assert passes[1].elevation_change_m is not None
    assert passes[1].elevation_change_m < 0
    assert _pass_directions(passes) == ("ascending", "descending")


def _write_raw_track(
    raw_dir: Path,
    activity_id: int,
    coordinates: list[tuple[float, float]],
    elevations: list[float],
    times: list[int],
) -> None:
    activity = {
        "id": activity_id,
        "name": "Direction test",
        "sport_type": "BackcountrySki",
        "start_date": "2026-12-23T16:00:00Z",
    }
    streams = {
        "latlng": {"data": [[latitude, longitude] for latitude, longitude in coordinates]},
        "altitude": {"data": elevations},
        "time": {"data": times},
    }
    path = raw_dir / "activities" / str(activity_id) / "track.gpx"
    path.parent.mkdir(parents=True, exist_ok=True)
    assert write_activity_gpx(activity, streams, path)


def test_classify_tracks_direction_reads_raw_gpx(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    raw = tmp_path / "raw"
    _write_activity_tables(derived)
    _write_run_areas(areas)
    _build_run_lists(areas, derived)
    _write_raw_track(
        raw,
        1,
        [(47.0, -121.50), (47.0, -121.495), (47.0, -121.49)],
        [2000.0, 1900.0, 1800.0],
        [0, 60, 120],
    )

    report = classify_tracks(
        derived,
        areas,
        activity_id=1,
        include_direction=True,
        raw_dir=raw,
    )

    match = report.tracks[0].matches[0]
    assert match.directions == ("descending",)
    assert len(match.passes) == 1
    pass_ = match.passes[0]
    assert pass_.direction == "descending"
    assert pass_.run_direction == "with_run"
    assert pass_.elevation_change_m == pytest.approx(-200.0)
    assert pass_.ascent_m == pytest.approx(0.0)
    assert pass_.descent_m == pytest.approx(200.0)
    assert pass_.duration_s == pytest.approx(120.0)
    assert pass_.point_count == 3

    payload = classification_report_dict(report)
    serialized = payload["tracks"][0]["matches"][0]
    assert serialized["directions"] == ["descending"]
    assert serialized["pass_count"] == 1
    assert serialized["passes"][0]["run_direction"] == "with_run"


def test_classify_tracks_direction_requires_raw_dir(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    _write_activity_tables(derived)
    _write_run_areas(areas)
    _build_run_lists(areas, derived)

    with pytest.raises(ValueError, match="requires --raw-dir"):
        classify_tracks(
            derived,
            areas,
            activity_id=1,
            include_direction=True,
        )


def test_cli_classify_direction_option_writes_pass_details(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    raw = tmp_path / "raw"
    output = tmp_path / "direction.json"
    _write_activity_tables(derived)
    _write_run_areas(areas)
    _build_run_lists(areas, derived)
    _write_raw_track(
        raw,
        1,
        [(47.0, -121.50), (47.0, -121.495), (47.0, -121.49)],
        [2000.0, 1900.0, 1800.0],
        [0, 60, 120],
    )

    result = CliRunner().invoke(
        app,
        [
            "tracks",
            "classify",
            "--activity-id",
            "1",
            "--direction",
            "--raw-dir",
            str(raw),
            "--derived-dir",
            str(derived),
            "--areas-dir",
            str(areas),
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(output.read_text())
    match = payload["tracks"][0]["matches"][0]
    assert match["directions"] == ["descending"]
    assert match["passes"][0]["run_direction"] == "with_run"
    assert match["passes"][0]["elevation_change_m"] == -200.0


def test_classify_all_skips_missing_and_non_line_tracks(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    areas = tmp_path / "areas"
    _write_activity_tables(derived)
    _write_run_areas(areas)
    _build_run_lists(areas, derived)
    tracks = gpd.GeoDataFrame(
        {"id": [1, 2]},
        geometry=[
            LineString([[-121.50, 47.00], [-121.49, 47.00]]),
            Point(-121.50, 47.00),
        ],
        crs="EPSG:4326",
    )
    tracks.to_parquet(derived / "tracks.parquet", index=False)

    report = classify_tracks(derived, areas, all_tracks=True)

    assert [track.activity_id for track in report.tracks] == [1]
    assert report.skipped_track_count == 1
    payload = classification_report_dict(report)
    assert payload["track_count"] == 1
    assert payload["skipped_track_count"] == 1


def test_elevation_segments_tracks_initial_extremes() -> None:
    elevations = [1000.0] * 20 + [990.0] * 20 + [1010.0] * 20

    segments = _elevation_segments(elevations)

    assert segments[-1][2] == "ascending"
    assert all(label != "descending" for _, _, label in segments)
