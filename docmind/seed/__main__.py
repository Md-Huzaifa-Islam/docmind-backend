"""`python -m docmind.seed` — demo data (see docmind/seed/base.py)."""

import logging

from docmind.core.config import get_settings
from docmind.core.logging import configure_logging
from docmind.db.session import session_scope
from docmind.seed.base import ADMIN_EMAIL, ADMIN_PASSWORD, ensure_base

log = logging.getLogger("docmind.seed")


def main() -> None:
    configure_logging(get_settings().log_level)
    with session_scope() as db:
        _, _, kb = ensure_base(db)
        print(f"Seeded org, users and KB '{kb.name}' (slug {kb.slug}).")
    print(f"Sign in as {ADMIN_EMAIL} / {ADMIN_PASSWORD}")


if __name__ == "__main__":
    main()
