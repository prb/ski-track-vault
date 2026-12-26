"""Runtime configuration for local Strava downloads."""

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from ski_track_vault.caltopo import CalTopoCredentials, load_credentials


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
    caltopo_account_id: str | None = None
    caltopo_credential_id: str | None = None
    caltopo_credential_key: SecretStr | None = None
    caltopo_credentials_path: Path = Path("scratch/caltopo/credentials.json")

    def require_client_credentials(self) -> tuple[str, str]:
        """Return the client ID and secret, or explain which setting is missing."""
        if not self.strava_client_id or self.strava_client_secret is None:
            raise ValueError(
                "Set STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET in your environment "
                "or in a gitignored .env file. Register an app at "
                "https://www.strava.com/settings/api."
            )
        return self.strava_client_id, self.strava_client_secret.get_secret_value()

    def caltopo_credentials(self) -> CalTopoCredentials | None:
        """Load CalTopo credentials from the environment or credential file."""
        if self.caltopo_credential_id is not None or self.caltopo_credential_key is not None:
            if self.caltopo_credential_id is None or self.caltopo_credential_key is None:
                raise ValueError(
                    "Set both CALTOPO_CREDENTIAL_ID and CALTOPO_CREDENTIAL_KEY, "
                    "or neither to use the credential file."
                )
            return CalTopoCredentials(
                account_id=self.caltopo_account_id or "",
                credential_id=self.caltopo_credential_id,
                key=self.caltopo_credential_key.get_secret_value(),
            )
        return load_credentials(self.caltopo_credentials_path)
