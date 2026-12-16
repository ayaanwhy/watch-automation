"""Sandbox-headless compressorNew (Phase 15.7; encoder unified with the service).

Compresses every PNG in --input-dir into --output-dir, keeping each file
name. PNG is the only output format.

The encoder and settings are the post-processing service's own
(`compress`): this script loads preprocessing/service/png_compressor.py by
path and decodes each image the way the service does (Pillow, converted to
8-bit RGBA, EXIF orientation not applied), so local and remote compression
produce the same PNG for the same input. That is sharp/libvips with the
BSD-2-Clause libimagequant 2.4.1 it bundles: palette, quality 98, zlib level
9, effort 4, dither 1.0. The GPL-licensed `imagequant` Python package is no
longer used, and there is no "plain optimize" fallback.

Node.js runs the helper: WPA_POSTPROCESSING_NODE if set (the desktop passes
its own Electron binary with ELECTRON_RUN_AS_NODE=1), otherwise `node` on
PATH. sharp resolves from the repository's node_modules (a desktop
dependency). If sharp cannot be loaded, or reports any libimagequant other
than the BSD build, the script fails before compressing anything and reports
`dependencyMissing` in its RESULT_JSON.

Differences from post-scripts/compressorNew.py: no interactive prompts, no
hardcoded personal folder list, single --input-dir/--output-dir pair
(Sandbox always gives one directory per stage), final RESULT_JSON summary
line.
"""
import argparse
import importlib.util
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image

THREADS = 16
REPO_ROOT = Path(__file__).resolve().parents[2]
PNG_COMPRESSOR = REPO_ROOT / "preprocessing" / "service" / "png_compressor.py"


def load_png_compressor():
    # Loaded by path: the module needs only the standard library, and
    # importing the `preprocessing.service` package would pull in the service.
    spec = importlib.util.spec_from_file_location("wpa_png_compressor", PNG_COMPRESSOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def process_image(png, compressor, in_path, out_path):
    with Image.open(in_path) as img:
        img.load()
        rgba = img if img.mode == "RGBA" else img.convert("RGBA")
        data = compressor.compress_rgba(
            rgba.tobytes(), rgba.width, rgba.height, effort=png.DEFAULT_PNG_EFFORT, quality=png.PNG_QUALITY
        )
    partial = out_path + ".partial"
    with open(partial, "wb") as handle:
        handle.write(data)
    os.replace(partial, out_path)


def fail(error, **extra):
    print(f"RESULT_JSON:{json.dumps({'ok': False, 'error': error, **extra})}")
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    if not os.path.isdir(args.input_dir):
        fail(f"Input directory not found: {args.input_dir}")

    os.makedirs(args.output_dir, exist_ok=True)

    files = [f for f in os.listdir(args.input_dir) if f.lower().endswith(".png") and not f.startswith(".")]
    if not files:
        fail("No PNG images found in input directory.")

    png = load_png_compressor()
    compressor = png.SharpPngCompressor()
    try:
        compressor.require_bsd_quantiser()
    except png.PngCompressionError as exc:
        fail(str(exc), dependencyMissing="sharp")

    processed = []
    failed = []

    def run_one(filename):
        in_path = os.path.join(args.input_dir, filename)
        out_path = os.path.join(args.output_dir, filename)
        try:
            process_image(png, compressor, in_path, out_path)
            return {"filename": filename, "ok": True}
        except Exception as exc:  # noqa: BLE001 - per-file failure, report and continue
            return {"filename": filename, "ok": False, "error": str(exc)}

    with ThreadPoolExecutor(max_workers=THREADS) as executor:
        futures = {executor.submit(run_one, f): f for f in files}
        for future in as_completed(futures):
            result = future.result()
            if result["ok"]:
                processed.append(result["filename"])
            else:
                failed.append(result)

    ok = len(failed) == 0
    print(f"RESULT_JSON:{json.dumps({'ok': ok, 'processed': processed, 'failed': failed})}")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
