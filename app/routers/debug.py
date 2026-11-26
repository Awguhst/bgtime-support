"""Testing aids, never for production.

- `mock_router` (MOCK_CUSTOMERS=true): the generated customers at /debug/customers
  (`GET .../customers/{customer_id}` -> account JSON or 404), the same shape your backend sends in the
  chat request's `customer` field. The bot looks them up by ID when a request carries no account.
- `console_router` (DEBUG_UI=true): what the debug console needs from the server: its configuration at
  /debug/config and the history of real conversations held through POST /v1/chat at /debug/conversations.
- `mount_debug_console` (DEBUG_UI=true): the static console page at /debug/.
"""
from __future__ import annotations

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import Settings
from ..conversations import ConversationStore
from ..customers import MockCustomerDirectory
from ..schemas import Conversation, ConversationSummary, CustomerRecord, DebugConfig, ErrorResponse, Limits

mock_router = APIRouter(prefix="/debug", tags=["debug"])
console_router = APIRouter(prefix="/debug", tags=["debug"])


def _directory(request: Request) -> MockCustomerDirectory:
    directory = getattr(request.app.state, "directory", None)
    if not isinstance(directory, MockCustomerDirectory):
        raise HTTPException(status_code=404, detail="Mock customers are not enabled (MOCK_CUSTOMERS=false)")
    return directory


def _store(request: Request) -> ConversationStore:
    store = getattr(request.app.state, "conversations", None)
    if store is None:
        raise HTTPException(status_code=404, detail="The conversation history is not enabled (DEBUG_UI=false)")
    return store


@mock_router.get("/customers", response_model=list[CustomerRecord], summary="The generated test customers")
async def list_customers(request: Request) -> list[dict]:
    """Every generated customer, with `customer_id`. Testing only (MOCK_CUSTOMERS=true)."""
    return _directory(request).list()


@mock_router.get("/customers/{customer_id}", response_model=CustomerRecord, summary="One generated test customer",
                 responses={404: {"model": ErrorResponse, "description": "No such customer"}})
async def get_customer(customer_id: str, request: Request) -> dict:
    """The account as JSON (the shape the chat request's `customer` field takes), or 404."""
    record = await _directory(request).get(customer_id)
    if record is None:
        raise HTTPException(status_code=404, detail="No account found for this customer.")
    return record


@console_router.get("/config", response_model=DebugConfig, summary="What the debug console needs to know")
async def debug_config(request: Request) -> DebugConfig:
    """The model, whether an API key is needed, where accounts come from and the request limits."""
    s: Settings = request.app.state.settings
    state = request.app.state
    return DebugConfig(
        version=__version__, model=s.anthropic_model, screenshot_model=s.screenshot_model_name, effort=s.claude_effort,
        auth_required=bool(s.api_key_set), account_source=state.accounts.mode, mock_customers=s.mock_customers,
        limits=Limits(max_history=s.max_history, max_message_chars=s.max_message_chars,
                      max_images_per_message=s.max_images_per_message, max_image_bytes=s.max_image_bytes),
        conversations=len(_store(request)),
    )


@console_router.get("/conversations", response_model=list[ConversationSummary],
                    summary="Conversations held through POST /v1/chat, newest first")
async def list_conversations(request: Request) -> list[ConversationSummary]:
    """Every conversation that carried a `conversation_id` since the history was last cleared
    (the newest `DEBUG_HISTORY_LIMIT` of them)."""
    return _store(request).list()


@console_router.get("/conversations/{conversation_id}", response_model=Conversation, summary="One conversation",
                    responses={404: {"model": ErrorResponse, "description": "No such conversation"}})
async def get_conversation(conversation_id: str, request: Request) -> Conversation:
    """The transcript as the last request carried it plus the bot's reply. `messages` can be sent back
    as they are to continue the conversation."""
    item = _store(request).get(conversation_id)
    if item is None:
        raise HTTPException(status_code=404, detail="No such conversation.")
    return item


@console_router.delete("/conversations/{conversation_id}", status_code=204, summary="Forget one conversation",
                       responses={404: {"model": ErrorResponse, "description": "No such conversation"}})
async def delete_conversation(conversation_id: str, request: Request) -> Response:
    if not _store(request).delete(conversation_id):
        raise HTTPException(status_code=404, detail="No such conversation.")
    return Response(status_code=204)


@console_router.delete("/conversations", status_code=204, summary="Forget every conversation")
async def clear_conversations(request: Request) -> Response:
    _store(request).clear()
    return Response(status_code=204)


def mount_debug_console(app: FastAPI, settings: Settings) -> None:
    directory = settings.static_dir / "debug"
    if not directory.is_dir():
        raise FileNotFoundError(f"debug console not found: {directory}")

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse("/debug/")

    app.mount("/debug", StaticFiles(directory=directory, html=True), name="debug")
