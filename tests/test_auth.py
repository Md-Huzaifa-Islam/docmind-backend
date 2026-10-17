from fastapi.testclient import TestClient

from tests.factories import PASSWORD, World, login


def test_login_returns_token_and_sets_cookie(client: TestClient, world: World) -> None:
    res = client.post("/api/v1/auth/login", json={"email": world.admin_email, "password": PASSWORD})
    assert res.status_code == 200
    body = res.json()
    assert body["token"] and body["user"]["role"] == "ADMIN"
    assert "dm_session" in res.cookies
    me = client.get("/api/v1/me")  # cookie session
    assert me.status_code == 200 and me.json()["email"] == world.admin_email


def test_wrong_password_is_rejected(client: TestClient, world: World) -> None:
    res = client.post("/api/v1/auth/login", json={"email": world.admin_email, "password": "nope"})
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "INVALID_CREDENTIALS"
    res = client.post("/api/v1/auth/login", json={"email": "ghost@test.dev", "password": "nope"})
    assert res.status_code == 401


def test_requires_authentication(client: TestClient) -> None:
    assert client.get("/api/v1/me").status_code == 401
    assert client.get("/api/v1/kbs", headers={"Authorization": "Bearer junk"}).status_code == 401


def test_cookie_writes_need_csrf_header(client: TestClient, world: World) -> None:
    client.post("/api/v1/auth/login", json={"email": world.admin_email, "password": PASSWORD})
    res = client.post("/api/v1/kbs", json={"name": "No header"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "CSRF_CHECK_FAILED"
    res = client.post("/api/v1/kbs", json={"name": "With header"}, headers={"X-Requested-With": "fetch"})
    assert res.status_code == 201


def test_logout_clears_cookie(client: TestClient, world: World) -> None:
    client.post("/api/v1/auth/login", json={"email": world.admin_email, "password": PASSWORD})
    assert client.post("/api/v1/auth/logout").status_code == 204
    assert client.get("/api/v1/me").status_code == 401


def test_bearer_token_works_without_cookie(client: TestClient, world: World) -> None:
    headers = login(client, world.member_email)
    res = client.get("/api/v1/me", headers=headers)
    assert res.status_code == 200 and res.json()["role"] == "MEMBER"
