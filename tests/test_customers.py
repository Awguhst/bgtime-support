"""The customer directories: generated test customers, and the platform's user endpoint called with the
customer's own session."""
import datetime as dt
import json

import httpx
import pytest
from pydantic import ValidationError

from app.customers import DirectoryError, HttpCustomerDirectory, MockCustomerDirectory, generate_customers, normalize_account
from app.schemas import CustomerRecord
from conftest import FakeClaude, auth, chat_body, claude_response, make_client, make_settings, text_block, tool_block

TODAY = dt.date(2026, 11, 26)


def test_generated_customers_are_deterministic_varied_and_consistent():
    first, second = generate_customers(24, 2026, TODAY), generate_customers(24, 2026, TODAY)
    assert first == second and first != generate_customers(24, 7, TODAY)
    assert len({c["customer_id"] for c in first}) == 24
    assert len({c["name"] for c in first}) == 24
    assert {c["status"] for c in first} == {"active", "payment_failed", "cancelled", "expired", "no_subscription"}
    assert {c["billed_via"] for c in first} >= {"web", "apple"}
    assert any(c["country"] == "BG" and c["last_ip"].startswith("212.5.128.") for c in first)  # the geo case
    for c in first:
        CustomerRecord.model_validate(c)  # the contract the real customer API should follow
        assert c["email"].endswith("@example.com")
        if c["status"] == "active":
            assert c["renews_at"] > TODAY.isoformat() and c["last_payment"]["result"] == "success" and c["auto_renew"]
        elif c["status"] == "payment_failed":
            assert c["renews_at"] <= TODAY.isoformat() and c["last_payment"]["result"] == "declined"
        elif c["status"] == "cancelled":
            assert c["cancelled_at"] <= TODAY.isoformat() < c["access_until"] and c["auto_renew"] is False
        elif c["status"] == "expired":
            assert c["expired_at"] < TODAY.isoformat() and c["renews_at"] is None
        else:
            assert c["plan"] is None and c["last_payment"] is None and c["registered_at"]
        if c["billed_via"] == "web" and c["payment_method"]["type"] in ("visa", "mastercard"):
            assert len(c["payment_method"]["last4"]) == 4


def test_mock_customer_endpoints_follow_the_customer_api_contract():
    with make_client(make_settings(mock_customers=True)) as client:
        assert client.get("/readyz").json()["account_source"] == "mock customers"
        listed = client.get("/debug/customers").json()
        assert len(listed) == 24 and listed[0]["customer_id"] == "c_1001"
        one = client.get("/debug/customers/c_1001")
        assert one.status_code == 200 and one.json() == listed[0]
        missing = client.get("/debug/customers/nobody")
        assert missing.status_code == 404 and missing.json()["detail"] == "No account found for this customer."
        assert client.get("/debug/", follow_redirects=True).status_code == 200  # the console is still served


def test_mock_endpoints_are_absent_without_the_flag(client):
    assert client.get("/debug/customers").status_code == 404


def test_bot_looks_the_account_up_by_id_in_the_mock_directory():
    claude = FakeClaude()
    claude.messages.script = [
        claude_response([tool_block("get_customer_account", {})], stop_reason="tool_use"),
        claude_response([text_block("Готово.")]),
    ] * 2
    with make_client(make_settings(mock_customers=True), claude) as client:
        record = client.get("/debug/customers/c_1003").json()
        body = {"customer_id": "c_1003", "messages": [{"role": "user", "content": "Кой ми е планът?"}]}  # no `customer`
        r = client.post("/v1/chat", json=body, headers=auth())
        assert r.status_code == 200 and r.json()["usage"]["tool_calls"] == ["get_customer_account"]
        offered, result = claude.messages.calls[0], claude.messages.calls[1]["messages"][-1]["content"][0]
        assert offered["tools"][0]["name"] == "get_customer_account"
        assert result["is_error"] is False
        assert json.loads(result["content"]) == {k: v for k, v in record.items()}  # nothing in it is sensitive

        r = client.post("/v1/chat", json={**body, "customer_id": "nobody"}, headers=auth())
        assert r.status_code == 200
        result = claude.messages.calls[3]["messages"][-1]["content"][0]
        assert result["is_error"] is True and result["content"] == "No account found for this customer."


