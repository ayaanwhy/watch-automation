import os
import sys
from pathlib import Path
import pandas as pd
from PIL import Image

# Share the orientation and pixel operation with the headless application path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from postProcessing.rotateGems.runner import orientation_action, process_one

# =======================
# CONFIG
# =======================

IMAGE_FOLDER = "/Volumes/PortableSSD 1/demo clients/crgems/Exports/slot4/prepped"
SHEET_PATH = ("/Volumes/PortableSSD 1/demo clients/crgems/sheets/VTO Stock Items To Do 5.xlsx")
OUTPUT_FOLDER = "/Volumes/PortableSSD 1/demo clients/crgems/Exports/slot4/compare"

MAX_IMAGES = None
# Set to None for no limit


# =======================
# SETUP
# =======================

os.makedirs(OUTPUT_FOLDER, exist_ok=True)


# =======================
# LOAD DATA
# =======================

ext = os.path.splitext(SHEET_PATH)[1].lower()


if ext in [".xlsx", ".xls"]:

    df = pd.read_excel(SHEET_PATH)

elif ext == ".csv":

    df = pd.read_csv(SHEET_PATH)

else:

    raise ValueError("Sheet must be .xlsx, .xls, or .csv")


# =======================
# VALIDATE COLUMNS
# =======================

required_cols = {"SKU", "Width", "Height"}


if not required_cols.issubset(df.columns):

    raise ValueError("Sheet must contain columns: " "'SKU', 'Width', and 'Height'")


# =======================
# CLEAN DATA
# =======================

df["SKU"] = df["SKU"].astype(str)

df["Width"] = pd.to_numeric(df["Width"], errors="coerce")

df["Height"] = pd.to_numeric(df["Height"], errors="coerce")


# =======================
# CREATE LOOKUP TABLE
# =======================

# SKU -> (Width mm, Height mm)

sku_to_mm = dict(zip(df["SKU"], zip(df["Width"], df["Height"])))


# =======================
# SCAN IMAGES
# =======================

image_files = [
    f
    for f in os.listdir(IMAGE_FOLDER)
    if (f.lower().endswith(".png") and not f.startswith("._"))
]


# =======================
# MAP SKU -> IMAGE
# =======================

sku_to_filename = {}


for f in image_files:

    base = os.path.splitext(f)[0]

    # Everything before the first ";"
    # is treated as the SKU.
    #
    # Example:
    #
    # ABC123;frontImage.png
    #
    # -> ABC123

    sku = base.split(";")[0]

    sku_to_filename[sku] = f


image_skus = list(sku_to_filename.keys())


# =======================
# MATCH IMAGES TO SHEET
# =======================

matched = []
unmatched_images = []
unmatched_skus = []


for sku in image_skus:

    if sku in sku_to_mm:

        matched.append(sku)

    else:

        unmatched_images.append(sku)


for sku in sku_to_mm:

    if sku not in image_skus:

        unmatched_skus.append(sku)


# Preserve order and remove duplicates

matched = list(dict.fromkeys(matched))


if MAX_IMAGES is not None:

    matched = matched[:MAX_IMAGES]


# =======================
# STEP 1 — SCAN REPORT
# =======================

print("\n--- SCAN REPORT ---")

print(f"Images found: " f"{len(image_files)}")

print(f"SKUs in sheet: " f"{len(sku_to_mm)}")

print(
    f"Matched SKUs: "
    f"{len(matched)}" + (f" / capped at " f"{MAX_IMAGES}" if MAX_IMAGES else "")
)


if unmatched_images:

    print("\nImages with NO " "matching SKU:")

    for sku in unmatched_images:

        print(f" - {sku}")


# =======================
# STEP 2 — ORIENTATION CHECK
# =======================

orientation_plan = {}

needs_rotation = []
already_correct = []


print("\n--- ORIENTATION PREVIEW ---")


