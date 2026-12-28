"""Unit tests for the five post-processing pixel operations (synthetic images)."""
from __future__ import annotations

import math
import subprocess
from io import BytesIO

import numpy as np
import pytest
from PIL import Image

from preprocessing.service import postprocessing_ops as ops
from preprocessing.service.png_compressor import HELPER, SharpPngCompressor
from preprocessing.service.postprocessing_ops import ImageFailure, ParamsError, SkipImage

MAX_PIXELS = 100_000_000
SHARP = SharpPngCompressor()
needs_sharp = pytest.mark.skipif(
    not SHARP.probe().get("available"),
    reason=f"The sharp helper needs Node.js and sharp: {SHARP.probe().get('error')}",
)


def rgba(height: int, width: int, fill=(0, 0, 0, 0)) -> np.ndarray:
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    arr[...] = fill
    return arr


def png(arr: np.ndarray) -> bytes:
    buffer = BytesIO()
    Image.fromarray(arr, "RGBA").save(buffer, format="PNG")
    return buffer.getvalue()


def decode(data: bytes) -> tuple[Image.Image, np.ndarray]:
    image = Image.open(BytesIO(data))
    image.load()
    return image, np.array(image.convert("RGBA"))


# ---- parameter validation -----------------------------------------------------


def test_job_param_defaults():
    assert ops.validate_job_params("compress", {}) == {"pngEffort": 4}
    assert ops.validate_job_params("compress", {"format": "png", "pngEffort": 7}) == {"pngEffort": 7}
    assert ops.validate_job_params("remove_shadows", {}) == {"alphaThreshold": 90}
    for name in ("trim_necklace", "pad", "fit_to_canvas"):
        assert ops.validate_job_params(name, {}) == {}


@pytest.mark.parametrize("operation,params", [
    ("compress", {"format": "jpeg"}),
    ("compress", {"format": "avif"}),
    ("compress", {"quality": 90}),       # AVIF-only parameter, removed
    ("compress", {"speed": 6}),
    ("compress", {"pngEffort": 11}),
    ("compress", {"pngEffort": 4.0}),
    ("compress", {"pngEffort": True}),
    ("compress", {"unknown": 1}),
    ("remove_shadows", {"alphaThreshold": 256}),
    ("remove_shadows", {"alphaThreshold": -1}),
    ("remove_shadows", {"alphaThreshold": "90"}),
    ("trim_necklace", {"anything": 1}),
    ("pad", {"top": 1}),
    ("fit_to_canvas", {"canvasWidthPx": 10}),
    ("compress", None),
    ("compress", []),
])
def test_invalid_job_params(operation, params):
    with pytest.raises(ParamsError):
        ops.validate_job_params(operation, params)


def test_compress_is_png_only():
    with pytest.raises(ParamsError, match="PNG is the only output format"):
        ops.validate_job_params("compress", {"format": "avif"})
    assert "AVIF" not in ops.ACCEPTED_FORMATS


def test_per_image_param_validation():
    assert ops.validate_image_params("pad", {"top": 3, "bottom": 0}) == {"top": 3, "bottom": 0}
    assert ops.validate_image_params("compress", None) == {}
    assert ops.validate_image_params("trim_necklace", {}) == {}
    for bad in [None, {}, {"top": 1}, {"top": -1, "bottom": 0}, {"top": 1, "bottom": 1, "left": 1}, {"top": "1", "bottom": 0}, [1, 2]]:
        with pytest.raises(ParamsError):
            ops.validate_image_params("pad", bad)
    ok = {"targetWidthPx": 10, "targetHeightPx": 5, "canvasWidthPx": 10}
    assert ops.validate_image_params("fit_to_canvas", ok) == ok
    with pytest.raises(ParamsError, match="canvasWidthPx"):
        ops.validate_image_params("fit_to_canvas", {**ok, "targetWidthPx": 11})
    with pytest.raises(ParamsError):
        ops.validate_image_params("fit_to_canvas", {**ok, "targetHeightPx": 0})
    with pytest.raises(ParamsError):
        ops.validate_image_params("compress", {"top": 1})


# ---- decoding --------------------------------------------------------------------


