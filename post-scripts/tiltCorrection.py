import os
import re
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import openpyxl


# ============================================================
# CONFIG
# ============================================================

INPUT_DIR = r"/Volumes/PortableSSD 1/demo clients/crgems/Exports/slot4/prepped"
OUTPUT_DIR = r"/Volumes/PortableSSD 1/demo clients/crgems/Exports/slot4/tilt"

EXCEL_FILE = r"/Volumes/PortableSSD 1/demo clients/crgems/sheets/VTO Stock Items To Do 5.xlsx"
EXCEL_SHEET = "Sheet1"

# Shapes that should be processed.
#
# "contains" matching is used, so values such as:
# "Pear"
# "Pear Modified"
# "Heart Brilliant"
# "Rectangle Step"
# will all match.
TARGET_SHAPES = [
    "Pear",
    "Heart",
    "Rectangle"
]

# ------------------------------------------------------------
# IMAGE MATCHING
# ------------------------------------------------------------

# Which spreadsheet columns should be used to match images?
#
# The script will try both Stock Code and Stock Item ID.
MATCH_STOCK_CODE = True
MATCH_STOCK_ITEM_ID = True

# ------------------------------------------------------------
# TILT SETTINGS
# ------------------------------------------------------------

# First-pass search resolution
COARSE_STEP = 1.0

# Second-pass refinement around the best angle
FINE_RANGE = 2.0
FINE_STEP = 0.05

# Alpha threshold used to create the gemstone mask
ALPHA_THRESHOLD = 10

# Ignore very tiny objects/noise
MIN_OBJECT_AREA = 500


# ============================================================
# EXCEL / PRODUCT MATCHING
# ============================================================

def normalize_string(value):
    """
    Normalize a value so that it can be compared reliably
    against filenames.

    Removes spaces, underscores, hyphens and other punctuation.
    """

    if value is None:
        return ""

    value = str(value).strip().lower()

    return re.sub(
        r"[^a-z0-9]",
        "",
        value
    )


def load_target_products():
    """
    Read the Excel file and return products whose Shape
    contains one of the TARGET_SHAPES.

    Returns a list of dictionaries.
    """

    print("\nReading product sheet...")

    if not os.path.exists(EXCEL_FILE):

        raise FileNotFoundError(
            f"Excel file not found:\n{EXCEL_FILE}"
        )

    workbook = openpyxl.load_workbook(
        EXCEL_FILE,
        read_only=True,
        data_only=True
    )

    if EXCEL_SHEET not in workbook.sheetnames:

        raise ValueError(
            f"Sheet '{EXCEL_SHEET}' not found.\n"
            f"Available sheets: {workbook.sheetnames}"
        )

    sheet = workbook[EXCEL_SHEET]

    # --------------------------------------------------------
    # Read headers
    # --------------------------------------------------------

    rows = sheet.iter_rows(
        values_only=True
    )

    headers = next(rows)

    headers = [
        str(header).strip()
        if header is not None
        else ""
        for header in headers
    ]

    header_map = {
        header.lower(): index
        for index, header in enumerate(headers)
    }

    required_columns = [
        "stock item id",
        "stock code",
        "shape"
    ]

    for column in required_columns:

        if column not in header_map:

            raise ValueError(
                f"Required column '{column}' "
                f"not found in Excel sheet."
            )

    stock_id_index = header_map["stock item id"]
    stock_code_index = header_map["stock code"]
    shape_index = header_map["shape"]

    # --------------------------------------------------------
    # Find target products
    # --------------------------------------------------------

    products = []

    for row in rows:

        if not row:
            continue

        shape = row[shape_index]

        if shape is None:
            continue

        shape_string = str(shape).strip()

        # Case-insensitive "contains" matching.
        matched_shape = None

        for target_shape in TARGET_SHAPES:

            if target_shape.lower() in shape_string.lower():

                matched_shape = target_shape
                break

        if matched_shape is None:
            continue

        stock_id = row[stock_id_index]
        stock_code = row[stock_code_index]

        products.append({
            "stock_id": str(stock_id).strip()
            if stock_id is not None
            else "",
            "stock_code": str(stock_code).strip()
            if stock_code is not None
            else "",
            "shape": shape_string,
            "matched_shape": matched_shape
        })

    workbook.close()

    return products


