"""Tests for Strava API pagination, authentication headers, and errors."""

import httpx
import pytest

from ski_track_vault.client import (
    ACTIVITY_STREAM_KEYS,
    API_BASE_URL,
    StravaAPIError,
    StravaClient,
    StravaError,
    StravaRateLimitError,
)


def test_iter_activities_sends_bearer_token_and_paginates() -> None:
    requested_pages: list[int] = []
    authorization_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        authorization_headers.append(request.headers.get("Authorization"))
        page = int(request.url.params["page"])
        requested_pages.append(page)
        if page == 1:
            return httpx.Response(200, json=[{"id": 1}])
        return httpx.Response(200, json=[])

    with httpx.Client(
        base_url=API_BASE_URL,
        transport=httpx.MockTransport(handler),
    ) as http_client:
        client = StravaClient("secret-token", http_client=http_client)
        activities = list(client.iter_activities(per_page=1))

    assert activities == [{"id": 1}]
    assert requested_pages == [1, 2]
    assert authorization_headers == ["Bearer secret-token", "Bearer secret-token"]


def test_get_activity_streams_requests_all_keys_by_type() -> None:
    captured_params: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_params.update(request.url.params)
        return httpx.Response(200, json={"latlng": {"data": [[47.0, -121.5]]}})

    with httpx.Client(
        base_url=API_BASE_URL,
        transport=httpx.MockTransport(handler),
    ) as http_client:
        client = StravaClient("token", http_client=http_client)
        streams = client.get_activity_streams(123)

    assert streams["latlng"]["data"] == [[47.0, -121.5]]
    assert captured_params["key_by_type"] == "true"
    assert captured_params["keys"].split(",") == list(ACTIVITY_STREAM_KEYS)


def test_rate_limit_error_exposes_usage_and_retry_after() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={
                "Retry-After": "120",
                "X-ReadRateLimit-Usage": "100,1000",
            },
            json={"message": "Rate Limit Exceeded"},
        )

    with httpx.Client(
        base_url=API_BASE_URL,
        transport=httpx.MockTransport(handler),
    ) as http_client:
        client = StravaClient("token", http_client=http_client)
        with pytest.raises(StravaRateLimitError) as error:
            list(client.iter_activities())

    assert error.value.retry_after == 120
    assert error.value.rate_limits["X-ReadRateLimit-Usage"] == "100,1000"


def test_api_error_includes_strava_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Record Not Found"})

    with httpx.Client(
        base_url=API_BASE_URL,
        transport=httpx.MockTransport(handler),
    ) as http_client:
        client = StravaClient("token", http_client=http_client)
        with pytest.raises(StravaAPIError, match="Record Not Found"):
            client.get_activity(999)


def test_server_error_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(500, json={"message": "Temporary"})
        return httpx.Response(200, json={"id": 1})

    monkeypatch.setattr("ski_track_vault.client.time.sleep", sleeps.append)
    with httpx.Client(
        base_url=API_BASE_URL,
        transport=httpx.MockTransport(handler),
    ) as http_client:
        client = StravaClient("token", http_client=http_client)
        assert client.get_activity(1) == {"id": 1}

    assert calls == 2
    assert sleeps == [0.5]


def test_non_object_activity_response_is_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    with httpx.Client(
        base_url=API_BASE_URL,
        transport=httpx.MockTransport(handler),
    ) as http_client:
        client = StravaClient("token", http_client=http_client)
        with pytest.raises(StravaError, match="not an object"):
            client.get_activity(1)


def test_non_array_activity_list_is_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    with httpx.Client(
        base_url=API_BASE_URL,
        transport=httpx.MockTransport(handler),
    ) as http_client:
        client = StravaClient("token", http_client=http_client)
        with pytest.raises(StravaError, match="not an array"):
            _consume(client)


def test_transport_errors_become_strava_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    with httpx.Client(
        base_url=API_BASE_URL,
        transport=httpx.MockTransport(handler),
    ) as http_client:
        client = StravaClient("token", http_client=http_client, max_retries=0)
        with pytest.raises(StravaError, match="Could not reach"):
            client.get_activity(1)


def _consume(client: StravaClient) -> None:
    """Consume the activity iterator so its validation executes."""
    list(client.iter_activities())
