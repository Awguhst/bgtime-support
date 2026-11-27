"""Fetches one web page and turns it into text. Runs in its own short-lived process:

    python -m app.links.fetcher    (a JSON job on stdin, a JSON result on stdout)

The process is started with an empty environment (no API key, no token, nothing from .env), holds no
cookies or credentials, writes no file, and is killed by its parent when it overruns. Whatever a hostile
page does to the parser or the decompressor stays in here.

Every address is validated before it is contacted, the first one and each redirect target alike:
1. the rules of `guard.check_link` (http/https only, a public host name, standard ports, no imitation of
   the brand, not a download);
2. the reputation check (`reputation.listed`): known malicious hosts are never contacted;
3. the host is resolved here and every address it resolves to must be public; the connection then goes
   to that very address (the request URL carries the IP, the Host header and the TLS name carry the host),
   so a DNS answer that changes between the check and the connection cannot redirect it.
"""
from __future__ import annotations

import asyncio
import json
import re
import socket
import sys
import zlib
from contextlib import AsyncExitStack
from http.cookiejar import CookieJar
from urllib.parse import urljoin

import httpx

from . import reputation
from .extract import decode, read_page
from .guard import BLOCKED, INACCESSIBLE, OK, UNSAFE, Link, LinkRefused, Policy, check_link, is_public_ip

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; BGTimeSupportBot/1.0; link reader)",
    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
    "Accept-Language": "bg,en;q=0.8",
    "Accept-Encoding": "gzip",
    "Connection": "close",
}
PAGE_TYPES = {"text/html": True, "application/xhtml+xml": True, "text/plain": False}  # type -> is it HTML
REDIRECTS = (301, 302, 303, 307, 308)
TIMEOUTS = httpx.Timeout(8.0, connect=5.0)
MEMORY_LIMIT = 1024 * 1024 * 1024  # address space of the process (Linux)


class NoCookies(CookieJar):
    """A cookie jar that keeps nothing: what one response sets is never sent with the next request."""

    def extract_cookies(self, response, request):
        pass

    def set_cookie(self, cookie):
        pass


async def system_resolve(host: str, port: int) -> list[str]:
    """Every address the host resolves to, IPv4 first."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise LinkRefused(INACCESSIBLE, "dns", host)
    return sorted(dict.fromkeys(info[4][0] for info in infos), key=lambda a: ":" in a)


async def _body(response: httpx.Response, limit: int) -> tuple[bytes, bool]:
    """At most `limit` bytes of the page, decompressed here with that same bound (a few kilobytes of gzip
    cannot unpack into gigabytes). Returns (bytes, was it cut off)."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding in ("", "identity"):
        unpack = None
    elif encoding in ("gzip", "x-gzip"):
        unpack = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        unpack = zlib.decompressobj()
    else:
        raise LinkRefused(INACCESSIBLE, "unreadable")
    out, received = bytearray(), 0
    async for chunk in response.aiter_raw(32768):
        received += len(chunk)
        try:
            out += unpack.decompress(chunk, limit + 1 - len(out)) if unpack else chunk
        except zlib.error:
            raise LinkRefused(INACCESSIBLE, "unreadable")
        if len(out) > limit or received > limit:
            return bytes(out[:limit]), True
    return bytes(out), False


async def _get(client: httpx.AsyncClient, link: Link, address: str, job: dict) -> str | dict:
    """One request to `address` for `link`. Returns the redirect target, or the page as a dict."""
    pinned = httpx.URL(scheme=link.scheme, host=address, port=link.port, raw_path=link.target.encode("ascii"))
    extensions = {"sni_hostname": link.host} if link.scheme == "https" else {}
    async with client.stream("GET", pinned, headers={"Host": link.host}, extensions=extensions) as r:
        if r.status_code in REDIRECTS:
            location = r.headers.get("location", "").strip()
            if not location:
                raise LinkRefused(INACCESSIBLE, "redirects", link.host)
            return urljoin(link.url, location)
        if r.status_code != 200:
            raise LinkRefused(INACCESSIBLE, "http_status", link.host, f"HTTP {r.status_code}")
        if "attachment" in r.headers.get("content-disposition", "").lower():
            raise LinkRefused(BLOCKED, "download", link.host)
        content_type = r.headers.get("content-type", "")
        kind = content_type.split(";", 1)[0].strip().lower()
        if kind not in PAGE_TYPES:
            raise LinkRefused(INACCESSIBLE, "content_type", link.host, re.sub(r"[^a-z0-9/+.-]", "", kind)[:60])
        body, cut = await _body(r, int(job.get("max_bytes", 2_000_000)))
    page = read_page(decode(body, content_type), PAGE_TYPES[kind], int(job.get("max_chars", 8000)))
    if not page["text"]:
        raise LinkRefused(INACCESSIBLE, "empty", link.host)
    return {"status": OK, "host": link.host, "final_url": link.url, "bytes": len(body), **page,
            "truncated": page["truncated"] or cut}


