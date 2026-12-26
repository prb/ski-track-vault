"""Pydantic models for the parts of Strava responses worth indexing."""

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class TokenSet(BaseModel):
    """OAuth tokens returned by Strava, including rotated refresh tokens."""

    model_config = ConfigDict(extra="allow")

    access_token: str = Field(repr=False)
    refresh_token: str = Field(repr=False)
    expires_at: int
    token_type: str = "Bearer"
    scope: str | None = None
    athlete: dict[str, Any] | None = None

    def expires_within(self, seconds: int) -> bool:
        """Return whether the access token needs refreshing within seconds."""
        return self.expires_at <= datetime.now(UTC).timestamp() + seconds


class ActivityMetadata(BaseModel):
    """A stable, flattened index record; the complete response stays in activity.json."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: int
    name: str
    sport_type: str | None = None
    activity_type: str | None = Field(default=None, alias="type")
    start_date: datetime | None = None
    start_date_local: datetime | None = None
    timezone: str | None = None
    description: str | None = None
    distance_m: float | None = Field(default=None, alias="distance")
    moving_time_s: int | None = Field(default=None, alias="moving_time")
    elapsed_time_s: int | None = Field(default=None, alias="elapsed_time")
    total_elevation_gain_m: float | None = Field(
        default=None,
        alias="total_elevation_gain",
    )
    elevation_high_m: float | None = Field(default=None, alias="elev_high")
    elevation_low_m: float | None = Field(default=None, alias="elev_low")
    average_speed_mps: float | None = Field(default=None, alias="average_speed")
    max_speed_mps: float | None = Field(default=None, alias="max_speed")
    start_latlng: tuple[float, float] | None = None
    end_latlng: tuple[float, float] | None = None
    private: bool | None = None
    visibility: str | None = None
    device_name: str | None = None
    external_id: str | None = None
    gear_id: str | None = None
    source_url: str
    links: list[str] = Field(default_factory=list)
    activity_path: str
    streams_path: str | None = None
    gpx_path: str | None = None

    @classmethod
    def from_activity(
        cls,
        activity: dict[str, Any],
        *,
        source_url: str,
        links: list[str],
        activity_path: str,
        streams_path: str | None,
        gpx_path: str | None,
    ) -> ActivityMetadata:
        """Build an index record without discarding the full raw activity."""
        return cls.model_validate(
            {
                **activity,
                "source_url": source_url,
                "links": links,
                "activity_path": activity_path,
                "streams_path": streams_path,
                "gpx_path": gpx_path,
            }
        )
