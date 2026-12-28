"""Pixel operations for the post-processing API.

Pure functions only: no HTTP, no job state, no filesystem. Each operation
reproduces the behaviour specified in "Post-processing API - handover to API
team" (Nov 2026). The reference implementation is the Sandbox (Node) team's
JavaScript, NOT the Python scripts in post-scripts/ or postProcessing/ (those
no longer match production). The JavaScript was not available while this was
written, so the behaviour follows the handover's exact-behaviour table; the
acceptance fixtures (tests/acceptance/) are the final arbiter.

Business rules (which images, which operation, operation order, sizes,
measurements, preview planning) stay in Sandbox. These functions only apply
the parameters they are given.
"""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Any, Callable

import numpy as np
from PIL import Image

from .png_compressor import DEFAULT_PNG_EFFORT, PNG_QUALITY, PngCompressionError, SharpPngCompressor, default_compressor

OPERATIONS = ("compress", "remove_shadows", "trim_necklace", "pad", "fit_to_canvas")
# Operations whose images[] entries carry per-image settings.
PER_IMAGE_PARAM_OPERATIONS = {"pad", "fit_to_canvas"}
ACCEPTED_FORMATS = {"PNG", "JPEG", "WEBP"}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_DIMENSION = 100_000


class ParamsError(ValueError):
    """Invalid job-level or per-image parameters (INVALID_PARAMS)."""


class ImageFailure(Exception):
    """A per-image failure with a stable code; the job continues."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code

    def as_error_string(self) -> str:
        return f"{self.code}: {self}"


class SkipImage(Exception):
    """Nothing to do for this image. run_operation turns it into the original
    image, unchanged, reported as status `skipped` with this reason."""


@dataclass(frozen=True)
class OperationOutput:
    data: bytes
    extension: str  # always ".png"
    content_type: str  # always "image/png"
    metrics: dict[str, int] | None = None
    # Set when the operation had nothing to do: `data` is the original image
    # and the image is reported as `skipped` with this reason.
    skipped: str | None = None


# ---- parameter validation --------------------------------------------------


def _int(params: dict[str, Any], key: str, *, low: int, high: int, default: int | None = None) -> int:
    if key not in params:
        if default is None:
            raise ParamsError(f"'{key}' is required.")
        return default
    value = params[key]
    # bool is an int subclass in Python; JSON true/false is never a number here.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ParamsError(f"'{key}' must be an integer.")
    if not low <= value <= high:
        raise ParamsError(f"'{key}' must be between {low} and {high}.")
    return value


def _reject_unknown(params: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(params) - allowed)
    if unknown:
        raise ParamsError(f"Unsupported {where} parameter(s): {', '.join(unknown)}.")


def validate_job_params(operation: str, params: Any) -> dict[str, Any]:
    """Validate and normalise job-level params (defaults filled in).

    Raises ParamsError; the API maps it to a whole-job 400 INVALID_PARAMS.
    """
    if not isinstance(params, dict):
        raise ParamsError("'params' must be a JSON object ({} when there are none).")
    if operation == "compress":
        # PNG is the only output. `format: "png"` is still accepted because the
        # handover's request examples send it; any other value is rejected.
        _reject_unknown(params, {"format", "pngEffort"}, "job")
        if "format" in params and params["format"] != "png":
            raise ParamsError("'format' must be \"png\" (PNG is the only output format).")
        return {"pngEffort": _int(params, "pngEffort", low=1, high=10, default=DEFAULT_PNG_EFFORT)}
    if operation == "remove_shadows":
        _reject_unknown(params, {"alphaThreshold"}, "job")
        return {"alphaThreshold": _int(params, "alphaThreshold", low=0, high=255, default=90)}
    if operation in ("trim_necklace", "pad", "fit_to_canvas"):
        # trim_necklace has no params; pad/fit_to_canvas take per-image params only.
        _reject_unknown(params, set(), "job")
        return {}
    raise ParamsError(f"Unsupported operation '{operation}'.")


def validate_image_params(operation: str, params: Any) -> dict[str, Any]:
    """Validate one image's params. Raises ParamsError (that image fails only)."""
    if operation not in PER_IMAGE_PARAM_OPERATIONS:
        if params in (None, {}):
            return {}
        raise ParamsError(f"'{operation}' does not accept per-image params.")
    if not isinstance(params, dict):
        raise ParamsError(f"'{operation}' requires per-image params as a JSON object.")
    if operation == "pad":
        _reject_unknown(params, {"top", "bottom"}, "per-image")
        return {
            "top": _int(params, "top", low=0, high=MAX_DIMENSION),
            "bottom": _int(params, "bottom", low=0, high=MAX_DIMENSION),
        }
    _reject_unknown(params, {"targetWidthPx", "targetHeightPx", "canvasWidthPx"}, "per-image")
    normalized = {
        "targetWidthPx": _int(params, "targetWidthPx", low=1, high=MAX_DIMENSION),
        "targetHeightPx": _int(params, "targetHeightPx", low=1, high=MAX_DIMENSION),
        "canvasWidthPx": _int(params, "canvasWidthPx", low=1, high=MAX_DIMENSION),
    }
    if normalized["targetWidthPx"] > normalized["canvasWidthPx"]:
        raise ParamsError("'targetWidthPx' must not exceed 'canvasWidthPx'.")
    return normalized


