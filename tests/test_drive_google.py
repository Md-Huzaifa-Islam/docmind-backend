"""The real Google path, with Google's HTTP endpoints replaced by an httpx.MockTransport:
OAuth state + PKCE, token refresh, pagination, export vs download, revoked grants, token encryption."""

import base64
import hashlib
import json
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from docmind.core.config import get_settings
from docmind.db.models import DriveConnection
from docmind.db.session import session_scope
from docmind.drive import crypto, google
from docmind.drive.types import GOOGLE_DOC, DriveAuthError, DriveError, DriveItem
from tests.factories import World, login

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def google_mode(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    s = get_settings()
    monkeypatch.setattr(s, "drive_provider", "google")
    monkeypatch.setattr(s, "google_client_id", "client-123.apps.googleusercontent.com")
    monkeypatch.setattr(s, "google_client_secret", "secret-xyz")
    seen: list[httpx.Request] = []
    yield seen
    google.transport = None


def use(handler: Handler, seen: list[httpx.Request] | None = None) -> None:
    def wrapped(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(req)
        return handler(req)

    google.transport = httpx.MockTransport(wrapped)


def form(req: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(req.content.decode()).items()}


def test_crypto_roundtrip_and_tamper() -> None:
    sealed = crypto.encrypt("1//refresh-token")
    assert sealed.startswith("v1:") and "refresh" not in sealed
    assert crypto.decrypt(sealed) == "1//refresh-token"
    assert crypto.encrypt("x") != crypto.encrypt("x")  # random nonce
    raw = bytearray(base64.urlsafe_b64decode(sealed[3:]))
    raw[-1] ^= 1
    with pytest.raises(crypto.TokenDecryptError):
        crypto.decrypt("v1:" + base64.urlsafe_b64encode(bytes(raw)).decode())


def _google_api(refresh: str = "1//refresh") -> Handler:
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.startswith(google.TOKEN_URL):
            body = form(req)
            if body["grant_type"] == "authorization_code":
                assert body["code"] == "auth-code"
                return httpx.Response(
                    200, json={"access_token": "at-1", "refresh_token": refresh, "expires_in": 3599}
                )
            return httpx.Response(200, json={"access_token": "at-2", "expires_in": 3599})
        if req.url.path.endswith("/about"):
            return httpx.Response(200, json={"user": {"emailAddress": "owner@acme.example"}})
        if url.startswith(google.REVOKE_URL):
            return httpx.Response(200)
        return httpx.Response(404)

    return handler


def test_oauth_connect_flow(client: TestClient, world: World, google_mode: list[httpx.Request]) -> None:
    h = login(client, world.admin_email)
    res = client.post(f"/api/v1/kbs/{world.kb_id}/drive/connect", headers=h)
    assert res.status_code == 200, res.text
    url = urlparse(res.json()["redirectUrl"])
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert url.netloc == "accounts.google.com"
    assert (
        q["scope"] == google.SCOPE and q["access_type"] == "offline" and q["code_challenge_method"] == "S256"
    )
    assert q["client_id"] == "client-123.apps.googleusercontent.com"

    use(_google_api(), google_mode)
    res = client.get(
        "/api/v1/drive/oauth/callback",
        params={"code": "auth-code", "state": q["state"]},
        headers=h,
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"].endswith(f"/kbs/{world.kb_id}/sources?drive=connected")

    # PKCE: the verifier sent to Google hashes to the challenge in the consent URL.
    token_call = next(r for r in google_mode if str(r.url).startswith(google.TOKEN_URL))
    verifier = form(token_call)["code_verifier"]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == q["code_challenge"]

    with session_scope() as db:
        conn = db.scalar(select(DriveConnection).where(DriveConnection.kb_id == world.kb_id))
        assert conn is not None and conn.provider == "google" and conn.account_email == "owner@acme.example"
        assert conn.refresh_token_enc and "1//refresh" not in conn.refresh_token_enc
        assert crypto.decrypt(conn.refresh_token_enc) == "1//refresh"

    # The state is single use.
    res = client.get(
        "/api/v1/drive/oauth/callback",
        params={"code": "auth-code", "state": q["state"]},
        headers=h,
        follow_redirects=False,
    )
    assert (
        res.status_code == 303
        and "drive=error" in res.headers["location"]
        and "already" in res.headers["location"]
    )

    # Disconnect revokes the grant at Google.
    google_mode.clear()
    assert client.delete(f"/api/v1/kbs/{world.kb_id}/drive", headers=h).status_code == 204
    revoke = next(r for r in google_mode if str(r.url).startswith(google.REVOKE_URL))
    assert form(revoke)["token"] == "1//refresh"


def test_oauth_state_rejects_other_user_and_denied(
    client: TestClient, world: World, google_mode: list[httpx.Request]
) -> None:
    h = login(client, world.admin_email)
    state = parse_qs(
        urlparse(
            client.post(f"/api/v1/kbs/{world.kb_id}/drive/connect", headers=h).json()["redirectUrl"]
        ).query
    )["state"][0]
    use(_google_api())
    other = login(client, world.other_admin_email)
    res = client.get(
        "/api/v1/drive/oauth/callback",
        params={"code": "auth-code", "state": state},
        headers=other,
        follow_redirects=False,
    )
    assert "drive=error" in res.headers["location"] and "another%20user" in res.headers["location"]
    res = client.get(
        "/api/v1/drive/oauth/callback",
        params={"code": "auth-code", "state": "forged"},
        headers=h,
        follow_redirects=False,
    )
    assert "drive=error" in res.headers["location"]
    res = client.get(
        "/api/v1/drive/oauth/callback", params={"error": "access_denied"}, headers=h, follow_redirects=False
    )
    assert "not%20granted" in res.headers["location"]
    with session_scope() as db:
        assert db.scalar(select(DriveConnection).where(DriveConnection.kb_id == world.other_kb_id)) is None


def test_connect_without_google_config(
    client: TestClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "drive_provider", "google")
    monkeypatch.setattr(get_settings(), "google_client_id", None)
    h = login(client, world.admin_email)
    res = client.post(f"/api/v1/kbs/{world.kb_id}/drive/connect", headers=h)
    assert res.status_code == 503 and res.json()["error"]["code"] == "DRIVE_NOT_CONFIGURED"


def test_client_pagination_shared_drives_and_downloads(google_mode: list[httpx.Request]) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).startswith(google.TOKEN_URL):
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3599})
        p, q = req.url.path, dict(req.url.params)
        assert req.headers["authorization"] == "Bearer at"
        if p.endswith("/drive/v3/files") and q.get("pageToken") is None:
            assert q["q"] == "'root' in parents and trashed = false"
            return httpx.Response(
                200,
                json={
                    "files": [{"id": "a", "name": "A", "mimeType": GOOGLE_DOC, "version": "7"}],
                    "nextPageToken": "p2",
                },
            )
        if p.endswith("/drive/v3/files"):
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "b",
                            "name": "b.pdf",
                            "mimeType": "application/pdf",
                            "version": "3",
                            "size": "12",
                        }
                    ]
                },
            )
        if p.endswith("/drives"):
            return httpx.Response(200, json={"drives": [{"id": "sd1", "name": "Team"}]})
        if p.endswith("/files/a/export"):
            assert q["mimeType"] == "text/markdown"
            return httpx.Response(200, content=b"# A\n")
        if p.endswith("/files/b"):
            assert q["alt"] == "media"
            return httpx.Response(200, content=b"%PDF-1.4 ...")
        return httpx.Response(404)

    use(handler, google_mode)
    d = google.GoogleDrive("1//r")
    items = d.children("root")
    assert [(i.id, i.version) for i in items] == [("a", "7"), ("b", "3"), ("sd1", "")]
    assert items[2].is_folder and items[2].name == "Team (shared drive)"
    assert items[0].web_url == "https://drive.google.com/open?id=a"
    assert d.download(items[0]) == b"# A\n"
    assert d.download(items[1]).startswith(b"%PDF")
    # One token refresh, reused for every call.
    assert sum(str(r.url).startswith(google.TOKEN_URL) for r in google_mode) == 1

    big = DriveItem(
        id="b", name="big.pdf", mime="application/pdf", version="1", web_url="", size=30 * 1024 * 1024
    )
    with pytest.raises(DriveError, match="20 MB"):
        d.download(big)


def test_client_refreshes_once_on_401_then_reports_revoked(google_mode: list[httpx.Request]) -> None:
    calls = {"api": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).startswith(google.TOKEN_URL):
            return httpx.Response(200, json={"access_token": f"at{calls['api']}", "expires_in": 3599})
        calls["api"] += 1
        if calls["api"] == 1:
            return httpx.Response(401)
        return httpx.Response(200, json={"user": {"emailAddress": "x@y.z"}})

    use(handler)
    assert google.GoogleDrive("1//r").account_email() == "x@y.z"
    assert calls["api"] == 2

    def revoked(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."}
        )

    use(revoked)
    with pytest.raises(DriveAuthError, match="Reconnect"):
        google.GoogleDrive("1//r").account_email()


def test_api_errors_are_readable(google_mode: list[httpx.Request]) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).startswith(google.TOKEN_URL):
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3599})
        body: dict[str, Any] = {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}
        return httpx.Response(403, content=json.dumps(body), headers={"content-type": "application/json"})

    use(handler)
    with pytest.raises(DriveError, match="userRateLimitExceeded"):
        google.GoogleDrive("1//r").get("abc")
