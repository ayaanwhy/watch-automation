"""Pixel-diff acceptance harness for post-processing reference fixtures.

The Sandbox team will supply ~10 real images per operation (from staging
storage) plus the outputs their current scripts produce. This module loads that fixture tree, runs
each case through the service's own operation code (the exact bytes the API
would return) and compares decoded pixels against the reference.

Layout (see README.md):

    <fixtures>/<operation>/cases.json        optional for compress/remove_shadows/trim_necklace
    <fixtures>/<operation>/input/<file>
    <fixtures>/<operation>/expected/<stem>.png

Check a delivered fixture tree before running it:

    PYTHONPATH=. python -m preprocessing.service.tests.acceptance.harness /path/to/fixtures
"""
from __future__ import annotations

import json
import math
import os
import sys
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from preprocessing.service.postprocessing_ops import (
    OPERATIONS,
    PER_IMAGE_PARAM_OPERATIONS,
    run_operation,
    validate_image_params,
    validate_job_params,
)

DEFAULT_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
MAX_PIXELS = 100_000_000
INPUT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
EXPECTED_CASES_PER_OPERATION = 10

# compress only needs to be visually equal; everything else must match.
DEFAULT_TOLERANCE: dict[str, dict[str, float]] = {
    "compress": {"maxAbs": 255, "meanAbs": 2.0, "minPsnr": 38.0},
    "remove_shadows": {"maxAbs": 0, "meanAbs": 0, "minPsnr": math.inf},
    "trim_necklace": {"maxAbs": 0, "meanAbs": 0, "minPsnr": math.inf},
    "pad": {"maxAbs": 0, "meanAbs": 0, "minPsnr": math.inf},
    "fit_to_canvas": {"maxAbs": 0, "meanAbs": 0, "minPsnr": math.inf},
}


@dataclass
class Case:
    operation: str
    name: str
    input_path: Path
    expected_path: Path | None
    job_params: dict[str, Any]
    image_params: Any
    expect_skipped: bool
    tolerance: dict[str, float]


@dataclass
class Comparison:
    ok: bool
    reason: str = ""
    max_abs: int = 0
    mean_abs: float = 0.0
    psnr: float = math.inf
    differing_pixels: int = 0
    stats: dict[str, Any] = field(default_factory=dict)


def fixtures_dir() -> Path:
    configured = os.environ.get("WPA_POSTPROCESSING_FIXTURES_DIR")
    return Path(configured).expanduser() if configured else DEFAULT_FIXTURES_DIR


def load_cases(root: Path) -> list[Case]:
    cases: list[Case] = []
    for operation in OPERATIONS:
        op_dir = root / operation
        if not op_dir.is_dir():
            continue
        spec: dict[str, Any] = {}
        if (op_dir / "cases.json").is_file():
            spec = json.loads((op_dir / "cases.json").read_text(encoding="utf-8"))
        job_params = spec.get("params", {})
        tolerance = {**DEFAULT_TOLERANCE[operation], **spec.get("tolerance", {})}
        explicit = spec.get("cases")
        if explicit is None:
            # Pair input/<name> with expected/<stem>.png by file name.
            input_dir = op_dir / "input"
            explicit = [{"input": p.name} for p in sorted(input_dir.iterdir()) if p.suffix.lower() in INPUT_EXTENSIONS] if input_dir.is_dir() else []
        for entry in explicit:
            input_path = op_dir / "input" / entry["input"]
            expected_name = entry.get("expected")
            if expected_name is None:
                # A skipped case's reference is the unchanged input, so its
                # expected file is optional.
                candidate = op_dir / "expected" / f"{input_path.stem}.png"
                expected_name = candidate.name if candidate.is_file() or not entry.get("expectSkipped") else None
            cases.append(Case(
                operation=operation,
                name=f"{operation}/{entry['input']}",
                input_path=input_path,
                expected_path=op_dir / "expected" / expected_name if expected_name else None,
                job_params=job_params,
                image_params=entry.get("params"),
                expect_skipped=bool(entry.get("expectSkipped")),
                tolerance={**tolerance, **entry.get("tolerance", {})},
            ))
    return cases


def decode(data: bytes) -> np.ndarray:
    with Image.open(BytesIO(data)) as image:
        image.load()
        return np.array(image.convert("RGBA"), dtype=np.uint8)


def normalise_transparent(pixels: np.ndarray) -> np.ndarray:
    """RGB under alpha 0 is invisible and encoder-dependent; zero it so the
    comparison only sees visible differences."""
    out = pixels.copy()
    out[out[..., 3] == 0] = 0
    return out