# ---- decode / encode ---------------------------------------------------------


def decode_rgba(data: bytes, *, max_pixels: int) -> np.ndarray:
    """Decode PNG/JPEG/WebP bytes into an HxWx4 uint8 RGBA array.

    EXIF orientation is deliberately NOT applied (Sandbox decision: match the
    Sandbox, which does not apply it). Pixels are used in stored order.
    """
    try:
        image = Image.open(BytesIO(data))
    except Exception as exc:
        raise ImageFailure("INVALID_IMAGE", "The file is not a readable image.") from exc
    with image:
        if image.format not in ACCEPTED_FORMATS:
            raise ImageFailure("INVALID_IMAGE", f"Unsupported image format ({image.format or 'unknown'}); expected PNG, JPEG or WebP.")
        width, height = image.size
        if width <= 0 or height <= 0 or width * height > max_pixels:
            raise ImageFailure("IMAGE_DIMENSIONS_EXCEEDED", f"The image is {width}x{height}; at most {max_pixels} pixels are supported.")
        try:
            image.load()
            rgba = image if image.mode == "RGBA" else image.convert("RGBA")
            return np.array(rgba, dtype=np.uint8)
        except Exception as exc:
            raise ImageFailure("INVALID_IMAGE", "The image could not be decoded.") from exc


def encode_png(pixels: np.ndarray) -> bytes:
    buffer = BytesIO()
    Image.fromarray(np.ascontiguousarray(pixels), "RGBA").save(buffer, format="PNG")
    return buffer.getvalue()


def _png_output(pixels: np.ndarray, metrics: dict[str, int] | None = None) -> OperationOutput:
    return OperationOutput(encode_png(pixels), ".png", "image/png", metrics)


def original_output(source: bytes, pixels: np.ndarray, *, metrics: dict[str, int] | None = None, skipped: str | None = None) -> OperationOutput:
    """The input returned unchanged: the original bytes when the source is a
    PNG, otherwise a lossless PNG of exactly the decoded pixels (outputs are
    always PNG, so a JPEG/WebP source is re-wrapped, never altered)."""
    data = source if source.startswith(PNG_SIGNATURE) else encode_png(pixels)
    return OperationOutput(data, ".png", "image/png", metrics, skipped)


def _check_output_pixels(width: int, height: int, max_pixels: int) -> None:
    if width * height > max_pixels:
        raise ImageFailure("INVALID_PARAMS", f"The output would be {width}x{height}; at most {max_pixels} pixels are supported.")


# ---- operations ----------------------------------------------------------------


def remove_shadows(pixels: np.ndarray, *, alphaThreshold: int) -> np.ndarray:
    """1) alpha < threshold -> 0; 2) rotate 90 degrees clockwise; 3) trim all four
    fully transparent edges. RGB values are left untouched."""
    out = pixels.copy()
    alpha = out[..., 3]
    alpha[alpha < alphaThreshold] = 0
    rotated = np.rot90(out, k=-1)  # k=-1 is clockwise
    visible = rotated[..., 3] > 0
    rows = np.flatnonzero(visible.any(axis=1))
    cols = np.flatnonzero(visible.any(axis=0))
    if rows.size == 0:
        raise SkipImage("The image is fully transparent after shadow removal; there is nothing to keep.")
    return rotated[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]


def trim_necklace(pixels: np.ndarray) -> np.ndarray:
    """Crop to the outermost non-transparent pixel on left, right and bottom;
    the top edge stays at row 0."""
    visible = pixels[..., 3] > 0
    rows = np.flatnonzero(visible.any(axis=1))
    cols = np.flatnonzero(visible.any(axis=0))
    if rows.size == 0:
        raise SkipImage("The image is fully transparent; there is nothing to trim.")
    return pixels[0:rows[-1] + 1, cols[0]:cols[-1] + 1]


