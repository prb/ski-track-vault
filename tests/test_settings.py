"""Tests for local credential-file loading."""

from pathlib import Path

import pytest

from ski_track_vault.settings import Settings


def test_settings_load_secret_config_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("STRAVA_CLIENT_ID", raising=False)
    monkeypatch.delenv("STRAVA_CLIENT_SECRET", raising=False)
    (tmp_path / "STRAVA_CONFIG.secret").write_text(
        "STRAVA_CLIENT_ID=12345\nSTRAVA_CLIENT_SECRET=local-secret\n"
    )

    settings = Settings()
    client_id, client_secret = settings.require_client_credentials()

    assert client_id == "12345"
    assert client_secret == "local-secret"
    assert "local-secret" not in repr(settings)


def test_settings_explain_missing_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("STRAVA_CLIENT_ID", raising=False)
    monkeypatch.delenv("STRAVA_CLIENT_SECRET", raising=False)

    with pytest.raises(ValueError, match="STRAVA_CLIENT_ID"):
        Settings().require_client_credentials()