def build_product_lookup(products):
    """
    Build a lookup table containing all possible identifiers
    for each target product.
    """

    lookup = {}

    for product in products:

        identifiers = []

        if MATCH_STOCK_CODE:

            stock_code = normalize_string(
                product["stock_code"]
            )

            if stock_code:
                identifiers.append(stock_code)

        if MATCH_STOCK_ITEM_ID:

            stock_id = normalize_string(
                product["stock_id"]
            )

            if stock_id:
                identifiers.append(stock_id)

        for identifier in identifiers:

            lookup.setdefault(
                identifier,
                []
            ).append(product)

    return lookup


def find_matching_images(products):
    """
    Find images in INPUT_DIR that correspond to the target
    products.
    """

    input_dir = Path(INPUT_DIR)

    if not input_dir.exists():

        raise FileNotFoundError(
            f"Input directory not found:\n{INPUT_DIR}"
        )

    extensions = {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp"
    }

    files = sorted(
        [
            f
            for f in input_dir.iterdir()
            if f.is_file()
            and f.suffix.lower() in extensions
            and not f.name.startswith("._")
        ]
    )

    lookup = build_product_lookup(
        products
    )

    matches = []

    for file in files:

        filename_normalized = normalize_string(
            file.stem
        )

        matched_products = []

        # ----------------------------------------------------
        # Exact identifier match
        # ----------------------------------------------------

        if filename_normalized in lookup:

            matched_products.extend(
                lookup[filename_normalized]
            )

        # ----------------------------------------------------
        # If exact match didn't work, check whether the
        # filename contains a product identifier.
        # ----------------------------------------------------

        if not matched_products:

            for identifier, identifier_products in lookup.items():

                if identifier and identifier in filename_normalized:

                    matched_products.extend(
                        identifier_products
                    )

        # Remove duplicate products
        unique_products = []

        seen = set()

        for product in matched_products:

            key = (
                product["stock_id"],
                product["stock_code"]
            )

            if key not in seen:

                seen.add(key)
                unique_products.append(product)

        for product in unique_products:

            matches.append({
                "file": file,
                "product": product
            })

    return matches


def print_matches(products, matches):
    """
    Print the products found in the Excel sheet and the images
    that were matched against them.
    """

    print("\n")
    print("=" * 70)
    print("TARGET PRODUCT ANALYSIS")
    print("=" * 70)

    print()

    print(
        f"Target shapes: {', '.join(TARGET_SHAPES)}"
    )

    print(
        f"Matching products in Excel: {len(products)}"
    )

    print(
        f"Matching images found:       {len(matches)}"
    )

    print()

    print("-" * 70)
    print("MATCHES")
    print("-" * 70)

    if not matches:

        print("No matching images were found.")

        return

    for index, match in enumerate(matches, start=1):

        product = match["product"]
        file = match["file"]

        print(
            f"{index:4}. "
            f"{file.name}"
        )

        print(
            f"      Stock Code: {product['stock_code']}"
        )

        print(
            f"      Stock ID:   {product['stock_id']}"
        )

        print(
            f"      Shape:      {product['shape']}"
        )

        print()

    print("-" * 70)


# ============================================================
# GEMSTONE PROCESSING
# ============================================================

def create_mask_from_alpha(image):

    if image.mode != "RGBA":

        image = image.convert("RGBA")

    alpha = np.array(
        image.getchannel("A")
    )

    mask = (
        alpha > ALPHA_THRESHOLD
    ).astype(np.uint8) * 255

    kernel = np.ones(
        (3, 3),
        np.uint8
    )

    mask = cv2.morphologyEx(
        mask,
        cv2.MORPH_OPEN,
        kernel,
        iterations=1
    )

    mask = cv2.morphologyEx(
        mask,
        cv2.MORPH_CLOSE,
        kernel,
        iterations=2
    )

    return mask


def get_largest_contour(mask):

    contours, _ = cv2.findContours(
        mask,
        cv2.RETR_EXTERNAL,
        cv2.CHAIN_APPROX_NONE
    )

    if not contours:
        return None

    contour = max(
        contours,
        key=cv2.contourArea
    )

    if cv2.contourArea(contour) < MIN_OBJECT_AREA:

        return None

    return contour


def get_centroid(contour):

    moments = cv2.moments(
        contour
    )

    if moments["m00"] == 0:

        return None

    cx = (
        moments["m10"]
        / moments["m00"]
    )

    cy = (
        moments["m01"]
        / moments["m00"]
    )

    return cx, cy


