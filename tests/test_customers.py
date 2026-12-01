"""The account sources: the account sent with the request, and the generated test customers."""
import datetime as dt
import json

import pytest
from pydantic import ValidationError

from app.customers import MockCustomerDirectory, generate_customers
from app.schemas import CustomerRecord
from conftest import FakeClaude, auth, claude_response, make_client, make_settings, text_block, tool_block

TODAY = dt.date(2026, 11, 26)


def test_generated_customers_are_deterministic_varied_and_consistent():
    first, second = generate_customers(24, 2026, TODAY), generate_customers(24, 2026, TODAY)
    assert first == second and first != generate_customers(24, 7, TODAY)
    assert len({c["customer_id"] for c in first}) == 25  # 24 generated plus the pinned US viewer
    assert len({c["name"] for c in first}) == 25
    assert {c["status"] for c in first} == {"active", "suspended", "canceled", "ended", None}  # None: never subscribed
    assert {c["billed_via"] for c in first} >= {"web", "apple"}
    assert any(c["country"] == "BG" and c["last_ip"].startswith("212.5.128.") for c in first)  # the geo case
    us = first[-1]
    assert us["customer_id"] == "c_1025" and us["country"] == "US" and us["plan"] == "Standard+"
    assert us["status"] == "active" and "Roku" in us["active_devices"]
    for c in first:
        CustomerRecord.model_validate(c)  # the shape the request's `customer` field takes
        assert c["email"].endswith("@example.com")
        if c["status"] == "active":
            assert c["renews_at"] > TODAY.isoformat() and c["last_payment"]["result"] == "success" and c["auto_renew"]
        elif c["status"] == "suspended":
            assert c["renews_at"] <= TODAY.isoformat() and c["last_payment"]["result"] == "declined"
        elif c["status"] == "canceled":
            assert c["cancelled_at"] <= TODAY.isoformat() < c["access_until"] and c["auto_renew"] is False
        elif c["status"] == "ended":
            assert c["expired_at"] < TODAY.isoformat() and c["renews_at"] is None
        else:
            assert c["plan"] is None and c["last_payment"] is None and c["registered_at"]
        if c["billed_via"] == "web" and c["payment_method"]["type"] in ("visa", "mastercard"):
            assert len(c["payment_method"]["last4"]) == 4


def test_mock_customer_endpoints_serve_accounts_in_the_request_shape():
    with make_client(make_settings(mock_customers=True)) as client:
        assert client.get("/readyz").json()["account_source"] == "mock customers"
        listed = client.get("/debug/customers").json()
        assert len(listed) == 25 and listed[0]["customer_id"] == "c_1001"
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

        # an ID that is not a test customer is a real request without an account: no account tool is offered
        r = client.post("/v1/chat", json={**body, "customer_id": "575a89a8005122497e000014"}, headers=auth())
        assert r.status_code == 200
        assert "get_customer_account" not in [t["name"] for t in claude.messages.calls[2]["tools"]]
        result = claude.messages.calls[3]["messages"][-1]["content"][0]  # and a call to it anyway finds nothing
        assert result["is_error"] is True and result["content"] == "No account found for this customer."


def test_a_real_account_sent_with_the_request_wins_over_the_test_customers():
    claude = FakeClaude()
    claude.messages.script = [
        claude_response([tool_block("get_customer_account", {})], stop_reason="tool_use"),
        claude_response([text_block("Готово.")]),
    ] * 2
    real = {"email": "real@example.org", "plan": "Standard+", "status": "active", "renews_at": "2026-12-15"}
    with make_client(make_settings(mock_customers=True), claude) as client:
        for customer_id in ("575a89a8005122497e000014", "c_1003"):  # an unknown ID, and one that is a test customer
            body = {"customer_id": customer_id, "customer": real,
                    "messages": [{"role": "user", "content": "Кой ми е планът?"}]}
            assert client.post("/v1/chat", json=body, headers=auth()).status_code == 200
            result = claude.messages.calls[-1]["messages"][-1]["content"][0]
            assert result["is_error"] is False and json.loads(result["content"]) == real


def test_settings_reject_bad_values():
    with pytest.raises(ValidationError, match="16 characters"):
        make_settings(api_keys="short")


@pytest.mark.anyio
async def test_mock_directory_returns_copies():
    directory = MockCustomerDirectory(today=TODAY)
    record = await directory.get("c_1001")
    record["plan"] = "changed"
    assert (await directory.get("c_1001"))["plan"] != "changed"
    assert await directory.get("c_9999") is None


@pytest.fixture
def anyio_backend():
    return "asyncio"
