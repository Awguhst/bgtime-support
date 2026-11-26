"""The debug console's conversation history (DEBUG_UI=true only; never in production).

The chat endpoint is stateless: every request carries the whole conversation. While the console is
served, the chat router hands each answered request to this store, which keeps the latest transcript per
`conversation_id` so the console can list and reopen real conversations. Screenshots are kept as the
analyst's findings only (the image data is dropped), and the account sent with a request is not stored.
The store lives in memory and, when a data directory is configured, in one
JSON file that survives restarts. The oldest conversations are dropped above `limit`.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import os
import threading
from pathlib import Path

try:
    import fcntl  # Linux: one lock shared by every uvicorn worker process
except ImportError:  # Windows runs a single worker, so the thread lock is enough
    fcntl = None

from .schemas import ChatRequest, ChatResponse, Conversation, ConversationSummary, StoredImage, StoredMessage, UsageTotals

log = logging.getLogger(__name__)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


class ConversationStore:
    def __init__(self, path: Path | None = None, limit: int = 300):
        self.path = path
        self.limit = limit
        self._lock = threading.Lock()
        self._items: dict[str, Conversation] = {}
        self._unwritable_warned = False
        if path is not None:
            self._load()

    # ---- persistence ----
    @contextlib.contextmanager
    def _locked(self):
        """Serialises access across threads and, when the history is a file, across worker processes. The file
        is the source of truth: it is re-read under the lock before every operation, so a conversation recorded
        by one uvicorn worker is listed by the others."""
        with self._lock:
            if self.path is None:
                yield
                return
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                lock_file = open(self.path.with_suffix(".lock"), "a")
            except OSError as e:
                if not self._unwritable_warned:
                    log.warning("conversation history at %s is not writable (%s); keeping it in memory", self.path, e)
                    self._unwritable_warned = True
                yield
                return
            with lock_file:
                if fcntl is not None:
                    fcntl.flock(lock_file, fcntl.LOCK_EX)
                try:
                    self._load()
                    yield
                finally:
                    if fcntl is not None:
                        fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _load(self) -> None:
        if not self.path:
            return
        if not self.path.is_file():
            self._items = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = [Conversation.model_validate(c) for c in raw]
        except (ValueError, OSError) as e:
            log.warning("conversation history at %s could not be read (%s); starting empty", self.path, e)
            return
        items.sort(key=lambda c: c.updated_at)
        self._items = {c.conversation_id: c for c in items[-self.limit:]}

    def _save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps([c.model_dump(mode="json") for c in self._items.values()], ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("conversation history could not be written to %s: %s", self.path, e)

    # ---- recording ----
    def record(self, req: ChatRequest, reply: str, escalate: bool, request_id: str, usage=None,
               screenshots=(), customer_name: str | None = None) -> Conversation | None:
        """Store the conversation as the request carried it plus the reply. Needs `conversation_id`."""
        if not req.conversation_id:
            return None
        findings = {s.name: s.findings for s in screenshots}  # reports for the images of the last message
        messages: list[StoredMessage] = []
        for m in req.messages:
            images = None
            if m.images:
                images = [StoredImage(name=im.name, findings=im.findings or findings.get(im.name)) for im in m.images]
            messages.append(StoredMessage(role=m.role, content=m.content, images=images))
        messages.append(StoredMessage(role="assistant", content=reply))
        now = utcnow()
        with self._locked():
            previous = self._items.pop(req.conversation_id, None)
            totals = previous.usage if previous else UsageTotals()
            if usage is not None:
                totals = UsageTotals(
                    input_tokens=totals.input_tokens + usage.input_tokens,
                    output_tokens=totals.output_tokens + usage.output_tokens,
                    cache_read_tokens=totals.cache_read_tokens + usage.cache_read_tokens,
                    screenshot_tokens=totals.screenshot_tokens + usage.screenshot_tokens,
                    duration_ms=totals.duration_ms + usage.duration_ms,
                    tool_calls=totals.tool_calls + list(usage.tool_calls),
                )
            item = Conversation(
                conversation_id=req.conversation_id, customer_id=req.customer_id,
                customer_name=customer_name or (previous.customer_name if previous else None) or
                (req.customer.name if req.customer and req.customer.name else None),
                customer_ip=req.customer_ip, started_at=previous.started_at if previous else now, updated_at=now,
                messages=messages, escalate=escalate, requests=(previous.requests if previous else 0) + 1,
                usage=totals, last_request_id=request_id,
            )
            self._items[req.conversation_id] = item  # re-inserted last: insertion order is recency order
            while len(self._items) > self.limit:
                del self._items[next(iter(self._items))]
            self._save()
        return item

    def record_response(self, req: ChatRequest, response: ChatResponse, customer_name: str | None = None):
        return self.record(req, response.reply, response.escalate, response.request_id, response.usage,
                           response.screenshots, customer_name)

    # ---- reading ----
    def list(self) -> list[ConversationSummary]:
        with self._locked():
            items = list(self._items.values())
        return [summarize(c) for c in reversed(items)]

    def get(self, conversation_id: str) -> Conversation | None:
        with self._locked():
            return self._items.get(conversation_id)

    def delete(self, conversation_id: str) -> bool:
        with self._locked():
            found = self._items.pop(conversation_id, None) is not None
            if found:
                self._save()
        return found

    def clear(self) -> int:
        with self._locked():
            count = len(self._items)
            self._items.clear()
            self._save()
        return count

    def __len__(self) -> int:
        return len(self._items)


def summarize(c: Conversation) -> ConversationSummary:
    first_user = next((m for m in c.messages if m.role == "user"), None)
    last = c.messages[-1] if c.messages else None
    return ConversationSummary(
        conversation_id=c.conversation_id, customer_id=c.customer_id, customer_name=c.customer_name,
        title=_text_or_image(first_user), preview=_text_or_image(last), message_count=len(c.messages),
        escalate=c.escalate, has_screenshots=any(m.images for m in c.messages),
        started_at=c.started_at, updated_at=c.updated_at,
    )


def _text_or_image(m: StoredMessage | None) -> str:
    if m is None:
        return ""
    text = " ".join(m.content.split())
    if not text and m.images:
        return "[снимка]" if len(m.images) == 1 else f"[{len(m.images)} снимки]"
    return text[:160]