def test_decode_accepts_png_jpeg_webp_and_rejects_others():
    arr = rgba(3, 4, (10, 20, 30, 255))
    for fmt in ("PNG", "JPEG", "WEBP"):
        buffer = BytesIO()
        Image.fromarray(arr, "RGBA").convert("RGB" if fmt == "JPEG" else "RGBA").save(buffer, format=fmt)
        decoded = ops.decode_rgba(buffer.getvalue(), max_pixels=MAX_PIXELS)
        assert decoded.shape == (3, 4, 4)
        assert (decoded[..., 3] == 255).all()
    gif = BytesIO()
    Image.fromarray(arr, "RGBA").save(gif, format="GIF")
    with pytest.raises(ImageFailure) as exc:
        ops.decode_rgba(gif.getvalue(), max_pixels=MAX_PIXELS)
    assert exc.value.code == "INVALID_IMAGE"
    with pytest.raises(ImageFailure) as exc:
        ops.decode_rgba(b"not an image", max_pixels=MAX_PIXELS)
    assert exc.value.code == "INVALID_IMAGE"


def _with_exif_orientation(fmt: str, arr: np.ndarray) -> bytes:
    exif = Image.Exif()
    exif[0x0112] = 6  # "rotate 90 CW to display"
    buffer = BytesIO()
    image = Image.fromarray(arr, "RGBA")
    (image.convert("RGB") if fmt == "JPEG" else image).save(buffer, format=fmt, exif=exif.tobytes(), **({"quality": 100} if fmt == "JPEG" else {}))
    return buffer.getvalue()


@pytest.mark.parametrize("fmt", ["PNG", "JPEG"])
def test_exif_orientation_is_not_applied(fmt):
    arr = rgba(3, 5, (200, 200, 200, 255))
    arr[0, 0] = (0, 0, 0, 255)  # marker in the stored top-left corner
    source = _with_exif_orientation(fmt, arr)
    with Image.open(BytesIO(source)) as check:
        assert check.getexif().get(0x0112) == 6
    decoded = ops.decode_rgba(source, max_pixels=MAX_PIXELS)
    assert decoded.shape == (3, 5, 4)                       # stored 5x3, not displayed 3x5
    assert decoded[0, 0, :3].max() < 30                     # marker still top-left
    out = ops.run_operation("pad", source, {}, {"top": 1, "bottom": 0}, max_pixels=MAX_PIXELS)
    assert Image.open(BytesIO(out.data)).size == (5, 4)     # padded in stored orientation


def test_decode_enforces_pixel_limit_before_decoding():
    with pytest.raises(ImageFailure) as exc:
        ops.decode_rgba(png(rgba(10, 10)), max_pixels=99)
    assert exc.value.code == "IMAGE_DIMENSIONS_EXCEEDED"


# ---- remove_shadows --------------------------------------------------------------


def test_remove_shadows_thresholds_rotates_clockwise_and_trims_all_sides():
    arr = rgba(6, 8)
    arr[1, 2] = (255, 0, 0, 90)    # == threshold: kept
    arr[1, 5] = (0, 255, 0, 89)    # < threshold: becomes transparent
    arr[4, 2] = (0, 0, 255, 200)   # kept
    out = ops.remove_shadows(arr, alphaThreshold=90)
    # Visible content spans rows 1..4, cols 2..2 before rotation (the green
    # pixel is dropped). Rotating 90 deg clockwise maps (r, c) -> (c, H-1-r),
    # so the kept pixels become one row; trimming leaves exactly 1x4.
    assert out.shape == (1, 4, 4)
    # Clockwise: the bottom pixel (row 4) ends up on the LEFT, the top (row 1) on the right.
    assert tuple(out[0, 0]) == (0, 0, 255, 200)
    assert tuple(out[0, 3]) == (255, 0, 0, 90)
    assert (out[0, 1:3, 3] == 0).all()


def test_remove_shadows_rotation_direction_on_asymmetric_image():
    arr = rgba(2, 3, (1, 1, 1, 255))
    arr[0, 0] = (9, 9, 9, 255)  # top-left marker
    out = ops.remove_shadows(arr, alphaThreshold=0)
    assert out.shape == (3, 2, 4)
    assert tuple(out[0, 1]) == (9, 9, 9, 255)  # top-left -> top-right when rotated clockwise


def test_remove_shadows_keeps_rgb_of_zeroed_pixels_and_default_threshold():
    arr = rgba(3, 3, (50, 60, 70, 255))
    arr[0, 0] = (1, 2, 3, 10)
    params = ops.validate_job_params("remove_shadows", {})
    out = ops.remove_shadows(arr, **params)
    assert out.shape == (3, 3, 4)
    # (0,0) rotates to (0,2); its alpha is zeroed, RGB untouched.
    assert tuple(out[0, 2]) == (1, 2, 3, 0)


