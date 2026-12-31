"""Command-line interface for Strava downloads and GeoJSON summaries."""

import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import duckdb
import typer
from rich.console import Console
from rich.table import Table

from ski_track_vault.auth import authorize, get_access_token
from ski_track_vault.caltopo import (
    CALTOPO_ACTIVATION_URL,
    CalTopoError,
    activate_with_code,
    load_credentials,
    save_credentials,
    sync_area_maps,
)
from ski_track_vault.classification import (
    DEFAULT_BUFFER_FEET,
    FEET_TO_METERS,
    METERS_TO_FEET,
    classify_area_visits,
    classify_tracks,
    write_area_visits_report,
    write_classification_report,
)
from ski_track_vault.client import StravaClient, StravaError, StravaRateLimitError
from ski_track_vault.geo import AreaSummary, summarize_area_directory
from ski_track_vault.report import build_outing_report, write_outing_report
from ski_track_vault.settings import Settings
from ski_track_vault.storage import build_storage
from ski_track_vault.sync import sync_activities

app = typer.Typer(
    help="Explore Strava backcountry ski tracks and GeoJSON run lists.",
    no_args_is_help=True,
    add_completion=False,
)
strava_app = typer.Typer(help="Download Strava activity data.", no_args_is_help=True)
areas_app = typer.Typer(help="Inspect GeoJSON run lists.", no_args_is_help=True)
storage_app = typer.Typer(help="Build the local DuckDB store.", no_args_is_help=True)
tracks_app = typer.Typer(help="Classify tracks against run lists.", no_args_is_help=True)
caltopo_app = typer.Typer(help="CalTopo authentication and map data.", no_args_is_help=True)
app.add_typer(strava_app, name="strava")
app.add_typer(areas_app, name="areas")
app.add_typer(storage_app, name="storage")
app.add_typer(tracks_app, name="tracks")
app.add_typer(caltopo_app, name="caltopo")
console = Console()


@strava_app.command("auth")
def auth_command(
    token_path: Annotated[
        Path | None,
        typer.Option("--token-path", help="Where to store OAuth tokens."),
    ] = None,
    no_browser: Annotated[
        bool,
        typer.Option("--no-browser", help="Print the authorization URL without opening it."),
    ] = False,
) -> None:
    """Authorize access to the configured Strava athlete account."""
    settings = Settings()
    try:
        client_id, client_secret = settings.require_client_credentials()
        tokens = authorize(
            client_id,
            client_secret,
            settings.strava_redirect_uri,
            token_path or settings.strava_token_path,
            open_browser=not no_browser,
        )
    except (OSError, RuntimeError, TimeoutError, ValueError) as error:
        console.print(f"Authorization failed: {error}", style="red")
        raise typer.Exit(1) from error
    athlete_name = ""
    if tokens.athlete:
        first = tokens.athlete.get("firstname", "")
        last = tokens.athlete.get("lastname", "")
        athlete_name = f" for {first} {last}".rstrip()
    console.print(f"Strava authorization saved{athlete_name}.", style="green")


@strava_app.command("sync")
def sync_command(
    output_dir: Annotated[
        Path | None,
        typer.Option("--output-dir", help="Directory for raw JSON and GPX files."),
    ] = None,
    after: Annotated[
        datetime | None,
        typer.Option("--after", formats=["%Y-%m-%d"], help="Only activities after this date."),
    ] = None,
    before: Annotated[
        datetime | None,
        typer.Option(
            "--before",
            formats=["%Y-%m-%d"],
            help="Only activities before this date.",
        ),
    ] = None,
    sport_type: Annotated[
        list[str] | None,
        typer.Option(
            "--sport-type",
            help="Strava sport type to include; repeat for multiple types.",
        ),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, help="Stop after this many matching activities."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Re-download activities that already exist."),
    ] = False,
) -> None:
    """Download BackcountrySki activity metadata, streams, and GPX tracks."""
    settings = Settings()
    destination = output_dir or settings.strava_output_dir
    try:
        client_id, client_secret = settings.require_client_credentials()
        access_token = get_access_token(
            client_id,
            client_secret,
            settings.strava_token_path,
        )
        with StravaClient(access_token) as client:
            report = sync_activities(
                client,
                destination,
                sport_types=tuple(sport_type or ["BackcountrySki"]),
                before=_epoch(before),
                after=_epoch(after),
                limit=limit,
                force=force,
            )
    except StravaRateLimitError as error:
        console.print(str(error), style="yellow")
        if error.rate_limits:
            console.print(error.rate_limits)
        console.print("Completed activities are saved. Rerun after the rate-limit window resets.")
        raise typer.Exit(2) from error
    except (OSError, StravaError, ValueError) as error:
        console.print(f"Sync failed: {error}", style="red")
        raise typer.Exit(1) from error

    console.print(
        f"Matched {report.matched}; downloaded {report.downloaded}; "
        f"skipped {report.skipped}; without GPS {report.without_gps}."
    )
    console.print(f"Output: {report.output_dir}")
    if report.rate_limits:
        console.print(f"Rate limits: {report.rate_limits}")


