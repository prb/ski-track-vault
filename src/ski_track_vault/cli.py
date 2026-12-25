"""Command-line interface for Strava downloads and GeoJSON summaries."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import duckdb
import typer
from rich.console import Console
from rich.table import Table

from ski_track_vault.auth import authorize, get_access_token
from ski_track_vault.client import StravaClient, StravaError, StravaRateLimitError
from ski_track_vault.geo import AreaSummary, summarize_area_directory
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
app.add_typer(strava_app, name="strava")
app.add_typer(areas_app, name="areas")
app.add_typer(storage_app, name="storage")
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
        Path,
        typer.Option("--input-dir", help="Directory containing GeoJSON files."),
    ] = Path("data/areas"),
    output: Annotated[
        Path,
        typer.Option("--output", help="Path for the combined JSON report."),
    ] = Path("scratch/area_summary.json"),
) -> None:
    """Validate and summarize GeoJSON run lists without modifying them."""
    try:
        summaries = summarize_area_directory(input_dir, output)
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
