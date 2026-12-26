"""Tests for CalTopo authentication and metadata-driven map sync."""

import base64
import hashlib
import hmac
import json
import stat
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from ski_track_vault.caltopo import (
    CalTopoAccessError,
    CalTopoCredentials,
    _signed_params,
    activate_with_code,
    fetch_map_state,
    load_credentials,
    parse_metadata_links,
    save_credentials,
    sync_area_maps,
)
from ski_track_vault.cli import app


def _credentials() -> CalTopoCredentials:
    return CalTopoCredentials(
        account_id="ABC123",
        credential_id="credential-id",
        key=base64.b64encode(b"test secret").decode(),
    )


def _feature_collection(title: str) -> dict[str, object]:
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": "feature-1",
                "properties": {"title": title, "class": "Shape"},
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[-121.5, 47.0], [-121.49, 47.0]],
                },
            }
        ],
    }


def test_parse_metadata_links_reads_map_ids_and_ignores_non_json(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "- [`Crystal_Area_Tours.json`](https://caltopo.com/m/EXAMPLE1/SHAREKEY) "
        "primary runs\n"
        "- [`Scott_s_opus__you_will_need_skins.json`](https://caltopo.com/m/EXAMPLE2)\n"
        "- [Documentation](https://example.com/help)\n"
    )

    links = parse_metadata_links(metadata)

    assert [(link.filename, link.map_id) for link in links] == [
        ("Crystal_Area_Tours.json", "EXAMPLE1"),
        ("Scott_s_opus__you_will_need_skins.json", "EXAMPLE2"),
    ]


def test_parse_metadata_links_rejects_invalid_or_duplicate_entries(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "- [one.json](https://example.com/m/ABC)\n"
        "- [two.json](https://caltopo.com/m/DEF)\n"
        "- [two.json](https://caltopo.com/m/GHI)\n"
    )

    with pytest.raises(ValueError, match="not a CalTopo map URL"):
        parse_metadata_links(metadata)

    metadata.write_text(
        "- [one.json](https://caltopo.com/m/ABC)\n- [one.json](https://caltopo.com/m/DEF)\n"
    )
    with pytest.raises(ValueError, match="Duplicate GeoJSON filename"):
        parse_metadata_links(metadata)


def test_signed_params_use_caltopo_request_format() -> None:
    credentials = _credentials()
    path = "/api/v1/map/ABC/since/0"
    expires = 1_700_000_000_000
    expected = base64.b64encode(
        hmac.new(
            b"test secret",
            f"GET {path}\n{expires}\n".encode(),
            hashlib.sha256,
        ).digest()
    ).decode()

    params = _signed_params(credentials, path, expires_ms=expires)

    assert params == {
        "json": "",
        "id": "credential-id",
        "expires": str(expires),
        "signature": expected,
    }


def test_fetch_map_state_signs_request_and_returns_geojson() -> None:
    state = _feature_collection("Signed run")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/map/ABC/since/0"
        assert request.url.params["id"] == "credential-id"
        assert request.url.params["signature"]
        assert request.url.params["expires"]
        return httpx.Response(200, json={"result": {"state": state}})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    assert fetch_map_state("ABC", _credentials(), client=client) == state


def test_fetch_map_state_supports_public_anonymous_maps() -> None:
    state = _feature_collection("Public run")

    def handler(request: httpx.Request) -> httpx.Response:
        assert "id" not in request.url.params
        return httpx.Response(200, json={"result": {"state": state}})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    assert fetch_map_state("PUBLIC", None, client=client) == state


def test_fetch_map_state_raises_access_error_on_401() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(401)))

    with pytest.raises(CalTopoAccessError, match="denied access"):
        fetch_map_state("PRIVATE", None, client=client)


def test_activate_with_code_exchanges_browser_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/activate"
        assert request.url.params["code"] == "browser-code"
        return httpx.Response(
            200,
            json={
                "code": "credential-id",
                "key": "a2V5",
                "account": {"id": "ABC123"},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))

    credentials = activate_with_code("browser-code", client=client)

    assert credentials.account_id == "ABC123"
    assert credentials.credential_id == "credential-id"
    assert credentials.key == "a2V5"


def test_credentials_round_trip_with_owner_only_permissions(tmp_path: Path) -> None:
    path = tmp_path / "caltopo" / "credentials.json"
    credentials = _credentials()

    save_credentials(path, credentials)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_credentials(path) == credentials
    assert credentials.key not in repr(credentials)