# ---- The platform's user endpoint, called with the customer's session ----

RAW_USER = {"ok": True, "data": {
    "id": 48213, "name": "Иван Петров", "email": "ivan@example.com", "country_code": "DE", "last_login_ip": "217.160.0.9",
    "subscription": {"plan_name": "Standard", "status": "active", "next_billing_date": "2026-12-15", "platform": "web",
                     "payment_method": {"type": "visa", "last4": "4242"},
                     "last_payment": {"date": "2026-11-15", "amount_eur": 10.99, "result": "success"}, "auto_renewal": True},
    "devices": ["Samsung Smart TV", "iPhone"],
    "password_hash": "x", "session_token": "y",
}}


def platform_api(request: httpx.Request) -> httpx.Response:
    """A stand-in for the team's platform: answers by the session it is given, like a real `/me` endpoint."""
    assert request.headers["Accept"] == "application/json"
    assert request.url.path == "/api/me"
    cookie = request.headers.get("cookie", "")
    bearer = request.headers.get("authorization", "")
    session = cookie.removeprefix("bgsess=") if cookie else bearer.removeprefix("Bearer ")
    if session == "sess-48213":
        return httpx.Response(200, json=RAW_USER)
    if session == "sess-expired":
        return httpx.Response(401, json={"error": "login required"})
    if session == "sess-broken":
        return httpx.Response(500)
    if session == "sess-text":
        return httpx.Response(200, text="not json")
    return httpx.Response(404)


def platform_settings(**overrides):
    values = {"customer_api_url": "https://platform.example/", "customer_api_path": "/api/me", "customer_session_cookie": "bgsess"}
    return make_settings(**{**values, **overrides})


def test_raw_user_records_are_flattened_onto_the_bot_fields():
    flat = normalize_account(RAW_USER)
    assert flat["plan"] == "Standard" and flat["renews_at"] == "2026-12-15" and flat["billed_via"] == "web"
    assert flat["auto_renew"] is True and flat["active_devices"] == ["Samsung Smart TV", "iPhone"]
    assert flat["country"] == "DE" and flat["last_ip"] == "217.160.0.9" and flat["name"] == "Иван Петров"
    assert "subscription" not in flat and "data" not in flat
    assert normalize_account({"plan": "Standard+", "foo": 1}) == {"plan": "Standard+", "foo": 1}  # already flat


@pytest.mark.anyio
async def test_http_directory_forwards_the_session_and_handles_errors():
    http = httpx.AsyncClient(transport=httpx.MockTransport(platform_api))
    directory = HttpCustomerDirectory(platform_settings(), http)
    assert directory.url_for("48213") == "https://platform.example/api/me"
    assert directory.headers_for("sess-48213")["Cookie"] == "bgsess=sess-48213"
    record = await directory.get("48213", "sess-48213")
    assert record["plan"] == "Standard" and record["active_devices"] == ["Samsung Smart TV", "iPhone"]
    assert await directory.get("48213", "sess-unknown") is None
    with pytest.raises(DirectoryError, match="No customer session"):
        await directory.get("48213", None)
    with pytest.raises(DirectoryError, match="not accepted"):
        await directory.get("48213", "sess-expired")
    with pytest.raises(DirectoryError, match="HTTP 500"):
        await directory.get("48213", "sess-broken")
    with pytest.raises(DirectoryError, match="invalid JSON"):
        await directory.get("48213", "sess-text")

    bearer = HttpCustomerDirectory(platform_settings(customer_api_auth="bearer"), http)
    assert bearer.headers_for("sess-48213") == {"Accept": "application/json", "Authorization": "Bearer sess-48213"}
    assert (await bearer.get("48213", "sess-48213"))["plan"] == "Standard"

    templated = HttpCustomerDirectory(platform_settings(customer_api_path="/v2/users/{customer_id}/subscription"), http)
    assert templated.url_for("a/b c") == "https://platform.example/v2/users/a%2Fb%20c/subscription"


