"""Headless, checkpointable Gemstone Editing pipeline.

The three outputs are produced from one canonical corrected image pool:
rotateGems generates ;compare and resizeGems independently generates
;frontImage. The resize and rotate helpers preserve the reference scripts'
orientation rules. Tilt correction calls the original script's processing
function so its contour and symmetry algorithm remains the source of truth.
"""
import argparse
import contextlib
import csv
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TILT_SCRIPT = ROOT / "post-scripts" / "tiltCorrection.py"


def emit(payload):
    print(json.dumps(payload, ensure_ascii=False), flush=True)


try:
    # Import all algorithm dependencies before processing any item. A missing
    # module is a runner startup error, never an image-level tilt failure.
    from PIL import Image
    import cv2  # noqa: F401
    import numpy  # noqa: F401
    import openpyxl  # noqa: F401

    sys.path.insert(0, str(ROOT))
    from postProcessing.rotateGems.runner import process_one as rotate_gems  # noqa: E402
    from postProcessing.resizeGems.runner import process_one as resize_gems  # noqa: E402
    _TILT_ALGORITHM = None
except Exception as exc:
    if __name__ == "__main__":
        emit({
            "type": "fatal", "error": "Gemstone Python dependencies could not be loaded.",
            "code": "PYTHON_DEPENDENCY_MISSING", "technical_message": f"{type(exc).__name__}: {exc}",
        })
        raise SystemExit(2)
    raise


