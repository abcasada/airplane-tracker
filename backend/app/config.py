import ipaddress
import secrets
from functools import cached_property
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Docker bridge networks; cloudflared reaches the app from one of these.
DEFAULT_TRUSTED_PROXIES = [
    "127.0.0.1/32",
    "::1/128",
    "172.16.0.0/12",
    "10.0.0.0/8",
    "192.168.0.0/16",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: Literal["production", "development"] = "production"
    data_dir: Path = Path("/data")
    public_url: str | None = None
    trusted_proxies: list[str] = DEFAULT_TRUSTED_PROXIES
    auth_mode: Literal["builtin", "proxy"] = "builtin"
    proxy_user_header: str = "Remote-User"
    setup_token: str | None = None
    secret_key: str | None = None
    session_days: int = 30
    log_level: str = "INFO"
    # Some APIs (planespotters.net) require a contact URL in the User-Agent.
    contact_url: str = "https://github.com/abcasada/airplane-tracker"
    # Background services (pollers, dataset downloads). Tests turn this off.
    run_background: bool = True

    ntfy_url: str | None = None
    ntfy_topic: str | None = None
    ntfy_token: str | None = None

    # Optional live sources; each is enabled only when configured (see docs/SOURCES.md).
    flyitaly_api_key: str | None = None
    opensky_client_id: str | None = None
    opensky_client_secret: str | None = None
    opensky_daily_credits: int = Field(4000, ge=1)  # 8000 for an active feeder
    # Your own receiver's aircraft.json over the LAN (readsb/ultrafeeder; dump978 for UAT).
    receiver_url: str | None = None
    receiver_uat_url: str | None = None
    receiver_interval_s: float = Field(1.0, ge=0.5, le=60)
    # Flightradar24 API (paid): on-demand lookups and gap-fill only, under a monthly credit cap.
    fr24_api_key: str | None = Field(
        None, validation_alias=AliasChoices("fr24_api_key", "fr24_api_token")
    )
    fr24_monthly_credits: int = Field(20000, ge=0)  # Explorer includes 30,000 a month
    fr24_credits_per_flight: float = Field(8.0, gt=0, le=1000)
    fr24_gap_fill: bool = True
    # hexdb.io lookups for aircraft the local datasets don't know (≤1 per 2 s, daily cap).
    hexdb_enabled: bool = True
    # FAA SWIM SCDS (TFMS flight data): on when host, VPN, username, password and queue are set.
    swim_host: str | None = None  # e.g. tcps://<scds-host>:55443
    swim_vpn: str | None = None
    swim_username: str | None = None
    swim_password: str | None = None
    swim_queue: str | None = None
    swim_trust_store: str = "/etc/ssl/certs"  # directory of CA certificates for TLS

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _split_csv(cls, v: object) -> object:
        if isinstance(v, str):
            return [p.strip() for p in v.split(",") if p.strip()]
        return v

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @cached_property
    def trusted_networks(self) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        return [ipaddress.ip_network(p, strict=False) for p in self.trusted_proxies]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "airplane-tracker.sqlite3"

    def resolved_secret_key(self) -> str:
        if self.secret_key:
            return self.secret_key
        path = self.data_dir / "secret.key"
        if path.exists():
            return path.read_text().strip()
        key = secrets.token_urlsafe(48)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(key)
        path.chmod(0o600)
        return key
