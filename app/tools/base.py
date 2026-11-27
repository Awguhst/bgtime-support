from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ToolContext:
    """What the tools know about the request they serve. Who the customer is never comes from the chat text."""

    customer_id: str
    customer_ip: str | None = None
    account: dict | None = None            # the account sent with the request, if any
    fetched_account: dict | None = None    # the account looked up in the test directory during this request
    account_error: str | None = None
    viewer: dict | None = field(default=None)
    # read_link: the links the customer wrote (key -> link as written), the only ones that may be opened,
    # and what happened to those the bot asked for during this request
    links: dict[str, str] = field(default_factory=dict)
    link_reports: list = field(default_factory=list)
    link_results: dict[str, tuple[str, bool]] = field(default_factory=dict)
    link_fetches: int = 0
