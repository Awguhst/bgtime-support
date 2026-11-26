"""The debug console's endpoints: /debug/config and the history of real conversations."""
import base64
import json

import anthropic
import httpx

from app.conversations import ConversationStore
from conftest import API_KEY, auth, chat_body, claude_response, make_client, make_settings, text_block, tool_block

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def test_config_describes_the_server(client):
    cfg = client.get("/debug/config").json()
    assert cfg["auth_required"] is True and cfg["account_source"] == "request only" and cfg["mock_customers"] is False
    assert cfg["model"] == "claude-haiku-5-5" and cfg["limits"]["max_images_per_message"] == 4
    assert cfg["conversations"] == 0


def test_conversation_is_recorded_and_can_be_reopened(client, claude):
    claude.messages.script = [
        claude_response([tool_block("get_customer_account", {})], stop_reason="tool_use"),
        claude_response([text_block("Планът ви е Standard.")]),
        claude_response([text_block("Подновява се на 15 ноември. [ESCALATE]")]),
    ]
    body = chat_body("Кой ми е планът?", conversation_id="conv_1", customer_ip="217.160.0.1",
                     customer={"name": "Иван Петров", "plan": "Standard", "card_number": "4242424242424242"})
    first = client.post("/v1/chat", json=body, headers=auth())
    assert first.status_code == 200 and first.json()["conversation_id"] == "conv_1"

    body["messages"] += [{"role": "assistant", "content": first.json()["reply"]}, {"role": "user", "content": "И кога?"}]
    second = client.post("/v1/chat", json=body, headers=auth()).json()
    assert second["escalate"] is True

    listed = client.get("/debug/conversations").json()
    assert [c["conversation_id"] for c in listed] == ["conv_1"]
    summary = listed[0]
    assert summary["customer_name"] == "Иван Петров" and summary["title"] == "Кой ми е планът?"
    assert summary["preview"] == "Подновява се на 15 ноември." and summary["message_count"] == 4
    assert summary["escalate"] is True and summary["has_screenshots"] is False

    full = client.get("/debug/conversations/conv_1").json()
    assert full["requests"] == 2 and full["customer_ip"] == "217.160.0.1" and full["customer_id"] == "c_1"
    assert [m["role"] for m in full["messages"]] == ["user", "assistant", "user", "assistant"]
    assert full["usage"]["tool_calls"] == ["get_customer_account"] and full["usage"]["input_tokens"] == 300
    assert "card_number" not in json.dumps(full) and "4242" not in json.dumps(full)  # the account is not stored
    assert client.get("/debug/config").json()["conversations"] == 1


def test_screenshots_are_kept_as_findings_only(client, claude):
    report = {"summary": "Error dialog", "device_or_app": "TV app", "visible_text": ["Код 1003"], "error_messages": [],
              "channels_or_shows": [], "problem_signs": [], "unclear": "", "related_to_support": True}
    claude.messages.script = [
        claude_response([tool_block("report_screenshot", report)], stop_reason="tool_use", input_tokens=900),
        claude_response([text_block("Код 1003 е проблем с връзката.")]),
    ]
    body = chat_body("", conversation_id="conv_img")
    body["messages"][0]["images"] = [{"name": "tv.png", "media_type": "image/png", "data": base64.b64encode(PNG_1PX).decode()}]
    assert client.post("/v1/chat", json=body, headers=auth()).status_code == 200
    stored = client.get("/debug/conversations/conv_img").json()
    image = stored["messages"][0]["images"][0]
    assert image["name"] == "tv.png" and 'visible_text: "Код 1003"' in image["findings"] and "data" not in image
    assert stored["usage"]["screenshot_tokens"] == 900
    summary = client.get("/debug/conversations").json()[0]
    assert summary["title"] == "[снимка]" and summary["has_screenshots"] is True

    # The stored messages continue the conversation as they are: no image upload, no analyst call
    claude.messages.calls.clear()
    body["messages"] = stored["messages"] + [{"role": "user", "content": "какъв беше кодът?"}]
    assert client.post("/v1/chat", json=body, headers=auth()).status_code == 200
    assert len(claude.messages.calls) == 1


