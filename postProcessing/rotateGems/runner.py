"""Headless rotateGems algorithm used by both Legacy and Sandbox."""
from PIL import Image


def orientation_action(image_width, image_height, width_mm, height_mm):
    """Return the reference script's measurement-vs-pixel orientation action."""
    sheet_orientation = (
        "landscape" if width_mm > height_mm else
        "portrait" if height_mm > width_mm else "square"
    )
    image_orientation = (
        "landscape" if image_width > image_height else
        "portrait" if image_height > image_width else "square"
    )
    if sheet_orientation != image_orientation and "square" not in (sheet_orientation, image_orientation):
        return "rotate_ccw"
    return "none"


def process_one(input_path, output_path, width_mm, height_mm):
    """Apply rotateGems' measurement-based orientation rule; never resize."""
    with Image.open(input_path) as source:
        image = source.convert("RGBA")
        image_width, image_height = image.size
        action = orientation_action(image_width, image_height, width_mm, height_mm)
        if action == "rotate_ccw":
            image = image.rotate(90, expand=True)  # preserve script's 90° CCW compare orientation
        image.save(output_path, format="PNG")
    return action