@areas_app.command("summarize")
def areas_summarize_command(
    input_dir: Annotated[
        Path | None,
        typer.Option("--input-dir", help="Directory containing GeoJSON files."),
    ] = None,
    output: Annotated[
        Path,
        typer.Option("--output", help="Path for the combined JSON report."),
    ] = Path("scratch/area_summary.json"),
) -> None:
    """Validate and summarize GeoJSON run lists without modifying them."""
    settings = Settings()
    try:
        summaries = summarize_area_directory(input_dir or settings.areas_dir, output)
    except (OSError, ValueError) as error:
        console.print(f"Area summary failed: {error}", style="red")
        raise typer.Exit(1) from error

    table = Table(title="GeoJSON area summary")
    table.add_column("File")
    table.add_column("Features", justify="right")
    table.add_column("Geometries", justify="right")
    table.add_column("Types")
    table.add_column("Line km", justify="right")
    table.add_column("GeoJSON errors", justify="right")
    table.add_column("Normalized positions", justify="right")
    for summary in summaries:
        table.add_row(*_area_row(summary))
    console.print(table)
    console.print(f"Report: {output}")
    for summary in summaries:
        console.print(
            f"{summary.source_file}: bounds={summary.bounds}; "
            f"invalid geometries={len(summary.invalid_geometry_titles)}; "
            f"null geometries={summary.null_geometry_count}",
            markup=False,
        )


