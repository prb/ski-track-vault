"""Command-line interface for Strava downloads and GeoJSON summaries."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from ski_track_vault.auth import authorize, get_access_token
from ski_track_vault.client import StravaClient, StravaError, StravaRateLimitError
from ski_track_vault.geo import AreaSummary, summarize_area_directory
from ski_track_vault.settings import Settings
from ski_track_vault.sync import sync_activities

app = typer.Typer(
    help="Explore Strava backcountry ski tracks and GeoJSON run lists.",
    no_args_is_help=True,
    add_completion=False,
)
strava_app = typer.Typer(help="Download Strava activity data.", no_args_is_help=True)
areas_app = typer.Typer(help="Inspect GeoJSON run lists.", no_args_is_help=True)
app.add_typer(strava_app, name="strava")
app.add_typer(areas_app, name="areas")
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


if __name__ == "__main__":
    app()
