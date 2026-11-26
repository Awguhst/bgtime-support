from conftest import API_KEY, auth, chat_body, make_client, make_settings


def test_chat_requires_api_key(client):
    r = client.post("/v1/chat", json=chat_body())
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "Bearer"
    assert r.json()["request_id"]


def test_wrong_key_is_rejected(client):
    assert client.post("/v1/chat", json=chat_body(), headers=auth("wrong-key-0123456789abcdef")).status_code == 401
    assert client.post("/v1/chat", json=chat_body(), headers={"Authorization": "Bearer nope"}).status_code == 401


def test_header_and_bearer_keys_work(client):
    assert client.post("/v1/chat", json=chat_body(), headers=auth()).status_code == 200
    assert client.post("/v1/chat", json=chat_body(), headers={"Authorization": f"Bearer {API_KEY}"}).status_code == 200


def test_health_needs_no_key(client):
    assert client.get("/healthz").json()["status"] == "ok"
    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["channels_loaded"] is True
    assert ready.json()["account_source"] == "request only"
    assert ready.json()["auth"] == "api key"


def test_open_access_when_no_keys_are_configured():
    with make_client(make_settings(api_keys="")) as client:
        assert client.get("/readyz").json()["auth"] == "none"
        assert client.post("/v1/chat", json=chat_body()).status_code == 200  # no key needed
        assert client.post("/v1/chat", json=chat_body(), headers=auth("anything")).status_code == 200  # a key is ignored


def test_docs_and_debug_console(client):
    assert client.get("/openapi.json").status_code == 200
    assert "/v1/chat" in client.get("/openapi.json").json()["paths"]
    assert client.get("/debug/", follow_redirects=True).status_code == 200
    assert client.get("/", follow_redirects=False).status_code in (302, 307)
