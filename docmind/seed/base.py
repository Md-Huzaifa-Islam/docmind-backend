"""Idempotent creation of the demo organization, users and knowledge base."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from docmind.core.kb_settings import dump_settings, load_settings
from docmind.core.security import hash_password
from docmind.db.models import KnowledgeBase, Organization, Role, User

ORG_NAME = "Northwind Software"
ADMIN_EMAIL = "admin@docmind.dev"
ADMIN_PASSWORD = "Demo1234!"
MEMBER_EMAIL = "agent@docmind.dev"
KB_NAME = "Northwind Help Center"
KB_SLUG = "demo"
# Fixed so the web app's /widget-demo page can embed the seeded KB without configuration.
KB_PUBLIC_KEY = "pk_northwind_demo"


def ensure_base(db: Session) -> tuple[Organization, User, KnowledgeBase]:
    org = db.scalar(select(Organization).where(Organization.name == ORG_NAME))
    if org is None:
        org = Organization(name=ORG_NAME)
        db.add(org)
        db.flush()
    admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
    if admin is None:
        admin = User(
            org_id=org.id,
            email=ADMIN_EMAIL,
            name="Avery Admin",
            password_hash=hash_password(ADMIN_PASSWORD),
            role=Role.ADMIN,
        )
        db.add(admin)
    if db.scalar(select(User).where(User.email == MEMBER_EMAIL)) is None:
        db.add(
            User(
                org_id=org.id,
                email=MEMBER_EMAIL,
                name="Sam Support",
                password_hash=hash_password(ADMIN_PASSWORD),
                role=Role.MEMBER,
            )
        )
    kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.org_id == org.id, KnowledgeBase.slug == KB_SLUG))
    if kb is None:
        settings = load_settings(None)
        settings.widget_theme.title = "Northwind Help"
        settings.widget_theme.welcome_message = "Hi! I answer questions from the Northwind Help Center."
        settings.support_url = "mailto:support@northwind.example"
        kb = KnowledgeBase(
            org_id=org.id,
            name=KB_NAME,
            slug=KB_SLUG,
            description="Product, billing, security and API documentation for Northwind Cloud.",
            public_key=KB_PUBLIC_KEY,
            settings=dump_settings(settings),
        )
        db.add(kb)
    db.flush()
    return org, admin, kb
