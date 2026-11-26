"""Language guard: a Bulgarian reply must not contain stray English words ("but", "freezing").

The model occasionally drops one in; the guard finds such words and asks the model once to rewrite the
reply in Bulgarian, keeping names, URLs and abbreviations.
"""
from __future__ import annotations

import re

import anthropic

LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]+")
URL_OR_EMAIL = re.compile(r"https?://\S+|\S+@\S+|\b[\w-]+\.(?:tv|com|bg|net|org|app)\b")
# Latin words that are fine inside a Bulgarian reply (besides channel names and what the customer wrote)
ALWAYS_OK = {
    "hd", "sd", "epg", "ok", "app", "wi", "fi", "wifi", "bgtime", "tv", "apple", "google", "play", "store",
    "iphone", "ipad", "itunes", "pay", "revolut", "visa", "mastercard", "paypal", "chromecast", "android",
    "ios", "samsung", "lg", "roku", "kodi", "fire", "amazon", "smart", "huawei", "appgallery", "vewd",
    "tizen", "facebook", "id", "email", "e-mail", "mail", "pin", "qr", "usb", "hdmi", "mbps", "standard",
    "plus", "vpn", "wi-fi", "smart-tv", "bgtime.tv", "max", "sport",
    "eur", "bgn", "usd", "gbp", "chf", "uhd", "fhd", "4k", "gb", "mb", "ip", "dns", "lan", "wlan",
}
PROSE_WORDS = {"these", "customers", "use", "not", "when", "ask", "if", "don't", "match", "you", "it", "is",
               "a", "the", "and", "or", "for", "to", "in", "on", "of", "with", "from", "that", "this"}


def channel_words(bot_document: str) -> set[str]:
    """Channel and brand names from the channel list section of the bot document (FOX, Crime, bTV...).

    Only words with a capital letter count, so the English prose in that section is not whitelisted.
    """
    m = re.search(r"^## BGTime channels.*?(?=^## )", bot_document, re.M | re.S)
    if not m:
        return set()
    words = {w.lower() for w in LATIN_WORD.findall(m.group(0)) if any(c.isupper() for c in w)}
    return words - PROSE_WORDS


def stray_latin_words(reply: str, customer_text: str, tool_text: str = "", bot_document: str = "") -> list[str]:
    """Latin words in a mostly-Cyrillic reply that are not names, URLs, words the customer used,
    or capitalised names that came back from a tool (show titles, channel names)."""
    allowed = ALWAYS_OK | channel_words(bot_document) | {w.lower() for w in LATIN_WORD.findall(customer_text)}
    allowed |= {w.lower() for w in LATIN_WORD.findall(tool_text) if w[0].isupper()}
    body = URL_OR_EMAIL.sub(" ", reply)
    cyrillic_words = len(re.findall(r"[Ѐ-ӿ]{2,}", body))
    words = (w.strip("'’-") for w in LATIN_WORD.findall(body))
    stray = sorted({w for w in words if w and w.lower() not in allowed})
    if cyrillic_words < 3 or len(stray) > cyrillic_words:
        return []  # not a Bulgarian reply (deliberate language switch): leave it alone
    return stray


async def rewrite_in_bulgarian(client: anthropic.AsyncAnthropic, model: str, reply: str, stray: list[str],
                               max_tokens: int = 800) -> str:
    prompt = (
        "Rewrite this customer-support reply so it is entirely in Bulgarian. Replace these foreign "
        f"words with natural Bulgarian: {', '.join(stray)}. Keep channel names, product names, URLs, "
        "currency codes such as EUR, and abbreviations such as HD, SD, EPG exactly as they are; never "
        "change amounts or currencies; change nothing else. "
        f"Reply with the rewritten text only.\n\n{reply}"
    )
    resp = await client.messages.create(model=model, max_tokens=max_tokens, output_config={"effort": "low"},
                                        messages=[{"role": "user", "content": prompt}])
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    return text or reply
