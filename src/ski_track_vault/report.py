"""Yearly outing and vertical-gain reports."""

import csv
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from io import StringIO
from pathlib import Path
from typing import Any

import pandas as pd

from ski_track_vault.classification import (
    DEFAULT_BUFFER_FEET,
    DEFAULT_REGION_BY_SOURCE,
    FEET_TO_METERS,
    METERS_TO_FEET,
    classify_area_visits,
)
from ski_track_vault.files import write_json, write_text


@dataclass(frozen=True)
class AreaOutings:
    """Outing count and Strava vertical gain for one broad area."""

    area: str
    outing_count: int
    vertical_gain_m: float


@dataclass(frozen=True)
class YearOutings:
    """Outing and vertical-gain totals for one local calendar year."""

    year: int
    outing_count: int
    vertical_gain_m: float
    areas: tuple[AreaOutings, ...]
    unmatched_outing_count: int
    unmatched_vertical_gain_m: float


@dataclass(frozen=True)
class OutingReport:
    """Yearly outing and vertical-gain report."""

    generated_at: datetime
    total_outings: int
    total_vertical_gain_m: float
    areas: tuple[AreaOutings, ...]
    unmatched_outing_count: int
    unmatched_vertical_gain_m: float
    years: tuple[YearOutings, ...]


@dataclass(frozen=True)
class _OutingRecord:
    activity_id: int
    name: str
    local_date: date
    vertical_gain_m: float


def build_outing_report(
    derived_dir: Path,
    areas_dir: Path,
    *,
    buffer_feet: float = DEFAULT_BUFFER_FEET,
    buffer_meters: float | None = None,
    min_run_coverage: float = 0.0,
    region_by_source: Mapping[str, str] | None = None,
) -> OutingReport:
    """Count outings and vertical gain by local year and broad area.

    Total outings come from the activities table. Area outings come from the
    same fast spatial match used by ``tracks areas``, but grouped into broad
    regions. An outing can count in more than one region, so area counts need
    not sum to the total.
    """
    if not 0.0 <= min_run_coverage <= 1.0:
        raise ValueError("Minimum run coverage must be between 0 and 1")
    buffer_m = buffer_meters if buffer_meters is not None else buffer_feet * FEET_TO_METERS
    if buffer_m <= 0:
        raise ValueError("The classification buffer must be greater than zero")

    outings = _load_outings(derived_dir)
    region_mapping = dict(
        DEFAULT_REGION_BY_SOURCE if region_by_source is None else region_by_source
    )
    area_report = classify_area_visits(
        derived_dir,
        areas_dir,
        buffer_feet=buffer_feet,
        buffer_meters=buffer_meters,
        min_run_coverage=min_run_coverage,
        region_by_source=region_mapping,
    )
    regions = sorted(set(region_mapping.values()) | {area.area for area in area_report.areas})

    activity_ids_by_year_region: dict[tuple[int, str], set[int]] = {}
    for area in area_report.areas:
        for visit in area.activities:
            if visit.local_date is None:
                continue
            key = (visit.local_date.year, area.area)
            activity_ids_by_year_region.setdefault(key, set()).add(visit.activity_id)

    outings_by_year: dict[int, list[_OutingRecord]] = {}
    for outing in outings:
        outings_by_year.setdefault(outing.local_date.year, []).append(outing)

    year_reports: list[YearOutings] = []
    for year in sorted(outings_by_year):
        year_outings = outings_by_year[year]
        matched_ids: set[int] = set()
        area_summaries: list[AreaOutings] = []
        for region in regions:
            region_ids = activity_ids_by_year_region.get((year, region), set())
            region_outings = [outing for outing in year_outings if outing.activity_id in region_ids]
            matched_ids.update(region_ids)
            area_summaries.append(
                AreaOutings(
                    area=region,
                    outing_count=len(region_outings),
                    vertical_gain_m=sum(outing.vertical_gain_m for outing in region_outings),
                )
            )
        unmatched = [outing for outing in year_outings if outing.activity_id not in matched_ids]
        year_reports.append(
            YearOutings(
                year=year,
                outing_count=len(year_outings),
                vertical_gain_m=sum(outing.vertical_gain_m for outing in year_outings),
                areas=tuple(area_summaries),
                unmatched_outing_count=len(unmatched),
                unmatched_vertical_gain_m=sum(outing.vertical_gain_m for outing in unmatched),
            )
        )

    area_totals = tuple(
        AreaOutings(
            area=region,
            outing_count=sum(year.areas[index].outing_count for year in year_reports),
            vertical_gain_m=sum(year.areas[index].vertical_gain_m for year in year_reports),
        )
        for index, region in enumerate(regions)
    )
    return OutingReport(
        generated_at=datetime.now(UTC),
        total_outings=len(outings),
        total_vertical_gain_m=sum(outing.vertical_gain_m for outing in outings),
        areas=area_totals,
        unmatched_outing_count=sum(year.unmatched_outing_count for year in year_reports),
        unmatched_vertical_gain_m=sum(year.unmatched_vertical_gain_m for year in year_reports),
        years=tuple(year_reports),
    )


