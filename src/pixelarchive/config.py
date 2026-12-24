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
    embedded: Literal["auto", "on", "off"] = Field(
        "auto",
        description="Run a worker inside `serve`. auto: on for SQLite (lite mode), off otherwise",
    )
    maintenance_interval: float = Field(
        300.0, gt=0, description="Seconds between scheduler ticks (fixity sweep, trash purge)"
    )


class MediaSettings(BaseModel):
    max_pixels: int = Field(250_000_000, gt=0, description="Decompression-bomb guard")
    max_file_bytes: int = Field(2_000_000_000, gt=0)
    thumb_s: int = Field(384, gt=0, description="Long edge in px")
    thumb_m: int = Field(1024, gt=0)
    # Viewing copies: 2048 px at Q55 is about 38% smaller than 2560 px at Q60 and looks the
    # same on screen; full detail stays in the archival copy (ADR 0015). After changing
    # these, `pixelarchive renditions` rebuilds the copies already made.
    access: int = Field(2048, gt=0)
    thumb_quality: int = Field(50, ge=1, le=100, description="AVIF Q for thumbnails")
    access_quality: int = Field(55, ge=1, le=100, description="AVIF Q for access copies")
    default_timezone: str = Field(
        "UTC", description="Used for EXIF dates without an offset, e.g. Asia/Kuala_Lumpur"
    )
    exiftool: str = "exiftool"
    cjxl: str = "cjxl"
    djxl: str = "djxl"


class CompressionSettings(BaseModel):
    balanced_threshold: float = Field(85.0, description="Min SSIMULACRA2 for balanced mode")
    aggressive_threshold: float = Field(70.0, description="Min SSIMULACRA2 for aggressive mode")
    balanced_distance: float = Field(1.0, gt=0, description="cjxl -d for balanced")
    aggressive_distance: float = Field(2.0, gt=0, description="cjxl -d for aggressive")
    aggressive_max_edge: int = Field(3840, gt=0)
    effort: int = Field(7, ge=1, le=10, description="cjxl -e")
    trash_days: int = Field(30, ge=0, description="Days an original stays in trash before purge")
    # Photos in no collection are compressed in archival mode, where an original only goes to
    # trash when it can be rebuilt byte for byte (or has the same pixels and metadata):
    # keeping it too would store the same picture twice (ADR 0014).
    remove_originals: bool = Field(
        True, description="Photos in no collection: trash originals the archival file rebuilds"
    )


class IngestSettings(BaseModel):
    watch_roots: list[Path] = Field(
        default_factory=list,
        description="Folders that watch folders must sit in. Empty: <library_path>/import",
    )
    watch_settle_seconds: int = Field(
        30, ge=0, description="A file must be unchanged this long before it is imported"
    )
    watch_batch: int = Field(200, gt=0, description="Files imported per scan job")


class FixitySettings(BaseModel):
    interval_days: int = Field(7, ge=1, description="Re-check each file at least this often")
    batch_size: int = Field(500, ge=1)


class BackupSettings(BaseModel):
    """Copies of the database and every stored file in another place (ADR 0026)."""

    path: Path | None = Field(
        None,
        description="Backup folder on another disk; empty: no automatic backups. Make the "
        "first one with `pixelarchive backup run`",
    )
    interval_hours: int = Field(24, ge=1, description="Hours between automatic backups")
    keep: int = Field(14, ge=1, description="Snapshots kept; older ones are removed")
    warn_days: int = Field(3, ge=1, description="Warn admins when the last backup is older")


class EventSettings(BaseModel):
    """How photos are grouped into events (ADR 0022). Changes apply at the next rebuild."""

    gap_hours: float = Field(3.0, gt=0, le=240, description="A longer pause starts a new event")
    distance_km: float = Field(5.0, gt=0, description="Photos farther apart are another event")
    merge_hours: float = Field(
        12.0, ge=0, le=240, description="Look-alike neighbours this close in time are one event"
    )
    merge_similarity: float = Field(
        0.85, ge=0, le=1, description="How alike (cosine) neighbours must look to be joined"
    )
    min_photos: int = Field(3, ge=2, description="Fewer photos than this are not an event")


class MapSettings(BaseModel):
    # The browser loads tiles from here, which tells the tile server which areas are viewed.
    # Point it at your own tile server for full privacy, or leave it empty to show points only.
    tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    attribution: str = "&copy; OpenStreetMap contributors"
    max_zoom: int = Field(19, ge=1, le=22)


