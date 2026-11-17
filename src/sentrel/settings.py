from typing import Self

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Local-development defaults; identical to the values in .env.example.
DEV_JWT_SECRET = "local-development-secret-change-me-0123456789"
MIN_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SENTREL_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://sentrel_app:sentrel_app@localhost:5432/sentrel"
    migration_database_url: str = (
        "postgresql+asyncpg://sentrel_owner:sentrel_owner@localhost:5432/sentrel"
    )
    jwt_secret: str = DEV_JWT_SECRET
    access_token_minutes: int = 60
    env: str = "local"

    @model_validator(mode="after")
    def _reject_weak_secret_outside_local(self) -> Self:
        if self.env != "local" and (
            len(self.jwt_secret) < MIN_SECRET_LENGTH or self.jwt_secret == DEV_JWT_SECRET
        ):
            raise ValueError(
                f"jwt_secret must be at least {MIN_SECRET_LENGTH} characters and not the "
                "development default when env is not 'local'"
            )
        return self
