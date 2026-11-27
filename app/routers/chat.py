from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..auth import require_api_key
from ..chat import FALLBACK_REPLY, ChatService, UpstreamError
from ..customers import MockCustomerDirectory
from ..schemas import ChatRequest, ChatResponse, ErrorResponse, UpstreamErrorResponse

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["chat"], dependencies=[Depends(require_api_key)])
PING_SECONDS = 15  # a comment line keeps the connection alive while a tool or the model is quiet


@router.post(
    "/chat",
    response_model=ChatResponse,
    summary="Answer the customer's latest message",
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        413: {"model": ErrorResponse, "description": "Body or an image too large"},
        422: {"model": ErrorResponse, "description": "Invalid request (see detail)"},
        503: {"model": UpstreamErrorResponse,
              "description": "Claude could not be reached; show `fallback_reply` and hand off"},
    },
)
async def chat(req: ChatRequest, request: Request) -> ChatResponse:
    """Stateless: send the whole conversation every time, oldest message first, ending with the customer's
    new message. The bot answers in Bulgarian. `escalate` is true when a human should take over now
    (refunds, payment disputes, unsolved technical problems, the customer asks for a person).

    The bot only ever sees the account of the customer it talks to: send it as JSON in `customer` (your
    backend has already authenticated the customer and has the account at hand). Without it the bot answers
    without account data, or, with `MOCK_CUSTOMERS=true`, looks a test customer up by `customer_id`.
    Screenshots go in `images` of a user message (base64); the response returns one report per image in
    `screenshots`, and on later turns the same message is sent back with the image's `findings` instead of
    its `data`.

    When the customer sends a web link, the bot may open it and answer from the page. `links` reports every
    link it tried; a link that was not opened (unsafe, suspicious, not public, unreachable) comes with a
    Bulgarian `notice`, which is already appended to `reply`.

    `conversation_id` is echoed back. With `DEBUG_UI=true` the conversation is also kept for the debug
    console (`GET /debug/conversations`), without image data or account.
    """
    service: ChatService = request.app.state.chat
    store = getattr(request.app.state, "conversations", None)
    keep = store is not None and bool(req.conversation_id)
    try:
        response = await service.chat(req, request.state.request_id)
    except UpstreamError as e:
        if keep:  # the platform shows fallback_reply and hands off, so that is what the history shows too
            store.record(req, FALLBACK_REPLY, True, request.state.request_id, screenshots=e.screenshots,
                         customer_name=await _customer_name(request, req))
        raise
    if keep:
        store.record_response(req, response, customer_name=await _customer_name(request, req))
    return response


STREAM_EXAMPLE = (
    'data: {"type": "round"}\n\n'
    'data: {"type": "tool", "name": "get_customer_account"}\n\n'
    'data: {"type": "round"}\n\n'
    'data: {"type": "delta", "text": "Абонаментът ви "}\n\n'
    'data: {"type": "delta", "text": "се подновява на 15 ноември."}\n\n'
    'data: {"type": "done", "reply": "Абонаментът ви се подновява на 15 ноември.", "escalate": false, '
    '"screenshots": [], "links": [], "request_id": "4f1c0b2e9a7d4b3c", "conversation_id": "conv_8f2a", '
    '"usage": {"input_tokens": 6120, "output_tokens": 48, "cache_read_tokens": 5900, "screenshot_tokens": 0, '
    '"tool_calls": ["get_customer_account"], "duration_ms": 2300}}\n\n'
)


@router.post(
    "/chat/stream",
    summary="Answer the customer's latest message, streamed as it is written",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {"example": STREAM_EXAMPLE}},
              "description": "Server-sent events; the `done` event is the `/v1/chat` response"},
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        413: {"model": ErrorResponse, "description": "Body or an image too large"},
        422: {"model": ErrorResponse, "description": "Invalid request (see detail)"},
    },
)
async def chat_stream(req: ChatRequest, request: Request) -> StreamingResponse:
    """The same request and the same answer as `POST /v1/chat`, as a stream of server-sent events (one JSON
    object per `data:` line) so the reply can be shown while it is being written:

    - `round`: the model starts (again, after tools ran); discard any text shown so far.
    - `delta`: the next piece of the reply, in order. After the bot has read a web page there are none:
      that reply is checked first and arrives whole in `done`.
    - `tool`: the bot is calling a tool (`name`).
    - `done`: the complete `/v1/chat` response. Show its `reply`: it can differ slightly from the joined
      deltas (the language guard, or a fallback).
    - `error`: what `/v1/chat` would have answered with: `status` and `detail`; for 503 also `fallback_reply`,
      `escalate` and `screenshots`.
    """
    service: ChatService = request.app.state.chat
    store = getattr(request.app.state, "conversations", None)
    keep = store is not None and bool(req.conversation_id)
    request_id = request.state.request_id
    queue: asyncio.Queue[dict] = asyncio.Queue()

    async def run():
        try:
            response = await service.chat(req, request_id, on_event=queue.put)
            if keep:
                store.record_response(req, response, customer_name=await _customer_name(request, req))
            await queue.put({"type": "done", **response.model_dump(mode="json")})
        except UpstreamError as e:
            if keep:
                store.record(req, FALLBACK_REPLY, True, request_id, screenshots=e.screenshots,
                             customer_name=await _customer_name(request, req))
            await queue.put({"type": "error", "status": 503, "request_id": request_id,
                             "detail": "The language model could not be reached; show fallback_reply and hand off",
                             "fallback_reply": FALLBACK_REPLY, "escalate": True,
                             "screenshots": [s.model_dump(mode="json") for s in e.screenshots]})
        except HTTPException as e:
            await queue.put({"type": "error", "status": e.status_code, "detail": e.detail, "request_id": request_id})
        except Exception:
            log.exception("unhandled error in streamed chat")
            await queue.put({"type": "error", "status": 500, "detail": "Internal server error", "request_id": request_id})

    async def events():
        task = asyncio.create_task(run())
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), PING_SECONDS)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                if event["type"] in ("done", "error"):
                    return
        finally:
            if not task.done():  # the client went away: stop paying for the answer
                task.cancel()

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _customer_name(request: Request, req: ChatRequest) -> str | None:
    """For the console's list: the name sent with the request, else the generated customer's name."""
    if req.customer and req.customer.name:
        return req.customer.name
    directory = getattr(request.app.state, "directory", None)
    if isinstance(directory, MockCustomerDirectory):
        record = await directory.get(req.customer_id)
        return record.get("name") if record else None
    return None
