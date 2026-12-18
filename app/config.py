"""Settings, read from environment variables or .env (prefix MH_)."""

import ssl
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MH_", env_file=ROOT / ".env", extra="ignore"
    )

    base_url: str = "http://127.0.0.1:9100/v1"
    api_key: str = ""  # a key saved on the admin page is used instead
    admin_password: str = ""  # the admin page is off while this is empty
    # Checking the gateway's HTTPS certificate: "true", "false" (trust any certificate),
    # or the path of a PEM file with the CA certificates to trust.
    tls_verify: str = "true"

    interval: float = Field(300, gt=0)
    timeout: float = Field(90, gt=0)
    max_tokens: int = Field(4096, gt=0)
    concurrency: int = Field(30, gt=0)
    requests_per_minute: int = Field(30, gt=0)
    runs: int = Field(1, gt=0)
    prompt: str = "Count from 1 to 100, separated by spaces. Output only the numbers."

    exclude_models: list[str] = []
    context_overrides: dict[str, int] = {}

    ttft_green_s: float = 2
    ttft_red_s: float = 5
    total_green_s: float = 10
    total_red_s: float = 30
    tps_green: float = 20
    tps_yellow: float = 5

    db_path: Path = ROOT / "data" / "model-health.db"
    scores_path: Path = ROOT / "data" / "eci_scores.csv"
    retention_days: int = Field(30, gt=0)

    # Zulip notifications. Values saved on the admin page replace these.
    zulip_enabled: bool = True
    zulip_site: str = ""  # e.g. https://zulip.example.com
    zulip_email: str = ""  # the bot's email address
    zulip_api_key: str = ""
    zulip_channel: str = ""
    zulip_topic: str = "model health"
    # Like tls_verify, for Zulip. Empty: the same as tls_verify.
    zulip_tls_verify: str = ""

    def gateway_verify(self) -> bool | ssl.SSLContext:
        """The `verify` value for the gateway client."""
        return tls_verify(self.tls_verify)


def turned_off(value: str) -> bool:
    return value.strip().lower() in ("false", "0", "no", "off")


def tls_verify(value: str) -> bool | ssl.SSLContext:
    """An httpx `verify` value from "true", "false" or the path of a CA file."""
    value = value.strip()
    if value.lower() in ("true", "1", "yes", "on", ""):
        return True
    if turned_off(value):
        return False
    return ssl.create_default_context(cafile=value)