@tracks_app.command("classify")
def tracks_classify_command(
    activity_id: Annotated[
        int | None,
        typer.Option("--activity-id", help="Select one Strava activity ID."),
    ] = None,
    local_date: Annotated[
        datetime | None,
        typer.Option(
            "--local-date",
            formats=["%Y-%m-%d"],
            help="Select activities by Strava local date (YYYY-MM-DD).",
        ),
    ] = None,
    title: Annotated[
        str | None,
        typer.Option(
            "--title",
            help="Select activities by exact, case-insensitive title.",
        ),
    ] = None,
    all_tracks: Annotated[
        bool,
        typer.Option("--all", help="Classify every stored track."),
    ] = False,
    buffer_feet: Annotated[
        float | None,
        typer.Option(
            "--buffer-feet",
            min=0.0,
            help="Match tolerance in feet. Defaults to 200 ft (60.96 m).",
        ),
    ] = None,
    buffer_meters: Annotated[
        float | None,
        typer.Option(
            "--buffer-meters",
            min=0.0,
            help="Match tolerance in meters; overrides --buffer-feet.",
        ),
    ] = None,
    min_run_coverage: Annotated[
        float,
        typer.Option(
            "--min-run-coverage",
            min=0.0,
            max=1.0,
            help="Only report runs covered at least this fraction (0-1).",
        ),
    ] = 0.0,
    direction: Annotated[
        bool,
        typer.Option(
            "--direction/--no-direction",
            help="Split matches into ascent/descent passes using raw GPX.",
        ),
    ] = False,
    limit: Annotated[
        int,
        typer.Option("--limit", min=1, help="Maximum rows to print per track."),
    ] = 25,
    output: Annotated[
        Path,
        typer.Option("--output", help="JSON or CSV report path."),
    ] = Path("scratch/track_classification.json"),
    derived_dir: Annotated[
        Path | None,
        typer.Option("--derived-dir", help="Directory containing derived Parquet tables."),
    ] = None,
    areas_dir: Annotated[
        Path | None,
        typer.Option("--areas-dir", help="Directory containing source GeoJSON run lists."),
    ] = None,
    raw_dir: Annotated[
        Path | None,
        typer.Option(
            "--raw-dir",
            help="Raw Strava archive for direction analysis (defaults to settings).",
        ),
    ] = None,
) -> None:
    """Classify a track against runs and tours in the local run lists."""
    if buffer_feet is not None and buffer_meters is not None:
        console.print("Use only one of --buffer-feet and --buffer-meters.", style="red")
        raise typer.Exit(1)
    if buffer_feet is None and buffer_meters is None:
        buffer_feet = DEFAULT_BUFFER_FEET

    settings = Settings()
    try:
        report = classify_tracks(
            derived_dir or settings.derived_dir,
            areas_dir or settings.areas_dir,
            activity_id=activity_id,
            local_date=local_date.date() if local_date is not None else None,
            title=title,
            all_tracks=all_tracks,
            buffer_feet=buffer_feet if buffer_feet is not None else DEFAULT_BUFFER_FEET,
            buffer_meters=buffer_meters,
            min_run_coverage=min_run_coverage,
            include_direction=direction,
            raw_dir=raw_dir or settings.strava_output_dir,
        )
        write_classification_report(report, output)
    except (OSError, ValueError) as error:
        console.print(f"Track classification failed: {error}", style="red")
        raise typer.Exit(1) from error

    console.print(
        f"Classified {len(report.tracks)} track(s) with a "
        f"{report.buffer_feet:g} ft / {report.buffer_m:g} m buffer."
    )
    if report.skipped_track_count:
        console.print(
            f"Skipped {report.skipped_track_count} track(s) without line geometry.",
            style="yellow",
        )
    for track in report.tracks:
        local_date_text = track.local_date.isoformat() if track.local_date else "unknown date"
        console.print(
            f"{track.track_title} ({track.activity_id}), {local_date_text}: "
            f"{len(track.matches)} matching run(s)."
        )
        table = Table(title=f"{track.track_title} ({track.activity_id})")
        table.add_column("Run")
        if direction:
            table.add_column("Direction")
        table.add_column("Folder / area")
        table.add_column("Source")
        table.add_column("Run coverage", justify="right")
        table.add_column("Track coverage", justify="right")
        table.add_column("Median m", justify="right")
        table.add_column("P95 m", justify="right")
        for match in track.matches[:limit]:
            run_title = match.run_title or f"(untitled feature {match.feature_index})"
            folder = match.folder or "(no folder)"
            row = [run_title]
            if direction:
                row.append(", ".join(match.directions) or "-")
            row.extend(
                [
                    f"{folder} / {match.area}",
                    f"{match.source_file}#{match.feature_index}",
                    f"{match.run_coverage:.1%}",
                    f"{match.track_coverage:.1%}",
                    f"{match.track_to_run_median_m:.1f}",
                    f"{match.track_to_run_p95_m:.1f}",
                ]
            )
            table.add_row(*row)
        if not track.matches:
            table.add_row("No matching runs", *([""] * (len(table.columns) - 1)))
        console.print(table)
        if len(track.matches) > limit:
            console.print(f"Showing {limit} of {len(track.matches)} matches; see {output}.")
    console.print(f"Report: {output}")


