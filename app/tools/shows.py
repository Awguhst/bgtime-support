"""Show search and the channel list, from the public pages of bgtime.tv (no API, no login).

The search page decides what it lists from the viewer's IP, passed as the `uip` query parameter: for an
IP inside Bulgaria it hides the channels in GEO_HIDDEN_CHANNELS and the Diema Sport channels in
EXTRA_CHANNEL_NAMES; for any other IP it lists everything. The program guide page ignores `uip`.
(Observed on 19 and 27 November 2026.)
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time

import httpx

from ..config import Settings

log = logging.getLogger(__name__)

SITE_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; BGTimeSupportBot/1.0)", "Accept-Language": "bg"}
SHOW_ITEM = re.compile(r'<a href="(/tv/program/[^"]+)" class="([^"]*show-item[^"]*)"[^>]*>(.*?)</a>', re.S)
SHOW_TITLE = re.compile(r'class="first-title"[^>]*>(.*?)</span>', re.S)
SHOW_DESC = re.compile(r'class="description"[^>]*>(.*?)</span>', re.S)
CHANNEL_INFO = re.compile(r'"key":"([a-z0-9_-]+)","title":"((?:[^"\\]|\\.)*)"')  # in the program guide page
# Channels the site hides from viewers located in Bulgaria. The search page honours uip, so their slugs turn
# up in results; the program guide page ignores it and drops them when this server runs in Bulgaria, so
# they are always added to the live channel list from here.
GEO_HIDDEN_CHANNELS = {"btvhd": "bTV", "btvaction": "bTV Action", "btvcinema": "bTV Cinema",
                       "btvcomedy": "bTV Comedy", "btvlady": "bTV Lady", "eurosport": "Eurosport",
                       "eurosport2": "Eurosport 2", "ringbg": "Ring.bg"}
# Slugs the search returns for channels that are not in the program guide: the DiemaXtra package (Diema Sport 1,
# 2 and 3) that Стандартен план + adds to the base plan. The site hides these inside Bulgaria as well.
EXTRA_CHANNEL_NAMES = {"diemasport": "Diema Sport", "diemasport2": "Diema Sport 2", "diemasport3": "Diema Sport 3"}
HIDDEN_IN_BULGARIA = set(GEO_HIDDEN_CHANNELS.values()) | set(EXTRA_CHANNEL_NAMES.values())
BULGARIA = {"bg", "bgr", "bulgaria", "българия"}  # how the account record may spell the country


class SiteError(Exception):
    """The site could not be read; the message is safe to show the model."""


def text_of(match: re.Match | None) -> str:
    if not match:
        return ""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", match.group(1)))).strip()


def aired_key(aired: str) -> str:
    """'16.11.2026 18:57:00' -> '2026-11-16 18:57:00' so that dates sort correctly; unknown formats sort first."""
    m = re.match(r"(\d\d)\.(\d\d)\.(\d{4})(.*)", aired or "")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}{m.group(4)}" if m else ""


def parse_search_page(page: str, guide: dict[str, str], site_url: str) -> dict:
    """The result cards of one search page -> shows whose name matches + recordings grouped by show."""
    names = {**GEO_HIDDEN_CHANNELS, **EXTRA_CHANNEL_NAMES, **guide}
    series, recordings = [], {}
    for href, classes, inner in SHOW_ITEM.findall(page):
        slug = next((c for c in classes.split() if c not in ("show-item", "sparticle")), "")
        channel = names.get(slug, slug)
        extra = {"not_in_program_guide": True} if guide and slug not in guide else {}
        title = text_of(SHOW_TITLE.search(inner))
        parts = href.strip("/").split("/")  # tv / program / show_id [/ episode_id]
        show_id = parts[2] if len(parts) > 2 else ""
        show_url = f"{site_url}/tv/program/{show_id}"
        if len(parts) == 3:  # a series/show whose name matches
            series.append({"title": title, "channel": channel, "url": show_url, **extra})
            continue
        raw = SHOW_DESC.search(inner)  # "16.11.2026 18:57:00<br>с. 2, еп. 20, episode title"
        pieces = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", p))).strip()
                  for p in re.split(r"<br\s*/?>", raw.group(1))] if raw else []
        aired = pieces[0] if pieces else ""
        episode = " ".join(pieces[1:]) if len(pieces) > 1 else ""
        entry = recordings.setdefault(show_id, {"title": title, "channel": channel, "url": show_url, **extra,
                                                "recordings_found": 0, "latest_aired": "", "oldest_aired": "",
                                                "latest_episodes": [], "_dates": []})
        entry["recordings_found"] += 1
        entry["_dates"].append((aired_key(aired), aired, episode))

    for entry in recordings.values():
        dated = sorted(entry.pop("_dates"), reverse=True)
        entry["latest_aired"], entry["oldest_aired"] = dated[0][1], dated[-1][1]
        entry["latest_episodes"] = [f"{a[:16]} {e}".strip() for _, a, e in dated[:3]]

    return {"shows_matching_name": series[:10],
            "recordings": sorted(recordings.values(), key=lambda e: aired_key(e["latest_aired"]), reverse=True)[:8]}


class SiteClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self._http = httpx.AsyncClient(base_url=settings.bgtime_site_url, headers=SITE_HEADERS,
                                       timeout=settings.site_timeout_s, follow_redirects=True, transport=transport)
        self._names: dict[str, str] = {}
        self._names_at = 0.0
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def channels_loaded(self) -> bool:
        return bool(self._names)

    async def get(self, path: str, params: dict | None = None, uip: str | None = None) -> httpx.Response:
        """GET a page as an anonymous visitor located at `uip`."""
        return await self._http.get(path, params={**(params or {}), "uip": uip or self.settings.bgtime_search_ip})

    async def channel_names(self) -> dict[str, str]:
        """Channel slug -> display name (e.g. 'novatv' -> 'Нова ТВ') from the program guide page, cached, plus
        the geo-hidden channels. Empty until the site has been read once; stale values are kept on failure."""
        if self._names and time.time() - self._names_at < self.settings.channel_list_ttl_s:
            return self._names
        async with self._lock:
            if self._names and time.time() - self._names_at < self.settings.channel_list_ttl_s:
                return self._names
            try:
                r = await self.get("/tv_program")
                names = {slug: json.loads(f'"{title}"') for slug, title in CHANNEL_INFO.findall(r.text)}
                if names:
                    self._names, self._names_at = {**GEO_HIDDEN_CHANNELS, **names}, time.time()
                else:
                    log.warning("no channel names found in %s/tv_program (HTTP %d)", self.settings.bgtime_site_url,
                                r.status_code)
            except (httpx.HTTPError, ValueError) as e:
                log.warning("could not read channel names from %s/tv_program: %s", self.settings.bgtime_site_url,
                            type(e).__name__)
            return self._names

    async def search_one(self, query: str, uip: str) -> dict:
        """One search on the site, as a visitor located at `uip`. Raises SiteError when the site fails."""
        try:
            r = await self.get("/search/", {"s": query}, uip)
        except httpx.HTTPError as e:
            raise SiteError(f"Site search unavailable: {type(e).__name__}") from e
        if r.status_code != 200:
            raise SiteError(f"Site search returned HTTP {r.status_code}.")
        return {"query": query, **parse_search_page(r.text, await self.channel_names(), self.settings.bgtime_site_url)}

    async def search_shows(self, query: str, alternative_titles: list[str] | None, viewer: dict) -> tuple[str, bool]:
        """Tool implementation: searches the query and every alternative title, as the site looks from the
        customer's location, and merges the results. Returns (result_text, is_error).

        A title whose results match the show's name exactly ranks first, so 'Приятели' beats the cartoons
        that merely contain 'Friends'.
        """
        fallback_ip = self.settings.bgtime_search_ip
        titles = list(dict.fromkeys(t.strip() for t in [query or "", *(alternative_titles or [])] if t and t.strip()))
        if not titles:
            return "Empty query.", True
        shows, recordings, searched = {}, {}, []
        try:
            pages = await asyncio.gather(*(self.search_one(t, viewer["uip"]) for t in titles[:5]))
        except SiteError as e:
            return str(e), True
        for one in pages:
            searched.append(one["query"])
            for s in one["shows_matching_name"]:
                shows.setdefault(s["url"], {**s, "matched_query": one["query"]})
            for r in one["recordings"]:
                recordings.setdefault(r["url"], {**r, "matched_query": one["query"]})
        log.info("search uip=%s from=%s titles=%d shows=%d recordings=%d",
                 viewer["uip"], viewer["where"], len(searched), len(shows), len(recordings))

        def not_exact(item: dict) -> bool:
            return item["title"].lower() != item["matched_query"].lower()

        newest_first = sorted(recordings.values(), key=lambda r: aired_key(r["latest_aired"]), reverse=True)
        result = {"query": query, "searched": searched, "searched_from": viewer["where"],
                  "shows_matching_name": sorted(shows.values(), key=lambda s: (not_exact(s), s["title"]))[:10],
                  # exact title matches first, newest first within each group (sort is stable)
                  "recordings": sorted(newest_first, key=not_exact)[:8]}

        # The site hides some channels for viewers in Bulgaria. When this customer is there (or their search
        # found nothing), search once more from abroad: what turns up on a hidden channel exists on BGTime
        # but is not available where the customer is, and the bot should say exactly that.
        hidden = []
        in_bulgaria = viewer["country"].lower() in BULGARIA
        if viewer["uip"] != fallback_ip and (in_bulgaria or not (shows or recordings)):
            seen = set(shows) | set(recordings)
            try:
                abroad = await asyncio.gather(*(self.search_one(t, fallback_ip) for t in searched))
            except SiteError:
                abroad = []
            for one in abroad:
                for item in one["shows_matching_name"] + one["recordings"]:
                    if item["url"] not in seen and item["channel"] in HIDDEN_IN_BULGARIA:
                        seen.add(item["url"])
                        hidden.append({k: item[k] for k in ("title", "channel", "latest_aired", "url") if k in item})
            if hidden:
                log.info("search hidden for uip=%s: %d entries", viewer["uip"], len(hidden))

        hidden_names = ", ".join(sorted(HIDDEN_IN_BULGARIA))
        geo = ""
        if hidden:
            result["hidden_from_this_customer"] = hidden[:8]
            geo = (f" hidden_from_this_customer lists matches on channels that the site hides for viewers inside "
                   f"Bulgaria ({hidden_names}), which is where this customer's IP is: the show exists on BGTime, "
                   "but the customer cannot watch it from there. Say that the channel is not available inside "
                   "Bulgaria; don't say the show is missing.")
        elif in_bulgaria:
            geo = f" This customer is in Bulgaria, where the site hides {hidden_names}; nothing on those channels matched."
        if not shows and not recordings:
            result["note"] = ("Nothing found for any of the titles. A wrong spelling or a different title on BGTime "
                              "gives no result." + geo)
        else:
            result["note"] = ("Results of all titles merged; matched_query says which title found each entry, and "
                              "entries whose title equals the query come first. The site shows only the newest "
                              "recordings (up to about 24) per search, so recordings_found is a lower bound. "
                              "Dates are Bulgarian time. An entry with not_in_program_guide is on a channel outside "
                              "the program guide: Diema Sport, Diema Sport 2 and Diema Sport 3 are the DiemaXtra "
                              "package, included in Стандартен план + only." + geo)
        return json.dumps(result, ensure_ascii=False), False