def build_centered_mask(mask, contour):

    cx, cy = get_centroid(
        contour
    )

    x, y, w, h = cv2.boundingRect(
        contour
    )

    size = int(
        max(w, h) * 2.5
    )

    size = max(
        size,
        256
    )

    center_x = size / 2
    center_y = size / 2

    tx = center_x - cx
    ty = center_y - cy

    transform = np.array([
        [1, 0, tx],
        [0, 1, ty]
    ], dtype=np.float32)

    centered = cv2.warpAffine(
        mask,
        transform,
        (size, size),
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0
    )

    return centered


def rotate_mask(mask, angle):

    h, w = mask.shape

    center = (
        w / 2,
        h / 2
    )

    matrix = cv2.getRotationMatrix2D(
        center,
        angle,
        1.0
    )

    return cv2.warpAffine(
        mask,
        matrix,
        (w, h),
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0
    )


def vertical_symmetry_score(mask):

    binary = mask > 0

    flipped = np.fliplr(
        binary
    )

    intersection = np.logical_and(
        binary,
        flipped
    ).sum()

    union = np.logical_or(
        binary,
        flipped
    ).sum()

    if union == 0:

        return 0.0

    return intersection / union


def get_contour_features(mask):

    contours, _ = cv2.findContours(
        mask,
        cv2.RETR_EXTERNAL,
        cv2.CHAIN_APPROX_NONE
    )

    if not contours:

        return None

    contour = max(
        contours,
        key=cv2.contourArea
    )

    points = contour.reshape(
        -1,
        2
    )

    x = points[:, 0]
    y = points[:, 1]

    top_y = np.min(y)
    bottom_y = np.max(y)

    top_points = points[
        y <= top_y
        + max(
            3,
            int(
                (bottom_y - top_y)
                * 0.04
            )
        )
    ]

    bottom_points = points[
        y >= bottom_y
        - max(
            3,
            int(
                (bottom_y - top_y)
                * 0.04
            )
        )
    ]

    top_width = (
        np.max(top_points[:, 0])
        - np.min(top_points[:, 0])
    )

    bottom_width = (
        np.max(bottom_points[:, 0])
        - np.min(bottom_points[:, 0])
    )

    moments = cv2.moments(
        contour
    )

    if moments["m00"] != 0:

        cx = (
            moments["m10"]
            / moments["m00"]
        )

        cy = (
            moments["m01"]
            / moments["m00"]
        )

    else:

        cx = np.mean(x)
        cy = np.mean(y)

    return {
        "top_width": top_width,
        "bottom_width": bottom_width,
        "centroid": (cx, cy),
        "height": bottom_y - top_y,
        "width": np.max(x) - np.min(x)
    }


def heart_shape_score(mask):

    features = get_contour_features(
        mask
    )

    if features is None:

        return 0.0

    height = features["height"]
    width = features["width"]

    if height <= 0 or width <= 0:

        return 0.0

    aspect_ratio = (
        height / width
    )

    verticality = np.clip(
        (aspect_ratio - 0.8) / 1.2,
        0.0,
        1.0
    )

    bottom_width = features[
        "bottom_width"
    ]

    bottom_pointiness = 1.0 - np.clip(
        bottom_width
        / max(
            width * 0.25,
            1
        ),
        0.0,
        1.0
    )

    top_width = features[
        "top_width"
    ]

    width_ratio = (
        top_width
        / max(
            bottom_width,
            1
        )
    )

    top_heaviness = np.clip(
        (width_ratio - 1.0) / 3.0,
        0.0,
        1.0
    )

    score = (
        verticality * 0.35
        + bottom_pointiness * 0.45
        + top_heaviness * 0.20
    )

    return float(score)