@tracks_app.command("areas")
def tracks_areas_command(
    activity_id: Annotated[
        int | None,
        typer.Option("--activity-id", help="Only include this Strava activity ID."),
    ] = None,
    local_date: Annotated[
        datetime | None,
        typer.Option(
            "--local-date",
            formats=["%Y-%m-%d"],
            help="Only include activities on this Strava local date.",
        ),
    ] = None,
    title: Annotated[
        str | None,
        typer.Option(
            "--title",
            help="Only include activities with this exact, case-insensitive title.",
        ),
    ] = None,
    buffer_feet: Annotated[
        float | None,
        typer.Option(
            "--buffer-feet",
            min=0.0,
            help="Match tolerance in feet. Defaults to 200 ft (60.96 m).",
        ),
    ] = None,
    buffer_meters: Annotated[
        float | None,
        typer.Option(
            "--buffer-meters",
            min=0.0,
            help="Match tolerance in meters; overrides --buffer-feet.",
        ),
    ] = None,
    min_run_coverage: Annotated[
        float,
        typer.Option(
            "--min-run-coverage",
            min=0.0,
            max=1.0,
            help="Count a visit only when at least one run is covered this much.",
        ),
    ] = 0.0,
    limit: Annotated[
        int,
        typer.Option("--limit", min=1, help="Maximum area rows to print."),
    ] = 50,
    output: Annotated[
        Path,
        typer.Option("--output", help="JSON or CSV area-visit report path."),
    ] = Path("scratch/track_areas.json"),
    derived_dir: Annotated[
        Path | None,
        typer.Option("--derived-dir", help="Directory containing derived Parquet tables."),
    ] = None,
    areas_dir: Annotated[
        Path | None,
        typer.Option("--areas-dir", help="Directory containing source GeoJSON run lists."),
    ] = None,
) -> None:
    """Total the areas visited by tracks, using GeoJSON folder names.

    Every stored track is included unless a selector is supplied. A track
    counts once per area, no matter how many runs it matches there.
    """
    if buffer_feet is not None and buffer_meters is not None:
        console.print("Use only one of --buffer-feet and --buffer-meters.", style="red")
        raise typer.Exit(1)
    if buffer_feet is None and buffer_meters is None:
        buffer_feet = DEFAULT_BUFFER_FEET

    settings = Settings()
    try:
        report = classify_area_visits(
            derived_dir or settings.derived_dir,
            areas_dir or settings.areas_dir,
            activity_id=activity_id,
            local_date=local_date.date() if local_date is not None else None,
            title=title,
            buffer_feet=buffer_feet if buffer_feet is not None else DEFAULT_BUFFER_FEET,
            buffer_meters=buffer_meters,
            min_run_coverage=min_run_coverage,
        )
        write_area_visits_report(report, output)
    except (OSError, ValueError) as error:
        console.print(f"Area summary failed: {error}", style="red")
        raise typer.Exit(1) from error

    console.print(
        f"{report.total_areas} area(s), {report.total_visits} area visit(s), "
        f"from {report.tracks_with_matches} of {report.track_count} tracks "
        f"with a {report.buffer_feet:g} ft / {report.buffer_m:g} m buffer."
    )
    if report.skipped_track_count:
        console.print(
            f"Skipped {report.skipped_track_count} track(s) without line geometry.",
            style="yellow",
        )
    table = Table(title="Areas visited")
    table.add_column("Area")
    table.add_column("Visits", justify="right")
    table.add_column("Runs", justify="right")
    table.add_column("Source files")
    table.add_column("First visit")
    table.add_column("Last visit")
    for summary in report.areas[:limit]:
        table.add_row(
            summary.area,
            str(summary.visit_count),
            str(summary.run_count),
            "\n".join(summary.source_files),
            summary.first_local_date.isoformat() if summary.first_local_date else "-",
            summary.last_local_date.isoformat() if summary.last_local_date else "-",
        )
    if not report.areas:
        table.add_row("No matching areas", "", "", "", "", "")
    console.print(table)
    if len(report.areas) > limit:
        console.print(f"Showing {limit} of {len(report.areas)} areas; see {output}.")
    console.print(f"Report: {output}")


