"""GeoJSON quality summaries for local ski run lists."""

import json
from collections import Counter
from pathlib import Path
from typing import Any

import geojson
from pydantic import BaseModel, Field
from pyproj import Geod
from shapely.geometry import shape
from shapely.geometry.base import BaseGeometry

from ski_track_vault.files import write_json

GEOD = Geod(ellps="WGS84")


class AreaSummary(BaseModel):
    """A non-destructive quality report for one GeoJSON file."""

    source_file: str
    feature_count: int
    geometry_count: int
    null_geometry_count: int
    geometry_types: dict[str, int] = Field(default_factory=dict)
    feature_classes: dict[str, int] = Field(default_factory=dict)
    geojson_error_count: int
    geojson_error_examples: list[str] = Field(default_factory=list)
    normalized_position_count: int
    invalid_geometry_titles: list[str] = Field(default_factory=list)
    empty_geometry_count: int
    bounds: tuple[float, float, float, float] | None = None
    line_length_km: float
    polygon_area_hectares: float


def summarize_area_file(path: Path) -> AreaSummary:
    """Summarize a FeatureCollection without changing the source file."""
    with path.open(encoding="utf-8") as file:
        payload = json.load(file)
    collection = geojson.GeoJSON.to_instance(payload)
    if not isinstance(collection, geojson.FeatureCollection):
        raise ValueError(f"{path} is not a GeoJSON FeatureCollection")

    features = collection.get("features", [])
    if not isinstance(features, list):
        raise ValueError(f"{path} has an invalid features member")

    geometry_types: Counter[str] = Counter()
    feature_classes: Counter[str] = Counter()
    invalid_titles: list[str] = []
    normalized_positions = 0
    null_geometries = 0
    empty_geometries = 0
    geometry_count = 0
    line_length_m = 0.0
    polygon_area_m2 = 0.0
    bounds: tuple[float, float, float, float] | None = None

    for index, feature in enumerate(features):
        properties = feature.get("properties") or {}
        feature_class = str(properties.get("class", "(missing)"))
        feature_classes[feature_class] += 1
        title = str(properties.get("title") or f"feature[{index}]")
        geometry = feature.get("geometry")
        if geometry is None:
            null_geometries += 1
            continue

        geometry_type = str(geometry.get("type", "(missing)"))
        geometry_types[geometry_type] += 1
        try:
            normalized_geometry, changed_positions = _normalize_geometry(geometry)
            geometry_shape = shape(normalized_geometry)
        except (TypeError, ValueError, AttributeError) as error:
            invalid_titles.append(f"{title}: {error}")
            continue
        normalized_positions += changed_positions
        if geometry_shape.is_empty:
            empty_geometries += 1
            continue
        if not geometry_shape.is_valid:
            invalid_titles.append(title)
            continue

        geometry_count += 1
        bounds = _merge_bounds(bounds, geometry_shape)
        if geometry_shape.geom_type in {"LineString", "MultiLineString"}:
            line_length_m += GEOD.geometry_length(geometry_shape)
        elif geometry_shape.geom_type in {"Polygon", "MultiPolygon"}:
            area, _perimeter = GEOD.geometry_area_perimeter(geometry_shape)
            polygon_area_m2 += abs(area)

    errors = collection.errors()
    return AreaSummary(
        source_file=path.name,
        feature_count=len(features),
        geometry_count=geometry_count,
        null_geometry_count=null_geometries,
        geometry_types=dict(sorted(geometry_types.items())),
        feature_classes=dict(sorted(feature_classes.items())),
        geojson_error_count=len(errors),
        geojson_error_examples=[str(error) for error in errors[:5]],
        normalized_position_count=normalized_positions,
        invalid_geometry_titles=invalid_titles,
        empty_geometry_count=empty_geometries,
        bounds=bounds,
        line_length_km=round(line_length_m / 1000, 3),
        polygon_area_hectares=round(polygon_area_m2 / 10_000, 3),
    )


def summarize_area_directory(input_dir: Path, output_path: Path) -> list[AreaSummary]:
    """Summarize all .json files in a directory and write the combined report."""
    paths = sorted(input_dir.glob("*.json"))
    if not paths:
        raise FileNotFoundError(f"No .json files found in {input_dir}")
    summaries = [summarize_area_file(path) for path in paths]
    write_json(
        output_path,
        [summary.model_dump(mode="json") for summary in summaries],
    )
    return summaries


def _normalize_geometry(geometry: Any) -> tuple[dict[str, Any], int]:
    """Copy a geometry and trim positions with more than three ordinates."""
    if not isinstance(geometry, dict):
        raise ValueError("Geometry is not an object")
    geometry_type = geometry.get("type")
    if geometry_type == "GeometryCollection":
        geometries = geometry.get("geometries", [])
        normalized_children = []
        changed = 0
        for child in geometries:
            normalized_child, child_changes = _normalize_geometry(child)
            normalized_children.append(normalized_child)
            changed += child_changes
        return {"type": geometry_type, "geometries": normalized_children}, changed

    changed = 0

    def normalize_position(position: Any) -> Any:
        nonlocal changed
        if isinstance(position, (list, tuple)) and len(position) > 3:
            changed += 1
            return list(position[:3])
        return position

    coordinates = geometry.get("coordinates")
    normalized_coordinates = _map_positions(coordinates, geometry_type, normalize_position)
    return {
        "type": geometry_type,
        "coordinates": normalized_coordinates,
    }, changed


def _map_positions(
    coordinates: Any,
    geometry_type: object,
    normalize_position: Any,
) -> Any:
    if geometry_type == "Point":
        return normalize_position(coordinates)
    if geometry_type in {"LineString", "MultiPoint"}:
        return [normalize_position(position) for position in coordinates]
    if geometry_type in {"Polygon", "MultiLineString"}:
        return [[normalize_position(position) for position in part] for part in coordinates]
    if geometry_type == "MultiPolygon":
        return [
            [[normalize_position(position) for position in ring] for ring in polygon]
            for polygon in coordinates
        ]
    raise ValueError(f"Unsupported geometry type: {geometry_type}")


def _merge_bounds(
    current: tuple[float, float, float, float] | None,
    geometry: BaseGeometry,
) -> tuple[float, float, float, float]:
    min_x, min_y, max_x, max_y = geometry.bounds
    if current is None:
        return (min_x, min_y, max_x, max_y)
    return (
        min(current[0], min_x),
        min(current[1], min_y),
        max(current[2], max_x),
        max(current[3], max_y),
    )