def compare(actual: np.ndarray, expected: np.ndarray, tolerance: dict[str, float]) -> Comparison:
    if actual.shape != expected.shape:
        return Comparison(False, f"size {actual.shape[1]}x{actual.shape[0]} != expected {expected.shape[1]}x{expected.shape[0]}")
    a = normalise_transparent(actual).astype(np.int16)
    e = normalise_transparent(expected).astype(np.int16)
    diff = np.abs(a - e)
    max_abs = int(diff.max()) if diff.size else 0
    mean_abs = float(diff.mean()) if diff.size else 0.0
    mse = float((diff.astype(np.float64) ** 2).mean()) if diff.size else 0.0
    psnr = math.inf if mse == 0 else 10 * math.log10(255 ** 2 / mse)
    differing = int((diff.max(axis=2) > 0).sum())
    failures = []
    if max_abs > tolerance["maxAbs"]:
        failures.append(f"max abs diff {max_abs} > {tolerance['maxAbs']}")
    if mean_abs > tolerance["meanAbs"]:
        failures.append(f"mean abs diff {mean_abs:.3f} > {tolerance['meanAbs']}")
    if psnr < tolerance["minPsnr"]:
        failures.append(f"PSNR {psnr:.2f} dB < {tolerance['minPsnr']}")
    return Comparison(not failures, "; ".join(failures), max_abs, mean_abs, psnr, differing)


def write_diff(report_dir: Path, case: Case, actual: np.ndarray, expected: np.ndarray) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    stem = case.name.replace("/", "__")
    Image.fromarray(actual, "RGBA").save(report_dir / f"{stem}.actual.png")
    if actual.shape == expected.shape:
        diff = np.abs(normalise_transparent(actual).astype(np.int16) - normalise_transparent(expected).astype(np.int16)).max(axis=2)
        heat = np.clip(diff * 8, 0, 255).astype(np.uint8)
        Image.fromarray(heat, "L").save(report_dir / f"{stem}.diff.png")


def run_case(case: Case, report_dir: Path | None = None) -> Comparison:
    source = case.input_path.read_bytes()
    job_params = validate_job_params(case.operation, case.job_params)
    image_params = validate_image_params(case.operation, case.image_params)
    result = run_operation(case.operation, source, job_params, image_params, max_pixels=MAX_PIXELS)
    if result.skipped and not case.expect_skipped:
        return Comparison(False, f"unexpectedly skipped: {result.skipped}")
    if case.expect_skipped and not result.skipped:
        return Comparison(False, "expected the image to be skipped, but it was processed")
    if result.extension != ".png" or result.content_type != "image/png":
        return Comparison(False, f"output is {result.content_type}, expected image/png")
    actual = decode(result.data)
    if result.skipped:
        # Sandbox decision: a skipped image comes back unchanged.
        original = decode(source)
        if not np.array_equal(actual, original):
            return Comparison(False, "skipped image was not returned unchanged")
        if case.expected_path is None:
            return Comparison(True)
    assert case.expected_path is not None
    if not case.expected_path.is_file():
        return Comparison(False, f"missing reference output {case.expected_path.name}")
    if case.expected_path.suffix.lower() != ".png":
        return Comparison(False, f"reference {case.expected_path.name} is not a PNG; every output is PNG")
    expected = decode(case.expected_path.read_bytes())
    comparison = compare(actual, expected, case.tolerance)
    comparison.stats = {"outputBytes": len(result.data), "referenceBytes": case.expected_path.stat().st_size}
    if not comparison.ok and report_dir is not None:
        write_diff(report_dir, case, actual, expected)
    return comparison


def check_fixture_tree(root: Path) -> list[str]:
    """Problems that would make a delivered fixture tree unusable or
    incomplete. Empty when every operation has enough complete cases."""
    problems: list[str] = []
    if not root.is_dir():
        return [f"{root} is not a directory"]
    try:
        cases = load_cases(root)
    except (OSError, ValueError, KeyError) as exc:
        return [f"could not read the fixture tree: {exc}"]
    for operation in OPERATIONS:
        mine = [c for c in cases if c.operation == operation]
        if len(mine) < EXPECTED_CASES_PER_OPERATION:
            problems.append(f"{operation}: {len(mine)} case(s); about {EXPECTED_CASES_PER_OPERATION} were agreed")
        for case in mine:
            if not case.input_path.is_file():
                problems.append(f"{case.name}: input file is missing")
            if case.expected_path is None and not case.expect_skipped:
                problems.append(f"{case.name}: no reference output")
            elif case.expected_path is not None and not case.expected_path.is_file():
                problems.append(f"{case.name}: reference output {case.expected_path.name} is missing")
            if operation in PER_IMAGE_PARAM_OPERATIONS and not isinstance(case.image_params, dict):
                problems.append(f"{case.name}: per-image params are required in cases.json")
            try:
                validate_job_params(operation, case.job_params)
                validate_image_params(operation, case.image_params)
            except ValueError as exc:
                problems.append(f"{case.name}: invalid params ({exc})")
    return problems


if __name__ == "__main__":  # pragma: no cover - manual fixture intake
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else fixtures_dir()
    found = check_fixture_tree(target)
    for line in found:
        print(f"- {line}")
    print(f"{target}: {'ready' if not found else f'{len(found)} problem(s)'}")
    sys.exit(1 if found else 0)