@tracks_app.command("report")
def tracks_report_command(
    buffer_feet: Annotated[
        float | None,
        typer.Option(
            "--buffer-feet",
            min=0.0,
            help="Match tolerance in feet. Defaults to 200 ft (60.96 m).",
        ),
    ] = None,
    buffer_meters: Annotated[
        float | None,
        typer.Option(
            "--buffer-meters",
            min=0.0,
            help="Match tolerance in meters; overrides --buffer-feet.",
        ),
    ] = None,
    min_run_coverage: Annotated[
        float,
        typer.Option(
            "--min-run-coverage",
            min=0.0,
            max=1.0,
            help="Count an area outing only when at least one run is covered this much.",
        ),
    ] = 0.0,
    output: Annotated[
        Path,
        typer.Option("--output", help="JSON or CSV outing report path."),
    ] = Path("scratch/outing_report.json"),
    derived_dir: Annotated[
        Path | None,
        typer.Option("--derived-dir", help="Directory containing derived Parquet tables."),
    ] = None,
    areas_dir: Annotated[
        Path | None,
        typer.Option("--areas-dir", help="Directory containing source GeoJSON run lists."),
    ] = None,
) -> None:
    """Report outings and vertical gain by local year and broad area."""
    if buffer_feet is not None and buffer_meters is not None:
        console.print("Use only one of --buffer-feet and --buffer-meters.", style="red")
        raise typer.Exit(1)
    if buffer_feet is None and buffer_meters is None:
        buffer_feet = DEFAULT_BUFFER_FEET

    settings = Settings()
    try:
        report = build_outing_report(
            derived_dir or settings.derived_dir,
            areas_dir or settings.areas_dir,
            buffer_feet=buffer_feet if buffer_feet is not None else DEFAULT_BUFFER_FEET,
            buffer_meters=buffer_meters,
            min_run_coverage=min_run_coverage,
        )
        write_outing_report(report, output)
    except (OSError, ValueError) as error:
        console.print(f"Outing report failed: {error}", style="red")
        raise typer.Exit(1) from error

    total_vertical_ft = report.total_vertical_gain_m * METERS_TO_FEET
    console.print(
        f"{report.total_outings} outings, "
        f"{report.total_vertical_gain_m:,.0f} m / {total_vertical_ft:,.0f} ft "
        "of vertical gain."
    )
    table = Table(title="Outings by year")
    table.add_column("Year")
    table.add_column("Outings", justify="right")
    for area in report.areas:
        table.add_column(area.area, justify="right")
    table.add_column("Unmatched", justify="right")
    table.add_column("Vertical m", justify="right")
    table.add_column("Vertical ft", justify="right")
    for year in report.years:
        areas_by_name = {area.area: area for area in year.areas}
        row = [str(year.year), str(year.outing_count)]
        row.extend(
            str(areas_by_name[area.area].outing_count) if area.area in areas_by_name else "0"
            for area in report.areas
        )
        row.extend(
            [
                str(year.unmatched_outing_count),
                f"{year.vertical_gain_m:,.0f}",
                f"{year.vertical_gain_m * METERS_TO_FEET:,.0f}",
            ]
        )
        table.add_row(*row)
    total_row = ["Total", str(report.total_outings)]
    total_row.extend(str(area.outing_count) for area in report.areas)
    total_row.extend(
        [
            str(report.unmatched_outing_count),
            f"{report.total_vertical_gain_m:,.0f}",
            f"{total_vertical_ft:,.0f}",
        ]
    )
    table.add_row(*total_row)
    console.print(table)
    console.print(f"Report: {output}")


