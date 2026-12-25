"""Runtime configuration for local Strava downloads."""

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings loaded from environment variables or a local .env file."""

    model_config = SettingsConfigDict(
        env_file=(".env", "STRAVA_CONFIG.secret"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    strava_client_id: str | None = None
    strava_client_secret: SecretStr | None = None
    strava_redirect_uri: str = "http://127.0.0.1:8765/callback"
    strava_token_path: Path = Path("scratch/strava/tokens.json")
    strava_output_dir: Path = Path("data/strava-raw")
    areas_dir: Path = Path("data/areas")
    derived_dir: Path = Path("data/derived")
    database_path: Path = Path("data/ski-tracks.duckdb")

    def require_client_credentials(self) -> tuple[str, str]:
        """Return the client ID and secret, or explain which setting is missing."""
        if not self.strava_client_id or self.strava_client_secret is None:
            raise ValueError(
                "Set STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET in your environment "
                "or in a gitignored .env file. Register an app at "
                "https://www.strava.com/settings/api."
            )
        return self.strava_client_id, self.strava_client_secret.get_secret_value()
