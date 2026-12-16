"""The desktop's local compressorNew uses the service's encoder.

postProcessing/compressorNew/runner.py (and the standalone
post-scripts/compressorNew.py) load png_compressor.py by path, so local and
remote compression must give the same bytes for the same input, PNG only,
with no GPL `imagequant` and no silent fallback when sharp is unavailable.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from preprocessing.service import postprocessing_ops as ops
from preprocessing.service import png_compressor
from preprocessing.service.png_compressor import PngCompressionError, SharpPngCompressor

REPO = Path(__file__).resolve().parents[3]
RUNNER = REPO / "postProcessing" / "compressorNew" / "runner.py"
STANDALONE = REPO / "post-scripts" / "compressorNew.py"
SHARP = SharpPngCompressor()
needs_sharp = pytest.mark.skipif(
    not SHARP.probe().get("available"),
    reason=f"PNG compression needs Node.js and sharp: {SHARP.probe().get('error')}",
)


def run_runner(input_dir: Path, output_dir: Path, **env: str) -> tuple[int, dict]:
    import os

    result = subprocess.run(
        [sys.executable, str(RUNNER), "--input-dir", str(input_dir), "--output-dir", str(output_dir)],
        capture_output=True, text=True, timeout=300, env={**os.environ, **env},
    )
    last = [line for line in result.stdout.splitlines() if line.startswith("RESULT_JSON:")][-1]
    return result.returncode, json.loads(last[len("RESULT_JSON:"):])


def sample_images() -> dict[str, Image.Image]:
    rng = np.random.default_rng(3)
    yy, xx = np.mgrid[0:96, 0:120]
    # Photographic: gradients + noise, soft alpha edge, fully transparent corners.
    photo = np.dstack([
        np.clip(120 + 80 * np.sin(xx / 9) + rng.normal(0, 8, xx.shape), 0, 255),
        np.clip(90 + 60 * np.cos(yy / 7) + rng.normal(0, 8, xx.shape), 0, 255),
        np.clip(60 + xx + rng.normal(0, 8, xx.shape), 0, 255),
        np.clip((50 - np.hypot(xx - 60, yy - 48)) * 40, 0, 255),
    ]).astype(np.uint8)
    # Flat colour with hard edges.
    flat = np.zeros((80, 80, 4), np.uint8)
    flat[10:70, 10:40] = (212, 175, 55, 255)
    flat[10:70, 40:70] = (30, 90, 200, 255)
    flat_image = Image.fromarray(flat, "RGBA")
    return {
        "photo.png": Image.fromarray(photo, "RGBA"),
        "flat.png": flat_image,
        "opaque-rgb.png": Image.fromarray(photo[..., :3].copy(), "RGB"),
        "palette-with-transparency.png": flat_image.quantize(8),
        "grey-alpha.png": Image.fromarray(photo, "RGBA").convert("LA"),
    }


# ---- module contract -----------------------------------------------------------------


def test_png_compressor_imports_without_numpy():
    # The local post-processing Python is only guaranteed to have Pillow.
    code = (
        "import sys, importlib.util\n"
        "sys.modules['numpy'] = None\n"
        f"spec = importlib.util.spec_from_file_location('m', {str(REPO / 'preprocessing/service/png_compressor.py')!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "print(m.PNG_QUALITY, m.DEFAULT_PNG_EFFORT, m.BSD_LIBIMAGEQUANT)\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["98", "4", "2.4.1"]


def test_service_and_local_share_one_set_of_settings():
    assert ops.validate_job_params("compress", {}) == {"pngEffort": png_compressor.DEFAULT_PNG_EFFORT}
    assert ops.PNG_QUALITY is png_compressor.PNG_QUALITY


def test_compress_rgba_rejects_a_buffer_of_the_wrong_size():
    with pytest.raises(PngCompressionError) as exc:
        SHARP.compress_rgba(b"\0" * 15, 2, 2, effort=4)
    assert exc.value.code == "PROCESSING_FAILED"
    with pytest.raises(PngCompressionError):
        SHARP.compress_rgba(b"", 0, 0, effort=4)


def test_require_bsd_quantiser_refuses_a_missing_node(tmp_path):
    with pytest.raises(PngCompressionError) as exc:
        SharpPngCompressor(node=str(tmp_path / "no-node")).require_bsd_quantiser()
    assert exc.value.code == "DEPENDENCY_MISSING"
    assert "Node.js was not found" in str(exc.value)


@pytest.mark.parametrize("version", ["2.15.1", "4.0.0", None])
def test_require_bsd_quantiser_refuses_any_other_libimagequant(version):
    # e.g. a system libvips linked against GPL libimagequant 2.5+.
    compressor = SharpPngCompressor()
    compressor._probe = {"available": True, "sharp": "0.33.5", "libvips": "8.15.3", "libimagequant": version}
    with pytest.raises(PngCompressionError) as exc:
        compressor.require_bsd_quantiser()
    assert exc.value.code == "DEPENDENCY_MISSING"
    assert "BSD-2-Clause" in str(exc.value)


@needs_sharp
def test_require_bsd_quantiser_accepts_the_bundled_build():
    assert SHARP.require_bsd_quantiser()["libimagequant"] == "2.4.1"


@needs_sharp
def test_compress_rgba_equals_compress_of_the_same_pixels():
    pixels = np.asarray(sample_images()["photo.png"])
    assert SHARP.compress_rgba(pixels.tobytes(), pixels.shape[1], pixels.shape[0], effort=4) == SHARP.compress(pixels, effort=4)


# ---- local runner ----------------------------------------------------------------------


@needs_sharp
def test_local_runner_output_is_byte_identical_to_the_service(tmp_path):
    source, output = tmp_path / "in", tmp_path / "out"
    source.mkdir()
    images = sample_images()
    for name, image in images.items():
        image.save(source / name)
    (source / "notes.txt").write_text("ignored")
    (source / ".hidden.png").write_bytes(b"ignored")

    code, result = run_runner(source, output)
    assert code == 0, result
    assert result["ok"] is True and sorted(result["processed"]) == sorted(images)
    assert sorted(p.name for p in output.iterdir()) == sorted(images)       # names kept, nothing else written

    for name in images:
        remote = ops.run_operation("compress", (source / name).read_bytes(), {"pngEffort": 4}, {}, max_pixels=100_000_000)
        local = (output / name).read_bytes()
        assert local == remote.data, name
        decoded = Image.open(BytesIO(local))
        decoded.verify()
        decoded = Image.open(BytesIO(local))
        assert decoded.format == "PNG" and decoded.mode == "P" and decoded.size == images[name].size, name


def test_local_runner_without_node_reports_dependency_missing_and_writes_nothing(tmp_path):
    source, output = tmp_path / "in", tmp_path / "out"
    source.mkdir()
    sample_images()["flat.png"].save(source / "flat.png")
    code, result = run_runner(source, output, WPA_POSTPROCESSING_NODE=str(tmp_path / "no-node"))
    assert code == 1
    assert result["ok"] is False and result["dependencyMissing"] == "sharp"
    assert "Node.js was not found" in result["error"]
    assert list(output.iterdir()) == []


def test_local_runner_rejects_an_empty_or_missing_input_dir(tmp_path):
    (tmp_path / "empty").mkdir()
    assert run_runner(tmp_path / "empty", tmp_path / "o1")[1]["error"] == "No PNG images found in input directory."
    assert run_runner(tmp_path / "missing", tmp_path / "o2")[1]["error"].startswith("Input directory not found")


@pytest.mark.parametrize("script", [RUNNER, STANDALONE], ids=["runner", "standalone"])
def test_local_compressors_are_png_only_and_do_not_use_imagequant(script):
    text = script.read_text(encoding="utf-8")
    assert not re.search(r"avif", text, re.IGNORECASE)
    assert not re.search(r"^\s*(import|from)\s+(imagequant|pillow_avif)\b", text, re.MULTILINE)
    assert "require_bsd_quantiser()" in text and "compress_rgba(" in text