@caltopo_app.command("auth")
def caltopo_auth_command(
    credentials_path: Annotated[
        Path | None,
        typer.Option(
            "--credentials-path",
            help="Where to store CalTopo credentials.",
        ),
    ] = None,
    code: Annotated[
        str | None,
        typer.Option(
            "--code",
            help="Activation code from the browser flow; skips the prompt.",
        ),
    ] = None,
    no_browser: Annotated[
        bool,
        typer.Option(
            "--no-browser",
            help="Print the activation URL instead of opening it.",
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Replace an existing credential file."),
    ] = False,
) -> None:
    """Create a personal-account CalTopo API credential."""
    settings = Settings()
    destination = credentials_path or settings.caltopo_credentials_path
    if destination.exists() and not force:
        console.print(
            f"CalTopo credentials already exist at {destination}. Use --force to replace them.",
            style="yellow",
        )
        raise typer.Exit(1)

    if code is None:
        if no_browser:
            console.print(f"Open this URL in your browser:\n{CALTOPO_ACTIVATION_URL}")
        else:
            webbrowser.open(CALTOPO_ACTIVATION_URL)
            console.print(f"Opened {CALTOPO_ACTIVATION_URL}")
        console.print(
            "Sign in, enter a device name, check the box, and click Sync Account. "
            "In browser developer tools, find the finish-activate request and "
            "copy its code query parameter."
        )
        code = typer.prompt("Activation code", hide_input=True)

    try:
        credentials = activate_with_code(code)
        save_credentials(destination, credentials)
    except (OSError, CalTopoError) as error:
        console.print(f"CalTopo authentication failed: {error}", style="red")
        raise typer.Exit(1) from error

    console.print(
        f"CalTopo credentials saved for account {credentials.account_id} to {destination}.",
        style="green",
    )


@areas_app.command("sync")
def areas_sync_command(
    metadata: Annotated[
        Path | None,
        typer.Option(
            "--metadata",
            help="Markdown file containing CalTopo GeoJSON links.",
        ),
    ] = None,
    areas_dir: Annotated[
        Path | None,
        typer.Option("--areas-dir", help="Directory for downloaded GeoJSON files."),
    ] = None,
    credentials_path: Annotated[
        Path | None,
        typer.Option(
            "--credentials-path",
            help="CalTopo credential file; defaults to settings.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Fetch and validate maps without writing GeoJSON files.",
        ),
    ] = False,
) -> None:
    """Download GeoJSON for the CalTopo maps linked from metadata.md."""
    settings = Settings()
    destination = areas_dir or settings.areas_dir
    metadata_path = metadata or (destination / "metadata.md")
    try:
        if credentials_path is not None:
            if not credentials_path.is_file():
                raise FileNotFoundError(
                    f"CalTopo credential file does not exist: {credentials_path}"
                )
            credentials = load_credentials(credentials_path)
        else:
            credentials = settings.caltopo_credentials()
        result = sync_area_maps(
            metadata_path,
            destination,
            credentials,
            dry_run=dry_run,
        )
    except (OSError, ValueError, CalTopoError) as error:
        console.print(f"Area sync failed: {error}", style="red")
        raise typer.Exit(1) from error

    action = "Would update" if dry_run else "Updated"
    console.print(
        f"{action} {len(result.updated)} map(s); "
        f"{len(result.unchanged)} unchanged in {result.output_dir}."
    )
    for filename in result.updated:
        console.print(f"  {filename}")
    if result.updated and not dry_run:
        console.print("Run 'uv run ski-vault storage build' to refresh derived tables.")


@tracks_app.command("visualize")
def tracks_visualize_command(
    area: Annotated[
        str | None,
        typer.Option("--area", help="Broad area to map, such as Crystal or Snoqualmie."),
    ] = None,
    activity_id: Annotated[
        int | None,
        typer.Option(
            "--activity-id",
            help="Map one activity instead of all outings in an area.",
        ),
    ] = None,
    overlay_area: Annotated[
        str | None,
        typer.Option(
            "--overlay-area",
            help="Include run-list elements for a broad area (with --activity-id).",
        ),
    ] = None,
    overlay_file: Annotated[
        list[str] | None,
        typer.Option(
            "--overlay-file",
            help="Include a run-list source file; repeat for multiple files.",
        ),
    ] = None,
    labels: Annotated[
        bool,
        typer.Option(
            "--labels/--no-labels",
            help="Label overlaid run-list features with their titles.",
        ),
    ] = False,
    arrows: Annotated[
        str,
        typer.Option(
            "--arrows",
            help="Direction arrowheads for activity maps: off, sparse, dense.",
        ),
    ] = "sparse",
    overlay_overlap: Annotated[
        float,
        typer.Option(
            "--overlay-overlap",
            min=0.0,
            max=100.0,
            help="Minimum percent of an overlay feature inside the activity corridor.",
        ),
    ] = 10.0,
    year: Annotated[
        int | None,
        typer.Option(
            "--year",
            min=1900,
            max=2100,
            help="Only include outings from this local calendar year.",
        ),
    ] = None,
    output: Annotated[
        Path,
        typer.Option("--output", help="PNG, PDF, or SVG map path."),
    ] = Path("scratch/track_map.png"),
    density: Annotated[
        bool,
        typer.Option(
            "--density/--no-density",
            help="Overlay a Datashader density surface.",
        ),
    ] = True,
    basemap: Annotated[
        bool,
        typer.Option(
            "--basemap/--no-basemap",
            help="Fetch an OpenTopoMap basemap (disable for offline rendering).",
        ),
    ] = True,
    width: Annotated[
        float,
        typer.Option("--width-inches", min=1.0, help="Figure width in inches."),
    ] = 12.0,
    height: Annotated[
        float,
        typer.Option("--height-inches", min=1.0, help="Figure height in inches."),
    ] = 9.0,
    dpi: Annotated[
        int,
        typer.Option("--dpi", min=50, help="Raster resolution for PNG and PDF output."),
    ] = 200,
    density_width: Annotated[
        int,
        typer.Option(
            "--density-width",
            min=64,
            help="Density raster width in pixels.",
        ),
    ] = 1200,
    density_opacity: Annotated[
        float,
        typer.Option(
            "--density-opacity",
            min=0.0,
            max=1.0,
            help="Opacity of the density layer.",
        ),
    ] = 0.8,
    track_alpha: Annotated[
        float,
        typer.Option(
            "--track-alpha",
            min=0.0,
            max=1.0,
            help="Opacity of the track lines.",
        ),
    ] = 0.3,
    buffer_feet: Annotated[
        float | None,
        typer.Option(
            "--buffer-feet",
            min=0.0,
            help="Match tolerance in feet. Defaults to 200 ft (60.96 m).",
        ),
    ] = None,
    buffer_meters: Annotated[
        float | None,
        typer.Option(
            "--buffer-meters",
            min=0.0,
            help="Match tolerance in meters; overrides --buffer-feet.",
        ),
    ] = None,
    min_run_coverage: Annotated[
        float,
        typer.Option(
            "--min-run-coverage",
            min=0.0,
            max=1.0,
            help="Assign an area only when at least one run is covered this much.",
        ),
    ] = 0.0,
    derived_dir: Annotated[
        Path | None,
        typer.Option("--derived-dir", help="Directory containing derived Parquet tables."),
    ] = None,
    areas_dir: Annotated[
        Path | None,
        typer.Option("--areas-dir", help="Directory containing source GeoJSON run lists."),
    ] = None,
) -> None:
    """Render an area's outings as a static map with optional density shading."""
    try:
        from ski_track_vault.visualize import (
            load_activity_track,
            load_area_tracks,
            load_overlay_features,
            render_track_map,
            trim_overlay_to_track,
        )
    except ImportError as error:
        console.print(
            "Visualization dependencies are missing. Run 'uv sync --extra viz'.",
            style="red",
        )
        raise typer.Exit(1) from error

    if activity_id is None:
        if area is None:
            console.print(
                "Use --area for all outings or --activity-id for one outing.",
                style="red",
            )
            raise typer.Exit(1)
        if overlay_area is not None or overlay_file:
            console.print(
                "--overlay-area and --overlay-file require --activity-id.",
                style="red",
            )
            raise typer.Exit(1)
    else:
        if area is not None:
            console.print(
                "--area cannot be combined with --activity-id; use --overlay-area "
                "to choose the run-list elements.",
                style="red",
            )
            raise typer.Exit(1)
        if year is not None:
            console.print(
                "--year cannot be combined with --activity-id.",
                style="red",
            )
            raise typer.Exit(1)
        if overlay_area is None and not overlay_file:
            console.print(
                "Choose --overlay-area or --overlay-file to include run-list elements.",
                style="red",
            )
            raise typer.Exit(1)

    arrow_spacings = {"off": None, "sparse": 1000.0, "dense": 250.0}
    if arrows not in arrow_spacings:
        console.print(
            "--arrows must be one of: off, sparse, dense.",
            style="red",
        )
        raise typer.Exit(1)

    if buffer_feet is not None and buffer_meters is not None:
        console.print("Use only one of --buffer-feet and --buffer-meters.", style="red")
        raise typer.Exit(1)
    if buffer_feet is None and buffer_meters is None:
        buffer_feet = DEFAULT_BUFFER_FEET

    settings = Settings()
    try:
        overlay = None
        if activity_id is not None:
            tracks = load_activity_track(
                derived_dir or settings.derived_dir,
                activity_id,
            )
            overlay = load_overlay_features(
                derived_dir or settings.derived_dir,
                area=overlay_area,
                files=overlay_file,
            )
            buffer_m = (
                buffer_meters
                if buffer_meters is not None
                else (buffer_feet if buffer_feet is not None else DEFAULT_BUFFER_FEET)
                * FEET_TO_METERS
            )
            overlay = trim_overlay_to_track(
                overlay,
                tracks,
                buffer_m=buffer_m,
                overlap_threshold=overlay_overlap / 100.0,
            )
            if overlay.empty:
                raise ValueError("No run-list features overlap the activity at that threshold")
            track_title = str(tracks.iloc[0]["track_title"])
            local_date = tracks.iloc[0]["local_date"]
            title = track_title
            if local_date is not None:
                title = f"{title} · {local_date}"
            title = f"{title} · 1 outing"
        else:
            tracks = load_area_tracks(
                derived_dir or settings.derived_dir,
                areas_dir or settings.areas_dir,
                area or "",
                year=year,
                buffer_feet=buffer_feet if buffer_feet is not None else DEFAULT_BUFFER_FEET,
                buffer_meters=buffer_meters,
                min_run_coverage=min_run_coverage,
            )
            title = f"{area} outings"
            if year is not None:
                title = f"{title} · {year}"
            title = f"{title} · {len(tracks)} outings"
        result = render_track_map(
            tracks,
            output,
            title=title,
            density=density,
            basemap=basemap,
            width_inches=width,
            height_inches=height,
            dpi=dpi,
            density_width=density_width,
            density_opacity=density_opacity,
            track_alpha=track_alpha,
            overlay=overlay,
            overlay_labels=labels,
            arrow_spacing_m=arrow_spacings[arrows] if activity_id is not None else None,
        )
    except (OSError, ValueError, RuntimeError) as error:
        console.print(f"Map rendering failed: {error}", style="red")
        raise typer.Exit(1) from error

    noun = "outing" if result.track_count == 1 else "outings"
    message = (
        f"Rendered {result.track_count} {noun} to {result.output_path} "
        f"(density={'on' if result.density else 'off'}, "
        f"basemap={'on' if result.basemap else 'off'}"
    )
    if result.overlay_count:
        message += f", {result.overlay_count} run-list features"
    console.print(f"{message}).")


def _area_row(summary: AreaSummary) -> tuple[str, str, str, str, str, str, str]:
    geometry_types = ", ".join(f"{name}: {count}" for name, count in summary.geometry_types.items())
    return (
        summary.source_file,
        str(summary.feature_count),
        str(summary.geometry_count),
        geometry_types,
        f"{summary.line_length_km:.1f}",
        str(summary.geojson_error_count),
        str(summary.normalized_position_count),
    )


def _epoch(value: datetime | None) -> int | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp())


