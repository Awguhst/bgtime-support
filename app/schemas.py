"""Request and response models of the public API (they also produce the OpenAPI documentation)."""
from __future__ import annotations

import datetime as dt
import ipaddress
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")


class Screenshot(BaseModel):
    """An image the customer attached to a message.

    Send `data` (base64) the first time. The response returns the analyst's `findings` for the image;
    on later turns send the same message back with `findings` instead of `data`, so the image is not
    uploaded or analysed again.
    """

    name: str = Field("screenshot", max_length=120, description="File name, shown to the bot")
    media_type: Literal["image/jpeg", "image/png", "image/gif", "image/webp", "image/jpg"] = "image/png"
    data: str | None = Field(None, max_length=7_200_000, description="The image, base64 (a data URL is accepted too)")
    findings: str | None = Field(None, max_length=8000,
                                 description="The analyst's report returned for this image on an earlier turn")

    @field_validator("media_type")
    @classmethod
    def _jpg(cls, value: str) -> str:
        return "image/jpeg" if value == "image/jpg" else value


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field("", max_length=20_000, description="The message text; may be empty when images are attached")
    images: list[Screenshot] | None = Field(None, max_length=8, description="Screenshots attached to a user message")


class CustomerAccount(BaseModel):
    """The customer's account as the platform knows it. Every field is optional and extra fields are passed
    on to the bot as they are, so send what the bot may talk about (plan, status, dates, devices,
    payment method by name) and nothing it must not see (card numbers, passwords, tokens)."""

    model_config = ConfigDict(extra="allow")

    name: str | None = None
    email: str | None = None
    country: str | None = Field(None, description="ISO country code of where the customer watches from (geo rules)")
    last_ip: str | None = Field(None, description="Public IP of the customer's last session (geo rules)")
    registered_at: str | None = Field(None, description="When the customer registered (ISO date)")
    plan: str | None = Field(None, description="e.g. Standard, Standard+; empty when never subscribed")
    billing_period: str | None = Field(None, description="e.g. monthly, 6-months")
    status: str | None = Field(None, description="active, canceled, suspended or ended; leave it out for a "
                                                 "customer who never subscribed")
    started_at: str | None = Field(None, description="Start of the subscription")
    renews_at: str | None = Field(None, description="Next charge; for suspended the date the charge was declined")
    cancelled_at: str | None = None
    access_until: str | None = Field(None, description="For a canceled subscription: end of the paid period")
    expired_at: str | None = None
    billed_via: str | None = Field(None, description="web, apple or google: where the subscription is managed")
    payment_method: dict[str, Any] | None = Field(None, description='e.g. {"type": "visa", "last4": "4242"}')
    auto_renew: bool | None = None
    active_devices: list[str] | None = None
    last_payment: dict[str, Any] | None = Field(None, description='e.g. {"date": "2026-10-15", "amount_eur": 10.99, "result": "success"}')


class CustomerRecord(CustomerAccount):
    """What a customer directory returns for `GET .../customers/{customer_id}`: the account, with its ID."""

    customer_id: str


class ChatRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "customer_id": "c_1001",
        "conversation_id": "conv_8f2a",
        "customer_ip": "217.160.0.1",
        "customer": {"name": "Иван Петров", "country": "DE", "plan": "Standard", "billing_period": "monthly",
                     "status": "active", "renews_at": "2026-11-15", "billed_via": "web",
                     "payment_method": {"type": "visa", "last4": "4242"}, "auto_renew": True,
                     "active_devices": ["Samsung Smart TV"],
                     "last_payment": {"date": "2026-10-15", "amount_eur": 10.99, "result": "success"}},
        "messages": [{"role": "user", "content": "Кога се подновява абонаментът ми?"}],
    }]})

    customer_id: str = Field(..., min_length=1, max_length=128,
                             description="Your ID of the authenticated customer. The bot can only see this customer.")
    messages: list[ChatMessage] = Field(..., min_length=1, max_length=200,
                                        description="The whole conversation so far, oldest first; the last one from the user")
    customer: CustomerAccount | None = Field(None, description="The customer's account, as your platform knows it. "
                                                               "Without it the bot answers without account data, or "
                                                               "(MOCK_CUSTOMERS=true) looks a test customer up by "
                                                               "customer_id")
    customer_ip: str | None = Field(None, description="Public IP of the customer's session; the show search uses it "
                                                      "to see the catalogue the customer sees")
    conversation_id: str | None = Field(None, max_length=128, description="Your conversation ID, for the logs only")

    @field_validator("customer_ip")
    @classmethod
    def _valid_ip(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if not value:
            return None
        try:
            ipaddress.ip_address(value)
        except ValueError:
            raise ValueError("customer_ip must be an IPv4 or IPv6 address")
        return value


class ScreenshotReport(BaseModel):
    name: str
    summary: str = Field(description="One or two sentences: what the image shows")
    findings: str = Field(description="The analyst's full report; send it back as `findings` of the image on later turns")


class LinkReport(BaseModel):
    """What happened to a link from the customer that the bot tried to open."""

    url: str = Field(description="The link as the customer wrote it")
    status: Literal["ok", "unsafe", "suspicious", "blocked", "inaccessible", "limited"] = Field(
        description="ok: the page was read. unsafe: on a blocklist of malicious sites. suspicious: imitates BGTime or "
                    "hides its target. blocked: not a public web page (other protocol, private address, a download). "
                    "inaccessible: the site did not deliver a page. limited: a rate limit. Only `ok` was opened.")
    reason: str | None = Field(None, description="Why, as a short code (e.g. reputation, lookalike, private_address, timeout)")
    notice: str | None = Field(None, description="The Bulgarian notice for the customer about a link that was not "
                                                 "opened. It is already at the end of `reply`.")
    final_url: str | None = Field(None, description="For ok: the address of the page that was read, after redirects")
    title: str | None = Field(None, description="For ok: the page's title")


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    screenshot_tokens: int = Field(0, description="Input tokens spent by the screenshot analyst")
    tool_calls: list[str] = Field(default_factory=list, description="Tools the bot called, in order")
    duration_ms: int = 0


class ChatResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "reply": "Абонаментът ви се подновява на 15 ноември 2026.", "escalate": False, "screenshots": [], "links": [],
        "request_id": "4f1c0b2e9a7d4b3c", "conversation_id": "conv_8f2a",
        "usage": {"input_tokens": 6120, "output_tokens": 48, "cache_read_tokens": 5900,
                  "screenshot_tokens": 0, "tool_calls": ["get_customer_account"], "duration_ms": 2300},
    }]})

    reply: str = Field(description="The bot's reply, in Bulgarian, plain text")
    escalate: bool = Field(description="True when the conversation should go to a human now")
    screenshots: list[ScreenshotReport] = Field(default_factory=list,
                                                description="One report per image attached to the last message")
    links: list[LinkReport] = Field(default_factory=list,
                                    description="One report per link of the customer's that the bot tried to open "
                                                "while answering; show a warning for any status other than ok")
    request_id: str
    conversation_id: str | None = Field(None, description="The request's conversation_id, echoed back")
    usage: Usage


class ErrorResponse(BaseModel):
    detail: Any = Field(description="What went wrong (a string, or a list of validation errors)")
    request_id: str | None = None


class UpstreamErrorResponse(ErrorResponse):
    fallback_reply: str = Field(description="A polite Bulgarian message you can show the customer")
    escalate: bool = True
    screenshots: list[ScreenshotReport] = Field(default_factory=list)


class HealthResponse(BaseModel):
    status: str
    version: str
    model: str | None = None
    channels_loaded: bool | None = None
    account_source: str | None = Field(None, description="request only | mock customers")
    auth: str | None = Field(None, description="api key | none (API_KEYS not set)")


# ---------------------------------------------------------------------------------------------------
# Debug console (DEBUG_UI=true): configuration and the conversation history
# ---------------------------------------------------------------------------------------------------


class Limits(BaseModel):
    max_history: int
    max_message_chars: int
    max_images_per_message: int
    max_image_bytes: int


class DebugConfig(BaseModel):
    """What the debug console needs to know about this server."""

    version: str
    model: str
    screenshot_model: str
    effort: str
    auth_required: bool = Field(description="True when API_KEYS is set and /v1 calls need a key")
    account_source: str = Field(description="request only | mock customers")
    mock_customers: bool = Field(description="True when GET /debug/customers lists generated test customers")
    limits: Limits
    conversations: int = Field(description="Conversations currently in the history")


class StoredImage(BaseModel):
    name: str
    findings: str | None = Field(None, description="The analyst's report; send it back as `findings` to continue the conversation")


class StoredMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = ""
    images: list[StoredImage] | None = None


class UsageTotals(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    screenshot_tokens: int = 0
    duration_ms: int = 0
    tool_calls: list[str] = Field(default_factory=list)


class ConversationSummary(BaseModel):
    conversation_id: str
    customer_id: str
    customer_name: str | None = None
    title: str = Field(description="The customer's first message")
    preview: str = Field(description="The last message of the conversation")
    message_count: int
    escalate: bool = Field(description="The latest reply handed the conversation to a human")
    has_screenshots: bool
    started_at: dt.datetime
    updated_at: dt.datetime


class Conversation(BaseModel):
    """A conversation held through POST /v1/chat, as the last request carried it plus the bot's reply.
    `messages` can be sent back as they are to continue the conversation (image findings included)."""

    conversation_id: str
    customer_id: str
    customer_name: str | None = None
    customer_ip: str | None = None
    started_at: dt.datetime
    updated_at: dt.datetime
    messages: list[StoredMessage]
    escalate: bool = False
    requests: int = Field(1, description="How many /v1/chat calls this conversation took")
    usage: UsageTotals = Field(default_factory=UsageTotals, description="Summed over all its requests")
    last_request_id: str | None = None
