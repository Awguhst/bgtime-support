"""Test doubles: a scripted Claude client, a bgtime.tv site served from canned HTML and a link fetcher that
never touches the network."""
from __future__ import annotations

import re
import types

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.tools.shows import SiteClient

API_KEY = "test-key-0123456789abcdef"
BULGARIAN_IP = "212.5.128.1"

GUIDE_PAGE = '{"channels":[{"key":"novatv","title":"Нова ТВ"},{"key":"novasport","title":"Nova Sport"},{"key":"bnt1","title":"БНТ 1"}]}'


def search_page(query: str, uip: str) -> str:
    """A search result page: 'Игри на волята' on Нова ТВ for everyone; 'Златното момче' on bTV Lady and
    'Футбол efbet Лига' on Diema Sport (the DiemaXtra package, outside the guide) only for viewers outside
    Bulgaria (the real site hides both for Bulgarian IPs)."""
    cards = []
    if "волята" in query:
        cards.append('<a href="/tv/program/100" class="show-item novatv"><span class="first-title">Игри на волята</span></a>')
        cards.append('<a href="/tv/program/100/1" class="show-item novatv"><span class="first-title">Игри на волята</span>'
                     '<span class="description">16.11.2026 18:57:00<br>с. 2, еп. 20</span></a>')
        cards.append('<a href="/tv/program/100/2" class="show-item novatv"><span class="first-title">Игри на волята</span>'
                     '<span class="description">17.11.2026 18:57:00<br>с. 2, еп. 21</span></a>')
    if "момче" in query and not uip.startswith("212.5."):
        cards.append('<a href="/tv/program/200/9" class="show-item btvlady"><span class="first-title">Златното момче</span>'
                     '<span class="description">15.11.2026 20:00:00<br>еп. 143</span></a>')
    if "efbet" in query.lower() and not uip.startswith("212.5."):
        cards.append('<a href="/tv/program/300/4" class="show-item diemasport"><span class="first-title">Футбол efbet Лига</span>'
                     '<span class="description">27.11.2026 20:25:00<br>Лудогорец - Левски</span></a>')
    return "<html><body>" + "".join(cards) + "</body></html>"


def site_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/tv_program":
        return httpx.Response(200, text=GUIDE_PAGE)
    if request.url.path == "/search/":
        return httpx.Response(200, text=search_page(request.url.params.get("s", ""), request.url.params.get("uip", "")))
    return httpx.Response(404)


def text_block(text: str):
    return types.SimpleNamespace(type="text", text=text)


def tool_block(name: str, tool_input: dict, block_id: str = "tu_1"):
    return types.SimpleNamespace(type="tool_use", name=name, input=tool_input, id=block_id)


def claude_response(blocks, stop_reason="end_turn", input_tokens=100, output_tokens=10, cached=50):
    return types.SimpleNamespace(content=list(blocks), stop_reason=stop_reason,
                                 usage=types.SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                                                             cache_read_input_tokens=cached))


class FakeMessages:
    def __init__(self):
        self.script: list = []   # responses (or exceptions) returned in order; then a default reply
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0) if self.script else claude_response([text_block("Здравейте, с какво да помогна?")])
        if isinstance(item, Exception):
            raise item
        return item

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0) if self.script else claude_response([text_block("Здравейте, с какво да помогна?")])
        return FakeStream(item)


class FakeStream:
    """The SDK's stream helper: the text arrives word by word, then the whole message."""

    def __init__(self, item):
        self.item = item

    async def __aenter__(self):
        if isinstance(self.item, Exception):
            raise self.item
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        for block in self.item.content:
            if block.type == "text":
                for piece in re.split(r"(?<= )", block.text):
                    if piece:
                        yield types.SimpleNamespace(type="text", text=piece, snapshot="")

    async def get_final_message(self):
        return self.item


class FakeClaude:
    def __init__(self):
        self.messages = FakeMessages()

    async def close(self):
        pass


class FakeSandbox:
    """Stands in for the fetcher process: answers every job with `result` (or with result(job) if callable)."""

    PAGE = {"status": "ok", "host": "example.com", "final_url": "https://example.com/page", "title": "Example",
            "description": "", "text": "Примерна страница за проверка.", "truncated": False, "bytes": 512,
            "redirected": False}

    def __init__(self, result=None):
        self.result = result or self.PAGE
        self.jobs: list[dict] = []

    async def run(self, job: dict) -> dict:
        self.jobs.append(job)
        return self.result(job) if callable(self.result) else self.result


def make_settings(**overrides) -> Settings:
    values = {"anthropic_api_key": "sk-ant-test", "api_keys": API_KEY, "debug_ui": True, "log_level": "WARNING",
              "claude_effort": "low", "mock_customers": False, "cors_origins": "", "anthropic_model": "claude-haiku-5-5",
              "screenshot_model": "", "max_history": 20, "max_body_bytes": 30 * 1024 * 1024}
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture(autouse=True)
def history_file(tmp_path, monkeypatch):
    """Every test's console history goes to its own temporary file, never to the repository's data/."""
    import app.main
    path = tmp_path / "conversations.json"
    monkeypatch.setattr(app.main, "HISTORY_FILE", path)
    return path


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def claude() -> FakeClaude:
    return FakeClaude()


def make_client(settings: Settings, claude: FakeClaude | None = None, sandbox: FakeSandbox | None = None) -> TestClient:
    """An app with the fake Claude, the canned site and a fake link fetcher; use as a context manager."""
    site = SiteClient(settings, transport=httpx.MockTransport(site_handler))
    return TestClient(create_app(settings, claude=claude or FakeClaude(), site=site, link_sandbox=sandbox or FakeSandbox()))


@pytest.fixture
def client(settings, claude):
    with make_client(settings, claude) as test_client:
        yield test_client


def auth(key: str = API_KEY) -> dict:
    return {"X-API-Key": key}


def chat_body(text: str = "Здравей", **extra) -> dict:
    return {"customer_id": "c_1", "messages": [{"role": "user", "content": text}], **extra}