def test_without_conversation_id_nothing_is_kept(client):
    assert client.post("/v1/chat", json=chat_body(), headers=auth()).status_code == 200
    assert client.get("/debug/conversations").json() == []


def test_fallback_after_a_claude_outage_is_recorded(client, claude):
    claude.messages.script = [anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))]
    r = client.post("/v1/chat", json=chat_body("ало", conversation_id="conv_down"), headers=auth())
    assert r.status_code == 503
    stored = client.get("/debug/conversations/conv_down").json()
    assert stored["escalate"] is True and stored["messages"][-1]["content"] == r.json()["fallback_reply"]


def test_delete_one_and_all(client):
    for cid in ("a", "b", "c"):
        client.post("/v1/chat", json=chat_body(conversation_id=cid), headers=auth())
    assert [c["conversation_id"] for c in client.get("/debug/conversations").json()] == ["c", "b", "a"]  # newest first
    assert client.delete("/debug/conversations/b").status_code == 204
    assert client.delete("/debug/conversations/b").status_code == 404
    assert client.get("/debug/conversations/b").status_code == 404
    assert client.delete("/debug/conversations").status_code == 204
    assert client.get("/debug/conversations").json() == []


def test_mock_customer_name_is_filled_in():
    with make_client(make_settings(mock_customers=True)) as client:
        client.post("/v1/chat", json=chat_body(conversation_id="x", customer_id="c_1001"), headers=auth())
        listed = client.get("/debug/conversations").json()
        assert listed[0]["customer_name"] == client.get("/debug/customers/c_1001").json()["name"]


def test_history_endpoints_need_the_console():
    with make_client(make_settings(debug_ui=False)) as client:
        client.post("/v1/chat", json=chat_body(conversation_id="x"), headers=auth())
        assert client.get("/debug/conversations").status_code == 404
        assert client.get("/debug/config").status_code == 404


def test_history_survives_a_restart_and_is_bounded(tmp_path):
    settings = make_settings(data_dir=tmp_path, debug_history_limit=2)
    with make_client(settings) as client:
        for cid in ("one", "two", "three"):
            client.post("/v1/chat", json=chat_body(conversation_id=cid), headers=auth())
        assert [c["conversation_id"] for c in client.get("/debug/conversations").json()] == ["three", "two"]
    assert (tmp_path / "conversations.json").is_file()
    with make_client(settings) as client:
        assert [c["conversation_id"] for c in client.get("/debug/conversations").json()] == ["three", "two"]


def test_history_is_shared_between_worker_processes(tmp_path):
    """Two stores over one file stand for two uvicorn workers: what one records, the other lists."""
    settings = make_settings(data_dir=tmp_path)
    with make_client(settings) as worker_a, make_client(settings) as worker_b:
        worker_a.post("/v1/chat", json=chat_body(conversation_id="from-a"), headers=auth())
        assert [c["conversation_id"] for c in worker_b.get("/debug/conversations").json()] == ["from-a"]
        worker_b.post("/v1/chat", json=chat_body(conversation_id="from-b"), headers=auth())
        assert [c["conversation_id"] for c in worker_a.get("/debug/conversations").json()] == ["from-b", "from-a"]
        assert worker_a.get("/debug/conversations/from-b").status_code == 200
        assert worker_b.delete("/debug/conversations").status_code in (200, 204)
        assert worker_a.get("/debug/conversations").json() == []


def test_unreadable_history_file_starts_empty(tmp_path):
    (tmp_path / "conversations.json").write_text("not json", encoding="utf-8")
    assert len(ConversationStore(tmp_path / "conversations.json")) == 0
