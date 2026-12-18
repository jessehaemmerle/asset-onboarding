"""Server-side validation of the signature (SPEC §4.6): not empty, enough points."""

from __future__ import annotations

import base64
import binascii
import io
import json

from PIL import Image, UnidentifiedImageError

from app.settings import SignatureConfig

_PREFIX = "data:image/png;base64,"
MAX_BASE64_CHARS = 1_400_000  # about 1 MB of PNG
MAX_STROKE_JSON_CHARS = 1_000_000
MAX_WIDTH, MAX_HEIGHT = 2400, 1200


class SignatureError(ValueError):
    """The message is shown on the tablet (German)."""


def _count_points(strokes_json: str) -> int:
    if not strokes_json or len(strokes_json) > MAX_STROKE_JSON_CHARS:
        raise SignatureError("Die Unterschrift ist leer.")
    try:
        strokes = json.loads(strokes_json)
    except ValueError as exc:
        raise SignatureError("Die Unterschrift konnte nicht gelesen werden.") from exc
    if not isinstance(strokes, list):
        raise SignatureError("Die Unterschrift konnte nicht gelesen werden.")
    total = 0
    for stroke in strokes:
        points = stroke.get("points") if isinstance(stroke, dict) else None
        if not isinstance(points, list):
            raise SignatureError("Die Unterschrift konnte nicht gelesen werden.")
        total += sum(1 for p in points if isinstance(p, dict) and "x" in p and "y" in p)
    return total


def _ink_pixels(image: Image.Image) -> int:
    if image.mode in ("RGBA", "LA", "PA"):
        alpha = image.convert("RGBA").getchannel("A")
        return sum(alpha.histogram()[33:])  # anything clearly not transparent
    grey = image.convert("L")
    return sum(grey.histogram()[:128])  # dark pixels on an opaque background


def validate_signature(data_url: str, strokes_json: str, config: SignatureConfig) -> bytes:
    """Returns the signature as a clean, re-encoded PNG or raises ``SignatureError``."""
    if not data_url:
        raise SignatureError("Die Unterschrift ist leer.")
    if len(data_url) > MAX_BASE64_CHARS:
        raise SignatureError("Die Unterschrift ist zu groß.")
    if not data_url.startswith(_PREFIX):
        raise SignatureError("Die Unterschrift konnte nicht gelesen werden.")
    try:
        raw = base64.b64decode(data_url[len(_PREFIX) :], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SignatureError("Die Unterschrift konnte nicht gelesen werden.") from exc

    try:
        image = Image.open(io.BytesIO(raw), formats=["PNG"])
        if image.width > MAX_WIDTH or image.height > MAX_HEIGHT:
            raise SignatureError("Die Unterschrift ist zu groß.")
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise SignatureError("Die Unterschrift konnte nicht gelesen werden.") from exc

    points = _count_points(strokes_json)
    if _ink_pixels(image) < config.min_ink_pixels:
        raise SignatureError("Die Unterschrift ist leer.")
    if points < config.min_points:
        raise SignatureError("Die Unterschrift ist zu kurz. Bitte noch einmal unterschreiben.")

    clean = io.BytesIO()
    image.convert("RGBA").save(clean, format="PNG", optimize=True)  # drops metadata chunks
    return clean.getvalue()
