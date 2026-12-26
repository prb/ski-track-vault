"""CalTopo authentication and GeoJSON map downloads.

Personal CalTopo accounts use the same signed-request scheme as service
accounts, with credentials created through CalTopo's browser-assisted offline
activation flow. The activation flow is not a documented public OAuth API, so
this module keeps the implementation small and isolated.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from ski_track_vault.files import write_json

CALTOPO_BASE_URL = "https://caltopo.com"
CALTOPO_ACTIVATION_URL = f"{CALTOPO_BASE_URL}/app/activate/offline?redirect=localhost"
MAP_PATH_TEMPLATE = "/api/v1/map/{map_id}/since/0"
_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


class CalTopoError(RuntimeError):
    """A CalTopo request or credential operation failed."""


class CalTopoAccessError(CalTopoError):
    """CalTopo denied access to a map."""


@dataclass(frozen=True)
class CalTopoCredentials:
    """Personal-account credentials used to sign CalTopo API requests."""

    account_id: str
    credential_id: str
    key: str = field(repr=False)


@dataclass(frozen=True)
class MapLink:
    """One filename-to-CalTopo-map mapping from metadata.md."""

    filename: str
    map_id: str
    url: str


@dataclass(frozen=True)
class AreaSyncResult:
    """Files changed by one area sync."""

    output_dir: Path
    updated: tuple[str, ...]
    unchanged: tuple[str, ...]
    dry_run: bool


def parse_metadata_links(metadata_path: Path) -> list[MapLink]:
    """Read CalTopo map links from a Markdown metadata file."""
    if not metadata_path.is_file():
        raise FileNotFoundError(f"Metadata file does not exist: {metadata_path}")
    links: list[MapLink] = []
    seen_filenames: set[str] = set()
    for line_number, line in enumerate(
        metadata_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        for match in _MARKDOWN_LINK.finditer(line):
            filename = match.group(1).strip().strip("`").strip()
            url = match.group(2).strip()
            if not filename.endswith(".json"):
                continue
            if Path(filename).name != filename:
                raise ValueError(
                    f"{metadata_path}:{line_number}: filename must not contain a path: {filename}"
                )
            parsed = urlsplit(url)
            path_parts = [part for part in parsed.path.split("/") if part]
            if (
                parsed.hostname not in {"caltopo.com", "www.caltopo.com"}
                or len(path_parts) < 2
                or path_parts[0] != "m"
            ):
                raise ValueError(f"{metadata_path}:{line_number}: not a CalTopo map URL: {url}")
            if filename in seen_filenames:
                raise ValueError(f"Duplicate GeoJSON filename in metadata: {filename}")
            seen_filenames.add(filename)
            links.append(MapLink(filename=filename, map_id=path_parts[1], url=url))
    if not links:
        raise ValueError(f"No CalTopo GeoJSON links found in {metadata_path}")
    return links


def activate_with_code(
    code: str,
    *,
    client: httpx.Client | None = None,
) -> CalTopoCredentials:
    """Exchange a browser activation code for reusable credentials."""
    if not code.strip():
        raise CalTopoError("An activation code is required")
    code = _extract_activation_code(code)
    owned_client = client is None
    http = client or httpx.Client(timeout=30.0)
    try:
        response = _get(
            http,
            f"{CALTOPO_BASE_URL}/api/v1/activate",
            params={"code": code.strip()},
            action="activate the credential",
        )
        payload = _response_json(response, "activate the credential")
    finally:
        if owned_client:
            http.close()

    account_id = _nested_string(payload, "account", "id")
    credential_id = _optional_string(payload.get("code"))
    key = _optional_string(payload.get("key"))
    if account_id is None or credential_id is None or key is None:
        raise CalTopoError("CalTopo activation response did not include credentials")
    return CalTopoCredentials(
        account_id=account_id,
        credential_id=credential_id,
        key=key,
    )


def _extract_activation_code(value: str) -> str:
    value = value.strip()
    if "code=" not in value:
        return value
    if "://" in value or value.startswith("finish-activate?"):
        query = urlsplit(value).query
    elif value.startswith("?"):
        query = value[1:]
    else:
        query = value
    code = parse_qs(query, keep_blank_values=True).get("code", [None])[0]
    return code if code is not None else value


def save_credentials(path: Path, credentials: CalTopoCredentials) -> None:
    """Write credentials atomically with owner-only permissions."""
    write_json(
        path,
        {
            "account_id": credentials.account_id,
            "credential_id": credentials.credential_id,
            "key": credentials.key,
            "created_at": datetime.now(UTC).isoformat(),
        },
    )
    path.chmod(0o600)


def load_credentials(path: Path) -> CalTopoCredentials | None:
    """Load credentials, returning None when the file does not exist."""
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CalTopoError(f"Could not read CalTopo credentials: {path}") from error
    if not isinstance(payload, dict):
        raise CalTopoError(f"CalTopo credentials are invalid: {path}")
    account_id = _optional_string(payload.get("account_id"))
    credential_id = _optional_string(payload.get("credential_id"))
    key = _optional_string(payload.get("key"))
    if account_id is None or credential_id is None or key is None:
        raise CalTopoError(f"CalTopo credentials are incomplete: {path}")
    return CalTopoCredentials(
        account_id=account_id,
        credential_id=credential_id,
        key=key,
    )


def fetch_map_state(
    map_id: str,
    credentials: CalTopoCredentials | None = None,
    *,
    client: httpx.Client | None = None,
) -> dict[str, object]:
    """Fetch a map as a GeoJSON FeatureCollection.

    Signed credentials are used when available. Public maps are retried
    anonymously if the credentials do not grant access.
    """
    owned_client = client is None
    http = client or httpx.Client(timeout=30.0)
    try:
        if credentials is not None:
            try:
                return _fetch_state_with_params(
                    http,
                    map_id,
                    _signed_params(credentials, MAP_PATH_TEMPLATE.format(map_id=map_id)),
                )
            except CalTopoAccessError:
                pass
        return _fetch_state_with_params(http, map_id, None)
    finally:
        if owned_client:
            http.close()


def sync_area_maps(
    metadata_path: Path,
    areas_dir: Path,
    credentials: CalTopoCredentials | None,
    *,
    client: httpx.Client | None = None,
    dry_run: bool = False,
) -> AreaSyncResult:
    """Download every map in metadata before writing any GeoJSON file."""
    links = parse_metadata_links(metadata_path)
    if not areas_dir.is_dir():
        raise FileNotFoundError(f"GeoJSON source directory does not exist: {areas_dir}")

    fetched: list[tuple[MapLink, dict[str, object]]] = []
    for link in links:
        try:
            state = fetch_map_state(link.map_id, credentials, client=client)
        except CalTopoAccessError as error:
            raise CalTopoAccessError(
                f"Could not read {link.filename} (map {link.map_id}). "
                "For a private map, run 'ski-vault caltopo auth' with an account "
                "that can read it."
            ) from error
        fetched.append((link, state))

    updated: list[str] = []
    unchanged: list[str] = []
    for link, state in fetched:
        destination = areas_dir / link.filename
        if _json_equivalent(destination, state):
            unchanged.append(link.filename)
        else:
            updated.append(link.filename)

    if not dry_run:
        for link, state in fetched:
            if link.filename in updated:
                write_json(areas_dir / link.filename, state)

    return AreaSyncResult(
        output_dir=areas_dir,
        updated=tuple(updated),
        unchanged=tuple(unchanged),
        dry_run=dry_run,
    )


def _fetch_state_with_params(
    client: httpx.Client,
    map_id: str,
    params: dict[str, str] | None,
) -> dict[str, object]:
    path = MAP_PATH_TEMPLATE.format(map_id=map_id)
    response = _get(
        client,
        f"{CALTOPO_BASE_URL}{path}",
        params=params,
        action=f"read map {map_id}",
    )
    payload = _response_json(response, f"read map {map_id}")
    result = payload.get("result")
    if not isinstance(result, dict):
        raise CalTopoError(f"CalTopo map {map_id} response has no result")
    state = result.get("state")
    if not isinstance(state, dict) or state.get("type") != "FeatureCollection":
        raise CalTopoError(f"CalTopo map {map_id} did not return a FeatureCollection")
    features = state.get("features")
    if not isinstance(features, list):
        raise CalTopoError(f"CalTopo map {map_id} has no feature list")
    return state


def _signed_params(
    credentials: CalTopoCredentials,
    path: str,
    *,
    expires_ms: int | None = None,
) -> dict[str, str]:
    expires = expires_ms if expires_ms is not None else int(time.time() * 1000) + 120_000
    data = f"GET {path}\n{expires}\n"
    try:
        secret = base64.b64decode(credentials.key)
    except (binascii.Error, ValueError) as error:
        raise CalTopoError("CalTopo credential key is not valid base64") from error
    signature = hmac.new(secret, data.encode(), hashlib.sha256).digest()
    return {
        "json": "",
        "id": credentials.credential_id,
        "expires": str(expires),
        "signature": base64.b64encode(signature).decode(),
    }


def _get(
    client: httpx.Client,
    url: str,
    *,
    params: dict[str, str] | None,
    action: str,
) -> httpx.Response:
    try:
        return client.get(url, params=params)
    except httpx.HTTPError as error:
        raise CalTopoError(f"Could not {action}: {error}") from error


def _response_json(
    response: httpx.Response,
    action: str,
) -> dict[str, object]:
    if response.status_code in {401, 403}:
        raise CalTopoAccessError(f"CalTopo denied access to {action}")
    if response.status_code >= 400:
        raise CalTopoError(f"CalTopo could not {action}: HTTP {response.status_code}")
    try:
        payload = response.json()
    except json.JSONDecodeError as error:
        raise CalTopoError(f"CalTopo returned invalid JSON for {action}") from error
    if not isinstance(payload, dict):
        raise CalTopoError(f"CalTopo returned an invalid response for {action}")
    return payload


def _json_equivalent(path: Path, payload: dict[str, object]) -> bool:
    if not path.is_file():
        return False
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return False
    if existing == payload:
        return True
    return _feature_collection_equivalent(existing, payload)


def _feature_collection_equivalent(left: object, right: object) -> bool:
    """Compare FeatureCollections without depending on feature order."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    left_features = left.get("features")
    right_features = right.get("features")
    if not isinstance(left_features, list) or not isinstance(right_features, list):
        return False
    if len(left_features) != len(right_features):
        return False
    left_other = {key: value for key, value in left.items() if key != "features"}
    right_other = {key: value for key, value in right.items() if key != "features"}
    if left_other != right_other:
        return False
    return sorted(_canonical_json(feature) for feature in left_features) == sorted(
        _canonical_json(feature) for feature in right_features
    )


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _nested_string(payload: dict[str, object], *keys: str) -> str | None:
    value: object = payload
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return _optional_string(value)


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
