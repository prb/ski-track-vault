"""Tests for Strava OAuth URL construction and token handling."""

import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from ski_track_vault.auth import (
    build_authorization_url,
    exchange_code,
    get_access_token,
    load_tokens,
    save_tokens,
)
from ski_track_vault.models import TokenSet


def test_authorization_url_requests_read_all_and_state() -> None:
    url = build_authorization_url(
        "12345",
        "http://127.0.0.1:8765/callback",
        "random-state",
    )
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)

    assert parsed.scheme == "https"
    assert parsed.netloc == "www.strava.com"
    assert parsed.path == "/oauth/authorize"
    assert query["client_id"] == ["12345"]
    assert query["redirect_uri"] == ["http://127.0.0.1:8765/callback"]
    assert query["response_type"] == ["code"]
    assert query["scope"] == ["activity:read_all"]
    assert query["state"] == ["random-state"]


def test_exchange_code_computes_expiration_from_expires_in() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode())
        assert body["grant_type"] == ["authorization_code"]
        assert body["code"] == ["short-lived-code"]
        return httpx.Response(
            200,
            json={
                "access_token": "access",
                "refresh_token": "refresh",
                "expires_in": 3600,
                "token_type": "Bearer",
                "athlete": {"id": 1, "firstname": "Test"},
            },
        )

    before = int(time.time())
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        tokens = exchange_code("client", "secret", "short-lived-code", http_client=http_client)
    after = int(time.time())

    assert tokens.access_token == "access"
    assert tokens.refresh_token == "refresh"
    assert before + 3600 <= tokens.expires_at <= after + 3600


def test_token_file_round_trip_uses_owner_only_permissions(tmp_path: Path) -> None:
    path = tmp_path / "tokens.json"
    tokens = TokenSet(
        access_token="access",
        refresh_token="refresh",
        expires_at=int(time.time()) + 3600,
        athlete={"id": 1},
    )

    save_tokens(tokens, path)
    loaded = load_tokens(path)

    assert loaded == tokens
    assert path.stat().st_mode & 0o777 == 0o600


def test_expired_access_token_is_refreshed_and_rotation_is_saved(tmp_path: Path) -> None:
    path = tmp_path / "tokens.json"
    save_tokens(
        TokenSet(
            access_token="expired",
            refresh_token="old-refresh",
            expires_at=int(time.time()) - 10,
        ),
        path,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode())
        assert body["grant_type"] == ["refresh_token"]
        assert body["refresh_token"] == ["old-refresh"]
        return httpx.Response(
            200,
            json={
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_at": int(time.time()) + 3600,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        access_token = get_access_token(
            "client",
            "secret",
            path,
            http_client=http_client,
        )

    assert access_token == "new-access"
    saved = load_tokens(path)
    assert saved.refresh_token == "new-refresh"


def test_oauth_callback_accepts_root_path_and_empty_query() -> None:
    import http.client
    import threading

    from ski_track_vault.auth import _CallbackHTTPServer, _OAuthCallbackHandler

    server = _CallbackHTTPServer(("127.0.0.1", 0), _OAuthCallbackHandler)
    server.expected_path = "/"
    server.result = None
    port = server.server_address[1]
    thread = threading.Thread(target=server.handle_request)
    thread.start()

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    connection.request("GET", "/")
    response = connection.getresponse()
    response.read()
    connection.close()
    thread.join(timeout=2)
    server.server_close()

    assert response.status == 200
    assert server.result == {}
    assert not thread.is_alive()
