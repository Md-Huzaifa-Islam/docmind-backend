import json
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEV_DRIVE_TOKEN_KEY = "dev-only-drive-token-key-change-me-32"


class Settings(BaseSettings):
    """Runtime configuration, read from the environment (and `.env` for local runs)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"

    database_url: str = "postgresql+psycopg://docmind:docmind@localhost:5435/docmind"
    redis_url: str = "redis://localhost:6381/0"

    jwt_secret: str = Field(default="dev-only-change-me-please-32-characters", min_length=32)
    session_ttl_hours: int = 12
    session_cookie: str = "dm_session"
    cookie_secure: bool = False

    # Origins of the web app (credentialed CORS). The web app normally proxies /api/v1,
    # so this only matters when the API is called cross-origin with cookies.
    # NoDecode: env values are comma-separated (or a JSON list), split by _split_csv below;
    # without it pydantic-settings JSON-decodes list fields first and rejects plain URLs.
    cors_origins: Annotated[list[str], NoDecode] = ["http://localhost:3000"]
    # Origins allowed to call the public widget endpoints ("*" = any site).
    widget_allowed_origins: Annotated[list[str], NoDecode] = ["*"]

    storage_dir: str = "./storage/uploads"
    max_upload_mb: int = 20
    max_sitemap_pages: int = 50
    url_fetch_timeout_s: float = 10.0
    # Tests and the seed may ingest local fixture servers; never enable in production.
    allow_private_urls: bool = False

    embedding_provider: Literal["mock", "openai"] = "mock"
    embedding_dim: int = 384
    embedding_batch_size: int = 64
    openai_api_key: str | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_embedding_model: str = "text-embedding-3-small"
    openai_chat_model: str = "gpt-4.1-mini"

    llm_provider: Literal["mock", "openai", "anthropic"] = "mock"
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-opus-5-5"

    chunk_target_tokens: int = 500
    chunk_overlap_tokens: int = 80
    max_context_tokens: int = 3000
    max_answer_tokens: int = 4000

    # Google Drive connector. `mock` serves a fixture drive, so the demo needs no Google account.
    drive_provider: Literal["mock", "google"] = "mock"
    google_client_id: str | None = None
    google_client_secret: str | None = None
    # Must match an authorized redirect URI of the OAuth client.
    drive_redirect_uri: str = "http://localhost:3000/api/v1/drive/oauth/callback"
    # Where the OAuth callback sends the browser back to (the web app).
    web_app_url: str = "http://localhost:3000"
    # Encrypts stored refresh tokens (AES-GCM; the key is derived from this secret).
    drive_token_key: str = Field(default=DEV_DRIVE_TOKEN_KEY, min_length=32)
    drive_sync_minutes: int = 30
    drive_max_files: int = 500

    public_rate_limit_per_minute: int = 20
    login_rate_limit_per_minute: int = 10

    celery_always_eager: bool = False

    @field_validator("cors_origins", "widget_allowed_origins", mode="before")
    @classmethod
    def _split_csv(cls, v: object) -> object:
        if isinstance(v, str):
            if v.strip().startswith("["):
                return json.loads(v)
            return [s.strip() for s in v.split(",") if s.strip()]
        return v

    @model_validator(mode="after")
    def _drive_secrets(self) -> "Settings":
        # Real Google tokens must never be encrypted with the public dev key.
        if self.env == "production" and self.drive_provider == "google":
            if self.drive_token_key == DEV_DRIVE_TOKEN_KEY:
                raise ValueError(
                    "Set DRIVE_TOKEN_KEY (32+ random characters) to use Google Drive in production"
                )
            if not self.google_client_id or not self.google_client_secret:
                raise ValueError("Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to use Google Drive")
        return self

    @property
    def default_threshold(self) -> float:
        # Calibrated on the seed eval set: hashed bag-of-words cosines are lower than
        # dense-model cosines for the same relevance.
        return 0.12 if self.embedding_provider == "mock" else 0.3


@lru_cache
def get_settings() -> Settings:
    return Settings()
