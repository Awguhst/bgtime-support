"""Is this host on a blocklist of malicious sites? Asked of two public DNS services that refuse to resolve
known malware, phishing and scam domains: Quad9 (threat feeds of some twenty security companies) and
Cloudflare's security resolver. Either one saying "blocked" is enough.

Only the host name leaves the service (never the path or the query of the link), over DNS-over-HTTPS.
How each service says "blocked" was observed on 27 November 2026 with their test domains
(isitblocked.org, malware.testcategory.com):
- Quad9 answers NXDOMAIN without the zone's SOA record; a name that really does not exist comes with one.
- Cloudflare answers with the address 0.0.0.0.
"""
from __future__ import annotations

import asyncio
import struct

import httpx

try:
    import h2  # noqa: F401  (httpx[http2]); without it Quad9 cannot be asked and Cloudflare decides alone
    HTTP2 = True
except ImportError:
    HTTP2 = False

QUAD9 = "https://dns.quad9.net/dns-query"                    # needs HTTP/2
CLOUDFLARE = "https://security.cloudflare-dns.com/dns-query"
RESOLVERS = (("quad9", QUAD9), ("cloudflare", CLOUDFLARE))
TIMEOUT_S = 4.0
NXDOMAIN = 3
A = 1


def dns_question(name: str) -> bytes:
    """A DNS query for the A record of `name` (RFC 1035); ID 0, as RFC 8484 asks of DNS-over-HTTPS."""
    labels = b"".join(bytes([len(label)]) + label for label in name.encode("ascii").split(b"."))
    return struct.pack("!HHHHHH", 0, 0x0100, 1, 0, 0, 0) + labels + b"\x00" + struct.pack("!HH", A, 1)


def _skip_name(message: bytes, i: int) -> int:
    while True:
        length = message[i]
        if length == 0:
            return i + 1
        if length & 0xC0:  # a pointer to a name elsewhere in the message: two bytes, and the name ends here
            return i + 2
        i += 1 + length


def dns_answer(message: bytes) -> tuple[int, int, list[str]]:
    """(response code, records in the authority section, IPv4 addresses answered). Raises ValueError on a
    message that is not a DNS response."""
    try:
        _, flags, questions, answers, authority, _ = struct.unpack("!HHHHHH", message[:12])
        if not flags & 0x8000:
            raise ValueError("not a response")
        i = 12
        for _ in range(questions):
            i = _skip_name(message, i) + 4
        addresses = []
        for _ in range(answers):
            i = _skip_name(message, i)
            rtype, _, _, size = struct.unpack("!HHIH", message[i:i + 10])
            i += 10
            if i + size > len(message):
                raise ValueError("truncated DNS message")
            if rtype == A and size == 4:
                addresses.append(".".join(str(b) for b in message[i:i + 4]))
            i += size
        return flags & 0xF, authority, addresses
    except (struct.error, IndexError) as e:
        raise ValueError("malformed DNS message") from e


def says_blocked(resolver: str, rcode: int, authority: int, addresses: list[str]) -> bool:
    if resolver == "quad9":
        return rcode == NXDOMAIN and authority == 0
    return "0.0.0.0" in addresses


async def _ask(client: httpx.AsyncClient, resolver: str, url: str, host: str) -> bool | None:
    """True: blocked, False: not blocked, None: the service gave no usable answer."""
    try:
        r = await client.post(url, content=dns_question(host),
                              headers={"content-type": "application/dns-message", "accept": "application/dns-message"})
        if r.status_code != 200:
            return None
        return says_blocked(resolver, *dns_answer(r.content))
    except (httpx.HTTPError, ValueError, UnicodeError):
        return None


def resolver_client(verify=True, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """The HTTP client for the two services; one per fetch, so its connections serve every redirect hop."""
    return httpx.AsyncClient(http2=HTTP2 and transport is None, timeout=TIMEOUT_S, trust_env=False, verify=verify,
                             transport=transport, headers={"user-agent": "link-reputation-check"})


async def listed(host: str, client: httpx.AsyncClient) -> tuple[bool | None, str]:
    """(True, who) when a service blocks the host, (False, "") when at least one answered and none blocks
    it, (None, "") when none could be asked: the caller then does not open the link."""
    verdicts = await asyncio.gather(*(_ask(client, name, url, host) for name, url in RESOLVERS))
    for (name, _), verdict in zip(RESOLVERS, verdicts):
        if verdict:
            return True, name
    return (False, "") if any(v is False for v in verdicts) else (None, "")
