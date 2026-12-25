"""A small, rate-limit-aware client for the Strava v3 API."""

import time
from collections.abc import Iterator, Mapping
from typing import Any

import httpx

API_BASE_URL = "https://www.strava.com/api/v3"
ACTIVITY_STREAM_KEYS = (
    "time",
    "latlng",
    "altitude",
    "distance",
    "velocity_smooth",
    "heartrate",
    "cadence",
    "watts",
    "temp",
    "moving",
    "grade_smooth",
)


class StravaError(RuntimeError):
    """Base class for Strava API failures."""


class StravaAPIError(StravaError):
    """An unsuccessful Strava API response."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        rate_limits: Mapping[str, str] | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(f"Strava API error {status_code}: {message}")
        self.status_code = status_code
        self.rate_limits = dict(rate_limits or {})
        self.retry_after = retry_after


class StravaRateLimitError(StravaAPIError):
    """A rate-limited response that should not be retried immediately."""


class StravaClient:
    """Read activities and streams for the authenticated athlete."""

    def __init__(
        self,
        access_token: str,
        *,
        http_client: httpx.Client | None = None,
        max_retries: int = 3,
        max_retry_wait_seconds: int = 60,
    ) -> None:
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(base_url=API_BASE_URL, timeout=30)
        self._access_token = access_token
        self._max_retries = max_retries
        self._max_retry_wait_seconds = max_retry_wait_seconds
        self.rate_limits: dict[str, str] = {}

    def __enter__(self) -> StravaClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP client when this object created it."""
        if self._owns_client:
            self._client.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int | float] | None = None,
    ) -> Any:
        headers = {"Authorization": f"Bearer {self._access_token}"}
        for attempt in range(self._max_retries + 1):
            try:
                response = self._client.request(
                    method,
                    path,
                    params=params,
                    headers=headers,
                )
            except httpx.TransportError as error:
                if attempt >= self._max_retries:
                    raise StravaError("Could not reach the Strava API") from error
                time.sleep(min(2**attempt * 0.5, 5))
                continue

            self._capture_rate_limits(response)
            if response.status_code == 429:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                if (
                    retry_after is not None
                    and retry_after <= self._max_retry_wait_seconds
                    and attempt < self._max_retries
                ):
                    time.sleep(retry_after)
                    continue
                raise StravaRateLimitError(
                    429,
                    _error_message(response),
                    rate_limits=self.rate_limits,
                    retry_after=retry_after,
                )
            if response.status_code >= 500 and attempt < self._max_retries:
                time.sleep(min(2**attempt * 0.5, 5))
                continue
            if response.is_error:
                raise StravaAPIError(
                    response.status_code,
                    _error_message(response),
                    rate_limits=self.rate_limits,
                )
            return response.json()
        raise AssertionError("retry loop exited unexpectedly")

    def _capture_rate_limits(self, response: httpx.Response) -> None:
        for header in (
            "X-RateLimit-Limit",
            "X-RateLimit-Usage",
            "X-ReadRateLimit-Limit",
            "X-ReadRateLimit-Usage",
        ):
            value = response.headers.get(header)
            if value is not None:
                self.rate_limits[header] = value

    def iter_activities(
        self,
        *,
        before: int | None = None,
        after: int | None = None,
        per_page: int = 200,
    ) -> Iterator[dict[str, Any]]:
        """Yield summary activities, following Strava's page-based pagination."""
        page = 1
        while True:
            params: dict[str, str | int | float] = {
                "page": page,
                "per_page": per_page,
            }
            if before is not None:
                params["before"] = before
            if after is not None:
                params["after"] = after
            payload = self._request("GET", "/athlete/activities", params=params)
            if not isinstance(payload, list):
                raise StravaError("Activity list response was not an array")
            yield from payload
            if len(payload) < per_page:
                return
            page += 1

    def get_activity(self, activity_id: int) -> dict[str, Any]:
        """Fetch the detailed activity, including its narrative description."""
        payload = self._request("GET", f"/activities/{activity_id}")
        if not isinstance(payload, dict):
            raise StravaError(f"Activity {activity_id} response was not an object")
        return payload

    def get_activity_streams(self, activity_id: int) -> dict[str, Any]:
        """Fetch all useful streams keyed by stream type."""
        payload = self._request(
            "GET",
            f"/activities/{activity_id}/streams",
            params={
                "keys": ",".join(ACTIVITY_STREAM_KEYS),
                "key_by_type": "true",
            },
        )
        if not isinstance(payload, dict):
            raise StravaError(f"Activity {activity_id} streams response was not an object")
        return payload


def _parse_retry_after(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return max(0, int(value))
    except ValueError:
        return None


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str):
            return message
    return response.text[:500]