def test_remove_shadows_fully_transparent_is_skipped():
    with pytest.raises(SkipImage):
        ops.remove_shadows(rgba(4, 4, (5, 5, 5, 40)), alphaThreshold=90)


@pytest.mark.parametrize("fill", [(0, 0, 0, 0), (9, 8, 7, 0), (5, 5, 5, 40)])
def test_remove_shadows_transparent_input_returns_original_unchanged(fill):
    # Fully transparent input (or nothing left after the threshold): skipped,
    # original returned byte-for-byte, no rotation or trim.
    source = png(rgba(4, 6, fill))
    result = ops.run_operation("remove_shadows", source, {"alphaThreshold": 90}, {}, max_pixels=MAX_PIXELS)
    assert result.skipped and "nothing to keep" in result.skipped
    assert result.data == source
    assert (result.extension, result.content_type) == (".png", "image/png")


def test_skipped_non_png_source_is_returned_as_identical_pixels():
    arr = rgba(3, 4, (1, 2, 3, 0))
    buffer = BytesIO()
    Image.fromarray(arr, "RGBA").save(buffer, format="WEBP", lossless=True)
    result = ops.run_operation("remove_shadows", buffer.getvalue(), {"alphaThreshold": 90}, {}, max_pixels=MAX_PIXELS)
    assert result.skipped and result.content_type == "image/png"
    assert np.array_equal(decode(result.data)[1], ops.decode_rgba(buffer.getvalue(), max_pixels=MAX_PIXELS))


# ---- trim_necklace -----------------------------------------------------------------


def test_trim_necklace_keeps_top_and_trims_left_right_bottom():
    arr = rgba(10, 12)
    arr[4, 3] = (10, 10, 10, 255)
    arr[6, 8] = (20, 20, 20, 1)  # any non-zero alpha counts as visible
    out = ops.trim_necklace(arr)
    assert out.shape == (7, 6, 4)          # rows 0..6, cols 3..8
    assert tuple(out[4, 0]) == (10, 10, 10, 255)
    assert tuple(out[6, 5]) == (20, 20, 20, 1)
    assert (out[0:4, :, 3] == 0).all()     # empty top rows preserved


def test_trim_necklace_metrics_and_skip():
    arr = rgba(5, 5)
    arr[2, 1:4] = (1, 1, 1, 255)
    result = ops.run_operation("trim_necklace", png(arr), {}, {}, max_pixels=MAX_PIXELS)
    assert result.metrics == {"width": 3, "height": 3}
    assert result.content_type == "image/png" and result.extension == ".png"
    empty = png(rgba(5, 7))
    skipped = ops.run_operation("trim_necklace", empty, {}, {}, max_pixels=MAX_PIXELS)
    assert skipped.skipped and skipped.data == empty          # same rule as remove_shadows
    assert skipped.metrics == {"width": 7, "height": 5}


# ---- pad -------------------------------------------------------------------------------


def test_pad_adds_transparent_rows_without_touching_pixels():
    arr = rgba(3, 4, (100, 50, 25, 128))
    out = ops.pad(arr, top=2, bottom=5, max_pixels=MAX_PIXELS)
    assert out.shape == (10, 4, 4)
    assert (out[:2] == 0).all() and (out[5:] == 0).all()
    # Straight copy: semi-transparent pixels are not re-composited.
    assert (out[2:5] == arr).all()


def test_pad_zero_is_identity_and_output_limit():
    arr = rgba(3, 4, (1, 2, 3, 4))
    assert (ops.pad(arr, top=0, bottom=0, max_pixels=MAX_PIXELS) == arr).all()
    # Sandbox decision: 0/0 returns the original unchanged and is `completed`.
    source = png(arr)
    result = ops.run_operation("pad", source, {}, {"top": 0, "bottom": 0}, max_pixels=MAX_PIXELS)
    assert result.data == source and result.skipped is None
    jpeg = BytesIO()
    Image.fromarray(arr, "RGBA").convert("RGB").save(jpeg, format="JPEG")
    rewrapped = ops.run_operation("pad", jpeg.getvalue(), {}, {"top": 0, "bottom": 0}, max_pixels=MAX_PIXELS)
    assert rewrapped.content_type == "image/png" and rewrapped.skipped is None
    assert np.array_equal(decode(rewrapped.data)[1], ops.decode_rgba(jpeg.getvalue(), max_pixels=MAX_PIXELS))
    with pytest.raises(ImageFailure) as exc:
        ops.pad(arr, top=10, bottom=0, max_pixels=20)
    assert exc.value.code == "INVALID_PARAMS"


