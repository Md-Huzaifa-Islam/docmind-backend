"""Request/response models. JSON uses camelCase; Python uses snake_case."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import EmailStr, Field

from docmind.core.kb_settings import CamelModel, KbSettings


class LoginIn(CamelModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=200)


class UserOut(CamelModel):
    id: uuid.UUID
    email: str
    name: str
    role: str
    org_id: uuid.UUID
    org_name: str


class LoginOut(CamelModel):
    token: str
    expires_at: datetime
    user: UserOut


class KbCreate(CamelModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)


class KbUpdate(CamelModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)


class KbOut(CamelModel):
    id: uuid.UUID
    name: str
    slug: str
    description: str
    public_key: str
    settings: KbSettings
    created_at: datetime
    document_count: int = 0
    ready_count: int = 0
    chunk_count: int = 0


class Page[T](CamelModel):
    items: list[T]
    total: int


JsonDict = dict[str, Any]
