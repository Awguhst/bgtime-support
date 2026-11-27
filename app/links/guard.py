"""Which links may be opened at all. Pure functions, no I/O.

The service applies these rules before it starts a fetch, and the fetcher applies them again to every
redirect target, so a harmless-looking link cannot lead the fetch somewhere it could not go directly.
"""
from __future__ import annotations

import ipaddress
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

# Outcomes of a link, from "read" to "never touched". Anything but OK means the page was not opened.
OK = "ok"
UNSAFE = "unsafe"              # on a blocklist of malicious sites
SUSPICIOUS = "suspicious"      # looks like a trap: imitates the brand, hides its target
BLOCKED = "blocked"            # not something the reader opens: not http(s), not public, a download
INACCESSIBLE = "inaccessible"  # could have been opened, but the site did not deliver a page
LIMITED = "limited"            # a rate limit said no
STATUSES = (OK, UNSAFE, SUSPICIOUS, BLOCKED, INACCESSIBLE, LIMITED)

MAX_URL_CHARS = 2048
PORTS = {"http": 80, "https": 443}  # the only ports contacted
INTERNAL_NAMES = ("localhost", "local", "internal", "intranet", "lan", "home", "corp", "arpa", "onion", "test",
                  "invalid")
# Paths that are files to download, not pages to read. The response's content type is checked as well;
# this only saves asking for them.
DOWNLOADS = frozenset("""exe msi msix msp bat cmd scr pif ps1 vbs hta lnk reg jar apk xapk aab ipa dmg pkg deb rpm
    appimage iso img bin dll sys cab zip rar 7z gz tgz bz2 xz tar torrent""".split())
HOSTNAME = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)(?:\.(?!-)[a-z0-9-]{1,63}(?<!-))+")
GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")  # every public IPv6 address is in here
LOOKALIKE = str.maketrans({"0": "o", "1": "i", "l": "i", "|": "i", "!": "i", "3": "e", "5": "s"})
SCHEME = re.compile(r"[a-z][a-z0-9+.-]*://", re.I)

# Links in running text. Every alternative can start only at the beginning of a word, so matching stays
# linear in the length of the text.
_END = r"""[^\s<>"'`«»“”„]"""
_NEW = r"(?<![@\w.:/-])"
_LINK = (rf"""[a-z][a-z0-9+.-]{{1,15}}://{_END}+"""                                   # scheme://anything
         rf"""|(?<![\w:/])//(?=[\w-]+\.){_END}+"""                                    # //example.com/page
         rf"""|\bwww\.{_END}+"""                                                      # www.example.com/page
         rf"""|{_NEW}(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:[a-z]{{2,24}}|xn--[a-z0-9-]{{2,59}})(?![\w@-])"""
         rf"""(?:[/?#]{_END}*)?"""                                                    # example.com, example.com/page
         rf"""|{_NEW}(?:\d{{1,3}}\.){{3}}\d{{1,3}}(?::\d+)?/{_END}*"""                # 203.0.113.9/page
         rf"""|{_NEW}(?:[^\W_](?:[\w-]*[^\W_])?\.)+[^\W\d_]{{2,24}}/{_END}*""")       # пример.бг/страница
_EMAIL = r"(?<![\w.+-])[\w.+-]+@(?P<mail>(?:[a-z0-9-]+\.)+[a-z]{2,24})"
LINK = re.compile(_LINK, re.I)
EMAIL = re.compile(_EMAIL, re.I)
LINK_OR_EMAIL = re.compile(f"{_EMAIL}|(?:{_LINK})", re.I)


class LinkRefused(Exception):
    """The link is not opened. `status` is one of the outcomes above, `reason` a short code that says why."""

    def __init__(self, status: str, reason: str, host: str = "", detail: str = ""):
        super().__init__(f"{status}/{reason}")
        self.status, self.reason, self.host, self.detail = status, reason, host, detail


@dataclass(frozen=True)
class Policy:
    official_hosts: tuple[str, ...] = ()   # the service's own site and its subdomains: never an imitation
    blocked_domains: tuple[str, ...] = ()  # the operator's blocklist; a domain covers its subdomains


