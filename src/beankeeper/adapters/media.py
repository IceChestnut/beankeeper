"""Image size normalization shared by chat adapters."""

from __future__ import annotations

from io import BytesIO


def prepare_image(data: bytes, max_bytes: int = 5 * 1024 * 1024) -> bytes | None:
    """Return an image at or below ``max_bytes``, or ``None`` if impossible.

    The original is returned untouched when it already fits. Otherwise Pillow
    downscales and re-encodes as JPEG; the caller decides whether to reject.
    """
    if not data:
        return None
    try:
        from PIL import Image

        if len(data) <= max_bytes:
            with Image.open(BytesIO(data)) as image:
                image.verify()
            return data
        image = Image.open(BytesIO(data)).convert("RGB")
        for max_dimension in (1600, 1280, 1024, 800, 640, 480):
            candidate_image = image.copy()
            candidate_image.thumbnail((max_dimension, max_dimension))
            for quality in (85, 75, 65, 55, 45, 35):
                buffer = BytesIO()
                candidate_image.save(buffer, format="JPEG", quality=quality, optimize=True)
                candidate = buffer.getvalue()
                if len(candidate) <= max_bytes:
                    return candidate
    except Exception:  # noqa: BLE001 - malformed image is a caller-level rejection
        return None
    return None