def find_best_rotation(mask):

    best_angle = 0.0
    best_score = -1.0

    angles = np.arange(
        0,
        180,
        1.0
    )

    for angle in angles:

        rotated = rotate_mask(
            mask,
            angle
        )

        symmetry = (
            vertical_symmetry_score(
                rotated
            )
        )

        heart = (
            heart_shape_score(
                rotated
            )
        )

        score = (
            symmetry * 0.45
            + heart * 0.55
        )

        if score > best_score:

            best_score = score
            best_angle = angle

    # --------------------------------------------------------
    # Fine search
    # --------------------------------------------------------

    fine_start = (
        best_angle - FINE_RANGE
    )

    fine_end = (
        best_angle + FINE_RANGE
    )

    fine_angles = np.arange(
        fine_start,
        fine_end,
        FINE_STEP
    )

    for angle in fine_angles:

        rotated = rotate_mask(
            mask,
            angle
        )

        symmetry = (
            vertical_symmetry_score(
                rotated
            )
        )

        heart = (
            heart_shape_score(
                rotated
            )
        )

        score = (
            symmetry * 0.45
            + heart * 0.55
        )

        if score > best_score:

            best_score = score
            best_angle = angle

    return best_angle, best_score


def rotate_image(image, angle):

    return image.rotate(
        angle,
        resample=Image.Resampling.BICUBIC,
        expand=True
    )


# ============================================================
# PROCESS ONE IMAGE
# ============================================================

def process_image(input_path, output_path):

    print(
        f"\nProcessing: {input_path.name}"
    )

    image = Image.open(
        input_path
    ).convert("RGBA")

    mask = create_mask_from_alpha(
        image
    )

    contour = get_largest_contour(
        mask
    )

    if contour is None:

        print(
            "  ✗ Could not find gemstone"
        )

        return False

    area = cv2.contourArea(
        contour
    )

    print(
        f"  Object area: {area:.0f}px"
    )

    centered_mask = (
        build_centered_mask(
            mask,
            contour
        )
    )

    angle, score = (
        find_best_rotation(
            centered_mask
        )
    )

    print(
        f"  Detected correction: "
        f"{angle:+.2f}°"
    )

    print(
        f"  Symmetry score: "
        f"{score:.4f}"
    )

    corrected = rotate_image(
        image,
        angle
    )

    corrected.save(
        output_path,
        "PNG"
    )

    print(
        f"  ✓ Saved: "
        f"{output_path.name}"
    )

    return True


# ============================================================
# MAIN
# ============================================================

def main():

    # --------------------------------------------------------
    # STEP 1 — Read Excel
    # --------------------------------------------------------

    products = load_target_products()

    if not products:

        print(
            "\nNo products matched the target shapes."
        )

        return

    # --------------------------------------------------------
    # STEP 2 — Find matching images
    # --------------------------------------------------------

    matches = find_matching_images(
        products
    )

    # --------------------------------------------------------
    # STEP 3 — Show what will be processed
    # --------------------------------------------------------

    print_matches(
        products,
        matches
    )

    if not matches:

        return

    # --------------------------------------------------------
    # STEP 4 — Confirmation
    # --------------------------------------------------------

    print()

    response = input(
        "Proceed with tilt correction "
        "for these images? (y/n): "
    ).strip().lower()

    if response not in {
        "y",
        "yes"
    }:

        print(
            "\nCancelled. No images were processed."
        )

        return

    # --------------------------------------------------------
    # STEP 5 — Create output directory
    # --------------------------------------------------------

    output_dir = Path(
        OUTPUT_DIR
    )

    output_dir.mkdir(
        parents=True,
        exist_ok=True
    )

    # --------------------------------------------------------
    # STEP 6 — Process matched images
    # --------------------------------------------------------

    print()
    print("=" * 70)
    print("STARTING TILT CORRECTION")
    print("=" * 70)

    successful = 0
    failed = 0

    # Avoid processing the same image twice if it happens
    # to match multiple identifiers.
    processed_files = set()

    for match in matches:

        input_file = match["file"]

        if input_file in processed_files:
            continue

        processed_files.add(
            input_file
        )

        output_file = (
            output_dir
            / f"{input_file.stem}.png"
        )

        try:

            success = process_image(
                input_file,
                output_file
            )

            if success:

                successful += 1

            else:

                failed += 1

        except Exception as e:

            failed += 1

            print(
                f"\n✗ ERROR: "
                f"{input_file.name}"
            )

            print(
                f"  {e}"
            )

    # --------------------------------------------------------
    # SUMMARY
    # --------------------------------------------------------

    print()
    print("=" * 70)
    print("COMPLETE")
    print("=" * 70)

    print(
        f"Processed: {successful}"
    )

    print(
        f"Failed:    {failed}"
    )

    print(
        f"Total:     {successful + failed}"
    )


if __name__ == "__main__":
    main()