@dataclass(frozen=True)
class Link:
    scheme: str
    host: str    # lower case, ASCII (an international name is in its xn-- form)
    port: int
    target: str  # path and query as sent in the request line

    @property
    def url(self) -> str:
        return f"{self.scheme}://{self.host}{self.target}"  # the port is always the scheme's own


def is_public_ip(address) -> bool:
    """True only for an address on the public internet: not loopback, private, link-local (cloud metadata),
    carrier NAT, multicast or reserved. For IPv6, only global unicast addresses that do not wrap an IPv4
    address (so no mapped, translated, 6to4, Teredo, site-local or unique-local forms)."""
    try:
        ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and (ip not in GLOBAL_UNICAST_V6 or ip.sixtofour or ip.teredo):
        return False
    return ip.is_global and not ip.is_multicast


def under(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains if d)


def _mixed_scripts(host: str) -> bool:
    """A label that mixes alphabets ('bgtіme' with a Cyrillic і) is how look-alike addresses are made."""
    for label in host.split("."):
        if not label.startswith("xn--"):
            continue
        try:
            text = label.encode("ascii").decode("idna")
        except UnicodeError:
            return True
        if len({unicodedata.name(ch, "?").split(" ")[0] for ch in text if ch.isalpha()}) > 1:
            return True
    return False


def _imitates(host: str, official_hosts) -> bool:
    """The host carries the brand's name ('bgtime-login.com', 'bgt1me.tv') without being the brand's site."""
    squashed = re.sub(r"[^a-z0-9]", "", host.translate(LOOKALIKE))
    for official in official_hosts:
        labels = official.split(".")
        brand = labels[-2] if len(labels) > 1 else labels[0]
        if len(brand) >= 5 and brand.translate(LOOKALIKE) in squashed:
            return True
    return False


def check_link(raw: str, policy: Policy = Policy()) -> Link:
    """Parse a link and apply every rule that needs no network. Raises LinkRefused; returns the link in the
    one form that is used from here on (the fetcher never re-parses the address it was given)."""
    raw = (raw or "").strip()
    if not raw or len(raw) > MAX_URL_CHARS or re.search(r"[\s\\\x00-\x1f\x7f]", raw):
        raise LinkRefused(BLOCKED, "invalid_url")
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        raise LinkRefused(BLOCKED, "invalid_url")
    scheme = parts.scheme.lower()
    if scheme not in PORTS:
        raise LinkRefused(BLOCKED, "scheme")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise LinkRefused(BLOCKED, "invalid_url")
    if "@" in parts.netloc:
        raise LinkRefused(SUSPICIOUS, "credentials", host)

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:  # a bare address: never opened, public or not
        raise LinkRefused(SUSPICIOUS, "ip_host", host) if is_public_ip(ip) else LinkRefused(BLOCKED, "private_address", host)
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise LinkRefused(BLOCKED, "invalid_url")
    labels = host.split(".")
    if len(labels) < 2 or labels[-1] in INTERNAL_NAMES:
        raise LinkRefused(BLOCKED, "internal_host", host)
    # the last label must be a name: '127.1', '0x7f.0.0.1' and '2130706433' are addresses in disguise
    if len(host) > 253 or not HOSTNAME.fullmatch(host) or not (labels[-1].isalpha() or labels[-1].startswith("xn--")):
        raise LinkRefused(BLOCKED, "invalid_url", host)
    if port is not None and port != PORTS[scheme]:  # http on 80, https on 443, nothing else
        raise LinkRefused(BLOCKED, "port", host)

    if under(host, policy.blocked_domains):
        raise LinkRefused(UNSAFE, "denylist", host)
    if not under(host, policy.official_hosts):
        if _mixed_scripts(host):
            raise LinkRefused(SUSPICIOUS, "mixed_script", host)
        if _imitates(host, policy.official_hosts):
            raise LinkRefused(SUSPICIOUS, "lookalike", host)
    name = unquote(parts.path).rsplit("/", 1)[-1]
    if "." in name and name.rsplit(".", 1)[1].lower() in DOWNLOADS:
        raise LinkRefused(BLOCKED, "download", host)

    target = quote(parts.path or "/", safe="/%:@!$&'()*+,;=~-._")
    if parts.query:
        target += "?" + quote(parts.query, safe="/%:@!$&'()*+,;=~-._?")
    return Link(scheme, host, PORTS[scheme], target)


