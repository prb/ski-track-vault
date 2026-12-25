"""Strava OAuth 2.0 helpers for a single local athlete."""

import html
import json
import os
import secrets
import tempfile
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from ski_track_vault.models import TokenSet

AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
TOKEN_URL = "https://www.strava.com/oauth/token"
REQUIRED_SCOPE = "activity:read_all"


def build_authorization_url(client_id: str, redirect_uri: str, state: str) -> str:
    """Build the browser URL that requests read access to all activities."""
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "approval_prompt": "auto",
        "scope": REQUIRED_SCOPE,
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def _token_from_response(payload: dict[str, object]) -> TokenSet:
    if "expires_at" not in payload and "expires_in" in payload:
        payload = {
            **payload,
            "expires_at": int(time.time()) + int(str(payload["expires_in"])),
        }
    return TokenSet.model_validate(payload)


def _post_for_token(
    data: dict[str, str],
    *,
    http_client: httpx.Client | None = None,
) -> TokenSet:
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=30)
    try:
        response = client.post(TOKEN_URL, data=data)
        if response.is_error:
            raise RuntimeError(
                f"Strava token request failed ({response.status_code}): {response.text}"
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Strava token endpoint returned a non-object response")
        return _token_from_response(payload)
    except httpx.TransportError as error:
        raise RuntimeError("Could not reach the Strava token endpoint") from error
    finally:
        if owns_client:
            client.close()


def exchange_code(
    client_id: str,
    client_secret: str,
    code: str,
    *,
    http_client: httpx.Client | None = None,
) -> TokenSet:
    """Exchange a short-lived authorization code for refreshable tokens."""
    return _post_for_token(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
        },
        http_client=http_client,
    )


def refresh_tokens(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    *,
    http_client: httpx.Client | None = None,
) -> TokenSet:
    """Refresh an access token and retain Strava's rotated refresh token."""
    return _post_for_token(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        http_client=http_client,
    )


def save_tokens(tokens: TokenSet, path: Path) -> None:
    """Atomically write tokens with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        text=True,
    )
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(tokens.model_dump_json(indent=2))
            file.write("\n")
        os.replace(temporary_path, path)
        path.chmod(0o600)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def load_tokens(path: Path) -> TokenSet:
    """Load a token file created by save_tokens."""
    with path.open(encoding="utf-8") as file:
        payload = json.load(file)
    return TokenSet.model_validate(payload)


def get_access_token(
    client_id: str,
    client_secret: str,
    token_path: Path,
    *,
    http_client: httpx.Client | None = None,
) -> str:
    """Load tokens, refresh them if needed, and return a usable access token."""
    if not token_path.exists():
        raise FileNotFoundError(
            f"No Strava token file at {token_path}. Run 'ski-vault strava auth' first."
        )
    tokens = load_tokens(token_path)
    if tokens.expires_within(300):
        tokens = refresh_tokens(
            client_id,
            client_secret,
            tokens.refresh_token,
            http_client=http_client,
        )
        save_tokens(tokens, token_path)
    return tokens.access_token


class _CallbackHTTPServer(HTTPServer):
    """HTTP server that carries the path expected from the OAuth redirect."""

    expected_path: str


class _OAuthCallbackHandler(BaseHTTPRequestHandler):
    """Capture the OAuth redirect query without rendering untrusted values."""

    server: _CallbackHTTPServer
    result: ClassVar[dict[str, list[str]]] = {}

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path != self.server.expected_path:
            self.send_error(404)
            return
        type(self).result = parse_qs(parsed.query)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        message = "Strava authorization received. You can close this window."
        self.wfile.write(
            (
                f"<!doctype html><title>Strava authorization</title><p>{html.escape(message)}</p>"
            ).encode()
        )

    def log_message(self, format: str, *args: object) -> None:
        """Keep OAuth query strings out of command output."""


def wait_for_oauth_callback(
    redirect_uri: str,
    expected_state: str,
    *,
    timeout_seconds: int = 300,
) -> tuple[str, str]:
    """Wait for Strava's loopback redirect and return (code, granted_scope)."""
    parsed = urlsplit(redirect_uri)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError("The OAuth redirect URI must use a loopback HTTP address")
    if parsed.port is None:
        raise ValueError("The OAuth redirect URI must include an explicit port")

    _OAuthCallbackHandler.result = {}
    server = _CallbackHTTPServer((parsed.hostname, parsed.port), _OAuthCallbackHandler)
    server.expected_path = parsed.path
    server.timeout = 1
    deadline = time.monotonic() + timeout_seconds
    try:
        while not _OAuthCallbackHandler.result and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if not _OAuthCallbackHandler.result:
        raise TimeoutError("Timed out waiting for the Strava authorization redirect")

    query = _OAuthCallbackHandler.result
    if query.get("state", [None])[0] != expected_state:
        raise RuntimeError("Strava OAuth state did not match; restart authorization")
    if "error" in query:
        raise RuntimeError(f"Strava authorization failed: {query['error'][0]}")
    code = query.get("code", [None])[0]
    scope = query.get("scope", [""])[0]
    if not code:
        raise RuntimeError("Strava redirect did not include an authorization code")
    granted_scopes = set(scope.replace(",", " ").split())
    if REQUIRED_SCOPE not in granted_scopes:
        raise RuntimeError(
            f"Strava did not grant {REQUIRED_SCOPE}; private activities cannot be downloaded"
        )
    return code, scope


def authorize(
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    token_path: Path,
    *,
    open_browser: bool = True,
) -> TokenSet:
    """Run the local OAuth flow and save the resulting tokens."""
    state = secrets.token_urlsafe(32)
    authorization_url = build_authorization_url(client_id, redirect_uri, state)
    print(f"Open this URL to authorize Strava access:\n{authorization_url}")
    if open_browser:
        webbrowser.open(authorization_url)
    code, _scope = wait_for_oauth_callback(redirect_uri, state)
    tokens = exchange_code(client_id, client_secret, code)
    save_tokens(tokens, token_path)
    return tokens