# ---- fit_to_canvas ---------------------------------------------------------------------


@needs_sharp
def test_fit_to_canvas_resizes_exactly_and_centres_with_floor():
    arr = rgba(4, 4, (200, 100, 50, 255))
    out = ops.fit_to_canvas(arr, targetWidthPx=3, targetHeightPx=6, canvasWidthPx=8, max_pixels=MAX_PIXELS)
    assert out.shape == (6, 8, 4)                  # canvas width x target height
    x = (8 - 3) // 2                                # floor -> 2
    assert (out[:, :x, 3] == 0).all() and (out[:, x + 3:, 3] == 0).all()
    assert (out[:, x:x + 3, 3] == 255).all()        # top = 0, full height
    assert (out[:, x:x + 3, :3] == (200, 100, 50)).all()


@needs_sharp
def test_fit_to_canvas_no_aspect_correction_and_equal_width():
    arr = rgba(10, 2, (9, 9, 9, 255))
    out = ops.fit_to_canvas(arr, targetWidthPx=7, targetHeightPx=3, canvasWidthPx=7, max_pixels=MAX_PIXELS)
    assert out.shape == (3, 7, 4)
    assert (out[..., 3] == 255).all()


def test_fit_to_canvas_target_wider_than_canvas_is_invalid_params():
    with pytest.raises(ImageFailure) as exc:
        ops.fit_to_canvas(rgba(2, 2), targetWidthPx=9, targetHeightPx=2, canvasWidthPx=8, max_pixels=MAX_PIXELS)
    assert exc.value.code == "INVALID_PARAMS"


@needs_sharp
def test_fit_to_canvas_resize_is_premultiplied():
    # A transparent neighbour must not bleed its (black) colour into the edge.
    arr = rgba(4, 4, (0, 0, 0, 0))
    arr[:, :2] = (255, 255, 255, 255)
    out = ops.resize_exact(arr, 2, 2)
    visible = out[..., 3] > 0
    assert (out[visible][:, :3] >= 250).all()



def soft_edged(height: int = 30, width: int = 40) -> np.ndarray:
    """A disc whose soft alpha edge reaches the borders, plus a hard opaque
    left edge: where enlarging with another Lanczos implementation differs."""
    yy, xx = np.mgrid[0:height, 0:width]
    distance = np.sqrt((xx - width / 2 + 0.5) ** 2 + (yy - height / 2 + 0.5) ** 2)
    arr = rgba(height, width, (200, 120, 40, 0))
    arr[..., 3] = np.clip((min(height, width) / 2 + 4 - distance) * 60, 0, 255).astype(np.uint8)
    arr[:, :3, 3] = 255
    return arr


def sharp_fill_reference(arr: np.ndarray, width: int, height: int) -> np.ndarray:
    """sharp(png).resize(width, height, {fit: 'fill'}) run directly, without
    the service's helper: the Sandbox's call."""
    script = (
        "import sharp from 'sharp';"
        "const chunks = []; for await (const c of process.stdin) chunks.push(c);"
        f"process.stdout.write(await sharp(Buffer.concat(chunks)).resize({width}, {height}, {{ fit: 'fill' }}).raw().toBuffer())"
    )
    result = subprocess.run([SHARP.node, "--input-type=module", "-e", script], input=png(arr), capture_output=True, cwd=HELPER.parent, check=True)
    return np.frombuffer(result.stdout, dtype=np.uint8).reshape(height, width, 4)


@needs_sharp
@pytest.mark.parametrize("size", [(100, 75), (20, 15), (80, 12), (13, 90), (41, 31), (1, 1)], ids=["enlarge", "shrink", "wider-shorter", "narrower-taller", "enlarge-by-one", "one-pixel"])
def test_resize_matches_sharp_fill_exactly(size):
    arr = soft_edged()
    width, height = size
    assert np.array_equal(ops.resize_exact(arr, width, height), sharp_fill_reference(arr, width, height))


