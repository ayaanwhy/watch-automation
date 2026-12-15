# Post-processing acceptance fixtures

Pixel-diff checks of the service's five post-processing operations against
reference outputs produced by the Sandbox team's current scripts (the agreed
source of truth; the Python scripts in `post-scripts/` are not).

## Status

No fixtures are available yet. The Sandbox team has agreed to build them from
staging storage (`https://minio.clouddeploy.in/testing`): about 10 real
images per operation plus the outputs their current scripts produce. Until
they arrive, the acceptance test is skipped. Nothing here invents reference
outputs, and the default tolerances below must not be loosened to make a case
pass.

What is needed from the Sandbox team, per operation:

1. `input/`: the source images as stored in staging (PNG, JPEG or WebP).
2. `expected/`: their scripts' output for each input, as PNG, same stem.
3. `cases.json` for `pad` and `fit_to_canvas` (per-image params), and for any
   operation where they used non-default job params.
4. Cases that exercise the agreed edge rules: a fully transparent
   `remove_shadows` and `trim_necklace` input (`"expectSkipped": true`; the
   expected file may be omitted because the output must equal the input), a
   `pad` with `top = bottom = 0`, and an input carrying EXIF orientation.

Intake check before running:

```sh
PYTHONPATH=. python -m preprocessing.service.tests.acceptance.harness /path/to/fixtures
```

It lists missing inputs or references, missing per-image params, invalid
params, and operations with fewer than 10 cases.

The test (`test_postprocessing_acceptance.py`) is skipped until fixtures are
present. It runs every case through the same operation code the API uses, so
a passing case means the API would return matching pixels.

## Where fixtures live

Real product images should not be committed (the repository also ignores
`*.png`). Keep the fixture set outside the repo and point the test at it:

```sh
export WPA_POSTPROCESSING_FIXTURES_DIR=/path/to/postprocessing-fixtures
export WPA_POSTPROCESSING_ACCEPTANCE_REPORT_DIR=/tmp/pp-acceptance-report   # optional
PYTHONPATH=. python -m pytest -p no:cacheprovider preprocessing/service/tests/acceptance -v
```

When a case fails and a report directory is set, `<operation>__<input>.actual.png`
and `<operation>__<input>.diff.png` (diff magnitude ×8) are written there.

## Layout

```
<fixtures>/
  compress/
    cases.json            optional
    input/48213_edited.png
    expected/48213_edited.png     (always PNG)
  remove_shadows/  input/  expected/  [cases.json]
  trim_necklace/   input/  expected/  [cases.json]
  pad/             input/  expected/  cases.json   (required: per-image params)
  fit_to_canvas/   input/  expected/  cases.json   (required: per-image params)
```

Without `cases.json`, every file in `input/` is paired with
`expected/<same stem>.png` and run with job params `{}` (the documented
defaults).

`cases.json`:

```json
{
  "params": { "format": "png", "pngEffort": 4 },
  "tolerance": { "maxAbs": 0, "meanAbs": 0, "minPsnr": "inf" },
  "cases": [
    { "input": "a.png", "params": { "top": 0, "bottom": 37 } },
    { "input": "b.png", "expected": "b.png", "tolerance": { "maxAbs": 2 } },
    { "input": "blank.png", "expectSkipped": true }
  ]
}
```

- `params`: job-level params, exactly as Sandbox would send them.
- `cases[].params`: per-image params (`pad`, `fit_to_canvas`).
- `expectSkipped`: the reference behaviour is "nothing to do" (a fully
  transparent `remove_shadows` or `trim_necklace` input). The service must
  report `skipped` and return the input unchanged; if an `expected` file is
  present it is compared as well.
- `tolerance`: overrides for the operation (job-wide) or one case.
  Use a JSON number; `"inf"` is not valid JSON, so omit `minPsnr` to keep the default.

## How images are compared

Both images are decoded to 8-bit RGBA. RGB under fully transparent pixels is
zeroed first (it is invisible and encoder-dependent). Sizes must match exactly.

| Operation | Default tolerance |
| --- | --- |
| `compress` | Visually equal: mean abs diff ≤ 2.0 and PSNR ≥ 38 dB (palette choices may differ). |
| `remove_shadows`, `trim_necklace`, `pad` | Exact (integer geometry; no resampling). |
| `fit_to_canvas` | Exact by default. The resize uses Pillow's Lanczos-3 in premultiplied alpha; if the reference uses sharp's default lanczos3, edge pixels may differ by a few levels. Agree a tolerance with the Sandbox team (e.g. `{"maxAbs": 3, "meanAbs": 0.5}`) rather than loosening the default silently. |

Behaviour already decided with the Sandbox team, which the fixtures should
confirm: a fully transparent `remove_shadows` input is skipped and returned
unchanged (as for `trim_necklace`); EXIF orientation is not applied; `pad`
with 0/0 returns the original as `completed`; `compress` is PNG only. Still
open: whether `remove_shadows` trims by `alpha > 0`, and the exact resize
kernel for `fit_to_canvas` (see the tolerance note above).
