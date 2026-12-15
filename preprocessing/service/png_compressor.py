"""PNG palette compression through sharp/libvips (the `compress` operation).

The Python service decodes and validates the image itself, then hands raw
8-bit RGBA to `png_compress/compress-png.mjs`, which calls sharp's
`png({palette: true, quality, compressionLevel: 9, effort, dither: 1})`.

Why sharp rather than the `imagequant` Python package: imagequant 1.1.6 bundles
libimagequant 2.15.1, which is GPL-3.0-or-later (or commercial). sharp's
prebuilt libvips bundles the libimagequant 2.4.1 fork, which is BSD-2-Clause,
and sharp is the library the reference implementation's options describe.
See README "PNG compression and licensing".

Configuration: WPA_POSTPROCESSING_NODE (default `node` on PATH). The helper
resolves `sharp` from png_compress/node_modules (Docker: `npm ci` there) or,
in a development checkout, from the repository's node_modules.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

import numpy as np

HELPER = Path(__file__).resolve().parent / "png_compress" / "compress-png.mjs"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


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
            raise PngCompressionError("DEPENDENCY_MISSING", f"Node.js was not found ({self.node}); PNG compression needs Node.js and sharp.") from exc
        except subprocess.TimeoutExpired as exc:
            raise PngCompressionError("PROCESSING_FAILED", f"PNG compression did not finish within {self.timeout:.0f} s.") from exc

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

    def compress(self, pixels: np.ndarray, *, effort: int, quality: int = 98) -> bytes:
        height, width = pixels.shape[:2]
        if pixels.ndim != 3 or pixels.shape[2] != 4 or pixels.dtype != np.uint8:
            raise PngCompressionError("PROCESSING_FAILED", "PNG compression expects 8-bit RGBA pixels.")
        result = self._run([str(width), str(height), str(effort), str(quality)], np.ascontiguousarray(pixels).tobytes())
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", "replace")
            if "Cannot find package 'sharp'" in stderr:
                raise PngCompressionError("DEPENDENCY_MISSING", "sharp is not installed for the PNG helper (run `npm ci` in preprocessing/service/png_compress).")
            raise PngCompressionError("PROCESSING_FAILED", f"PNG compression failed: {self._diagnostic(result)}")
        if not result.stdout.startswith(PNG_SIGNATURE):
            raise PngCompressionError("PROCESSING_FAILED", "PNG compression returned something that is not a PNG.")
        return result.stdout


_default: SharpPngCompressor | None = None
_default_lock = threading.Lock()


def default_compressor() -> SharpPngCompressor:
    global _default
    with _default_lock:
        if _default is None:
            _default = SharpPngCompressor()
        return _default
