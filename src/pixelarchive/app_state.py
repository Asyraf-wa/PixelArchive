"""Process-wide wiring: settings → engine → session factory → storage."""

from dataclasses import dataclass
from functools import cached_property

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.config import Settings, get_settings
from pixelarchive.db.engine import make_engine, make_session_factory
from pixelarchive.storage import Storage, storage_from_settings


@dataclass
class AppState:
    settings: Settings

    @cached_property
    def engine(self) -> Engine:
        return make_engine(self.settings.resolved_database_url)

    @cached_property
    def session_factory(self) -> sessionmaker[Session]:
        return make_session_factory(self.engine)

    @cached_property
    def storage(self) -> Storage:
        return storage_from_settings(self.settings)

    @classmethod
    def from_env(cls) -> "AppState":
        return cls(get_settings())
