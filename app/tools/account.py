"""The customer's account: sent by the calling platform with the request, or fetched from the configured
customer directory (your platform, with the customer's own session, in production; generated customers
in testing).

SECURITY: the customer ID always comes from the API request, never from the chat text, so the bot can
only ever see the account of the customer it is talking to.
"""
from __future__ import annotations

import json
import logging
import re

from ..customers import CustomerDirectory, DirectoryError
from .base import ToolContext

log = logging.getLogger(__name__)
SENSITIVE_KEY = re.compile(r"password|passwd|token|secret|card_?number|pan\b|cvv|cvc|iban|api_?key", re.I)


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
        return ctx.account is not None or self.directory is not None

    async def record(self, ctx: ToolContext) -> dict | None:
        """The account as a dict: the one sent with the request, else looked up once per request."""
        if ctx.account is not None:
            return ctx.account
        if ctx.fetched_account is not None or ctx.account_error is not None or self.directory is None:
            return ctx.fetched_account
        try:
            found = await self.directory.get(ctx.customer_id, ctx.session)
        except DirectoryError as e:
            ctx.account_error = str(e)
            log.warning("customer=%s account_lookup_failed=%s", ctx.customer_id, e)
            return None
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
