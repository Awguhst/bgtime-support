from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ToolContext:
    """What the tools know about the request they serve. Nothing here comes from the chat text."""

    customer_id: str
    customer_ip: str | None = None
    session: str | None = None             # the customer's session on the platform, forwarded to the customer API
    account: dict | None = None            # the account sent with the request, if any
    fetched_account: dict | None = None    # the account fetched from the customer API during this request
    account_error: str | None = None
    viewer: dict | None = field(default=None)
