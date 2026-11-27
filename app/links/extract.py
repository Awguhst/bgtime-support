"""A web page as plain text: what a visitor would read, and nothing a browser would run.

No script is executed, no image, frame, stylesheet or other resource is loaded, no form is submitted.
Text that the page hides from its visitors (hidden elements, comments, invisible characters) is dropped:
that is where instructions aimed at a chatbot are usually put. Where the markup is ambiguous the reader
errs on the side of hiding. It cannot see what a stylesheet hides, so the text it returns is still
untrusted and is handed on as such.
"""
from __future__ import annotations

import codecs
import re
import unicodedata
from collections import Counter
from html.parser import HTMLParser

# Elements whose content is not text for a reader
SKIPPED = frozenset("""script style noscript noframes noembed template svg math iframe frame frameset object embed
    applet canvas audio video select datalist nav footer aside dialog rp""".split())
VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
BLOCKS = frozenset("""p div br li tr h1 h2 h3 h4 h5 h6 section article header main ul ol table blockquote pre dd dt
    td th figcaption form title details summary""".split())
# A start tag that ends an element of these kinds left open just before it (<p>one<p>two, <li>a<li>b)
ENDS = {"p": {"p"}, "li": {"li"}, "dt": {"dt", "dd"}, "dd": {"dt", "dd"}, "tr": {"tr", "td", "th"},
        "td": {"td", "th"}, "th": {"td", "th"}, "option": {"option"}}
MAX_DEPTH = 400     # elements open at once; a page nested deeper is read up to that point
MAX_TAGS = 200_000  # tags handled per page

CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
CSS_ESCAPE = re.compile(r"\\([0-9a-f]{1,6})\s?", re.I)
HIDING = re.compile(r"display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|clip(?:-path)?\s*:"
                    r"|(?:left|right|top|bottom|text-indent|margin-left|margin-top)\s*:\s*-\d{3,}")
SIZED = re.compile(r"(?<![\w-])(opacity|font-size|font|width|height|max-width|max-height)\s*:\s*(\d*\.?\d+)\s*(px|pt)?")

META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([a-zA-Z0-9_:.-]+)""", re.I)
# Charsets a browser would decode. Python knows many more codecs (utf-7, punycode, unicode_escape); with
# those a page could show a visitor gibberish and this reader an instruction.
CHARSETS = frozenset(codecs.lookup(name).name for name in """utf-8 ascii latin-1 iso-8859-2 iso-8859-5 iso-8859-7
    iso-8859-9 iso-8859-15 windows-1250 windows-1251 windows-1252 windows-1253 windows-1254 windows-1257 koi8-r koi8-u
    cp866 mac-cyrillic gbk gb18030 big5 shift_jis euc-jp euc-kr""".split())
# Characters that render as nothing or as blank although Unicode does not class them as invisible
BLANKS = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\uffa0\ufe00-\ufe0f\U000e0100-\U000e01ef]")


class _Enough(Exception):
    pass


def hides(style: str) -> bool:
    """Does this inline style keep the element's text from the visitor?"""
    css = CSS_COMMENT.sub("", style)
    css = CSS_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)) if 0 < int(m.group(1), 16) < 0xD800 else "", css)
    css = css.replace("\\", "").lower()
    if HIDING.search(css):
        return True
    collapsed = False
    for name, number, unit in SIZED.findall(css):
        value = float(number)
        if name == "opacity" and value <= 0.1:
            return True
        if name in ("font-size", "font") and (value == 0 or (unit and value <= 2)):
            return True
        collapsed |= name not in ("opacity", "font-size", "font") and value == 0
    return collapsed and "overflow" in css