def write_outing_report(report: OutingReport, output_path: Path) -> None:
    """Write an outing report as JSON or CSV."""
    suffix = output_path.suffix.lower()
    if suffix == ".json":
        write_json(output_path, outing_report_dict(report))
    elif suffix == ".csv":
        write_text(output_path, _outing_report_csv(report))
    else:
        raise ValueError("Outing report output must end in .json or .csv")


def outing_report_dict(report: OutingReport) -> dict[str, Any]:
    """Convert an outing report to JSON-compatible values."""
    return {
        "generated_at": report.generated_at.isoformat(),
        "total_outings": report.total_outings,
        "total_vertical_gain_m": round(report.total_vertical_gain_m, 1),
        "total_vertical_gain_ft": round(report.total_vertical_gain_m * METERS_TO_FEET, 1),
        "unmatched_outing_count": report.unmatched_outing_count,
        "unmatched_vertical_gain_m": round(report.unmatched_vertical_gain_m, 1),
        "unmatched_vertical_gain_ft": round(
            report.unmatched_vertical_gain_m * METERS_TO_FEET,
            1,
        ),
        "areas": [_area_outings_dict(area) for area in report.areas],
        "years": [
            {
                "year": year.year,
                "outing_count": year.outing_count,
                "vertical_gain_m": round(year.vertical_gain_m, 1),
                "vertical_gain_ft": round(year.vertical_gain_m * METERS_TO_FEET, 1),
                "unmatched_outing_count": year.unmatched_outing_count,
                "unmatched_vertical_gain_m": round(
                    year.unmatched_vertical_gain_m,
                    1,
                ),
                "unmatched_vertical_gain_ft": round(
                    year.unmatched_vertical_gain_m * METERS_TO_FEET,
                    1,
                ),
                "areas": [_area_outings_dict(area) for area in year.areas],
            }
            for year in report.years
        ],
    }


def _area_outings_dict(area: AreaOutings) -> dict[str, Any]:
    return {
        "area": area.area,
        "outing_count": area.outing_count,
        "vertical_gain_m": round(area.vertical_gain_m, 1),
        "vertical_gain_ft": round(area.vertical_gain_m * METERS_TO_FEET, 1),
    }