@needs_sharp
def test_fit_to_canvas_enlarged_edges_match_sharp_not_pillow():
    # The Sandbox live check: enlarging with Pillow's LANCZOS left edge alpha
    # far from sharp's. The service must now match sharp exactly.
    arr = soft_edged()
    out = ops.fit_to_canvas(arr, targetWidthPx=100, targetHeightPx=75, canvasWidthPx=120, max_pixels=MAX_PIXELS)
    reference = sharp_fill_reference(arr, 100, 75)
    assert np.array_equal(out[:, 10:110], reference)
    assert (out[:, :10] == 0).all() and (out[:, 110:] == 0).all()
    pillow = np.array(Image.fromarray(arr, "RGBA").resize((100, 75), Image.Resampling.LANCZOS))
    assert np.abs(pillow[..., 3].astype(int) - reference[..., 3].astype(int)).max() > 32   # the old mismatch


def test_resize_at_the_same_size_returns_the_pixels_without_node(tmp_path):
    arr = soft_edged()
    out = ops.resize_exact(arr, 40, 30, compressor=SharpPngCompressor(node=str(tmp_path / "no-node")))
    assert np.array_equal(out, arr) and out is not arr


def test_fit_to_canvas_without_node_fails_the_image_with_dependency_missing(tmp_path):
    missing = SharpPngCompressor(node=str(tmp_path / "no-node"))
    params = {"targetWidthPx": 8, "targetHeightPx": 6, "canvasWidthPx": 10}
    with pytest.raises(ImageFailure) as exc:
        ops.run_operation("fit_to_canvas", png(soft_edged()), {}, params, max_pixels=MAX_PIXELS, compressor=missing)
    assert exc.value.code == "DEPENDENCY_MISSING"


def test_run_operation_passes_the_sharp_helper_to_fit_to_canvas():
    calls = []

    class Recorder:
        def resize(self, pixels, width, height):
            calls.append((pixels.shape, width, height))
            return np.full((height, width, 4), 7, dtype=np.uint8)

    params = {"targetWidthPx": 3, "targetHeightPx": 2, "canvasWidthPx": 5}
    out = ops.run_operation("fit_to_canvas", png(rgba(4, 4, (1, 1, 1, 255))), {}, params, max_pixels=MAX_PIXELS, compressor=Recorder())
    assert calls == [((4, 4, 4), 3, 2)]
    _, pixels = decode(out.data)
    assert pixels.shape == (2, 5, 4) and (pixels[:, 1:4] == 7).all() and (pixels[:, [0, 4]] == 0).all()

# ---- compress ---------------------------------------------------------------------------


