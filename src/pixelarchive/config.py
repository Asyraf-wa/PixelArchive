"""Settings from (highest wins): init kwargs, environment (PIXELARCHIVE_*), .env,
pixelarchive.toml, defaults.

Nested values use a double underscore in env vars, e.g. PIXELARCHIVE_STORAGE__BACKEND=s3.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

CONFIG_FILE = "pixelarchive.toml"


class StorageSettings(BaseModel):
    backend: Literal["local", "s3"] = "local"
    # Local backend: defaults to <library_path>/files when empty.
    path: Path | None = None
    # S3 backend
    bucket: str | None = None
    prefix: str = ""
    endpoint_url: str | None = None
    region: str | None = None
    access_key_id: str | None = None
    secret_access_key: SecretStr | None = None


class WorkerSettings(BaseModel):
    poll_interval: float = Field(1.0, gt=0, description="Seconds to sleep when the queue is empty")
    backoff_base: float = Field(10.0, gt=0, description="Seconds; doubles each attempt")
    backoff_max: float = Field(3600.0, gt=0)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PIXELARCHIVE_",
        env_nested_delimiter="__",
        env_file=".env",
        extra="ignore",
        toml_file=CONFIG_FILE,
    )

    library_path: Path = Field(Path("./library"), description="Root folder for local data")
    database_url: str | None = Field(
        None, description="SQLAlchemy URL. Empty means SQLite at <library_path>/pixelarchive.db"
    )
    secret_key: SecretStr = SecretStr("dev-insecure-change-me")
    log_level: str = "INFO"
    log_json: bool = False
    storage: StorageSettings = StorageSettings()
    worker: WorkerSettings = WorkerSettings()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(settings_cls),
            file_secret_settings,
        )

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.library_path / 'pixelarchive.db').resolve()}"

    @property
    def resolved_storage_path(self) -> Path:
        return (self.storage.path or self.library_path / "files").resolve()

    @property
    def is_sqlite(self) -> bool:
        return self.resolved_database_url.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()
