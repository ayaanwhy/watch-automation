"""sharp/libvips for the post-processing service: PNG palette compression (the
`compress` operation) and exact-size resizing (the `fit_to_canvas` resize).

The Python service decodes and validates the image itself, then hands raw
8-bit RGBA to `png_compress/compress-png.mjs`, which calls sharp's
`png({palette: true, quality, compressionLevel: 9, effort, dither: 1})`, or
for `resize`, sharp's `resize(w, h, {fit: 'fill'})` with its default lanczos3
kernel: the call the Sandbox makes, so enlarged edges match it exactly.

Why sharp rather than the `imagequant` Python package: imagequant 1.1.6 bundles
libimagequant 2.15.1, which is GPL-3.0-or-later (or commercial). sharp's
prebuilt libvips bundles the libimagequant 2.4.1 fork, which is BSD-2-Clause,
and sharp is the library the reference implementation's options describe.
See README "PNG compression and licensing".

Configuration: WPA_POSTPROCESSING_NODE (default `node` on PATH). The helper
resolves `sharp` from png_compress/node_modules (Docker: `npm ci` there) or,
in a development checkout, from the repository's node_modules.

This module is also the desktop's local compressor: postProcessing/compressorNew/runner.py
and post-scripts/compressorNew.py load it by path, so the local and remote
paths use one encoder and one set of settings. It therefore needs only the
standard library at import time (the local post-processing Python may not
have numpy); `compress_rgba` takes raw bytes.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

HELPER = Path(__file__).resolve().parent / "png_compress" / "compress-png.mjs"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# The compression settings, shared by the service and the local scripts.
PNG_QUALITY = 98
DEFAULT_PNG_EFFORT = 4
# The libimagequant fork bundled with sharp's prebuilt libvips (BSD-2-Clause).
# Any other build (e.g. a system libvips linked against libimagequant 2.5+,
# which is GPL-3.0-or-later) is refused by `require_bsd_quantiser`.
BSD_LIBIMAGEQUANT = "2.4.1"


class PngCompressionError(Exception):
    """Compression failed. `code` is a per-image API error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class SharpPngCompressor:
    def __init__(self, node: str | None = None, *, helper: Path = HELPER, timeout: float = 600.0):
        self.node = node or os.environ.get("WPA_POSTPROCESSING_NODE") or "node"
        self.helper = helper
        self.timeout = timeout
        self._probe: dict[str, Any] | None = None
        self._probe_lock = threading.Lock()

    def _run(self, args: list[str], data: bytes | None) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(
                [self.node, str(self.helper), *args],
                input=data,
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise PngCompressionError("DEPENDENCY_MISSING", f"Node.js was not found ({self.node}); the PNG helper needs Node.js and sharp.") from exc
        except subprocess.TimeoutExpired as exc:
            raise PngCompressionError("PROCESSING_FAILED", f"The PNG helper did not finish within {self.timeout:.0f} s.") from exc

    @staticmethod
    def _diagnostic(result: subprocess.CompletedProcess[bytes]) -> str:
        lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
        return lines[-1][:300] if lines else f"exit code {result.returncode}"

    def probe(self) -> dict[str, Any]:
        """Versions of sharp/libvips/libimagequant actually loaded, or
        {"available": False, "error": ...}. Cached after the first success."""
        with self._probe_lock:
            if self._probe is not None:
                return self._probe
            try:
                result = self._run(["--probe"], None)
            except PngCompressionError as exc:
                return {"available": False, "error": str(exc)}
            if result.returncode != 0:
                missing = "Cannot find package 'sharp'" in result.stderr.decode("utf-8", "replace")
                hint = "sharp is not installed for the PNG helper (run `npm ci` in preprocessing/service/png_compress)" if missing else self._diagnostic(result)
                return {"available": False, "error": hint}
            try:
                versions = json.loads(result.stdout)
            except ValueError:
                return {"available": False, "error": "The PNG helper returned an unreadable version report."}
            self._probe = {"available": True, **versions}
            return self._probe

    def require_bsd_quantiser(self) -> dict[str, Any]:
        """Probe, and refuse to compress unless sharp loads and reports the
        BSD-2-Clause libimagequant build. Raises DEPENDENCY_MISSING."""
        probe = self.probe()
        if not probe.get("available"):
            raise PngCompressionError("DEPENDENCY_MISSING", f"PNG compressor unavailable: {probe.get('error')}")
        if probe.get("libimagequant") != BSD_LIBIMAGEQUANT:
            raise PngCompressionError(
                "DEPENDENCY_MISSING",
                f"sharp reports libimagequant {probe.get('libimagequant')!r}; only the bundled BSD-2-Clause build "
                f"{BSD_LIBIMAGEQUANT} is allowed (see README \"PNG compression and licensing\").",
            )
        return probe

    def compress(self, pixels: "np.ndarray", *, effort: int, quality: int = PNG_QUALITY) -> bytes:
        if pixels.ndim != 3 or pixels.shape[2] != 4 or str(pixels.dtype) != "uint8":
            raise PngCompressionError("PROCESSING_FAILED", "PNG compression expects 8-bit RGBA pixels.")
        height, width = pixels.shape[:2]
        return self.compress_rgba(pixels.tobytes(), width, height, effort=effort, quality=quality)

    def compress_rgba(self, data: bytes, width: int, height: int, *, effort: int, quality: int = PNG_QUALITY) -> bytes:
        """Palette PNG of `width`x`height` raw 8-bit RGBA bytes (row-major)."""
        if width < 1 or height < 1 or len(data) != width * height * 4:
            raise PngCompressionError("PROCESSING_FAILED", "PNG compression expects width*height*4 bytes of RGBA.")
        result = self._run([str(width), str(height), str(effort), str(quality)], data)
        self._check(result, "PNG compression")
        if not result.stdout.startswith(PNG_SIGNATURE):
            raise PngCompressionError("PROCESSING_FAILED", "PNG compression returned something that is not a PNG.")
        return result.stdout

    def resize(self, pixels: "np.ndarray", width: int, height: int) -> "np.ndarray":
        """Resize 8-bit RGBA to exactly `width`x`height` (no aspect correction)
        with sharp's `resize(width, height, {fit: 'fill'})`: lanczos3 in
        premultiplied alpha, sharp's default. No other resampler is used."""
        import numpy as np

        if pixels.ndim != 3 or pixels.shape[2] != 4 or str(pixels.dtype) != "uint8":
            raise PngCompressionError("PROCESSING_FAILED", "Resizing expects 8-bit RGBA pixels.")
        if width < 1 or height < 1:
            raise PngCompressionError("PROCESSING_FAILED", "Resizing needs a width and height of at least 1.")
        in_height, in_width = pixels.shape[:2]
        if (in_width, in_height) == (width, height):
            return pixels.copy()  # sharp returns the pixels unchanged at the same size
        result = self._run(["--resize", str(in_width), str(in_height), str(width), str(height)], np.ascontiguousarray(pixels).tobytes())
        self._check(result, "Resizing")
        if len(result.stdout) != width * height * 4:
            raise PngCompressionError("PROCESSING_FAILED", f"Resizing returned {len(result.stdout)} bytes; expected {width * height * 4}.")
        return np.frombuffer(result.stdout, dtype=np.uint8).reshape(height, width, 4).copy()

    def _check(self, result: subprocess.CompletedProcess[bytes], what: str) -> None:
        if result.returncode == 0:
            return
        if "Cannot find package 'sharp'" in result.stderr.decode("utf-8", "replace"):
            raise PngCompressionError("DEPENDENCY_MISSING", "sharp is not installed for the PNG helper (run `npm ci` in preprocessing/service/png_compress).")
        raise PngCompressionError("PROCESSING_FAILED", f"{what} failed: {self._diagnostic(result)}")


_default: SharpPngCompressor | None = None
_default_lock = threading.Lock()


def default_compressor() -> SharpPngCompressor:
    global _default
    with _default_lock:
        if _default is None:
            _default = SharpPngCompressor()
        return _default
