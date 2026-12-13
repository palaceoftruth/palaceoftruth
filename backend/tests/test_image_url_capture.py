"""A captured URL that is itself an image must reach the vision pipeline.

The webpage route sends the URL to a text model, which answers "I can't view
images" and stores that as the summary. X and Twitter serve media as
``/media/<id>?format=jpg`` with no path extension, so extension-only detection
routed every X image to the text model.
"""

import pytest

from app.api.capture import _is_image_url, _resolve_capture_kind
from app.schemas.ingest import BrowserCaptureRequest


@pytest.mark.parametrize(
    "url",
    [
        "https://pbs.twimg.com/media/HZPWiwvWkAAku4A?format=jpg&name=4096x4096",
        "https://pbs.twimg.com/media/HZPaeWKa8AALHWa?format=jpg&name=large",
        "https://example.com/photo.jpg",
        "https://example.com/photo.JPEG",
        "https://example.com/scan.png",
        "https://example.com/anim.webp",
        "https://example.com/pic.avif",
        "https://cdn.example.com/render?format=png",
    ],
)
def test_an_image_url_is_recognised(url: str) -> None:
    assert _is_image_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/article",
        "https://example.com/blog/post-with-photo-in-body",
        "https://x.com/someone/status/123456789",
        "https://www.youtube.com/watch?v=5uk2IP_7O_U",
        "https://example.com/report.pdf",
        "https://example.com/download?format=zip",
    ],
)
def test_a_page_is_not_an_image(url: str) -> None:
    assert _is_image_url(url) is False


def test_an_image_url_resolves_to_the_image_kind() -> None:
    body = BrowserCaptureRequest(url="https://pbs.twimg.com/media/HZPWiwvWkAAku4A?format=jpg")
    assert _resolve_capture_kind(body, body.url) == "image"


def test_a_social_post_keeps_the_social_kind() -> None:
    url = "https://x.com/someone/status/123456789"
    body = BrowserCaptureRequest(url=url)
    assert _resolve_capture_kind(body, url) == "social_post"


def test_a_selection_note_still_wins_over_an_image_url() -> None:
    body = BrowserCaptureRequest(
        url="https://example.com/photo.jpg", selection_text="a note about the image"
    )
    assert _resolve_capture_kind(body, body.url) == "selection_note"
