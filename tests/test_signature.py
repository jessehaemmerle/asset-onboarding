from __future__ import annotations

import base64
import io
import json

import pytest
from PIL import Image

from app.services.signature import SignatureError, validate_signature
from app.settings import SignatureConfig
from tests.conftest import signature_data_url, signature_png, stroke_json

CONFIG = SignatureConfig(min_points=30, min_ink_pixels=300)


def data_url(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def blank(size: tuple[int, int] = (600, 200), mode: str = "RGBA") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, (0, 0, 0, 0) if mode == "RGBA" else (255, 255, 255)).save(buffer, "PNG")
    return buffer.getvalue()


def test_real_signature_is_accepted_and_normalised_to_png() -> None:
    png = validate_signature(signature_data_url(), stroke_json(60), CONFIG)

    image = Image.open(io.BytesIO(png))
    assert image.format == "PNG"
    assert image.size == (600, 200)


def test_empty_signature_is_rejected() -> None:
    with pytest.raises(SignatureError, match="leer"):
        validate_signature(data_url(blank()), stroke_json(60), CONFIG)


def test_blank_white_canvas_without_alpha_is_rejected() -> None:
    with pytest.raises(SignatureError, match="leer"):
        validate_signature(data_url(blank(mode="RGB")), stroke_json(60), CONFIG)


def test_missing_image_is_rejected() -> None:
    with pytest.raises(SignatureError, match="leer"):
        validate_signature("", stroke_json(60), CONFIG)


def test_too_few_points_are_rejected_even_with_ink() -> None:
    with pytest.raises(SignatureError, match="kurz"):
        validate_signature(signature_data_url(), stroke_json(5), CONFIG)


def test_a_dot_is_rejected_even_if_the_client_claims_many_points() -> None:
    with pytest.raises(SignatureError, match=r"leer|kurz"):
        validate_signature(data_url(signature_png(strokes=0)), stroke_json(500), CONFIG)


@pytest.mark.parametrize(
    "strokes",
    ["", "not json", "{}", '[{"points": "x"}]', json.dumps([{"points": [1, 2, 3]}] * 3)],
)
def test_malformed_stroke_data_is_rejected(strokes: str) -> None:
    with pytest.raises(SignatureError):
        validate_signature(signature_data_url(), strokes, CONFIG)


@pytest.mark.parametrize(
    "payload",
    [
        "data:image/jpeg;base64,AAAA",
        "data:image/png;base64,!!!not-base64!!!",
        "data:image/png;base64," + base64.b64encode(b"not a png at all").decode(),
        "https://example.test/signature.png",
    ],
)
def test_anything_but_a_png_data_url_is_rejected(payload: str) -> None:
    with pytest.raises(SignatureError):
        validate_signature(payload, stroke_json(60), CONFIG)


def test_oversized_images_are_rejected_before_decoding() -> None:
    with pytest.raises(SignatureError, match="groß"):
        validate_signature(data_url(blank(size=(6000, 3000))), stroke_json(60), CONFIG)


def test_oversized_payload_is_rejected() -> None:
    with pytest.raises(SignatureError, match="groß"):
        validate_signature("data:image/png;base64," + "A" * 2_000_000, stroke_json(60), CONFIG)
