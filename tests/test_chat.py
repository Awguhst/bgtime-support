import base64
import json

import anthropic
import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.tools.shows import SiteClient
from conftest import BULGARIAN_IP, auth, chat_body, claude_response, make_settings, site_handler, text_block, tool_block

ACCOUNT = {"name": "Иван Петров", "plan": "Standard", "status": "active", "renews_at": "2026-11-15",
           "country": "DE", "last_ip": "217.160.0.1", "payment_method": {"type": "visa", "last4": "4242"}}
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def test_plain_reply(client, claude):
    claude.messages.script = [claude_response([text_block("Абонаментът се подновява на 15 ноември.")])]
    r = client.post("/v1/chat", json=chat_body("Кога се подновява?"), headers={**auth(), "X-Request-ID": "req-abc"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply"] == "Абонаментът се подновява на 15 ноември."
    assert body["escalate"] is False
    assert body["screenshots"] == []
    assert body["request_id"] == "req-abc" == r.headers["X-Request-ID"]
    assert body["usage"]["input_tokens"] == 100 and body["usage"]["cache_read_tokens"] == 50
    call = claude.messages.calls[0]
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "Нова ТВ" in call["system"][0]["text"]  # the live channel list made it into the prompt
    assert [t["name"] for t in call["tools"]] == ["search_shows", "read_link"]  # no account given: no account tool


def test_account_tool_round_trip(client, claude):
    claude.messages.script = [
        claude_response([tool_block("get_customer_account", {})], stop_reason="tool_use"),
        claude_response([text_block("Планът ви е Standard и се подновява на 15 ноември 2026.")]),
    ]
    r = client.post("/v1/chat", json=chat_body("Кой ми е планът?", customer=ACCOUNT), headers=auth())
    assert r.status_code == 200
    assert r.json()["usage"]["tool_calls"] == ["get_customer_account"]
    first, second = claude.messages.calls
    assert [t["name"] for t in first["tools"]] == ["get_customer_account", "search_shows", "read_link"]
    result = second["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and result["is_error"] is False
    assert json.loads(result["content"])["plan"] == "Standard"


@pytest.mark.parametrize("contact", [
    {"name": "Мария Колева", "email": "maria@example.org"},  # a visitor who gave a name and an email
    {"name": "", "email": ""},                               # the fields are there but empty
])
def test_contact_details_alone_are_not_an_account(client, claude, contact):
    r = client.post("/v1/chat", json=chat_body("Кога ми се подновява абонаментът?", customer=contact), headers=auth())
    assert r.status_code == 200
    assert [t["name"] for t in claude.messages.calls[0]["tools"]] == ["search_shows", "read_link"]


def test_empty_account_fields_are_left_out(client, claude):
    claude.messages.script = [
        claude_response([tool_block("get_customer_account", {})], stop_reason="tool_use"),
        claude_response([text_block("Готово.")]),
    ]
    account = {"name": "Иван Петров", "email": "", "plan": "Standard", "status": "suspended", "country": ""}
    client.post("/v1/chat", json=chat_body("Активен ли е абонаментът ми?", customer=account), headers=auth())
    sent = json.loads(claude.messages.calls[1]["messages"][-1]["content"][0]["content"])
    assert sent == {"name": "Иван Петров", "plan": "Standard", "status": "suspended"}


def test_sensitive_account_fields_never_reach_the_model(client, claude):
    claude.messages.script = [
        claude_response([tool_block("get_customer_account", {})], stop_reason="tool_use"),
        claude_response([text_block("Готово.")]),
    ]
    account = {**ACCOUNT, "card_number": "4242424242424242", "password_hash": "x", "api_token": "y"}
    client.post("/v1/chat", json=chat_body("тест", customer=account), headers=auth())
    sent = json.loads(claude.messages.calls[1]["messages"][-1]["content"][0]["content"])
    assert "card_number" not in sent and "password_hash" not in sent and "api_token" not in sent
    assert sent["payment_method"] == {"type": "visa", "last4": "4242"}


def test_search_tool_sees_the_site_as_the_customer(client, claude):
    claude.messages.script = [
        claude_response([tool_block("search_shows", {"query": "златното момче"})], stop_reason="tool_use"),
        claude_response([text_block("Златното момче е по bTV Lady, който не е достъпен от България.")]),
    ]
    body = chat_body("има ли златното момче", customer={**ACCOUNT, "country": "BG", "last_ip": BULGARIAN_IP})
    r = client.post("/v1/chat", json=body, headers=auth())
    assert r.status_code == 200
    result = json.loads(claude.messages.calls[1]["messages"][-1]["content"][0]["content"])
    assert result["searched_from"] == "BG"
    assert result["recordings"] == []  # hidden for Bulgarian viewers
    assert result["hidden_from_this_customer"][0]["channel"] == "bTV Lady"


def test_escalation_marker(client, claude):
    claude.messages.script = [claude_response([text_block("Предавам ви на колега. [ESCALATE]")])]
    body = client.post("/v1/chat", json=chat_body("искам човек"), headers=auth()).json()
    assert body["escalate"] is True and body["reply"] == "Предавам ви на колега."


def test_language_guard_rewrites_stray_english(client, claude):
    claude.messages.script = [
        claude_response([text_block("Разбирам, but каналът работи нормално при нас.")]),
        claude_response([text_block("Разбирам, но каналът работи нормално при нас.")]),
    ]
    body = client.post("/v1/chat", json=chat_body("не ми работи нова"), headers=auth()).json()
    assert body["reply"] == "Разбирам, но каналът работи нормално при нас."
    assert "but" in claude.messages.calls[1]["messages"][0]["content"]  # the rewrite request names the word


def test_screenshot_is_analysed_and_reported(client, claude):
    report = {"summary": "Error dialog in the TV app", "device_or_app": "Android TV app", "visible_text": ["Код 1003"],
              "error_messages": ["Код 1003"], "channels_or_shows": ["Нова Спорт"], "problem_signs": ["dialog"],
              "unclear": "", "related_to_support": True}
    claude.messages.script = [
        claude_response([tool_block("report_screenshot", report)], stop_reason="tool_use", input_tokens=900),
        claude_response([text_block("Съобщението Код 1003 означава проблем с връзката.")]),
    ]
    body = chat_body("това ми излиза")
    body["messages"][0]["images"] = [{"name": "tv.png", "media_type": "image/png", "data": base64.b64encode(PNG_1PX).decode()}]
    r = client.post("/v1/chat", json=body, headers=auth())
    assert r.status_code == 200
    out = r.json()
    assert out["screenshots"][0]["summary"] == "Error dialog in the TV app"
    assert 'visible_text: "Код 1003"' in out["screenshots"][0]["findings"]
    assert out["usage"]["screenshot_tokens"] == 900
    analyst_call, chat_call = claude.messages.calls
    assert analyst_call["tool_choice"] == {"type": "tool", "name": "report_screenshot"}
    assert analyst_call["messages"][0]["content"][0]["type"] == "image"
    assert chat_call["messages"][0]["content"].startswith('<screenshot n="1" name="tv.png">')
    assert chat_call["messages"][0]["content"].endswith("това ми излиза")


def test_findings_are_reused_without_the_image(client, claude):
    body = chat_body("какъв беше кодът?")
    body["messages"] = [
        {"role": "user", "content": "това ми излиза",
         "images": [{"name": "tv.png", "findings": "summary: Error dialog\nvisible_text: \"Код 1003\""}]},
        {"role": "assistant", "content": "Код 1003 означава проблем с връзката."},
        {"role": "user", "content": "какъв беше кодът?"},
    ]
    r = client.post("/v1/chat", json=body, headers=auth())
    assert r.status_code == 200
    assert r.json()["screenshots"] == []  # reports are returned only for the last message
    assert len(claude.messages.calls) == 1  # no analyst call
    assert "<screenshot" in claude.messages.calls[0]["messages"][0]["content"]


@pytest.mark.parametrize("body, detail", [
    ({"customer_id": "c_1", "messages": [{"role": "assistant", "content": "x"}]}, "last message must be from the user"),
    ({"customer_id": "c_1", "messages": [{"role": "user", "content": "  "}]}, "message is empty"),
    ({"customer_id": "c_1", "messages": [{"role": "user", "content": "x", "images": [{"name": "a.png", "data": "!!!"}]}]}, "not valid base64"),
    ({"customer_id": "c_1", "messages": [{"role": "user", "content": "x", "images": [{"name": "a.png"}]}]}, "send data (base64) or findings"),
    ({"customer_id": "c_1", "messages": [{"role": "user", "content": "x", "images": [{"name": "a.png", "data": "AAAA"}] * 5}]}, "At most 4 images"),
])
def test_invalid_requests(client, body, detail):
    r = client.post("/v1/chat", json=body, headers=auth())
    assert r.status_code == 422, r.text
    assert detail in r.json()["detail"]


def test_schema_validation_errors(client):
    r = client.post("/v1/chat", json=chat_body(customer_ip="not-an-ip"), headers=auth())
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "customer_ip"]
    assert client.post("/v1/chat", json={"customer_id": "c_1", "messages": []}, headers=auth()).status_code == 422
    assert client.post("/v1/chat", json={"messages": [{"role": "user", "content": "x"}]}, headers=auth()).status_code == 422


def test_claude_outage_returns_503_with_fallback(client, claude):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    claude.messages.script = [anthropic.APIConnectionError(request=request)]
    r = client.post("/v1/chat", json=chat_body(), headers=auth())
    assert r.status_code == 503
    body = r.json()
    assert body["escalate"] is True and "support@bgtime.tv" in body["fallback_reply"]
    assert r.headers["Retry-After"] == "10"


def test_truncated_reply_is_retried_with_more_room(client, claude):
    claude.messages.script = [
        claude_response([text_block("Код 1")], stop_reason="max_tokens", output_tokens=1200),
        claude_response([text_block("Код 1003 означава проблем с връзката.")]),
    ]
    body = client.post("/v1/chat", json=chat_body("това ми излиза"), headers=auth()).json()
    assert body["reply"] == "Код 1003 означава проблем с връзката." and body["escalate"] is False
    first, second = claude.messages.calls
    assert second["max_tokens"] == 2 * first["max_tokens"]


def test_still_truncated_reply_hands_off(client, claude):
    claude.messages.script = [claude_response([text_block("Код 1")], stop_reason="max_tokens")] * 2
    body = client.post("/v1/chat", json=chat_body("това ми излиза"), headers=auth()).json()
    assert body["escalate"] is True and "support@bgtime.tv" in body["reply"]
    assert len(claude.messages.calls) == 2


def test_tool_limit_hands_off(client, claude):
    claude.messages.script = [claude_response([tool_block("search_shows", {"query": "x"})], stop_reason="tool_use")] * 5
    body = client.post("/v1/chat", json=chat_body("има ли х"), headers=auth()).json()
    assert body["escalate"] is True
    assert len(claude.messages.calls) == 4  # 1 + MAX_TOOL_ROUNDS


def test_body_size_limit():
    settings = make_settings(max_body_bytes=500)
    app = create_app(settings, claude=__import__("conftest").FakeClaude(),
                     site=SiteClient(settings, transport=httpx.MockTransport(site_handler)))
    with TestClient(app) as client:
        r = client.post("/v1/chat", json=chat_body("x" * 600), headers=auth())
        assert r.status_code == 413
        assert client.post("/v1/chat", json=chat_body("ok"), headers=auth()).status_code == 200


def test_history_is_trimmed_and_starts_with_the_user():
    settings = make_settings(max_history=3)
    claude = __import__("conftest").FakeClaude()
    app = create_app(settings, claude=claude, site=SiteClient(settings, transport=httpx.MockTransport(site_handler)))
    with TestClient(app) as client:
        msgs = [{"role": "user", "content": "1"}, {"role": "assistant", "content": "2"},
                {"role": "user", "content": "3"}, {"role": "assistant", "content": "4"}, {"role": "user", "content": "5"}]
        assert client.post("/v1/chat", json={"customer_id": "c", "messages": msgs}, headers=auth()).status_code == 200
        sent = claude.messages.calls[0]["messages"]
        assert [m["content"] for m in sent] == ["3", "4", "5"]


def sse_events(text: str) -> list[dict]:
    return [json.loads(chunk.split("data:", 1)[1]) for chunk in text.split("\n\n") if chunk.startswith("data:")]


def test_stream_sends_the_reply_as_it_is_written(client, claude):
    claude.messages.script = [
        claude_response([tool_block("search_shows", {"query": "Игри на волята"})], stop_reason="tool_use"),
        claude_response([text_block("Игри на волята е по Нова ТВ.")]),
    ]
    r = client.post("/v1/chat/stream", json=chat_body("ima li igri na volqta", conversation_id="conv_s1"), headers=auth())
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = sse_events(r.text)
    assert [e["type"] for e in events[:3]] == ["round", "tool", "round"]
    assert events[1]["name"] == "search_shows"
    deltas = [e["text"] for e in events if e["type"] == "delta"]
    assert len(deltas) > 1 and "".join(deltas) == "Игри на волята е по Нова ТВ."
    done = events[-1]
    assert done["type"] == "done" and done["reply"] == "Игри на волята е по Нова ТВ." and done["escalate"] is False
    assert done["usage"]["tool_calls"] == ["search_shows"] and done["conversation_id"] == "conv_s1"
    assert client.get("/debug/conversations/conv_s1", headers=auth()).json()["messages"][-1]["content"] == done["reply"]


def test_stream_reports_an_upstream_failure_like_chat_does(client, claude):
    claude.messages.script = [anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))]
    r = client.post("/v1/chat/stream", json=chat_body(), headers=auth())
    assert r.status_code == 200
    last = sse_events(r.text)[-1]
    assert last["type"] == "error" and last["status"] == 503 and last["escalate"] is True
    assert last["fallback_reply"].startswith("Съжаляваме")


def test_stream_needs_the_api_key(client):
    r = client.post("/v1/chat/stream", json=chat_body())
    assert r.status_code == 401 and r.headers["content-type"].startswith("application/json")
