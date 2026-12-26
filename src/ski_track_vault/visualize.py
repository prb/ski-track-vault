"""Static maps of outings, with optional topo basemaps and density shading."""

from dataclasses import dataclass
from pathlib import Path

import geopandas as gpd

from ski_track_vault.classification import (
    DEFAULT_BUFFER_FEET,
    DEFAULT_REGION_BY_SOURCE,
    TARGET_CRS,
    classify_area_visits,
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
            color="#1f77b4",
            linewidth=0.8,
            alpha=track_alpha if density else max(track_alpha, 0.7),
            zorder=3,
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
    )
