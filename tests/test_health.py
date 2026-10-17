from fastapi.testclient import TestClient


def test_health(client: TestClient) -> None:
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}
    assert res.headers["x-request-id"]


def test_ready_reports_database_and_redis(client: TestClient) -> None:
    res = client.get("/ready")
    assert res.status_code == 200
    assert res.json()["checks"] == {"database": "up", "redis": "up"}


def test_unknown_route_uses_error_format(client: TestClient) -> None:
    res = client.get("/nope")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"


def test_openapi_is_served(client: TestClient) -> None:
    res = client.get("/openapi.json")
    assert res.status_code == 200
    assert res.json()["info"]["title"] == "DocMind API"
