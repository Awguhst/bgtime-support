import json

import httpx
import pytest

from app.tools.shows import GEO_HIDDEN_CHANNELS, SiteClient, aired_key, parse_search_page
from conftest import BULGARIAN_IP, make_settings, search_page, site_handler


def test_aired_key_sorts_bulgarian_dates():
    assert aired_key("16.11.2026 18:57:00") == "2026-11-16 18:57:00"
    assert aired_key("") == "" and aired_key("soon") == ""
    assert sorted(["02.01.2026 10:00", "16.11.2025 18:57"], key=aired_key) == ["16.11.2025 18:57", "02.01.2026 10:00"]


def test_parse_search_page_groups_recordings_newest_first():
    guide = {"novatv": "Нова ТВ"}
    result = parse_search_page(search_page("игри на волята", "1.2.3.4"), guide, "https://bgtime.tv")
    assert result["shows_matching_name"] == [{"title": "Игри на волята", "channel": "Нова ТВ", "url": "https://bgtime.tv/tv/program/100"}]
    rec = result["recordings"][0]
    assert rec["recordings_found"] == 2
    assert rec["latest_aired"] == "17.11.2026 18:57:00" and rec["oldest_aired"] == "16.11.2026 18:57:00"
    assert rec["latest_episodes"][0] == "17.11.2026 18:57 с. 2, еп. 21"


def test_channels_outside_the_guide_are_flagged():
    result = parse_search_page(search_page("златното момче", "1.2.3.4"), {"novatv": "Нова ТВ"}, "https://bgtime.tv")
    rec = result["recordings"][0]
    assert rec["channel"] == "bTV Lady" and rec["not_in_program_guide"] is True  # known slug, not in this guide


@pytest.mark.anyio
async def test_search_from_bulgaria_reports_hidden_channels():
    settings = make_settings()
    site = SiteClient(settings, transport=httpx.MockTransport(site_handler))
    viewer = {"uip": BULGARIAN_IP, "country": "BG", "where": "BG"}
    text, is_error = await site.search_shows("златното момче", ["Golden Boy"], viewer)
    await site.aclose()
    assert not is_error
    result = json.loads(text)
    assert result["searched"] == ["златното момче", "Golden Boy"]
    assert result["recordings"] == [] and result["shows_matching_name"] == []
    assert result["hidden_from_this_customer"][0]["channel"] in GEO_HIDDEN_CHANNELS.values()
    assert "not available inside Bulgaria" in result["note"]


@pytest.mark.anyio
async def test_search_from_abroad_finds_everything():
    settings = make_settings()
    site = SiteClient(settings, transport=httpx.MockTransport(site_handler))
    result = json.loads((await site.search_shows("игри на волята", None, {"uip": "217.160.0.1", "country": "DE", "where": "DE"}))[0])
    await site.aclose()
    assert result["recordings"][0]["channel"] == "Нова ТВ"
    assert "hidden_from_this_customer" not in result


@pytest.mark.anyio
async def test_diema_sport_is_flagged_as_the_package_abroad_and_hidden_in_bulgaria():
    settings = make_settings()
    site = SiteClient(settings, transport=httpx.MockTransport(site_handler))
    abroad = json.loads((await site.search_shows("efbet Лига", None, {"uip": "217.160.0.1", "country": "DE", "where": "DE"}))[0])
    bulgaria = json.loads((await site.search_shows("efbet Лига", None, {"uip": BULGARIAN_IP, "country": "BG", "where": "BG"}))[0])
    await site.aclose()
    rec = abroad["recordings"][0]
    assert rec["channel"] == "Diema Sport" and rec["not_in_program_guide"] is True
    assert "DiemaXtra" in abroad["note"] and "hidden_from_this_customer" not in abroad
    assert bulgaria["recordings"] == [] and bulgaria["shows_matching_name"] == []
    assert bulgaria["hidden_from_this_customer"][0]["channel"] == "Diema Sport"
    assert "not available inside Bulgaria" in bulgaria["note"]


@pytest.mark.anyio
async def test_site_down_is_reported_not_raised():
    settings = make_settings()
    site = SiteClient(settings, transport=httpx.MockTransport(lambda r: httpx.Response(502)))
    text, is_error = await site.search_shows("x", None, {"uip": "1.2.3.4", "country": "", "where": "?"})
    names = await site.channel_names()
    await site.aclose()
    assert is_error and "HTTP 502" in text
    assert names == {}


@pytest.fixture
def anyio_backend():
    return "asyncio"
