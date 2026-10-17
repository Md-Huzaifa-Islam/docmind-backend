from fastapi.testclient import TestClient

from tests.factories import World, login


def test_admin_crud_and_settings(client: TestClient, world: World) -> None:
    h = login(client, world.admin_email)
    res = client.post("/api/v1/kbs", json={"name": "Support Docs!"}, headers=h)
    assert res.status_code == 201
    kb = res.json()
    assert kb["slug"] == "support-docs"
    assert kb["publicKey"].startswith("pk_")
    assert kb["settings"]["topK"] == 6 and kb["settings"]["hybrid"] is True

    # Same name → unique slug
    assert (
        client.post("/api/v1/kbs", json={"name": "Support Docs"}, headers=h).json()["slug"]
        == "support-docs-2"
    )

    res = client.patch(
        f"/api/v1/kbs/{kb['id']}/settings",
        json={"topK": 4, "hybrid": False, "widgetTheme": {"color": "#112233"}},
        headers=h,
    )
    assert res.status_code == 200
    s = res.json()["settings"]
    assert s["topK"] == 4 and s["hybrid"] is False
    assert s["widgetTheme"]["color"] == "#112233"
    assert s["widgetTheme"]["title"] == "Ask our docs"  # untouched keys kept

    res = client.patch(f"/api/v1/kbs/{kb['id']}/settings", json={"topK": 99}, headers=h)
    assert res.status_code == 422

    old_key = kb["publicKey"]
    assert client.post(f"/api/v1/kbs/{kb['id']}/rotate-key", headers=h).json()["publicKey"] != old_key

    assert (
        client.patch(f"/api/v1/kbs/{kb['id']}", json={"name": "Renamed"}, headers=h).json()["name"]
        == "Renamed"
    )
    assert client.delete(f"/api/v1/kbs/{kb['id']}", headers=h).status_code == 204
    assert client.get(f"/api/v1/kbs/{kb['id']}", headers=h).status_code == 404


def test_members_can_read_but_not_manage(client: TestClient, world: World) -> None:
    h = login(client, world.member_email)
    assert client.get(f"/api/v1/kbs/{world.kb_id}", headers=h).status_code == 200
    assert client.post("/api/v1/kbs", json={"name": "x"}, headers=h).status_code == 403
    assert client.patch(f"/api/v1/kbs/{world.kb_id}/settings", json={"topK": 3}, headers=h).status_code == 403


def test_knowledge_bases_are_isolated_by_organization(client: TestClient, world: World) -> None:
    h = login(client, world.other_admin_email)
    ids = [k["id"] for k in client.get("/api/v1/kbs", headers=h).json()]
    assert str(world.other_kb_id) in ids and str(world.kb_id) not in ids
    assert client.get(f"/api/v1/kbs/{world.kb_id}", headers=h).status_code == 404
    assert client.patch(f"/api/v1/kbs/{world.kb_id}", json={"name": "x"}, headers=h).status_code == 404
    assert client.delete(f"/api/v1/kbs/{world.kb_id}", headers=h).status_code == 404
    assert client.get("/api/v1/kbs/not-a-uuid", headers=h).status_code == 404