for sku in matched:

    width_mm, height_mm = sku_to_mm[sku]

    # Skip invalid measurements

    if pd.isna(width_mm) or pd.isna(height_mm) or width_mm <= 0 or height_mm <= 0:

        print(f"{sku}: INVALID " f"Width/Height — skipped")

        continue

    img_path = os.path.join(IMAGE_FOLDER, sku_to_filename[sku])

    try:

        with Image.open(img_path) as img:

            img_w, img_h = img.size

    except Exception as e:

        print(f"{sku}: could not read " f"image — {e}")

        continue

    # =================================
    # DETERMINE SHEET ORIENTATION
    # =================================
    #
    # Width > Height
    # -> LANDSCAPE
    #
    # Height > Width
    # -> PORTRAIT
    #
    # Equal dimensions
    # -> SQUARE

    if width_mm > height_mm:

        sheet_orientation = "landscape"

    elif height_mm > width_mm:

        sheet_orientation = "portrait"

    else:

        sheet_orientation = "square"

    # =================================
    # DETERMINE IMAGE ORIENTATION
    # =================================

    if img_w > img_h:

        image_orientation = "landscape"

    elif img_h > img_w:

        image_orientation = "portrait"

    else:

        image_orientation = "square"

    # =================================
    # COMPARE
    # =================================

    action = orientation_action(img_w, img_h, width_mm, height_mm)

    if action == "none" and sheet_orientation == image_orientation:

        orientation_plan[sku] = "none"

        already_correct.append(sku)

        print(
            f"{sku}: "
            f"Sheet {width_mm:g}×"
            f"{height_mm:g} "
            f"({sheet_orientation}) | "
            f"Image {img_w}×{img_h} "
            f"({image_orientation}) "
            f"→ OK"
        )

    elif action == "none":

        # A square has no meaningful
        # directional mismatch.

        orientation_plan[sku] = "none"

        already_correct.append(sku)

        print(
            f"{sku}: "
            f"Sheet {width_mm:g}×"
            f"{height_mm:g} "
            f"({sheet_orientation}) | "
            f"Image {img_w}×{img_h} "
            f"({image_orientation}) "
            f"→ no rotation"
        )

    else:

        # Direction mismatch.
        #
        # Rotate 90° ANTI-CLOCKWISE.
        #
        # PIL:
        #
        # rotate(90)
        #
        # = 90° counter-clockwise.

        orientation_plan[sku] = action

        needs_rotation.append(sku)

        print(
            f"{sku}: "
            f"Sheet {width_mm:g}×"
            f"{height_mm:g} "
            f"({sheet_orientation}) | "
            f"Image {img_w}×{img_h} "
            f"({image_orientation}) "
            f"→ ROTATE 90° CCW"
        )


print("\n--- ORIENTATION SUMMARY ---")

print(f"Already correct: " f"{len(already_correct)}")

print(f"Need rotation: " f"{len(needs_rotation)}")


if needs_rotation:

    print("\nImages that will be rotated:")

    for sku in needs_rotation:

        print(f" - {sku}")


# =======================
# CONFIRM
# =======================

confirm = input("\nApply orientation corrections? " "(y/n): ").strip().lower()


if confirm != "y":

    print("aborted. nothing touched. " "vibes intact.")

    exit()


# =======================
# STEP 3 — PROCESS
# =======================

print("\n--- PROCESSING ---")


processed = 0
copied = 0
errors = 0


for sku in matched:

    # Only process SKUs that successfully
    # received an orientation plan.

    if sku not in orientation_plan:

        continue

    img_path = os.path.join(IMAGE_FOLDER, sku_to_filename[sku])

    out_path = os.path.join(OUTPUT_FOLDER, sku_to_filename[sku])

    try:

        with Image.open(img_path) as img:
            orig_w, orig_h = img.size
        action = process_one(img_path, out_path, *sku_to_mm[sku])
        with Image.open(out_path) as img:
            new_w, new_h = img.size
        if action == "rotate_ccw":
            processed += 1
            print(f"{sku}: {orig_w}×{orig_h} → {new_w}×{new_h} [90° CCW]")
        else:
            copied += 1
            print(f"{sku}: {orig_w}×{orig_h} → unchanged")

    except Exception as e:

        errors += 1

        print(f"{sku}: ERROR — {e}")


# =======================
# FINAL REPORT
# =======================

print("\n--- COMPLETE ---")

print(f"Rotated: {processed}")

print(f"Unchanged: {copied}")

print(f"Errors: {errors}")

print("\ndone. orientation corrected. " "nothing resized. no funny business.")