def test_sync_area_maps_fetches_all_before_writing(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    areas = tmp_path / "areas"
    areas.mkdir()
    metadata.write_text(
        "- [Crystal_Area_Tours.json](https://caltopo.com/m/PUBLIC1)\n"
        "- [Snoqualmie_Area_Tours.json](https://caltopo.com/m/PRIVATE2)\n"
    )
    existing = areas / "Crystal_Area_Tours.json"
    existing.write_text('{"type": "FeatureCollection", "features": []}')

    def handler(request: httpx.Request) -> httpx.Response:
        if "PRIVATE2" in request.url.path:
            return httpx.Response(401)
        return httpx.Response(
            200,
            json={
                "result": {
                    "state": _feature_collection("Updated public run"),
                }
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))

    with pytest.raises(CalTopoAccessError, match="caltopo auth"):
        sync_area_maps(metadata, areas, None, client=client)

    assert json.loads(existing.read_text())["features"] == []


def test_sync_area_maps_writes_updates_and_skips_unchanged(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    areas = tmp_path / "areas"
    areas.mkdir()
    metadata.write_text("- [Crystal_Area_Tours.json](https://caltopo.com/m/PUBLIC1)\n")
    state = _feature_collection("Updated run")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"state": state}})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    first = sync_area_maps(metadata, areas, None, client=client)
    second = sync_area_maps(metadata, areas, None, client=client)

    assert first.updated == ("Crystal_Area_Tours.json",)
    assert first.unchanged == ()
    assert second.updated == ()
    assert second.unchanged == ("Crystal_Area_Tours.json",)
    assert json.loads((areas / "Crystal_Area_Tours.json").read_text()) == state


def test_sync_area_maps_dry_run_does_not_write(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    areas = tmp_path / "areas"
    areas.mkdir()
    metadata.write_text("- [Crystal_Area_Tours.json](https://caltopo.com/m/PUBLIC1)\n")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"result": {"state": _feature_collection("Dry run")}},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))

    result = sync_area_maps(metadata, areas, None, client=client, dry_run=True)

    assert result.updated == ("Crystal_Area_Tours.json",)
    assert result.dry_run is True
    assert not (areas / "Crystal_Area_Tours.json").exists()


def test_cli_areas_sync_reports_missing_metadata(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app,
        [
            "areas",
            "sync",
            "--metadata",
            str(tmp_path / "missing.md"),
            "--areas-dir",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 1
    assert "Area sync failed" in result.output


def test_activate_with_code_decodes_url_encoded_code() -> None:
    seen_codes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_codes.append(request.url.params["code"])
        return httpx.Response(
            200,
            json={
                "code": "credential-id",
                "key": "a2V5",
                "account": {"id": "ABC123"},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))

    activate_with_code("https://caltopo.com/app/activate?code=ab%2Bc%3D", client=client)
    activate_with_code("code=ab%2Bc%3D", client=client)

    assert seen_codes == ["ab+c=", "ab+c="]


def test_cli_areas_sync_rejects_missing_explicit_credentials(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    metadata.write_text("- [Crystal_Area_Tours.json](https://caltopo.com/m/EXAMPLE1)\n")

    result = CliRunner().invoke(
        app,
        [
            "areas",
            "sync",
            "--metadata",
            str(metadata),
            "--areas-dir",
            str(tmp_path),
            "--credentials-path",
            str(tmp_path / "missing.json"),
        ],
    )

    assert result.exit_code == 1
    assert "credential file does not exist" in result.output


def test_sync_area_maps_ignores_feature_order_and_duplicate_ids(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    areas = tmp_path / "areas"
    areas.mkdir()
    metadata.write_text("- [Crystal_Area_Tours.json](https://caltopo.com/m/PUBLIC1)\n")
    feature_a = {
        "type": "Feature",
        "id": "duplicate-id",
        "properties": {"title": "First"},
        "geometry": {"type": "Point", "coordinates": [-121.5, 47.0]},
    }
    feature_b = {
        "type": "Feature",
        "id": "duplicate-id",
        "properties": {"title": "Second"},
        "geometry": {"type": "Point", "coordinates": [-121.49, 47.0]},
    }
    state = {"type": "FeatureCollection", "features": [feature_a, feature_b]}
    local = {"type": "FeatureCollection", "features": [feature_b, feature_a]}
    destination = areas / "Crystal_Area_Tours.json"
    destination.write_text(json.dumps(local))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"state": state}})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    result = sync_area_maps(metadata, areas, None, client=client)

    assert result.updated == ()
    assert result.unchanged == ("Crystal_Area_Tours.json",)
    assert json.loads(destination.read_text()) == local


def test_sync_area_maps_still_detects_real_feature_changes(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    areas = tmp_path / "areas"
    areas.mkdir()
    metadata.write_text("- [Crystal_Area_Tours.json](https://caltopo.com/m/PUBLIC1)\n")
    original = {
        "type": "Feature",
        "id": "feature-1",
        "properties": {"title": "Original"},
        "geometry": {"type": "Point", "coordinates": [-121.5, 47.0]},
    }
    changed = {
        "type": "Feature",
        "id": "feature-1",
        "properties": {"title": "Changed"},
        "geometry": {"type": "Point", "coordinates": [-121.5, 47.0]},
    }
    destination = areas / "Crystal_Area_Tours.json"
    destination.write_text(json.dumps({"type": "FeatureCollection", "features": [original]}))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"result": {"state": {"type": "FeatureCollection", "features": [changed]}}},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))

    result = sync_area_maps(metadata, areas, None, client=client)

    assert result.updated == ("Crystal_Area_Tours.json",)
    assert json.loads(destination.read_text())["features"][0]["properties"]["title"] == ("Changed")