# ---------------------------------------------------------------------------------------------------
# Links inside chat text
# ---------------------------------------------------------------------------------------------------


_CLOSERS = {")": "(", "]": "[", "}": "{"}


def _trim(token: str) -> str:
    """A link as it was meant: without the sentence punctuation that follows it, and without a closing
    bracket that was opened before the link."""
    end, brackets = len(token), None
    while end:
        last = token[end - 1]
        if last in ".,;:!?…*_":
            end -= 1
        elif last in _CLOSERS:
            if brackets is None:
                brackets = Counter(ch for ch in token if ch in "()[]{}")
            if brackets[last] <= brackets[_CLOSERS[last]]:
                break
            brackets[last] -= 1
            end -= 1
        else:
            break
    return token[:end]


def _after_scheme(token: str) -> str:
    token = token.strip().replace("\\", "/")  # browsers read a backslash in an address as a slash
    scheme = SCHEME.match(token)
    return token[scheme.end():] if scheme else token.removeprefix("//")


def host_of(token: str) -> str:
    """The host a link or a bare domain in running text points at (lenient; '' if there is none)."""
    return re.split(r"[/?#]", _after_scheme(token), maxsplit=1)[0].rsplit("@", 1)[-1].split(":", 1)[0].rstrip(".").lower()


def link_key(token: str) -> str:
    """What makes two spellings the same link: scheme, letter case of the host, a trailing slash, percent
    encoding and the #fragment do not count."""
    rest = _after_scheme(_trim(token.strip())).split("#", 1)[0]
    host = re.match(r"[^/?]*", rest).group(0)
    return unquote(host.lower() + rest[len(host):]).rstrip("/")


def add_links(found: dict[str, str], text: str, limit: int = 20) -> dict[str, str]:
    """Add the links in a piece of chat text to `found`: key (see link_key) -> the link as written, with
    https:// in front when the customer left the scheme out. When two spellings share a key, the https one
    is kept, then the http one."""
    def rank(link: str) -> int:
        return 0 if link[:8].lower() == "https://" else 1 if link[:7].lower() == "http://" else 2

    for match in LINK.finditer(text or ""):
        token = _trim(match.group(0))
        if len(token) > MAX_URL_CHARS or not host_of(token):
            continue
        link = token if SCHEME.match(token) else "https:" + token if token.startswith("//") else "https://" + token
        key = link_key(token)
        if key in found and rank(found[key]) <= rank(link):
            continue
        if key not in found and len(found) >= limit:
            break
        found[key] = link
    return found


def links_in(text: str, limit: int = 20) -> dict[str, str]:
    return add_links({}, text, limit)


def hosts_in(text: str) -> set[str]:
    """Every host named in a text, as a link, a bare domain or an email address ('www.' dropped)."""
    hosts = {m.group("mail").lower() for m in EMAIL.finditer(text or "")}
    hosts |= {host_of(_trim(m.group(0))) for m in LINK.finditer(text or "")}
    return {h.removeprefix("www.") for h in hosts if h}


def strip_links(text: str, allowed, placeholder: str) -> tuple[str, int]:
    """Replace every link and email address whose host `allowed(host)` rejects ('www.' dropped first).
    Returns (text, how many were replaced)."""
    removed = 0

    def swap(match: re.Match) -> str:
        nonlocal removed
        token = match.group(0)
        kept = _trim(token)
        host = (match.group("mail") or host_of(kept)).lower().removeprefix("www.")
        if not host or allowed(host):
            return token
        removed += 1
        return placeholder + token[len(kept):]

    return LINK_OR_EMAIL.sub(swap, text), removed
