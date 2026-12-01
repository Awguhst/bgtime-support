"""The customer's account: sent by the calling platform with the request (production), or looked up by
customer ID in the generated test customers (MOCK_CUSTOMERS=true).

SECURITY: the customer ID always comes from the API request, never from the chat text, so the bot can
only ever see the account of the customer it is talking to.
"""
from __future__ import annotations

import json
import logging
import re

from ..customers import CustomerDirectory
from .base import ToolContext

log = logging.getLogger(__name__)
SENSITIVE_KEY = re.compile(r"password|passwd|token|secret|card_?number|pan\b|cvv|cvc|iban|api_?key", re.I)


CONTACT_KEYS = {"name", "email"}  # who the person is, not what they are subscribed to


def account_from_request(customer: dict | None) -> dict | None:
    """The account a request carries, without its empty values. A record with nothing but contact details
    (a visitor who gave a name and an email and has no BGTime account linked) is not an account: the bot
    then answers as it does without one."""
    if not customer:
        return None
    account = {k: v for k, v in customer.items() if v not in (None, "", [], {})}
    return account if any(k not in CONTACT_KEYS for k in account) else None


def scrub(value):
    """Drop keys that must never reach the model, whatever the platform sends."""
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if not SENSITIVE_KEY.search(str(k))}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


class AccountSource:
    def __init__(self, directory: CustomerDirectory | None):
        self.directory = directory

    @property
    def mode(self) -> str:
        return self.directory.name if self.directory else "request only"

    def available(self, ctx: ToolContext) -> bool:
        """True when there is an account to show: sent with the request, or a test customer with this ID.
        Any other ID on a server with test customers is a real request without an account (a lead), and
        is answered as in production: without the account tool."""
        return ctx.account is not None or (self.directory is not None and self.directory.knows(ctx.customer_id))

    async def record(self, ctx: ToolContext) -> dict | None:
        """The account as a dict: the one sent with the request, else looked up once per request."""
        if ctx.account is not None:
            return ctx.account
        if ctx.fetched_account is not None or ctx.account_error is not None or self.directory is None:
            return ctx.fetched_account
        found = await self.directory.get(ctx.customer_id)
        if found is None:
            ctx.account_error = "No account found for this customer."
            log.info("customer=%s account_lookup=not_found", ctx.customer_id)
            return None
        ctx.fetched_account = scrub(found)
        return ctx.fetched_account

    async def get(self, ctx: ToolContext) -> tuple[str, bool]:
        """Tool implementation. Returns (result_text, is_error)."""
        record = await self.record(ctx)
        if record is None:
            return ctx.account_error or "Account data is not available in this conversation.", True
        return json.dumps(scrub(record), ensure_ascii=False), False
