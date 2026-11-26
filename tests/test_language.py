from app.language import channel_words, stray_latin_words

DOC = """## BGTime channels

These are the channels: Nova Sport, FOX Crime, bTV Lady. Don't use this list for anything else.

## Next section
"""


def test_finds_stray_english_words():
    assert stray_latin_words("Разбирам, but каналът е freezing при нас.", "") == ["but", "freezing"]


def test_allows_names_customer_words_and_tool_names():
    reply = "Каналът Nova Sport работи. Пробвайте на iPhone, както писахте за Chromecast. Сериалът Friends е по FOX."
    assert stray_latin_words(reply, "имам Chromecast", tool_text='{"title": "Friends"}', bot_document=DOC) == []


def test_tool_text_only_allows_capitalised_words():
    assert stray_latin_words("Записът е available от вчера.", "", tool_text="available") == ["available"]


def test_non_bulgarian_reply_is_left_alone():
    assert stray_latin_words("Sure, I can answer in English for your husband.", "") == []
    assert stray_latin_words("Да but", "") == []  # too short to judge


def test_channel_words_come_from_the_channel_section_only():
    words = channel_words(DOC)
    assert {"nova", "sport", "fox", "crime", "btv", "lady"} <= words
    assert "these" not in words and "use" not in words and "next" not in words