def account_sent_to_the_model(claude: FakeClaude) -> dict:
    return json.loads(claude.messages.calls[1]["messages"][-1]["content"][0]["content"])


def scripted_claude() -> FakeClaude:
    claude = FakeClaude()
    claude.messages.script = [
        claude_response([tool_block("get_customer_account", {})], stop_reason="tool_use"),
        claude_response([text_block("Планът ви е Standard.")]),
    ]
    return claude


def test_session_in_the_body_fetches_the_account_as_the_customer():
    claude = scripted_claude()
    http = httpx.AsyncClient(transport=httpx.MockTransport(platform_api))
    with make_client(platform_settings(), claude, http=http) as client:
        assert client.get("/readyz").json()["account_source"] == "customer api"
        assert client.get("/debug/customers").status_code == 404  # no mock endpoints with a real platform
        r = client.post("/v1/chat", json=chat_body("Кой ми е планът?", customer_id="48213", session="sess-48213"), headers=auth())
        assert r.status_code == 200 and r.json()["reply"] == "Планът ви е Standard."
        sent = account_sent_to_the_model(claude)
        assert sent["plan"] == "Standard" and sent["renews_at"] == "2026-12-15" and sent["billed_via"] == "web"
        assert "password_hash" not in sent and "session_token" not in sent  # scrubbed before the model sees it


def test_session_cookie_on_the_request_is_used_when_the_browser_calls_directly():
    claude = scripted_claude()
    http = httpx.AsyncClient(transport=httpx.MockTransport(platform_api))
    with make_client(platform_settings(), claude, http=http) as client:
        r = client.post("/v1/chat", json=chat_body(customer_id="48213"), headers={**auth(), "Cookie": "other=1; bgsess=sess-48213"})
        assert r.status_code == 200
        assert account_sent_to_the_model(claude)["plan"] == "Standard"


def test_missing_or_expired_session_is_a_tool_error_not_a_crash():
    for session, message in [(None, "No customer session came with the request, so the account cannot be fetched."),
                             ("sess-expired", "The customer's session was not accepted by the customer service (expired or logged out).")]:
        claude = scripted_claude()
        http = httpx.AsyncClient(transport=httpx.MockTransport(platform_api))  # the app closes it on shutdown
        with make_client(platform_settings(), claude, http=http) as client:
            body = chat_body(customer_id="48213", **({"session": session} if session else {}))
            assert client.post("/v1/chat", json=body, headers=auth()).status_code == 200
            result = claude.messages.calls[1]["messages"][-1]["content"][0]
            assert result["is_error"] is True and result["content"] == message


def test_customer_api_outage_is_a_tool_error_not_a_crash():
    claude = scripted_claude()

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    with make_client(platform_settings(), claude, http=httpx.AsyncClient(transport=httpx.MockTransport(down))) as client:
        r = client.post("/v1/chat", json=chat_body(customer_id="48213", session="sess-48213"), headers=auth())
        assert r.status_code == 200
        result = claude.messages.calls[1]["messages"][-1]["content"][0]
        assert result["is_error"] is True and result["content"] == "Customer service unavailable: ConnectError"


def test_settings_reject_two_directories_and_bad_values():
    with pytest.raises(ValidationError, match="MOCK_CUSTOMERS and CUSTOMER_API_URL"):
        make_settings(mock_customers=True, customer_api_url="https://platform.example")
    with pytest.raises(ValidationError, match="start with /"):
        make_settings(customer_api_path="me")
    with pytest.raises(ValidationError, match="cookie name"):
        make_settings(customer_session_cookie="bad name")
    with pytest.raises(ValidationError, match="16 characters"):
        make_settings(api_keys="short")


@pytest.mark.anyio
async def test_mock_directory_returns_copies():
    directory = MockCustomerDirectory(today=TODAY)
    record = await directory.get("c_1001", None)
    record["plan"] = "changed"
    assert (await directory.get("c_1001", None))["plan"] != "changed"
    assert await directory.get("c_9999", None) is None


@pytest.fixture
def anyio_backend():
    return "asyncio"
