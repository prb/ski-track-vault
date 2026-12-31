"""Static maps of outings, with optional topo basemaps and density shading."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import geopandas as gpd
from shapely.geometry import LineString, MultiLineString, Point
from shapely.geometry.base import BaseGeometry

from ski_track_vault.classification import (
    DEFAULT_BUFFER_FEET,
    DEFAULT_REGION_BY_SOURCE,
    TARGET_CRS,
    classify_area_visits,
    region_for_source_file,
    select_tracks,
)

WEB_MERCATOR = "EPSG:3857"
DENSITY_COLORS = ("#0d0887", "#6a00a8", "#b12a90", "#e16462", "#fca636", "#f0f921")


@dataclass(frozen=True)
class MapRender:
    """Result of one rendered map."""

    output_path: Path
    track_count: int
    density: bool
    basemap: bool
    overlay_count: int = 0


def load_area_tracks(
    derived_dir: Path,
    areas_dir: Path,
    area: str,
    *,
    year: int | None = None,
    buffer_feet: float = DEFAULT_BUFFER_FEET,
    buffer_meters: float | None = None,
    min_run_coverage: float = 0.0,
) -> gpd.GeoDataFrame:
    """Load tracks assigned to a broad area by the run/folder classifier."""
    area_report = classify_area_visits(
        derived_dir,
        areas_dir,
        buffer_feet=buffer_feet,
        buffer_meters=buffer_meters,
        min_run_coverage=min_run_coverage,
        region_by_source=DEFAULT_REGION_BY_SOURCE,
    )
    wanted = area.strip().casefold()
    area_summary = next(
        (summary for summary in area_report.areas if summary.area.casefold() == wanted),
        None,
    )
    if area_summary is None:
        available = ", ".join(summary.area for summary in area_report.areas) or "none"
        raise ValueError(f"No outings found for area {area!r}. Available areas: {available}")

    activity_ids = {visit.activity_id for visit in area_summary.activities}
    records: list[dict[str, object]] = []
    for track in select_tracks(
        derived_dir,
        all_tracks=True,
        allow_missing_tracks=True,
    ):
        if track.activity_id not in activity_ids:
            continue
        if year is not None and (track.local_date is None or track.local_date.year != year):
            continue
        records.append(
            {
                "activity_id": track.activity_id,
                "track_title": track.name,
                "local_date": track.local_date,
                "geometry": track.geometry,
            }
        )

    if not records:
        suffix = f" in {year}" if year is not None else ""
        raise ValueError(f"No outings found for area {area!r}{suffix}")
    frame = gpd.GeoDataFrame(records, geometry="geometry", crs=TARGET_CRS)
    return frame.to_crs(WEB_MERCATOR)


def load_activity_track(
    derived_dir: Path,
    activity_id: int,
) -> gpd.GeoDataFrame:
    """Load one activity track as a one-row GeoDataFrame."""
    tracks = select_tracks(derived_dir, activity_id=activity_id)
    if not tracks:
        raise ValueError(f"No track found for activity {activity_id}")
    track = tracks[0]
    frame = gpd.GeoDataFrame(
        [
            {
                "activity_id": track.activity_id,
                "track_title": track.name,
                "local_date": track.local_date,
                "geometry": track.geometry,
            }
        ],
        geometry="geometry",
        crs=TARGET_CRS,
    )
    return frame.to_crs(WEB_MERCATOR)


def load_overlay_features(
    derived_dir: Path,
    *,
    area: str | None = None,
    files: list[str] | None = None,
) -> gpd.GeoDataFrame:
    """Load run-list geometries for one or more source files or broad areas."""
    if area is None and not files:
        raise ValueError("Select an overlay with --overlay-area or --overlay-file")
    run_lists_path = derived_dir / "run_lists.parquet"
    if not run_lists_path.is_file():
        raise FileNotFoundError(
            f"Derived run-list table is missing: {run_lists_path}. "
            "Run 'ski-vault storage build' first."
        )

    run_lists = gpd.read_parquet(run_lists_path)
    if run_lists.crs is None:
        raise ValueError(f"{run_lists_path} has no coordinate reference system")
    available_files = set(run_lists["source_file"].dropna().astype(str))
    selected_files = set(files or [])
    if area is not None:
        wanted = area.strip().casefold()
        area_files = {
            source_file
            for source_file in available_files
            if region_for_source_file(
                source_file,
                DEFAULT_REGION_BY_SOURCE,
            ).casefold()
            == wanted
        }
        if not area_files:
            raise ValueError(f"No run-list files found for area {area!r}")
        selected_files.update(area_files)
    missing = selected_files.difference(available_files)
    if missing:
        raise ValueError(
            f"Run-list file(s) not found: {', '.join(sorted(missing))}. "
            f"Available: {', '.join(sorted(available_files))}"
        )

    overlay = run_lists.loc[
        run_lists["source_file"].isin(selected_files)
        & run_lists.geometry.notna()
        & ~run_lists.geometry.is_empty
    ].copy()
    if overlay.empty:
        raise ValueError("The selected run-list files have no drawable geometries")
    return overlay.to_crs(WEB_MERCATOR)


def trim_overlay_to_track(
    overlay: gpd.GeoDataFrame,
    track: gpd.GeoDataFrame,
    *,
    buffer_m: float,
    overlap_threshold: float,
) -> gpd.GeoDataFrame:
    """Keep overlay features that overlap the activity's buffered corridor.

    Line features use length within the corridor, polygons use area, and
    points/markers are kept when they fall inside it. A threshold of zero
    keeps any intersecting feature.
    """
    if not 0.0 <= overlap_threshold <= 1.0:
        raise ValueError("Overlay overlap threshold must be between 0 and 1")
    if overlay.empty or track.empty:
        return overlay
    if overlay.crs is None or track.crs is None:
        raise ValueError("Overlay and track must both have a CRS")

    track_geometry = track.to_crs(overlay.crs).geometry.union_all()
    corridor = track_geometry.buffer(buffer_m)
    keep: list[object] = []
    for row in overlay.itertuples():
        geometry = getattr(row, "geometry", None)
        if not isinstance(geometry, BaseGeometry) or geometry.is_empty:
            continue
        if not corridor.intersects(geometry):
            continue
        if overlap_threshold == 0.0:
            keep.append(row.Index)
            continue
        if geometry.geom_type in {"LineString", "MultiLineString"}:
            length = geometry.length
            fraction = geometry.intersection(corridor).length / length if length else 0.0
        elif geometry.geom_type in {"Polygon", "MultiPolygon"}:
            area = geometry.area
            fraction = geometry.intersection(corridor).area / area if area else 0.0
        else:
            fraction = 1.0 if corridor.covers(geometry) else 0.0
        if fraction >= overlap_threshold:
            keep.append(row.Index)
    return overlay.loc[keep].copy()


def render_track_map(
    tracks: gpd.GeoDataFrame,
    output_path: Path,
    *,
    title: str | None = None,
    density: bool = True,
    basemap: bool = True,
    width_inches: float = 12.0,
    height_inches: float = 9.0,
    dpi: int = 200,
    density_width: int = 1200,
    density_opacity: float = 0.8,
    track_alpha: float = 0.3,
    overlay: gpd.GeoDataFrame | None = None,
    overlay_labels: bool = False,
    arrow_spacing_m: float | None = None,
) -> MapRender:
    """Render tracks and optional density shading to PNG, PDF, or SVG."""
    if tracks.empty:
        raise ValueError("No tracks to render")
    if tracks.crs is None:
        raise ValueError("Tracks have no coordinate reference system")
    suffix = output_path.suffix.lower()
    if suffix not in {".png", ".pdf", ".svg"}:
        raise ValueError("Map output must end in .png, .pdf, or .svg")
    if not 0.0 <= density_opacity <= 1.0:
        raise ValueError("Density opacity must be between 0 and 1")
    if not 0.0 <= track_alpha <= 1.0:
        raise ValueError("Track opacity must be between 0 and 1")
    if density_width < 64:
        raise ValueError("Density width must be at least 64 pixels")

    import matplotlib

    matplotlib.use("Agg", force=False)
    import matplotlib.pyplot as plt

    plot_tracks = tracks.to_crs(WEB_MERCATOR)
    min_x, min_y, max_x, max_y = plot_tracks.total_bounds
    span_x = max(max_x - min_x, 100.0)
    span_y = max(max_y - min_y, 100.0)
    min_x -= span_x * 0.05
    max_x += span_x * 0.05
    min_y -= span_y * 0.05
    max_y += span_y * 0.05

    figure, axis = plt.subplots(
        figsize=(width_inches, height_inches),
        facecolor="#f7f5f0",
    )
    try:
        axis.set_facecolor("#f7f5f0")
        axis.set_xlim(min_x, max_x)
        axis.set_ylim(min_y, max_y)
        axis.set_aspect("equal")

        if basemap:
            import contextily as ctx

            try:
                ctx.add_basemap(
                    axis,
                    source=ctx.providers.OpenTopoMap,
                    crs=WEB_MERCATOR,
                    attribution=False,
                    zorder=0,
                )
            except Exception as error:
                raise RuntimeError(
                    f"Could not load the topo basemap: {error}. "
                    "Use --no-basemap for an offline map."
                ) from error

        overlay_frame: gpd.GeoDataFrame | None = None
        if overlay is not None:
            if overlay.empty:
                raise ValueError("The overlay has no features")
            if overlay.crs is None:
                raise ValueError("Overlay has no coordinate reference system")
            overlay_frame = overlay.to_crs(WEB_MERCATOR)
            line_mask = overlay_frame.geom_type.isin(["LineString", "MultiLineString"])
            polygon_mask = overlay_frame.geom_type.isin(["Polygon", "MultiPolygon"])
            point_mask = overlay_frame.geom_type.isin(["Point", "MultiPoint"])
            if line_mask.any():
                overlay_frame.loc[line_mask].plot(
                    ax=axis,
                    color="#0000ff",
                    linewidth=0.8,
                    alpha=0.75,
                    zorder=1,
                )
            if polygon_mask.any():
                overlay_frame.loc[polygon_mask].plot(
                    ax=axis,
                    facecolor="none",
                    edgecolor="#0000ff",
                    linewidth=0.8,
                    alpha=0.75,
                    zorder=1,
                )
            if point_mask.any():
                overlay_frame.loc[point_mask].plot(
                    ax=axis,
                    color="#0000ff",
                    markersize=10,
                    alpha=0.75,
                    zorder=1,
                )
            if overlay_labels:
                for row in overlay_frame.itertuples(index=False):
                    title = getattr(row, "title", None)
                    geometry = getattr(row, "geometry", None)
                    if (
                        not isinstance(title, str)
                        or not title
                        or not isinstance(geometry, BaseGeometry)
                    ):
                        continue
                    label_point = (
                        geometry if isinstance(geometry, Point) else geometry.representative_point()
                    )
                    axis.text(
                        label_point.x,
                        label_point.y,
                        title,
                        fontsize=7,
                        color="#0000cc",
                        ha="center",
                        va="center",
                        zorder=5,
                    )

        if density:
            import datashader as ds
            import datashader.transfer_functions as tf
            import spatialpandas as sp

            plot_height = max(
                64,
                min(2000, int(density_width * (max_y - min_y) / (max_x - min_x))),
            )
            canvas = ds.Canvas(
                plot_width=density_width,
                plot_height=plot_height,
                x_range=(min_x, max_x),
                y_range=(min_y, max_y),
            )
            spatial_tracks = sp.GeoDataFrame(plot_tracks)
            aggregate = canvas.line(
                spatial_tracks,
                geometry="geometry",
                agg=ds.count(),
            )
            shaded = tf.shade(aggregate, cmap=DENSITY_COLORS, how="eq_hist", min_alpha=40)
            axis.imshow(
                shaded.to_pil(),
                extent=(min_x, max_x, min_y, max_y),
                origin="upper",
                interpolation="bilinear",
                alpha=density_opacity,
                zorder=2,
            )

        plot_tracks.plot(
            ax=axis,
            color="#000000" if overlay is not None else "#1f77b4",
            linewidth=2.0 if overlay is not None else 0.8,
            alpha=track_alpha if density else max(track_alpha, 0.7),
            zorder=3,
        )
        if arrow_spacing_m is not None and not plot_tracks.empty:
            _add_direction_arrows(
                axis,
                plot_tracks.geometry.iloc[0],
                arrow_spacing_m,
            )
        if title:
            axis.set_title(title, fontsize=14, pad=12)
        if basemap:
            axis.text(
                0.01,
                0.01,
                "Basemap: OpenTopoMap / OpenStreetMap contributors",
                transform=axis.transAxes,
                fontsize=7,
                color="#333333",
                bbox={"facecolor": "white", "alpha": 0.7, "edgecolor": "none"},
                zorder=4,
            )
        axis.set_axis_off()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        figure.savefig(
            output_path,
            dpi=dpi,
            bbox_inches="tight",
            pad_inches=0.1,
            facecolor=figure.get_facecolor(),
        )
    finally:
        plt.close(figure)

    return MapRender(
        output_path=output_path,
        track_count=len(plot_tracks),
        density=density,
        basemap=basemap,
        overlay_count=len(overlay_frame) if overlay_frame is not None else 0,
    )


def _arrow_positions(length: float, spacing_m: float) -> list[float]:
    """Return distances along a line for direction arrowheads."""
    if length <= 0 or spacing_m <= 0:
        return []
    positions: list[float] = []
    current = spacing_m
    while current < length:
        positions.append(current)
        current += spacing_m
    if not positions:
        return [length]
    if length - positions[-1] <= spacing_m * 0.25:
        positions[-1] = length
    else:
        positions.append(length)
    return positions


def _add_direction_arrows(
    axis: Any,
    geometry: BaseGeometry,
    spacing_m: float,
) -> None:
    """Draw arrowheads along a track at a regular spacing."""
    if isinstance(geometry, MultiLineString):
        lines = list(geometry.geoms)
    elif isinstance(geometry, LineString):
        lines = [geometry]
    else:
        return

    for line in lines:
        for position in _arrow_positions(line.length, spacing_m):
            end = line.interpolate(position)
            start = line.interpolate(max(0.0, position - min(100.0, spacing_m / 2)))
            if start.distance(end) < 1.0:
                continue
            axis.annotate(
                "",
                xy=(end.x, end.y),
                xytext=(start.x, start.y),
                arrowprops={
                    "arrowstyle": "-|>",
                    "color": "#000000",
                    "lw": 2.0,
                    "mutation_scale": 18,
                },
                zorder=6,
            )