def load_tilt_algorithm():
    global _TILT_ALGORITHM
    if _TILT_ALGORITHM is not None:
        return _TILT_ALGORITHM
    import importlib.util
    spec = importlib.util.spec_from_file_location("wpa_tilt_correction", TILT_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load tilt-correction algorithm: {TILT_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _TILT_ALGORITHM = module
    return _TILT_ALGORITHM

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
TARGET_SHAPES = ("pear", "heart", "rectangle")


def verify_image(path):
    with Image.open(path) as image:
        image.verify()
    with Image.open(path) as image:
        return image.size


def trim_to_alpha(source, destination):
    with Image.open(source) as image:
        rgba = image.convert("RGBA")
        alpha = rgba.getchannel("A")
        bounds = alpha.getbbox()
        if bounds is None:
            raise ValueError("Image has no non-transparent pixels to trim.")
        rgba.crop(bounds).save(destination, format="PNG")


def normalized(value):
    import re
    return re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower())


def eligible_for_tilt(sku, row):
    shape = str(row.get("shape") or "")
    if not any(target in shape.lower() for target in TARGET_SHAPES):
        return False
    filename = normalized(sku)
    # The reference script matches Stock Code and Stock Item ID against the
    # normalized filename. SKU is a different metadata field and must not be
    # treated as one of those identifiers. If the identifiers are absent or
    # blank, the image is ineligible and passes through unchanged.
    identifiers = [row.get("stockCode"), row.get("stockItemId")]
    ids = [normalized(value) for value in identifiers if normalized(value)]
    return any(identifier == filename or identifier in filename for identifier in ids)


def fail_for(sku, stage, code, message, detail=None, event_image=None):
    emit({
        "type": "error", "image": event_image or f"{sku}.png", "stage": stage,
        "code": code, "error": message,
        "technical_message": detail or message,
        "retryable": True,
    })


def start_stage(sku, stage, event_image=None):
    emit({"type": "progress", "status": "start", "image": event_image or f"{sku}.png", "stage": stage})


def finish_stage(sku, stage, event_image=None):
    emit({"type": "progress", "status": "done", "image": event_image or f"{sku}.png", "stage": stage})


def ensure_valid(path, stage):
    if not path.is_file():
        raise FileNotFoundError(f"{stage} did not create {path.name}.")
    verify_image(path)


def discard_invalid_checkpoint(path, stage):
    if not path.exists():
        return
    try:
        ensure_valid(path, stage)
    except Exception:
        path.unlink(missing_ok=True)


def valid_measurements(row):
    width, height = row.get("widthMm"), row.get("heightMm")
    if isinstance(width, bool) or not isinstance(width, (int, float)) or width <= 0:
        raise ValueError("Width must be a finite positive measurement in millimeters.")
    if isinstance(height, bool) or not isinstance(height, (int, float)) or height <= 0:
        raise ValueError("Height must be a finite positive measurement in millimeters.")
    if not (float(width) < float("inf") and float(height) < float("inf")):
        raise ValueError("Width and Height must be finite positive measurements in millimeters.")
    return float(width), float(height)


def process_item(sku, source, row, output_dir, workspace, display_sku=None, resume_from_stage=None):
    event_image = f"{display_sku or sku}.png"
    initial_dir = workspace / "initial-trim"
    tilt_dir = workspace / "tilt-correction"
    corrected_dir = workspace / "corrected-pool"
    compare_dir = output_dir
    front_dir = output_dir
    for directory in (initial_dir, tilt_dir, corrected_dir, compare_dir, front_dir):
        directory.mkdir(parents=True, exist_ok=True)

    initial = initial_dir / f"{sku}.png"
    tilted = tilt_dir / f"{sku}.png"
    corrected = corrected_dir / f"{sku}.png"
    compare = compare_dir / f"{sku};compare.png"
    front = front_dir / f"{sku};frontImage.png"
    review_reason = None

    start_stage(sku, "initial_trim", event_image)
    try:
        discard_invalid_checkpoint(initial, "Initial Trim")
        if not initial.exists():
            trim_to_alpha(source, initial)
        ensure_valid(initial, "Initial Trim")
    except Exception as exc:
        fail_for(sku, "initial_trim", "EDITING_TRIM_FAILED", "Initial edge-to-edge trim failed.", str(exc), event_image)
        return False
    finish_stage(sku, "initial_trim", event_image)

    start_stage(sku, "tilt_correction", event_image)
    eligible = eligible_for_tilt(sku, row)
    try:
        discard_invalid_checkpoint(tilted, "Tilt Correction")
        if not tilted.exists():
            if eligible:
                # process_image returns False when no suitable gemstone contour
                # can be found. Preserve that as a review condition; never
                # fall through using the uncorrected input.
                with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink):
                    succeeded = load_tilt_algorithm().process_image(initial, tilted)
                if not succeeded:
                    review_reason = "Tilt correction was required but no gemstone contour could be corrected."
                else:
                    ensure_valid(tilted, "Tilt Correction")
            else:
                shutil.copyfile(initial, tilted)
        if review_reason:
            emit({
                "type": "complete", "image": event_image, "status": "needs_manual_review",
                "code": "GEMSTONE_TILT_REVIEW",
                "needs_fixing": True, "review_stage": "tilt_correction",
                "review_reason": review_reason, "initial_trim": str(initial),
                "duration_ms": 0,
            })
            return "needs_review"
        ensure_valid(tilted, "Tilt Correction")
    except Exception as exc:
        emit({
            "type": "complete", "image": event_image, "status": "needs_manual_review",
            "code": "GEMSTONE_TILT_REVIEW",
            "needs_fixing": True, "review_stage": "tilt_correction",
            "review_reason": "Tilt correction was required but failed.",
            "technical_message": str(exc), "initial_trim": str(initial), "duration_ms": 0,
        })
        return "needs_review"
    finish_stage(sku, "tilt_correction", event_image)

    start_stage(sku, "post_correction_trim", event_image)
    try:
        discard_invalid_checkpoint(corrected, "Post-Correction Trim")
        if not corrected.exists():
            trim_to_alpha(tilted, corrected)
        ensure_valid(corrected, "Post-Correction Trim")
    except Exception as exc:
        fail_for(sku, "post_correction_trim", "GEMSTONE_POST_TRIM_FAILED", "Post-correction edge-to-edge trim failed.", str(exc), event_image)
        return False
    finish_stage(sku, "post_correction_trim", event_image)

    # Both branches consume `corrected` directly. Neither output is used as
    # the other's input; checkpointing is independent per branch.
    start_stage(sku, "compare_generation", event_image)
    try:
        width, height = valid_measurements(row)
        discard_invalid_checkpoint(compare, "Compare Generation")
        reuse_compare = resume_from_stage == "front_image_generation"
        if not compare.exists() or not reuse_compare:
            rotate_gems(corrected, compare, width, height)
        ensure_valid(compare, "Compare Generation")
    except ValueError as exc:
        fail_for(sku, "compare_generation", "INVALID_GEMSTONE_DIMENSIONS", "Gemstone Width and Height metadata are required for compare generation.", str(exc), event_image)
        return False
    except Exception as exc:
        fail_for(sku, "compare_generation", "GEMSTONE_COMPARE_FAILED", "Compare image generation failed.", str(exc), event_image)
        return False
    finish_stage(sku, "compare_generation", event_image)

    start_stage(sku, "front_image_generation", event_image)
    try:
        shape = row.get("shape")
        if not isinstance(shape, str) or not shape.strip():
            raise LookupError("Shape is required for front-image generation.")
        width, height = valid_measurements(row)
        discard_invalid_checkpoint(front, "Front Image Generation")
        # A failed front-image stage always reruns its branch. Both branches
        # still read the corrected pool; compare reuse is controlled above.
        resize_gems(corrected, front, width, height, shape)
        ensure_valid(front, "Front Image Generation")
    except LookupError as exc:
        fail_for(sku, "front_image_generation", "MISSING_GEMSTONE_SHAPE", "Gemstone Shape metadata is required for front-image generation.", str(exc), event_image)
        return False
    except ValueError as exc:
        fail_for(sku, "front_image_generation", "INVALID_GEMSTONE_DIMENSIONS", "Gemstone Width and Height metadata are required for front-image generation.", str(exc), event_image)
        return False
    except Exception as exc:
        fail_for(sku, "front_image_generation", "GEMSTONE_FRONT_IMAGE_FAILED", "Front-image generation failed.", str(exc), event_image)
        return False
    finish_stage(sku, "front_image_generation", event_image)

    emit({
        "type": "complete", "image": event_image, "status": "completed",
        "compare": str(compare), "frontImage": str(front),
        "correctedImage": str(corrected), "duration_ms": 0,
    })
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--workspace-dir", required=True)
    parser.add_argument("--resume-from-stage", choices=("initial_trim", "tilt_correction", "post_correction_trim", "compare_generation", "front_image_generation"))
    parser.add_argument("--items-file")
    parser.add_argument("--metadata-file")
    args = parser.parse_args()
    input_dir, output_dir, workspace = map(Path, (args.input_dir, args.output_dir, args.workspace_dir))
    if not input_dir.is_dir():
        print(f"Gemstone input directory not found: {input_dir}", file=sys.stderr)
        return 2
    try:
        if bool(args.items_file) == bool(args.metadata_file):
            raise ValueError("provide exactly one of --items-file or --metadata-file")
        if args.items_file:
            with open(args.items_file, "r", encoding="utf-8") as stream:
                items = json.load(stream)
        else:
            metadata_path = Path(args.metadata_file)
            suffix = metadata_path.suffix.lower()
            if suffix == ".csv":
                with open(metadata_path, "r", encoding="utf-8-sig", newline="") as stream:
                    rows = list(csv.DictReader(stream))
            elif suffix in (".xlsx", ".xlsm"):
                import openpyxl
                book = openpyxl.load_workbook(metadata_path, read_only=True, data_only=True)
                sheet = book.active
                values = sheet.iter_rows(values_only=True)
                headers = [str(value).strip() if value is not None else "" for value in next(values)]
                rows = [dict(zip(headers, values)) for values in values]
                book.close()
            elif suffix == ".xls":
                import xlrd
                book = xlrd.open_workbook(metadata_path)
                sheet = book.sheet_by_index(0)
                headers = [str(sheet.cell_value(0, col)).strip() for col in range(sheet.ncols)]
                rows = [dict(zip(headers, [sheet.cell_value(row, col) for col in range(sheet.ncols)])) for row in range(1, sheet.nrows)]
            else:
                raise ValueError("Gemstone metadata must be a .csv, .xls, .xlsx, or .xlsm file")
            if not rows:
                raise ValueError("Gemstone metadata sheet has no data rows")
            fields = {str(key).strip().lower(): key for key in rows[0]}
            # Production inventory exports may identify image files by
            # Stock Item ID instead of exposing a separate SKU column. Use
            # that as the file key only when SKU is absent; keep Stock Code
            # and Stock Item ID distinct in the row because tilt eligibility
            # uses those source identifiers independently.
            sku_field = fields.get("sku") or fields.get("stock item id")
            if sku_field is None:
                raise ValueError("Gemstone metadata requires an SKU or Stock Item ID column")
            required = ("width", "height", "shape")
            missing = [key for key in required if key not in fields]
            if missing:
                labels = {"width": "Width", "height": "Height", "shape": "Shape"}
                raise ValueError("Gemstone metadata requires columns: " + ", ".join(labels[key] for key in missing))
            items = {}
            for source_row in rows:
                sku = str(source_row.get(sku_field) or "").strip()
                if not sku:
                    continue
                def measurement(value):
                    if value is None or isinstance(value, (int, float)):
                        return value
                    try:
                        return float(str(value).strip())
                    except (TypeError, ValueError):
                        return value
                items[sku] = {
                    "widthMm": measurement(source_row.get(fields["width"])),
                    "heightMm": measurement(source_row.get(fields["height"])),
                    "shape": str(source_row.get(fields["shape"]) or "").strip(),
                    "stockCode": source_row.get(fields.get("stock code")) if "stock code" in fields else None,
                    "stockItemId": source_row.get(fields.get("stock item id")) if "stock item id" in fields else None,
                }
        if not isinstance(items, dict):
            raise ValueError("metadata sidecar must be an object keyed by SKU")
    except Exception as exc:
        missing_dependency = isinstance(exc, ModuleNotFoundError)
        emit({
            "type": "fatal",
            "error": "A Gemstone metadata dependency is missing." if missing_dependency else "Could not load Gemstone metadata.",
            "code": "PYTHON_DEPENDENCY_MISSING" if missing_dependency else "METADATA_INVALID",
            "technical_message": f"{type(exc).__name__}: {exc}",
        })
        return 2
    output_dir.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    files = sorted(p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS and not p.name.startswith("."))
    if not files:
        print("Gemstone input folder contains no supported images.", file=sys.stderr)
        return 2
    event_names = []
    for image_path in files:
        stem = image_path.stem.split(";", 1)[0]
        row = items.get(stem)
        display_sku = row.get("displaySku", stem) if isinstance(row, dict) else stem
        event_names.append(f"{display_sku}.png")
    emit({"type": "start", "total": len(files), "images": event_names, "output_dir": str(output_dir)})
    failed = 0
    succeeded = 0
    needs_fixing = 0
    started = time.time()
    seen = set()
    cancel_requested = threading.Event()

    # Keep stdin reads off the processing thread. Unlike select.select on
    # stdin, a daemon reader thread works with Windows pipes as well as POSIX.
    def read_commands():
        for line in sys.stdin:
            try:
                command = json.loads(line)
            except Exception:
                continue
            if command.get("cmd") == "cancel":
                cancel_requested.set()
                return

    threading.Thread(target=read_commands, daemon=True).start()
    for source in files:
        if cancel_requested.is_set():
            emit({"type": "done", "succeeded": succeeded, "failed": failed, "needs_fixing": needs_fixing, "total_duration_ms": int((time.time() - started) * 1000), "cancelled": True})
            return 3
        sku = source.stem.split(";", 1)[0]
        if sku in seen:
            continue
        seen.add(sku)
        row = items.get(sku)
        if not isinstance(row, dict):
            fail_for(sku, "compare_generation", "METADATA_ROW_MISSING", "No Gemstone metadata row matches this SKU.")
            failed += 1
            continue
        display_sku = row.get("displaySku", sku)
        if not isinstance(display_sku, str) or not display_sku.strip():
            display_sku = sku
        result = process_item(sku, source, row, output_dir, workspace, display_sku, args.resume_from_stage)
        if result == "needs_review":
            needs_fixing += 1
        elif not result:
            failed += 1
        else:
            succeeded += 1
    emit({"type": "done", "succeeded": succeeded, "failed": failed, "needs_fixing": needs_fixing, "total_duration_ms": int((time.time() - started) * 1000), "cancelled": False})
    # Per-image failures are already structured in the stream. Keep the
    # process successful so the orchestrator can preserve other images and
    # the failed item's precise stage instead of converting them to a batch
    # startup failure.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
