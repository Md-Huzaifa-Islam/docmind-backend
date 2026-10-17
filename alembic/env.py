from alembic import context
from sqlalchemy import create_engine, pool

from docmind.core.config import get_settings

target_metadata = None
try:
    from docmind.db.models import Base

    target_metadata = Base.metadata
except ImportError:  # models not defined yet
    pass


def run_migrations_online() -> None:
    url = context.config.attributes.get("url") or get_settings().database_url
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
