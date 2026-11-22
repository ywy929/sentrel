from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from sentrel.identity.passwords import MIN_PASSWORD_LENGTH

# Local-development defaults; identical to the values in .env.example.
DEV_JWT_SECRET = "local-development-secret-change-me-0123456789"
DEV_FORWARDER_SECRET = "local-development-forwarder-secret-0123456789"
DEV_BROKER_AUTH_SECRET = "local-development-broker-auth-secret-0123456789"
DEV_SCHEDULER_SECRET = "local-development-scheduler-secret-0123456789"
DEV_COMMANDER_SECRET = "local-development-commander-secret-0123456789"
DEV_BLOB_SIGNING_SECRET = "local-development-blob-signing-secret-0123456789"
# The demo profile's seed password and vendor secrets (compose.yaml).
DEV_SEED_PASSWORD = "demo-password"
DEV_POLARBASE_VENDOR_SECRET = "local-development-polarbase-secret-0123456789"
DEV_CHILLNET_VENDOR_SECRET = "local-development-chillnet-secret-0123456789"
MIN_SECRET_LENGTH = 32


class Settings(BaseSettings):
    # A refused start lands in logs: its error names the setting and never echoes the values.
    model_config = SettingsConfigDict(
        env_prefix="SENTREL_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    database_url: str = "postgresql+asyncpg://sentrel_app:sentrel_app@localhost:5432/sentrel"
    migration_database_url: str = (
        "postgresql+asyncpg://sentrel_owner:sentrel_owner@localhost:5432/sentrel"
    )
    # Pooled engine size: up to pool_size + max_overflow connections per process.
    database_pool_size: int = Field(default=5, ge=1)
    database_max_overflow: int = Field(default=5, ge=0)
    jwt_secret: str = DEV_JWT_SECRET
    access_token_minutes: int = 60
    env: str = "local"
    # None: json, except text when env is local or test.
    log_format: Literal["text", "json"] | None = None
    forwarder_secret: str = DEV_FORWARDER_SECRET
    broker_auth_secret: str = DEV_BROKER_AUTH_SECRET
    scheduler_secret: str = DEV_SCHEDULER_SECRET
    commander_secret: str = DEV_COMMANDER_SECRET
    blob_store: Literal["local", "s3", "gcs"] = "local"
    blob_local_dir: str = "var/blobs"
    blob_signing_secret: str = DEV_BLOB_SIGNING_SECRET
    blob_max_bytes: int = 10485760
    blob_bucket: str | None = None
    s3_endpoint_url: str | None = None
    s3_region: str = "us-east-1"
    api_url: str = "http://localhost:8000"
    broker_url: str = "mqtt://localhost:1883"
    dead_letter_path: str = "var/dead-letter.jsonl"
    # Browser origins the MCP door accepts; a request with no Origin header is always accepted.
    mcp_allowed_origins: list[str] = []
    # Read by `sentrel seed` (from its environment); here so env "public" can refuse the demo's.
    seed_password: str | None = None
    # The seeded viewers' own password (SENTREL_SEED_VIEWER_PASSWORD), the one to hand visitors.
    seed_viewer_password: str | None = None
    # The demo integrations' vendor secrets (SENTREL_VENDOR_SECRET_<ref>, resolved by
    # sentrel.vendors.credentials); here too only so env "public" can refuse compose.yaml's.
    vendor_secret_polarbase_demo: str | None = None
    vendor_secret_chillnet_demo: str | None = None
    # Hosts a vendor integration's base URL may name; empty, any host.
    vendor_allowed_hosts: list[str] = []
    # The assistant: off with no key. With no MCP URL it calls the app's own /mcp in process.
    gemini_api_key: str | None = None
    ui_dist_dir: str = "ui/dist"
    assistant_enabled: bool = True
    assistant_model: str = "gemini-2.5-flash"
    assistant_mcp_url: str | None = None
    # At least the 90 s question deadline plus session setup, so no grant expires mid-question.
    assistant_grant_seconds: int = Field(default=120, ge=120)

    @model_validator(mode="after")
    def _reject_weak_secrets_outside_local(self) -> Self:
        if self.env != "local" and (
            len(self.jwt_secret.strip()) < MIN_SECRET_LENGTH or self.jwt_secret == DEV_JWT_SECRET
        ):
            raise ValueError(
                f"jwt_secret must be at least {MIN_SECRET_LENGTH} characters and not the "
                "development default when env is not 'local'"
            )
        internal = {
            "forwarder_secret": (self.forwarder_secret, DEV_FORWARDER_SECRET),
            "broker_auth_secret": (self.broker_auth_secret, DEV_BROKER_AUTH_SECRET),
            "scheduler_secret": (self.scheduler_secret, DEV_SCHEDULER_SECRET),
            "commander_secret": (self.commander_secret, DEV_COMMANDER_SECRET),
            "blob_signing_secret": (self.blob_signing_secret, DEV_BLOB_SIGNING_SECRET),
        }
        if self.env != "local":
            for name, (value, default) in internal.items():
                if len(value.strip()) < MIN_SECRET_LENGTH or value == default:
                    raise ValueError(
                        f"{name} must be at least {MIN_SECRET_LENGTH} characters and not the "
                        "development default when env is not 'local'"
                    )
            if len({value for value, _ in internal.values()}) != len(internal):
                raise ValueError(
                    "forwarder_secret, broker_auth_secret, scheduler_secret, "
                    "commander_secret and blob_signing_secret must all differ"
                )
        # The public deploy: one host behind a tunnel, its UI the one browser origin.
        if self.env == "public":
            if self.seed_password == DEV_SEED_PASSWORD:
                raise ValueError("seed_password must not be the demo default when env is 'public'")
            # Visitors get the viewer password; it must not open an admin account too.
            if self.seed_password is not None or self.seed_viewer_password is not None:
                viewer = self.seed_viewer_password
                if viewer is None:
                    raise ValueError(
                        "seed_viewer_password is required with seed_password when env is 'public'"
                    )
                if len(viewer.strip()) < MIN_PASSWORD_LENGTH:
                    raise ValueError(
                        f"seed_viewer_password must be at least {MIN_PASSWORD_LENGTH} "
                        "characters when env is 'public'"
                    )
                if viewer == self.seed_password:
                    raise ValueError(
                        "seed_viewer_password must differ from seed_password when env is 'public'"
                    )
            demo_vendor = {DEV_POLARBASE_VENDOR_SECRET, DEV_CHILLNET_VENDOR_SECRET}
            for name in ("vendor_secret_polarbase_demo", "vendor_secret_chillnet_demo"):
                if getattr(self, name) in demo_vendor:
                    raise ValueError(f"{name} must not be the demo default when env is 'public'")
            if not self.mcp_allowed_origins:
                raise ValueError(
                    "mcp_allowed_origins must list the public UI origin when env is 'public'"
                )
            if not self.vendor_allowed_hosts:
                raise ValueError(
                    "vendor_allowed_hosts must list the vendor hosts when env is 'public'"
                )
        # The one-host public deploy keeps blobs on the API's own disk; anything else, a bucket.
        if self.blob_store == "local" and self.env not in ("local", "test", "public"):
            raise ValueError(
                f"blob_store 'local' is for development and env 'public' only, not {self.env!r}"
            )
        if self.blob_store != "local" and not self.blob_bucket:
            raise ValueError(f"blob_bucket is required when blob_store is {self.blob_store!r}")
        return self