def gradient(height=32, width=48) -> np.ndarray:
    y, x = np.mgrid[0:height, 0:width]
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    arr[..., 0] = (x * 5) % 256
    arr[..., 1] = (y * 7) % 256
    arr[..., 2] = 128
    arr[..., 3] = np.where(x < width // 4, 0, 255)
    return arr


def product_like(height=120, width=160) -> np.ndarray:
    """Two flat colours, an anti-aliased edge, transparent background:
    representative of edited product images, under 256 distinct colours."""
    y, x = np.mgrid[0:height, 0:width]
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    r = np.hypot(x - width / 2, y - height / 2)
    alpha = np.clip((40 - r) * 64, 0, 255).astype(np.uint8)   # opaque disc, soft edge
    arr[..., :3] = np.where((x < width / 2)[..., None], (180, 140, 40), (30, 60, 200))
    arr[..., 3] = alpha
    return arr


def composited_psnr(a: np.ndarray, b: np.ndarray, background: float) -> float:
    def over(px):
        alpha = px[..., 3:4].astype(float) / 255
        return px[..., :3].astype(float) * alpha + background * (1 - alpha)
    mse = ((over(a) - over(b)) ** 2).mean()
    return math.inf if mse == 0 else 10 * math.log10(255 ** 2 / mse)


def idat_zlib_header(data: bytes) -> bytes:
    position = 8
    while position < len(data):
        length = int.from_bytes(data[position:position + 4], "big")
        if data[position + 4:position + 8] == b"IDAT":
            return data[position + 8:position + 10]
        position += 12 + length
    raise AssertionError("no IDAT chunk")


def without_hidden_rgb(px: np.ndarray) -> np.ndarray:
    out = px.copy()
    out[out[..., 3] == 0] = 0
    return out


@needs_sharp
def test_compress_is_palette_png_level9_and_visually_lossless():
    arr = product_like()
    source = png(arr)
    result = ops.run_operation("compress", source, ops.validate_job_params("compress", {}), {}, max_pixels=MAX_PIXELS, compressor=SHARP)
    assert (result.extension, result.content_type) == (".png", "image/png")
    assert result.metrics == {"inputBytes": len(source), "outputBytes": len(result.data)}
    image, pixels = decode(result.data)
    assert image.format == "PNG" and image.mode == "P"           # palette PNG
    assert "transparency" in image.info                          # alpha kept via tRNS
    header = idat_zlib_header(result.data)
    assert header[0] & 0x0F == 8 and header[1] >> 6 == 3          # deflate, FLEVEL 3 = maximum compression
    # Visually lossless as seen on any background (libimagequant weights colour
    # error by alpha, so faint anti-aliased edge pixels may shift slightly).
    for background in (255.0, 0.0):
        assert composited_psnr(arr, pixels, background) >= 50
    # Inside the object every channel (alpha included) is within dithering
    # noise; the background away from the edge stays fully transparent.
    y, x = np.mgrid[0:arr.shape[0], 0:arr.shape[1]]
    r = np.hypot(x - arr.shape[1] / 2, y - arr.shape[0] / 2)
    assert np.abs(pixels[r < 36].astype(int) - arr[r < 36].astype(int)).max() <= 4
    assert (pixels[..., 3][r > 44] == 0).all()


@needs_sharp
def test_compress_smooth_image_is_visually_equal_and_keeps_transparency():
    h, w = 120, 160
    y, x = np.mgrid[0:h, 0:w]
    arr = np.zeros((h, w, 4), dtype=np.uint8)
    arr[..., 0] = x * 255 // w
    arr[..., 1] = y * 255 // h
    arr[..., 2] = 128
    arr[..., 3] = np.where((x > 20) & (x < 140) & (y > 15) & (y < 105), 255, 0)
    result = ops.run_operation("compress", png(arr), {"pngEffort": 4}, {}, max_pixels=MAX_PIXELS, compressor=SHARP)
    image, pixels = decode(result.data)
    assert image.mode == "P" and len(image.getpalette() or []) // 3 <= 256
    # Hard-edged alpha survives exactly: background clear, object opaque.
    assert np.array_equal(pixels[..., 3], arr[..., 3])
    for background in (255.0, 0.0):
        assert composited_psnr(arr, pixels, background) >= 38      # the acceptance threshold for compress
    visible = arr[..., 3] == 255
    assert np.abs(pixels[visible].astype(int) - arr[visible].astype(int)).mean() <= 2


@needs_sharp
@pytest.mark.parametrize("effort", [1, 4, 10])
def test_compress_accepts_every_png_effort(effort):
    result = ops.run_operation("compress", png(product_like(40, 40)), {"pngEffort": effort}, {}, max_pixels=MAX_PIXELS, compressor=SHARP)
    assert decode(result.data)[0].mode == "P"


def test_compress_passes_quality_98_and_effort_to_the_encoder():
    calls = []

    class Recorder:
        def compress(self, pixels, *, effort, quality):
            calls.append((pixels.shape, effort, quality))
            return png(pixels)

    ops.run_operation("compress", png(rgba(2, 3, (1, 1, 1, 255))), {"pngEffort": 6}, {}, max_pixels=MAX_PIXELS, compressor=Recorder())
    assert calls == [((2, 3, 4), 6, 98)]


def test_compress_without_node_fails_the_image_with_dependency_missing(tmp_path):
    missing = SharpPngCompressor(node=str(tmp_path / "no-node"))
    with pytest.raises(ImageFailure) as exc:
        ops.run_operation("compress", png(rgba(2, 2, (1, 1, 1, 255))), {"pngEffort": 4}, {}, max_pixels=MAX_PIXELS, compressor=missing)
    assert exc.value.code == "DEPENDENCY_MISSING"
    assert missing.probe() == {"available": False, "error": str(exc.value)}


@needs_sharp
def test_png_compressor_reports_the_bsd_libimagequant_build():
    probe = SHARP.probe()
    assert probe["libimagequant"] == "2.4.1"    # BSD-2-Clause fork bundled by sharp-libvips
    assert probe["sharp"] == "0.33.5"