async def fetch(job: dict, *, resolve=system_resolve, transport: httpx.AsyncBaseTransport | None = None,
                listed=None) -> dict:
    """Open job["url"], following up to job["max_redirects"] validated redirects. Never raises for a link
    that cannot be read: the result says why ("status", "reason", "host"). `resolve`, `transport` and
    `listed` (async host -> (blocked?, by whom)) are replaced in tests."""
    policy = Policy(tuple(job.get("official_hosts") or ()), tuple(job.get("blocked_domains") or ()))
    url, host, hops, vetted = str(job["url"]), "", 0, set()
    try:
        check_link(url, policy)  # before anything is set up
        async with AsyncExitStack() as stack:
            tls = httpx.create_ssl_context() if transport is None else True  # loaded once, used by both clients
            client = await stack.enter_async_context(httpx.AsyncClient(
                transport=transport, trust_env=False, follow_redirects=False, timeout=TIMEOUTS, headers=HEADERS,
                cookies=NoCookies(), verify=tls, limits=httpx.Limits(max_keepalive_connections=0)))
            if listed is None and job.get("reputation", True):
                resolvers = await stack.enter_async_context(reputation.resolver_client(tls))
                listed = lambda name: reputation.listed(name, resolvers)  # noqa: E731
            while True:
                link = check_link(url, policy)
                host = link.host
                if job.get("reputation", True) and host not in vetted:
                    bad, who = await listed(host)
                    if bad:
                        raise LinkRefused(UNSAFE, "reputation", host, who)
                    if bad is None:
                        raise LinkRefused(INACCESSIBLE, "unchecked", host)
                    vetted.add(host)
                addresses = await resolve(host, link.port)
                if not addresses or not all(is_public_ip(a) for a in addresses):
                    raise LinkRefused(BLOCKED, "private_address", host)
                got = await _get(client, link, addresses[0], job)
                if isinstance(got, dict):
                    return {**got, "redirected": hops > 0}
                hops += 1
                if hops > int(job.get("max_redirects", 4)):
                    raise LinkRefused(INACCESSIBLE, "redirects", host)
                url = got
    except LinkRefused as e:
        return {"status": e.status, "reason": e.reason, "host": e.host or host, "detail": e.detail, "redirected": hops > 0}
    except httpx.TimeoutException:
        reason = "timeout"
    except httpx.ConnectError as e:
        reason = "tls" if re.search(r"certificate|ssl|tls", str(e), re.I) else "connect"
    except httpx.HTTPError:
        reason = "connect"
    except (httpx.InvalidURL, ValueError):  # an address or a body that the libraries below could not take
        reason = "unreadable"
    return {"status": INACCESSIBLE, "reason": reason, "host": host, "detail": "", "redirected": hops > 0}


async def run(job: dict, **doubles) -> dict:
    """`fetch` under one deadline for everything: lookups, redirects, a server that drips its answer."""
    try:
        return await asyncio.wait_for(fetch(job, **doubles), float(job.get("timeout_s", 12)))
    except asyncio.TimeoutError:
        return {"status": INACCESSIBLE, "reason": "timeout", "host": "", "detail": "", "redirected": False}


def restrict(cpu_seconds: int) -> None:
    """Linux: cap the memory and CPU time of this process and forbid it to write files or dump core. (On
    Windows there is no equivalent in the standard library; the parent's deadline still applies.)"""
    try:
        import resource
        import signal
    except ImportError:
        return
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # a write to a file fails with an error instead of killing us
    for name, value in (("RLIMIT_CORE", 0), ("RLIMIT_FSIZE", 0), ("RLIMIT_CPU", cpu_seconds), ("RLIMIT_AS", MEMORY_LIMIT)):
        try:
            resource.setrlimit(getattr(resource, name), (value, value))
        except (AttributeError, ValueError, OSError):
            pass


def main() -> None:
    job = json.loads(sys.stdin.buffer.read(65536))
    restrict(int(float(job.get("timeout_s", 12))) + 5)
    try:
        result = asyncio.run(run(job))
    except Exception as e:  # noqa: BLE001  whatever went wrong in here, the parent gets an answer it can use
        result = {"status": INACCESSIBLE, "reason": "error", "host": "", "detail": type(e).__name__, "redirected": False}
    sys.stdout.write(json.dumps(result))  # ASCII-only JSON, whatever the console encoding


if __name__ == "__main__":
    main()
