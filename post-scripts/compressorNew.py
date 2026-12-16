import importlib.util
import os
import threading
from pathlib import Path
from PIL import Image
from concurrent.futures import ThreadPoolExecutor, as_completed

# PNG is the only output. Compression uses the same encoder and settings as the
# app (postProcessing/compressorNew) and the post-processing service: sharp/libvips
# with its BSD-2-Clause libimagequant, via preprocessing/service/png_compressor.py
# (palette, quality 98, zlib level 9, effort 4, dither 1.0). Needs Node.js (or
# WPA_POSTPROCESSING_NODE) and the repository's node_modules (`npm install`).
_PNG_COMPRESSOR = Path(__file__).resolve().parents[1] / "preprocessing" / "service" / "png_compressor.py"
_spec = importlib.util.spec_from_file_location("wpa_png_compressor", _PNG_COMPRESSOR)
png = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(png)

# =======================
# CONFIG
# =======================
# Add as many input folders as you need — they all compress into one shared OUTPUT_FOLDER.
INPUT_FOLDERS = [
    # "/Volumes/PortableSSD 1/demo clients/seiko/Exports/slot8/exported2",
    # "/Volumes/PortableSSD 1/demo clients/seiko/Exports/slot8/compare2",
    # "/Volumes/PortableSSD 1/demo clients/misc/slot10/exported",
    "/Volumes/PortableSSD/SandboxStuff/newtypes/exported2",

    # "/Volumes/PortableSSD 1/demo clients/titan/batches/batch15c/exported",
    # "/Volumes/PortableSSD 1/demo clients/titan/batches/batch15c/compare"
    # "/Volumes/PortableSSD 1/demo clients/crgems/Exports/slot3/compare",
    # "/Volumes/PortableSSD 1/demo clients/crgems/Exports/slot3/resized"
]

OUTPUT_FOLDER = "/Volumes/PortableSSD/SandboxStuff/newtypes/compressed2"

MAX_IMAGES = None  # per-folder limit
THREADS = 16

os.makedirs(OUTPUT_FOLDER, exist_ok=True)

# =======================
# CONFIRMATION
# =======================
print("📁 Input folders queued:")
for in_folder in INPUT_FOLDERS:
    exists = "✅" if os.path.isdir(in_folder) else "❌ MISSING"
    print(f"   {exists}  {in_folder}")
print(f"\n📤 Output folder: {OUTPUT_FOLDER}")

proceed = input("\nProceed with these folders? [y/n]: ").strip().lower()
if proceed != "y":
    print("Aborted.")
    raise SystemExit

# =======================
# STATS (thread-safe)
# =======================
stats_lock = threading.Lock()
total_original = 0
total_compressed = 0
processed = 0
failed = 0

def kb(b):
    return b / 1024

# =======================
# COMPRESSOR
# =======================
OUTPUT_FORMAT = "PNG"
OUTPUT_EXT = ".png"
compressor = png.SharpPngCompressor()
try:
    versions = compressor.require_bsd_quantiser()
except png.PngCompressionError as e:
    print(f"❌ {e}")
    raise SystemExit(1)
print(f"\n🎨 PNG quantization via sharp {versions['sharp']} (libimagequant {versions['libimagequant']})\n")

# =======================
# WORKER
# =======================
def process_image(in_folder, out_filename, filename):
    global total_original, total_compressed, processed, failed

    in_path = os.path.join(in_folder, filename)
    out_path = os.path.join(OUTPUT_FOLDER, out_filename)
    original_size = os.path.getsize(in_path)

    try:
        with Image.open(in_path) as img:
            img.load()
            rgba = img if img.mode == "RGBA" else img.convert("RGBA")
            # Quantize to 256 colors — the big savings happen here
            data = compressor.compress_rgba(
                rgba.tobytes(), rgba.width, rgba.height,
                effort=png.DEFAULT_PNG_EFFORT, quality=png.PNG_QUALITY,
            )
        with open(out_path, "wb") as out_file:
            out_file.write(data)

        compressed_size = os.path.getsize(out_path)
        saved = original_size - compressed_size
        percent = (saved / original_size) * 100 if original_size else 0

        with stats_lock:
            total_original += original_size
            total_compressed += compressed_size
            processed += 1

        print(
            f"🔥 [{os.path.basename(in_folder)}] {filename} → {out_filename} | "
            f"{kb(original_size):.1f} KB → {kb(compressed_size):.1f} KB "
            f"({percent:.1f}% saved)"
        )

    except Exception as e:
        with stats_lock:
            processed += 1
            failed += 1
        print(f"❌ [{os.path.basename(in_folder)}] {filename} failed — {e}")

# =======================
# COLLECT FILES (all folders → one flat output)
# =======================
jobs = []  # list of (in_folder, out_filename, filename)
seen_out_names = set()
collisions = 0

for in_folder in INPUT_FOLDERS:
    if not os.path.isdir(in_folder):
        print(f"⚠️  Skipping missing folder: {in_folder}")
        continue

    folder_files = [
        f for f in os.listdir(in_folder)
        if f.lower().endswith(".png") and not f.startswith("._")
    ]

    if MAX_IMAGES is not None:
        folder_files = folder_files[:MAX_IMAGES]
        print(f"⚠️  Limited to {MAX_IMAGES} images for {in_folder}")

    print(f"📂 {in_folder} → {len(folder_files)} images queued")

    for f in folder_files:
        out_filename = os.path.splitext(f)[0] + OUTPUT_EXT

        # Collision handling: if two input folders produce the same output
        # filename, prefix subsequent ones with their source folder name so
        # nothing silently overwrites.
        if out_filename in seen_out_names:
            source_tag = os.path.basename(os.path.normpath(in_folder))
            out_filename = f"{source_tag}_{out_filename}"
            collisions += 1

        seen_out_names.add(out_filename)
        jobs.append((in_folder, out_filename, f))

if collisions:
    print(f"⚠️  {collisions} filename collision(s) detected — colliding files were prefixed with their source folder name.")

print(f"\n🚀 Processing {len(jobs)} images total across {THREADS} threads...\n")

# =======================
# PROCESS
# =======================
with ThreadPoolExecutor(max_workers=THREADS) as executor:
    futures = {
        executor.submit(process_image, in_folder, out_filename, f): f
        for in_folder, out_filename, f in jobs
    }
    for future in as_completed(futures):
        pass

# =======================
# SUMMARY
# =======================
total_saved = total_original - total_compressed
total_percent = (total_saved / total_original) * 100 if total_original else 0

print("\n📉 FINAL DAMAGE REPORT")
print(f"Format used:      {OUTPUT_FORMAT}")
print(f"Threads used:     {THREADS}")
print(f"Input folders:    {len(INPUT_FOLDERS)}")
print(f"Output folder:    {OUTPUT_FOLDER}")
print(f"Images processed: {processed}" + (f" / {MAX_IMAGES} per folder (limited)" if MAX_IMAGES else ""))
print(f"Filename collisions resolved: {collisions}")
print(f"Failed:           {failed}")
print(f"Original total:   {kb(total_original):.1f} KB")
print(f"Compressed total: {kb(total_compressed):.1f} KB")
print(f"Saved:            {kb(total_saved):.1f} KB ({total_percent:.1f}%)")
print("\n✨ Images quantized. Pixels survived. Filesizes did not.")