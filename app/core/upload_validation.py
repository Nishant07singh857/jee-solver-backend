"""Shared image-upload validation for the AI photo endpoints.

Security properties (P1, SEC-06):
- The file is read in chunks and rejected as soon as it exceeds the
  size limit, so an oversized upload is never fully loaded into memory.
- The declared Content-Type is never trusted: the bytes must decode as
  a real image (Pillow ``verify()`` + full ``load()``) whose detected
  format is on the allowlist.
- A pixel-count cap guards against decompression bombs (a tiny file
  that expands to a gigantic bitmap).
- The decoded image is re-created from raw pixels (first frame only
  for animated formats), so EXIF/metadata and any trailing payload
  never reach the AI provider or downstream code.

Limits are env-configurable and read per request so operators (and
tests) can tune them without a code change:
- ``MAX_IMAGE_UPLOAD_BYTES`` (takes precedence), or
- ``MAX_IMAGE_UPLOAD_MB`` (default 10), and
- ``MAX_IMAGE_PIXELS`` (default 25,000,000).
"""

import io
import logging
import os
import struct
import zlib

from fastapi import HTTPException, UploadFile
from PIL import Image, UnidentifiedImageError

logger = logging.getLogger(__name__)

DEFAULT_MAX_UPLOAD_MB = 10
DEFAULT_MAX_IMAGE_PIXELS = 25_000_000
_CHUNK_SIZE = 64 * 1024

# Formats the Gemini vision endpoints accept and Pillow can verify.
# BMP/GIF dropped (sweep M16): product promise is photo
# uploads (JPEG/PNG/WebP); GIF/BMP only widened decode surface.
ALLOWED_IMAGE_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})


def max_upload_bytes() -> int:
    """Configured upload size limit in bytes (fail-safe to default)."""
    raw_bytes = os.getenv("MAX_IMAGE_UPLOAD_BYTES")
    if raw_bytes:
        try:
            value = int(raw_bytes)
            if value > 0:
                return value
        except ValueError:
            logger.warning("Ignoring invalid MAX_IMAGE_UPLOAD_BYTES value")
    raw_mb = os.getenv("MAX_IMAGE_UPLOAD_MB")
    if raw_mb:
        try:
            value = float(raw_mb)
            if value > 0:
                return int(value * 1024 * 1024)
        except ValueError:
            logger.warning("Ignoring invalid MAX_IMAGE_UPLOAD_MB value")
    return DEFAULT_MAX_UPLOAD_MB * 1024 * 1024


def max_image_pixels() -> int:
    raw = os.getenv("MAX_IMAGE_PIXELS")
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            logger.warning("Ignoring invalid MAX_IMAGE_PIXELS value")
    return DEFAULT_MAX_IMAGE_PIXELS


async def read_validated_image(file: UploadFile) -> Image.Image:
    """Read an uploaded image with size/type/pixel validation.

    Returns a fully decoded PIL Image. Raises HTTPException 400 for a
    missing/non-image/oversized-pixel file and 413 for a file over the
    byte limit. Error details are generic and safe to show clients.
    """
    limit = max_upload_bytes()
    chunks = []
    total = 0
    while True:
        chunk = await file.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=413,
                detail=(
                    "Image is too large. "
                    f"Maximum allowed size is {limit // (1024 * 1024) or 1} MB."
                    if limit >= 1024 * 1024
                    else "Image is too large."
                ),
            )
        chunks.append(chunk)

    if total == 0:
        raise HTTPException(status_code=400, detail="No image file was provided.")

    data = b"".join(chunks)
    # Decode/verify/rebuild is synchronous CPU work: run it in the
    # threadpool so it cannot stall the event loop (M16). No global
    # Image.MAX_IMAGE_PIXELS mutation (race-prone): the explicit
    # width*height checks below enforce the pixel cap.
    from fastapi.concurrency import run_in_threadpool

    return await run_in_threadpool(_decode_validated, data)


def _decode_validated(data: bytes) -> Image.Image:
    try:
        # First pass: verify structure/integrity without trusting the
        # client-supplied content type or filename.
        with Image.open(io.BytesIO(data)) as probe:
            detected_format = probe.format
            width, height = probe.size
            if detected_format not in ALLOWED_IMAGE_FORMATS:
                raise HTTPException(
                    status_code=400,
                    detail="Unsupported image format. Please upload a JPEG, PNG or WebP image.",
                )
            if width <= 0 or height <= 0 or width * height > max_image_pixels():
                raise HTTPException(
                    status_code=400,
                    detail="Image dimensions are too large.",
                )
            probe.verify()
        # verify() leaves the image unusable; reopen and fully decode so
        # truncated/corrupt payloads fail here, not inside the AI call.
        with Image.open(io.BytesIO(data)) as image:
            # Animated formats: only the first frame is ever used, so
            # a many-frame file cannot expand work downstream.
            try:
                image.seek(0)
            except EOFError:
                pass
            image.load()
            if image.width * image.height > max_image_pixels():
                raise HTTPException(
                    status_code=400,
                    detail="Image dimensions are too large.",
                )
            # Rebuild from pixels: drops EXIF/metadata/palette tricks.
            return Image.frombytes(image.mode, image.size,
                                   image.tobytes())
    except HTTPException:
        raise
    except Image.DecompressionBombError:
        raise HTTPException(
            status_code=400,
            detail="Image dimensions are too large.",
        )
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        # Pillow's PNG plugin raises SyntaxError on a bad chunk CRC
        # ("broken PNG file (bad header checksum in b'IDAT')") from
        # verify(); other plugins surface truncated/corrupt payloads
        # as EOFError / struct.error / zlib.error. All of these are
        # a bad upload (400), never a server error (500).
        SyntaxError,
        EOFError,
        struct.error,
        zlib.error,
    ):
        raise HTTPException(
            status_code=400,
            detail="File provided is not a valid image.",
        )