class AnalysisSettings(BaseModel):
    enabled: bool = Field(
        True, description="Analyse new photos after processing (needs the `ai` extra)"
    )
    modules: list[Literal["embed", "detect", "caption", "quality", "ocr", "faces"]] = Field(
        ["embed", "detect", "caption", "quality", "ocr"],
        description='Analysis modules run on new photos; add "faces" to find people (opt-in)',
    )
    embed_provider: str = Field("siglip2", description="Embedding analyzer: siglip2 or fake")
    embed_model: str = Field(
        "google/siglip2-base-patch16-224", description="Hugging Face model id for siglip2"
    )
    detect_provider: str = Field("rtdetr", description="Object detector: rtdetr or fake")
    detect_model: str = Field("PekingU/rtdetr_v2_r18vd", description="Hugging Face model id")
    detect_min_confidence: float = Field(
        0.5, ge=0, le=1, description="Objects found with less confidence are not kept"
    )
    # Off by default: opus-mt's Malay is fair at best (docs/models.md). Translations are
    # labelled "Machine translated" and never indexed for search.
    caption_languages: list[str] = Field(
        [], description='Languages English captions are machine translated into, e.g. ["ms"]'
    )
    translate_provider: str = Field("opus", description="Caption translator: opus or fake")
    translate_model: str = Field("Helsinki-NLP/opus-mt-en-mul", description="Hugging Face id")
    quality_provider: str = Field("basic", description="Quality scorer (no model needed)")
    quality_model: str = Field("laplacian-histogram", description="Unused by the basic scorer")
    caption_provider: str = Field("florence2", description="Captioner: florence2 or fake")
    caption_model: str = Field(
        "florence-community/Florence-2-base", description="Hugging Face model id for florence2"
    )
    ocr_provider: str = Field("tesseract", description="Text reader: tesseract or fake")
    ocr_model: str = Field(
        "msa+eng", description="Tesseract languages joined with +, e.g. msa+eng or msa+eng+chi_sim"
    )
    ocr_min_confidence: float = Field(
        0.6, ge=0, le=1, description="Lines read with less confidence are not kept"
    )
    # Faces are opt-in (not in the default modules) and never leave the machine (ADR 0012).
    faces_provider: str = Field(
        "sface",
        description="Face finder: sface, insightface (non-commercial weights) or fake",
    )
    faces_model: str = Field("yunet-2023mar+sface-2021dec", description="Label for the models")
    faces_min_confidence: float = Field(
        0.8, ge=0, le=1, description="Faces found with less confidence are not kept"
    )
    faces_min_size: int = Field(24, ge=8, le=512, description="Smallest face kept, in pixels")
    # Empty: the provider's own values (services/people.py LIMITS); each model scores the
    # same pair of faces differently.
    faces_match: float | None = Field(
        None,
        ge=0,
        le=1,
        description="Cosine similarity a new face needs to join a known person automatically",
    )
    faces_cluster: float | None = Field(
        None,
        ge=0,
        le=1,
        description="Average cosine similarity for unknown faces to form a new person",
    )
    device: Literal["auto", "cpu", "cuda"] = "auto"
    batch_size: int = Field(
        16,
        ge=1,
        le=256,
        description="Most photos given to a model at once; fewer when memory is short",
    )
    queue: str = Field("gpu", description="Job queue for model work; any worker may serve it")
    model_dir: Path | None = Field(None, description="Weights cache; default <library>/models")


class SearchSettings(BaseModel):
    min_text_score: float | None = Field(
        None, description="Minimum text-to-image similarity; empty uses the model's default"
    )
    similar_min_score: float = Field(
        0.75, ge=-1, le=1, description="Minimum image-to-image similarity for 'more like this'"
    )


class ChatSettings(BaseModel):
    """Chat with the archive (ADR 0011): an LLM turns a question into search words and filters.
    Any OpenAI-compatible endpoint: DeepSeek, OpenAI, OpenRouter, or a local Ollama/LM Studio."""

    enabled: bool = Field(False, description="Show the chat page (needs base_url and model)")
    base_url: str = Field(
        "https://api.deepseek.com",
        description="OpenAI-compatible API root, e.g. http://localhost:11434/v1 for Ollama",
    )
    api_key: SecretStr | None = Field(None, description="Bearer key; empty for local servers")
    model: str = Field("deepseek-chat", description="Model name at that endpoint, e.g. qwen3:4b")
    timeout: float = Field(30.0, gt=0, le=300, description="Seconds to wait for an answer")


class MailSettings(BaseModel):
    """Email for alerts (a stored file failing its checksum). Off until `host` is set; uses
    your own mail server, nothing else is contacted."""

    host: str | None = Field(None, description="SMTP server, e.g. smtp.example.org (empty: off)")
    port: int = Field(587, ge=1, le=65535)
    username: str | None = None
    password: SecretStr | None = None
    sender: str = Field("pixelarchive@localhost", description="From address")
    security: Literal["starttls", "ssl", "none"] = Field(
        "starttls", description="starttls (port 587), ssl (port 465) or none (local relay)"
    )
    to: list[str] = Field(
        default_factory=list, description="Who gets alerts; empty: every active admin"
    )
    link_base: str | None = Field(
        None,
        description="This archive's address for links in emails, e.g. https://photos.example.org",
    )
    timeout: float = Field(20.0, gt=0, le=120)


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
    secure_cookies: bool = Field(
        False, description="Send the session cookie over HTTPS only (set when behind TLS)"
    )
    log_level: str = "INFO"
    log_json: bool = False
    storage: StorageSettings = StorageSettings()
    worker: WorkerSettings = WorkerSettings()
    media: MediaSettings = MediaSettings()
    compression: CompressionSettings = CompressionSettings()
    ingest: IngestSettings = IngestSettings()
    fixity: FixitySettings = FixitySettings()
    backup: BackupSettings = BackupSettings()
    events: EventSettings = EventSettings()
    map: MapSettings = MapSettings()
    analysis: AnalysisSettings = AnalysisSettings()
    search: SearchSettings = SearchSettings()
    chat: ChatSettings = ChatSettings()
    mail: MailSettings = MailSettings()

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
    def resolved_watch_roots(self) -> list[Path]:
        roots = self.ingest.watch_roots or [self.library_path / "import"]
        return [r.resolve() for r in roots]

    @property
    def resolved_storage_path(self) -> Path:
        return (self.storage.path or self.library_path / "files").resolve()

    @property
    def work_dir(self) -> Path:
        """Scratch space for encoders; on the same disk as the library so moves are cheap."""
        return (self.library_path / "tmp").resolve()

    @property
    def resolved_model_dir(self) -> Path:
        return self.analysis.model_dir or self.library_path / "models"

    @property
    def embedded_worker(self) -> bool:
        mode = self.worker.embedded
        return mode == "on" or (mode == "auto" and self.is_sqlite)

    @property
    def is_sqlite(self) -> bool:
        return self.resolved_database_url.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()