def pad(pixels: np.ndarray, *, top: int, bottom: int, max_pixels: int) -> np.ndarray:
    """Add `top`/`bottom` fully transparent rows; width and existing pixels are
    unchanged (a straight copy, no alpha compositing)."""
    height, width = pixels.shape[:2]
    _check_output_pixels(width, height + top + bottom, max_pixels)
    out = np.zeros((height + top + bottom, width, 4), dtype=np.uint8)
    out[top:top + height] = pixels
    return out


def resize_exact(pixels: np.ndarray, width: int, height: int, *, compressor: SharpPngCompressor | None = None) -> np.ndarray:
    """Resize to exactly width x height (no aspect correction) with sharp's
    `resize(width, height, {fit: 'fill'})`, default lanczos3 kernel in
    premultiplied alpha: the call the Sandbox makes, so enlarging and
    shrinking both match it exactly. There is no Pillow fallback: without
    Node.js/sharp the image fails with DEPENDENCY_MISSING."""
    try:
        return (compressor or default_compressor()).resize(pixels, width, height)
    except PngCompressionError as exc:
        raise ImageFailure(exc.code, str(exc)) from exc


def fit_to_canvas(pixels: np.ndarray, *, targetWidthPx: int, targetHeightPx: int, canvasWidthPx: int, max_pixels: int, compressor: SharpPngCompressor | None = None) -> np.ndarray:
    """Resize to exactly target W x H, then place on a transparent canvas of
    canvasWidthPx x targetHeightPx at top = 0, x = floor((canvas - target) / 2)."""
    if targetWidthPx > canvasWidthPx:
        raise ImageFailure("INVALID_PARAMS", "'targetWidthPx' must not exceed 'canvasWidthPx'.")
    _check_output_pixels(canvasWidthPx, targetHeightPx, max_pixels)
    resized = resize_exact(pixels, targetWidthPx, targetHeightPx, compressor=compressor)
    canvas = np.zeros((targetHeightPx, canvasWidthPx, 4), dtype=np.uint8)
    x = (canvasWidthPx - targetWidthPx) // 2
    canvas[:, x:x + targetWidthPx] = resized
    return canvas


def compress(source: bytes, pixels: np.ndarray, *, pngEffort: int, compressor: SharpPngCompressor | None = None) -> OperationOutput:
    """Palette-quantised PNG via sharp/libvips: quality 98, zlib level 9,
    dithering 1.0, `pngEffort` as sharp's `effort`. See png_compressor.py."""
    try:
        data = (compressor or default_compressor()).compress(pixels, effort=pngEffort, quality=PNG_QUALITY)
    except PngCompressionError as exc:
        raise ImageFailure(exc.code, str(exc)) from exc
    return OperationOutput(data, ".png", "image/png", {"inputBytes": len(source), "outputBytes": len(data)})


def run_operation(
    operation: str,
    source: bytes,
    job_params: dict[str, Any],
    image_params: dict[str, Any],
    *,
    max_pixels: int,
    decode: Callable[..., np.ndarray] = decode_rgba,
    compressor: SharpPngCompressor | None = None,
) -> OperationOutput:
    """Decode `source` and apply one validated operation. Raises ImageFailure
    for per-image failures. An image with nothing to do (fully transparent
    for remove_shadows/trim_necklace) comes back unchanged with `skipped` set.
    `compressor` is the sharp helper, used by `compress` and `fit_to_canvas`."""
    pixels = decode(source, max_pixels=max_pixels)
    if operation == "compress":
        return compress(source, pixels, compressor=compressor, **job_params)
    if operation == "remove_shadows":
        try:
            return _png_output(remove_shadows(pixels, **job_params))
        except SkipImage as exc:
            return original_output(source, pixels, skipped=str(exc))
    if operation == "trim_necklace":
        try:
            out = trim_necklace(pixels)
        except SkipImage as exc:
            size = {"width": int(pixels.shape[1]), "height": int(pixels.shape[0])}
            return original_output(source, pixels, metrics=size, skipped=str(exc))
        return _png_output(out, {"width": int(out.shape[1]), "height": int(out.shape[0])})
    if operation == "pad":
        if image_params["top"] == 0 and image_params["bottom"] == 0:
            # Sandbox decision: nothing to add -> the original, unchanged, `completed`.
            return original_output(source, pixels)
        return _png_output(pad(pixels, max_pixels=max_pixels, **image_params))
    if operation == "fit_to_canvas":
        return _png_output(fit_to_canvas(pixels, max_pixels=max_pixels, compressor=compressor, **image_params))
    raise ImageFailure("UNSUPPORTED_OPERATION", f"Unsupported operation '{operation}'.")
