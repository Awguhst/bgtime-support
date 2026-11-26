import base64

import pytest
from fastapi import HTTPException

from app.schemas import Screenshot
from app.screenshots import decode_image, quoted_text, report_text


def test_report_text_lists_every_field():
    text = report_text({"summary": "Login screen", "device_or_app": "iOS app", "visible_text": ["Вход", "Парола"],
                        "error_messages": [], "channels_or_shows": [], "problem_signs": ["login form"],
                        "unclear": "", "related_to_support": True})
    assert text.splitlines() == [
        "summary: Login screen", "device_or_app: iOS app", 'visible_text: "Вход" | "Парола"', "error_messages: none",
        "channels_or_shows: none", 'problem_signs: "login form"', "unclear: nothing",
    ]
    assert quoted_text(text) == ["Вход", "Парола", "login form"]


def test_report_text_marks_unrelated_images_and_failures():
    assert report_text({"summary": "A cat", "related_to_support": False}).endswith(
        "note: this image has nothing to do with TV, streaming, payments or a device")
    assert report_text({"summary": "down", "error": True}) == "analysis_failed: down"


def test_decode_image_accepts_data_urls_and_checks_size():
    raw = b"\x89PNG fake"
    shot = Screenshot(name="a.png", media_type="image/png", data="data:image/png;base64," + base64.b64encode(raw).decode())
    assert decode_image(shot, 1, max_bytes=100) == raw
    with pytest.raises(HTTPException) as too_big:
        decode_image(shot, 1, max_bytes=4)
    assert too_big.value.status_code == 413
    with pytest.raises(HTTPException) as empty:
        decode_image(Screenshot(name="a.png", data=""), 2, max_bytes=100)
    assert empty.value.status_code == 422 and "Image 2" in empty.value.detail


def test_jpg_alias_is_normalised():
    assert Screenshot(media_type="image/jpg").media_type == "image/jpeg"
