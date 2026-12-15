"""Acceptance: service outputs vs. the Sandbox team's reference outputs.

Skipped until fixtures exist. Point WPA_POSTPROCESSING_FIXTURES_DIR at the
fixture tree (see README.md); set WPA_POSTPROCESSING_ACCEPTANCE_REPORT_DIR to
write actual/diff images for any failing case.
"""
from __future__ import annotations

import os
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from preprocessing.service.postprocessing_ops import run_operation, validate_job_params

from .harness import check_fixture_tree, compare, fixtures_dir, load_cases, run_case

ROOT = fixtures_dir()
CASES = load_cases(ROOT) if ROOT.is_dir() else []
REPORT_DIR = Path(os.environ["WPA_POSTPROCESSING_ACCEPTANCE_REPORT_DIR"]) if os.environ.get("WPA_POSTPROCESSING_ACCEPTANCE_REPORT_DIR") else None


@pytest.mark.skipif(not CASES, reason=f"No post-processing reference fixtures found under {ROOT} (set WPA_POSTPROCESSING_FIXTURES_DIR)")
@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_matches_reference_output(case):
    result = run_case(case, REPORT_DIR)
    assert result.ok, f"{case.name}: {result.reason} (differing pixels: {result.differing_pixels}, max {result.max_abs}, mean {result.mean_abs:.3f}, PSNR {result.psnr:.2f})"


# ---- self-test of the harness on a synthetic fixture tree (always runs) ---------------


def _write_png(path: Path, pixels: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(pixels, "RGBA").save(path)


def test_harness_detects_matches_and_mismatches(tmp_path):
    pixels = np.zeros((6, 8, 4), dtype=np.uint8)
    pixels[1:5, 2:6] = (180, 90, 30, 255)
    pixels[0, 0] = (1, 2, 3, 40)
    # A trim_necklace case whose reference is produced by the service itself...
    _write_png(tmp_path / "trim_necklace/input/a.png", pixels)
    buffer = BytesIO()
    Image.fromarray(pixels, "RGBA").save(buffer, "PNG")
    result = run_operation("trim_necklace", buffer.getvalue(), {}, {}, max_pixels=10**8)
    (tmp_path / "trim_necklace/expected").mkdir(parents=True)
    (tmp_path / "trim_necklace/expected/a.png").write_bytes(result.data)
    # ...a pad case with per-image params and a deliberately wrong reference...
    _write_png(tmp_path / "pad/input/b.png", pixels)
    _write_png(tmp_path / "pad/expected/b.png", np.zeros((9, 8, 4), dtype=np.uint8))
    (tmp_path / "pad/cases.json").write_text('{"cases": [{"input": "b.png", "params": {"top": 1, "bottom": 2}}]}')
    # ...and a skipped trim case.
    _write_png(tmp_path / "trim_necklace/input/empty.png", np.zeros((3, 3, 4), dtype=np.uint8))

    cases = {c.name: c for c in load_cases(tmp_path)}
    assert set(cases) == {"trim_necklace/a.png", "trim_necklace/empty.png", "pad/b.png"}
    assert run_case(cases["trim_necklace/a.png"]).ok
    mismatch = run_case(cases["pad/b.png"], tmp_path / "report")
    assert not mismatch.ok and "max abs diff" in mismatch.reason
    assert (tmp_path / "report" / "pad__b.png.diff.png").is_file()
    skipped = run_case(cases["trim_necklace/empty.png"])
    assert not skipped.ok and "unexpectedly skipped" in skipped.reason
    # A skipped case passes when the image comes back unchanged; no reference file is needed.
    cases["trim_necklace/empty.png"].expect_skipped = True
    cases["trim_necklace/empty.png"].expected_path = None
    assert run_case(cases["trim_necklace/empty.png"]).ok


def test_fixture_check_reports_incomplete_trees(tmp_path):
    pixels = np.zeros((4, 4, 4), dtype=np.uint8)
    pixels[1:3, 1:3] = (9, 9, 9, 255)
    _write_png(tmp_path / "pad/input/a.png", pixels)
    _write_png(tmp_path / "remove_shadows/input/clear.png", np.zeros((2, 2, 4), dtype=np.uint8))
    (tmp_path / "remove_shadows/cases.json").write_text('{"cases": [{"input": "clear.png", "expectSkipped": true}]}')
    problems = check_fixture_tree(tmp_path)
    assert "pad/a.png: per-image params are required in cases.json" in problems
    assert "pad/a.png: reference output a.png is missing" in problems
    assert any(p.startswith("compress: 0 case(s)") for p in problems)
    # The skipped case needs no reference output.
    assert not any(p.startswith("remove_shadows/clear.png") for p in problems)
    assert check_fixture_tree(tmp_path / "missing") == [f"{tmp_path / 'missing'} is not a directory"]


def test_compare_ignores_rgb_under_full_transparency_and_applies_tolerance():
    a = np.zeros((2, 2, 4), dtype=np.uint8)
    b = a.copy()
    b[0, 0] = (255, 255, 255, 0)  # invisible difference
    assert compare(a, b, {"maxAbs": 0, "meanAbs": 0, "minPsnr": float("inf")}).ok
    b[1, 1] = (3, 0, 0, 255)
    strict = compare(a, b, {"maxAbs": 0, "meanAbs": 0, "minPsnr": float("inf")})
    assert not strict.ok
    assert compare(a, b, {"maxAbs": 255, "meanAbs": 255, "minPsnr": 0}).ok
    assert not compare(a, np.zeros((3, 2, 4), dtype=np.uint8), {"maxAbs": 255, "meanAbs": 255, "minPsnr": 0}).ok
    assert validate_job_params("compress", {})["pngEffort"] == 4
