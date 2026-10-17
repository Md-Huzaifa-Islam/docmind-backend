"""Test setup: a dedicated `docmind_test` database and Redis db 1 on the compose services,
so tests never touch dev data. Celery runs eagerly (tasks execute inline)."""

import os

os.environ.setdefault("ENV", "test")
_base = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://docmind:docmind@localhost:5435/docmind_test"
)
os.environ["DATABASE_URL"] = _base
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://localhost:6381/1")
os.environ["CELERY_ALWAYS_EAGER"] = "true"
os.environ["EMBEDDING_PROVIDER"] = "mock"
os.environ["EMBEDDING_DIM"] = "384"
os.environ["LLM_PROVIDER"] = "mock"
os.environ["LOG_LEVEL"] = "WARNING"
os.environ.setdefault("STORAGE_DIR", "/tmp/docmind-test-uploads")

from collections.abc import Iterator  # noqa: E402

import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402


def _ensure_database() -> None:
    url = make_url(_base)
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        exists = c.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": url.database}).scalar()
        if not exists:
            c.execute(text(f'CREATE DATABASE "{url.database}"'))
    admin.dispose()


@pytest.fixture(scope="session", autouse=True)
def _database() -> Iterator[None]:
    _ensure_database()
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")
    engine = create_engine(_base)
    with engine.begin() as c:
        c.execute(text("TRUNCATE organizations CASCADE"))
    engine.dispose()
    from docmind.core.redis import get_redis

    get_redis().flushdb()
    yield


@pytest.fixture
def client() -> Iterator[TestClient]:
    from docmind.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def world() -> "World":
    from tests.factories import make_world

    return make_world()


from tests.factories import World  # noqa: E402
