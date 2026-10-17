from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from docmind.core.config import get_settings

DEFAULT_FALLBACK = (
    "I couldn't find this in the documentation. Try rephrasing your question, "
    "or contact support and a person will help you."
)


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class WidgetTheme(CamelModel):
    color: str = Field(default="#4f46e5", pattern=r"^#[0-9a-fA-F]{6}$")
    title: str = Field(default="Ask our docs", max_length=60)
    welcome_message: str = Field(default="Hi! Ask me anything about our product.", max_length=300)


class KbSettings(CamelModel):
    """Per-knowledge-base retrieval and bot settings (stored as JSONB, merged with defaults)."""

    top_k: int = Field(default=6, ge=1, le=20)
    threshold: float = Field(default_factory=lambda: get_settings().default_threshold, ge=0, le=1)
    hybrid: bool = True
    rerank: bool = False
    fallback_text: str = Field(default=DEFAULT_FALLBACK, min_length=1, max_length=500)
    support_url: str | None = Field(default=None, max_length=300)
    widget_theme: WidgetTheme = Field(default_factory=WidgetTheme)
    # Sites allowed to embed this KB's widget; empty = any site in WIDGET_ALLOWED_ORIGINS.
    allowed_origins: list[str] = Field(default_factory=list, max_length=20)


def load_settings(raw: dict[str, Any] | None) -> KbSettings:
    return KbSettings.model_validate(raw or {})


def dump_settings(s: KbSettings) -> dict[str, Any]:
    return s.model_dump(by_alias=True)