def _outing_report_csv(report: OutingReport) -> str:
    fieldnames = [
        "year",
        "outing_count",
        "vertical_gain_m",
        "vertical_gain_ft",
        "unmatched_outing_count",
        "unmatched_vertical_gain_m",
        "unmatched_vertical_gain_ft",
    ]
    for area in report.areas:
        fieldnames.extend(
            [
                f"{area.area}_outings",
                f"{area.area}_vertical_gain_m",
                f"{area.area}_vertical_gain_ft",
            ]
        )

    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for year in report.years:
        writer.writerow(_year_csv_row(year, report.areas))
    writer.writerow(
        {
            "year": "total",
            "outing_count": report.total_outings,
            "vertical_gain_m": round(report.total_vertical_gain_m, 1),
            "vertical_gain_ft": round(
                report.total_vertical_gain_m * METERS_TO_FEET,
                1,
            ),
            "unmatched_outing_count": report.unmatched_outing_count,
            "unmatched_vertical_gain_m": round(
                report.unmatched_vertical_gain_m,
                1,
            ),
            "unmatched_vertical_gain_ft": round(
                report.unmatched_vertical_gain_m * METERS_TO_FEET,
                1,
            ),
            **{
                key: value
                for area in report.areas
                for key, value in (
                    (f"{area.area}_outings", area.outing_count),
                    (f"{area.area}_vertical_gain_m", round(area.vertical_gain_m, 1)),
                    (
                        f"{area.area}_vertical_gain_ft",
                        round(area.vertical_gain_m * METERS_TO_FEET, 1),
                    ),
                )
            },
        }
    )
    return output.getvalue()


def _year_csv_row(
    year: YearOutings,
    total_areas: tuple[AreaOutings, ...],
) -> dict[str, Any]:
    areas_by_name = {area.area: area for area in year.areas}
    row: dict[str, Any] = {
        "year": year.year,
        "outing_count": year.outing_count,
        "vertical_gain_m": round(year.vertical_gain_m, 1),
        "vertical_gain_ft": round(year.vertical_gain_m * METERS_TO_FEET, 1),
        "unmatched_outing_count": year.unmatched_outing_count,
        "unmatched_vertical_gain_m": round(year.unmatched_vertical_gain_m, 1),
        "unmatched_vertical_gain_ft": round(
            year.unmatched_vertical_gain_m * METERS_TO_FEET,
            1,
        ),
    }
    for area in total_areas:
        area_year = areas_by_name.get(area.area)
        row[f"{area.area}_outings"] = area_year.outing_count if area_year else 0
        row[f"{area.area}_vertical_gain_m"] = (
            round(area_year.vertical_gain_m, 1) if area_year else 0.0
        )
        row[f"{area.area}_vertical_gain_ft"] = (
            round(area_year.vertical_gain_m * METERS_TO_FEET, 1) if area_year else 0.0
        )
    return row


def _load_outings(derived_dir: Path) -> list[_OutingRecord]:
    activities_path = derived_dir / "activities.parquet"
    if not activities_path.is_file():
        raise FileNotFoundError(
            f"Derived activity table is missing: {activities_path}. "
            "Run 'ski-vault storage build' first."
        )
    activities = pd.read_parquet(activities_path)
    required = {"id", "start_date_local"}
    missing = required.difference(activities.columns)
    if missing:
        columns = ", ".join(sorted(missing))
        raise ValueError(f"{activities_path} is missing columns: {columns}")

    activities["start_date_local"] = pd.to_datetime(
        activities["start_date_local"],
        utc=True,
    )
    has_name = "name" in activities.columns
    has_vertical = "total_elevation_gain_m" in activities.columns
    if not has_name:
        activities["name"] = None
    if not has_vertical:
        activities["total_elevation_gain_m"] = None
    outings: dict[int, _OutingRecord] = {}
    for row in activities.itertuples(index=False):
        activity_id = _required_int(row.id)
        local_date = _optional_date(row.start_date_local)
        if local_date is None:
            continue
        name = _optional_string(row.name) or f"Activity {activity_id}"
        vertical = _optional_float(row.total_elevation_gain_m)
        outings[activity_id] = _OutingRecord(
            activity_id=activity_id,
            name=name,
            local_date=local_date,
            vertical_gain_m=max(0.0, vertical or 0.0),
        )
    return list(outings.values())


def _required_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError(f"Expected an integer identifier, got {value!r}")
    return int(value)


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    text = str(value)
    return text if text else None


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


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
