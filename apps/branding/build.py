"""Prepare the exact owner-supplied Aevra logo and deterministic PNG/favicon derivatives without changing the original."""

import hashlib
import io
import json
import logging
import shutil
from pathlib import Path

from PIL import Image

LOGGER = logging.getLogger(__name__)
SOURCE = "aevra-dragon-nose-mask-red-black-1024.png"
# Served PNG sizes: 512 for the desktop and the web manifest, 192 for the web
# manifest and in-page logos, 180 for apple-touch.
PNG_SIZES = {"icon.png": 512, "icon-192.png": 192, "icon-180.png": 180}
FAVICON_SIZES = [(16, 16), (32, 32), (48, 48), (64, 64)]


def prepare(source, destination):
    """Publish the colored dragon logo and its resized icons with source hashes and no added border or background."""
    source, destination = Path(source), Path(destination)
    png = (source / SOURCE).read_bytes()
    original = Image.open(io.BytesIO(png))
    if original.format != "PNG" or original.mode != "RGBA":
        raise ValueError("unsupported_brand_png")
    if original.size != (1024, 1024):
        raise ValueError("unexpected_brand_dimensions")
    original = original.convert("RGBA")
    destination.mkdir(mode=0o755, parents=True, exist_ok=False)
    try:
        (destination / "logo.png").write_bytes(png)
        for name, size in PNG_SIZES.items():
            original.resize((size, size), Image.Resampling.LANCZOS).save(
                destination / name, optimize=True
            )
        original.save(destination / "favicon.ico", sizes=FAVICON_SIZES)
        files = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(destination.iterdir())
        }
        manifest = dict(
            schema_version=1,
            product="Aevra",
            source_files={SOURCE: hashlib.sha256(png).hexdigest()},
            files=files,
            derivatives="Colored nose-mask dragon resized with LANCZOS to 512, 192 and 180 PNGs and a 16/32/48/64 favicon; transparent corners kept, no added border or background; source logo bytes unchanged.",
        )
        (destination / "manifest.json").write_text(json.dumps(manifest, indent=2))
    except Exception:
        shutil.rmtree(destination)
        raise
    LOGGER.info("aevra_brand_prepared files=%d", len(files))
    return manifest
