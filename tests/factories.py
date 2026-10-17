import uuid
from dataclasses import dataclass

from fastapi.testclient import TestClient

from docmind.core.kb_settings import dump_settings, load_settings
from docmind.core.security import hash_password, new_public_key
from docmind.db.models import KnowledgeBase, Organization, Role, User
from docmind.db.session import session_scope

PASSWORD = "Secret123!"
_HASH = hash_password(PASSWORD)


@dataclass
class World:
    """Two organizations, each with an admin, a member and one knowledge base."""

    org_id: uuid.UUID
    admin_email: str
    member_email: str
    kb_id: uuid.UUID
    kb_public_key: str
    other_org_id: uuid.UUID
    other_admin_email: str
    other_kb_id: uuid.UUID


def _org(tag: str) -> tuple[uuid.UUID, str, str, uuid.UUID, str]:
    with session_scope() as db:
        org = Organization(name=f"Org {tag}")
        db.add(org)
        db.flush()
        admin = f"admin-{tag}@test.dev"
        member = f"member-{tag}@test.dev"
        db.add(User(org_id=org.id, email=admin, name="Admin", password_hash=_HASH, role=Role.ADMIN))
        db.add(User(org_id=org.id, email=member, name="Member", password_hash=_HASH, role=Role.MEMBER))
        kb = KnowledgeBase(
            org_id=org.id,
            name=f"KB {tag}",
            slug=f"kb-{tag}",
            public_key=new_public_key(),
            settings=dump_settings(load_settings(None)),
        )
        db.add(kb)
        db.flush()
        return org.id, admin, member, kb.id, kb.public_key


def make_world() -> World:
    tag = uuid.uuid4().hex[:8]
    org_id, admin, member, kb_id, pk = _org(tag)
    other_org, other_admin, _, other_kb, _ = _org(tag + "x")
    return World(org_id, admin, member, kb_id, pk, other_org, other_admin, other_kb)


def login(client: TestClient, email: str) -> dict[str, str]:
    res = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    client.cookies.clear()
    return {"Authorization": f"Bearer {res.json()['token']}"}
