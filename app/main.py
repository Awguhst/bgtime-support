"""The FastAPI application. Run with:  uvicorn app.main:create_app --factory"""
from __future__ import annotations

import logging
import re
import uuid
from contextlib import asynccontextmanager

import anthropic
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .chat import FALLBACK_REPLY, ChatService, UpstreamError
from .config import Settings
from .context import ContextFiles
from .conversations import ConversationStore
from .customers import build_directory
from .logs import request_id_var, setup_logging
from .routers import chat as chat_router
from .routers import health as health_router
from .routers.debug import console_router, mock_router, mount_debug_console
from .screenshots import ScreenshotAnalyst
from .tools import ToolRunner
from .tools.account import AccountSource
from .tools.shows import SiteClient

log = logging.getLogger("bgtime")

DESCRIPTION = """Customer support bot for BGTime.tv, built on the Claude API.

Your platform authenticates the customer, keeps the conversation, and calls **POST /v1/chat** with the whole
conversation and the customer's ID. The bot answers in Bulgarian, tells you when a human should take over
(`escalate`), and reads screenshots the customer attaches.

The customer's account (plan, status, renewal date, platform, payment method, last payment, auto-renewal,
connected devices) is fetched from your platform **with the customer's own session**: send the session cookie
value or access token as `session`, or let the browser's cookie travel with the request. The bot needs no
service token of its own. You can also send the account in the request (`customer`) if you have it at hand.

When `API_KEYS` is set, every `/v1` call needs one of those keys: `X-API-Key: <key>` or
`Authorization: Bearer <key>`. Without `API_KEYS` the API is open (testing on a private network only).
Every response carries `X-Request-ID` (yours, if you sent one), which also appears in the server log.
"""
TAGS = [
    {"name": "chat", "description": "The conversation endpoint your chat interface calls."},
    {"name": "health", "description": "Probes for your orchestrator; no authentication."},
    {"name": "debug", "description": "Testing aids. With MOCK_CUSTOMERS=true: the generated test customers, served with "
                                     "the same contract your customer API should offer. With DEBUG_UI=true: the debug "
                                     "console's configuration and its history of real conversations."},
]
SAFE_ID = re.compile(r"[^A-Za-z0-9._-]")


class RequestIdMiddleware:
    """Takes X-Request-ID from the caller or makes one; puts it in the log context and the response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        incoming = SAFE_ID.sub("", Headers(scope=scope).get("x-request-id", ""))[:64]
        request_id = incoming or uuid.uuid4().hex[:16]
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id)

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).append("X-Request-ID", request_id)
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            request_id_var.reset(token)


class BodyLimitMiddleware:
    """Rejects bodies above MAX_BODY_BYTES (screenshots are the only large payloads)."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        detail = f"Request body larger than {self.max_bytes // 1024 // 1024} MB"
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_bytes:
            response = JSONResponse({"detail": detail, "request_id": scope.get("state", {}).get("request_id")}, status_code=413)
            return await response(scope, receive, send)
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise HTTPException(status_code=413, detail=detail)
            return message

        await self.app(scope, limited_receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    context = ContextFiles(settings.context_dir)
    context.check()
    claude = getattr(app.state, "claude_override", None) or anthropic.AsyncAnthropic(
        api_key=settings.anthropic_api_key.get_secret_value(),
        timeout=settings.anthropic_timeout_s, max_retries=settings.anthropic_max_retries)
    http = getattr(app.state, "http_override", None) or httpx.AsyncClient(timeout=settings.customer_api_timeout_s)
    site = getattr(app.state, "site_override", None) or SiteClient(settings)
    directory = build_directory(settings, http)
    accounts = AccountSource(directory)
    app.state.context, app.state.site, app.state.accounts, app.state.directory = context, site, accounts, directory
    app.state.conversations = None
    if settings.debug_ui:  # the console's history of real conversations; never in production
        history_file = settings.data_dir / "conversations.json" if settings.data_dir else None
        app.state.conversations = ConversationStore(history_file, settings.debug_history_limit)
    app.state.chat = ChatService(settings, claude, context, site, ToolRunner(settings, accounts, site),
                                 ScreenshotAnalyst(claude, settings))
    channels = await site.channel_names()  # warm the channel list; the site being down is not fatal
    log.info("started version=%s model=%s screenshot_model=%s account_source=%s channels=%d debug_ui=%s auth=%s",
             __version__, settings.anthropic_model, settings.screenshot_model_name, accounts.mode,
             len(channels), settings.debug_ui, "api key" if settings.api_key_set else "none")
    if not settings.api_key_set:
        log.warning("API_KEYS is not set: /v1 accepts requests without an API key. Set it before exposing the service.")
    if settings.mock_customers:
        log.warning("MOCK_CUSTOMERS=true: the bot answers from generated test accounts, not real customer data")
    try:
        yield
    finally:
        await site.aclose()
        await http.aclose()
        await claude.close()


def create_app(settings: Settings | None = None, *, claude=None, site: SiteClient | None = None,
               http: httpx.AsyncClient | None = None) -> FastAPI:
    """Build the application. `claude`, `site` and `http` (the client for the customer API) can be
    replaced with test doubles."""
    settings = settings or Settings()
    setup_logging(settings.log_level, settings.log_format)

    app = FastAPI(
        title="BGTime.tv support bot API", version=__version__, description=DESCRIPTION, openapi_tags=TAGS,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.claude_override = claude
    app.state.site_override = site
    app.state.http_override = http

    # Middleware order: outermost first. CORS only when origins are configured.
    if settings.cors_origin_list:
        # allow_credentials: the browser may send the platform's session cookie with the chat request
        app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list, allow_methods=["POST", "GET"],
                           allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Request-ID"],
                           expose_headers=["X-Request-ID"], allow_credentials=True)
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(RequestIdMiddleware)

    def request_id(request) -> str:
        return getattr(request.state, "request_id", None)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc: StarletteHTTPException):
        return JSONResponse({"detail": exc.detail, "request_id": request_id(request)},
                            status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc: RequestValidationError):
        return JSONResponse({"detail": jsonable_encoder(exc.errors(), exclude={"input", "url"}),
                             "request_id": request_id(request)}, status_code=422)

    @app.exception_handler(UpstreamError)
    async def upstream_error(request, exc: UpstreamError):
        return JSONResponse({"detail": "The language model could not be reached; show fallback_reply and hand off",
                             "request_id": request_id(request), "fallback_reply": FALLBACK_REPLY, "escalate": True,
                             "screenshots": [s.model_dump() for s in exc.screenshots]},
                            status_code=503, headers={"Retry-After": "10"})

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc: Exception):
        log.exception("unhandled error: %s", type(exc).__name__)
        return JSONResponse({"detail": "Internal server error", "request_id": request_id(request)}, status_code=500)

    app.include_router(health_router.router)
    app.include_router(chat_router.router)
    # The /debug routers go before the static mount, so /debug/customers and /debug/config win over /debug/*
    if settings.mock_customers:
        app.include_router(mock_router)
    if settings.debug_ui:
        app.include_router(console_router)
        mount_debug_console(app, settings)
    else:
        @app.get("/", include_in_schema=False)
        async def root():
            return {"service": "BGTime.tv support bot", "version": __version__,
                    "docs": "/docs" if settings.docs_enabled else None}
    return app