class _Reader(HTMLParser):
    def __init__(self, budget: int):
        super().__init__(convert_charrefs=True)
        self.budget = budget          # characters to collect before stopping
        self.parts: list[str] = []
        self.title: list[str] = []
        self.description = ""
        self._open: list[tuple[str, bool]] = []  # open elements: (tag, hides its content)
        self._names: Counter[str] = Counter()    # how many of each tag are open
        self._hidden = 0
        self._size = 0
        self._tags = 0

    def _count(self) -> None:
        self._tags += 1
        if self._tags > MAX_TAGS:
            raise _Enough

    def _pop(self) -> None:
        tag, hidden = self._open.pop()
        self._names[tag] -= 1
        self._hidden -= hidden

    def handle_starttag(self, tag, attrs):
        self._count()
        attrs = dict(attrs)
        if tag == "meta" and not self.description and (attrs.get("name") or attrs.get("property") or "").lower() in (
                "description", "og:description"):
            self.description = (attrs.get("content") or "")[:500]
        if tag in BLOCKS:
            self.parts.append("\n")
        if tag in VOID:
            return
        while self._open and self._open[-1][0] in ENDS.get(tag, ()):
            self._pop()
        if len(self._open) >= MAX_DEPTH:  # beyond this nothing could be tracked, so nothing more is read
            raise _Enough
        hidden = (tag in SKIPPED or "hidden" in attrs or (attrs.get("aria-hidden") or "").lower() == "true"
                  or (tag == "details" and "open" not in attrs) or hides(attrs.get("style") or ""))
        self._open.append((tag, hidden))
        self._names[tag] += 1
        self._hidden += hidden

    def handle_endtag(self, tag):
        self._count()
        if tag in BLOCKS:
            self.parts.append("\n")
        if not self._names[tag]:
            return
        inside = 0
        for name, hidden in reversed(self._open):  # the innermost open element with this name
            inside += 1
            if name == tag:
                break
            # A hidden element ends only with its own end tag. '<span><div hidden></span>secret</div>' keeps
            # 'secret' hidden in a browser, which ignores that </span>; so does this.
            if hidden:
                return
        for _ in range(inside):
            self._pop()

    def handle_data(self, data):
        if self._hidden:
            return
        if self._open and self._open[-1][0] == "title":
            if not self.title:  # the first title is the page's
                self.title.append(data[:300])
            return
        data = data[:self.budget - self._size + 1]
        self.parts.append(data)
        self._size += len(data)
        if self._size > self.budget:
            raise _Enough


def clean(text: str) -> str:
    """Readable text only: compatibility forms folded (ｆｕｌｌｗｉｄｔｈ, 𝐛𝐨𝐥𝐝), invisible and control characters
    removed (zero-width, bidirectional overrides, Unicode tags, blank fillers), whitespace collapsed."""
    text = BLANKS.sub("", unicodedata.normalize("NFKC", BLANKS.sub("", text)))
    text = "".join(ch for ch in text if ch == "\n" or (ch == "\t" or unicodedata.category(ch)[0] != "C"))
    lines = (re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def decode(body: bytes, content_type: str) -> str:
    """Bytes to text with the charset the server named, else the page's <meta charset>, else UTF-8. Only
    charsets that browsers decode are honoured."""
    named = re.search(r"charset\s*=\s*[\"']?([\w:.-]+)", content_type or "", re.I)
    sniffed = META_CHARSET.search(body[:4096])
    for name in (named.group(1) if named else None, sniffed.group(1).decode("ascii") if sniffed else None):
        try:
            if name and codecs.lookup(name).name in CHARSETS:
                return body.decode(name, errors="replace")
        except (LookupError, ValueError):
            continue
    return body.decode("utf-8", errors="replace")


def read_page(markup: str, is_html: bool, max_chars: int) -> dict:
    """{"title", "description", "text", "truncated"} for a page; `text` is at most `max_chars` long."""
    budget = max_chars * 4  # room for the whitespace and invisible characters that cleaning removes
    if not is_html:
        text, title, description = clean(markup[:budget]), "", ""
    else:
        reader = _Reader(budget)
        try:
            reader.feed(markup)
            reader.close()
        except _Enough:
            pass
        text = clean("".join(reader.parts))
        title, description = clean(" ".join(reader.title))[:200], clean(reader.description)[:300]
    return {"title": title.replace("\n", " "), "description": description.replace("\n", " "),
            "text": text[:max_chars], "truncated": len(text) > max_chars}