@storage_app.command("build")
def storage_build_command(
    raw_dir: Annotated[
        Path | None,
        typer.Option("--raw-dir", help="Immutable Strava archive directory."),
    ] = None,
    areas_dir: Annotated[
        Path | None,
        typer.Option("--areas-dir", help="Source GeoJSON run-list directory."),
    ] = None,
    derived_dir: Annotated[
        Path | None,
        typer.Option("--derived-dir", help="Output directory for GeoParquet tables."),
    ] = None,
    database: Annotated[
        Path | None,
        typer.Option("--database", help="DuckDB database file to create or update."),
    ] = None,
    with_spatial: Annotated[
        bool,
        typer.Option(
            "--spatial/--no-spatial",
            help="Install or load DuckDB's spatial extension.",
        ),
    ] = True,
) -> None:
    """Build GeoParquet tables and a DuckDB database from local source files."""
    settings = Settings()
    try:
        result = build_storage(
            raw_dir or settings.strava_output_dir,
            areas_dir or settings.areas_dir,
            derived_dir or settings.derived_dir,
            database or settings.database_path,
            with_spatial=with_spatial,
        )
    except (OSError, ValueError, duckdb.Error) as error:
        console.print(f"Storage build failed: {error}", style="red")
        raise typer.Exit(1) from error

    console.print(
        f"Built {result.activity_count} activities, {result.track_count} tracks, "
        f"and {result.run_list_feature_count} run-list features."
    )
    console.print(f"GeoParquet: {result.derived_dir}")
    console.print(f"DuckDB: {result.database_path}")


@storage_app.command("info")
def storage_info_command(
    database: Annotated[
        Path | None,
        typer.Option("--database", help="DuckDB database to inspect."),
    ] = None,
) -> None:
    """Show row counts for the local DuckDB views."""
    settings = Settings()
    database_path = database or settings.database_path
    if not database_path.is_file():
        console.print(f"DuckDB database does not exist: {database_path}", style="red")
        raise typer.Exit(1)

    connection = duckdb.connect(str(database_path), read_only=True)
    try:
        table = Table(title=str(database_path))
        table.add_column("View")
        table.add_column("Rows", justify="right")
        for view_name in ("activities", "tracks", "run_lists", "activity_tracks"):
            count = connection.execute(f"SELECT COUNT(*) FROM {view_name}").fetchone()
            if count is None:
                raise ValueError(f"Could not count rows in {view_name}")
            table.add_row(view_name, str(count[0]))
    except (duckdb.Error, ValueError) as error:
        console.print(f"Could not inspect storage: {error}", style="red")
        raise typer.Exit(1) from error
    finally:
        connection.close()
    console.print(table)


if __name__ == "__main__":
    app()
