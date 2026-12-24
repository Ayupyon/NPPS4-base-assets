"""Create content-addressed, aspect-preserving WebP preview variants."""
from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageOps

from scripts.common import contained_path, sha256_bytes

VARIANT_LIMITS = {'thumb': 200, 'medium': 512, 'full': None}


class PreviewWriter:
    def __init__(self, directory: Path):
        self.directory = directory
        self.files: dict[str, Path] = {}
        self.converted: dict[str, dict] = {}

    def store(self, data: bytes, size: tuple[int, int]) -> dict:
        digest = sha256_bytes(data)
        name = f'images/{digest[:2]}/{digest}.webp'
        path = contained_path(self.directory, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.read_bytes() != data:
            raise ValueError(f'Conflicting content address: {name}')
        if not path.exists():
            path.write_bytes(data)
        self.files[name] = path
        return {'file': name, 'sha256': digest, 'size': len(data), 'content_type': 'image/webp', 'width': size[0], 'height': size[1]}

    def image(self, source: Path) -> dict:
        raw = source.read_bytes()
        identity = sha256_bytes(raw)
        if identity in self.converted:
            return self.converted[identity]
        with Image.open(io.BytesIO(raw)) as original:
            if original.format not in ('PNG', 'JPEG', 'WEBP') or getattr(original, 'is_animated', False):
                raise ValueError(f'Unsupported image: {source}')
            image = ImageOps.exif_transpose(original)
            image = image.convert('RGBA' if 'A' in image.getbands() or 'transparency' in image.info else 'RGB')
            variants, sizes = {}, {}
            for name, limit in VARIANT_LIMITS.items():
                scaled = image.copy()
                if limit is not None:
                    scaled.thumbnail((limit, limit), Image.Resampling.LANCZOS)
                if scaled.size not in sizes:
                    output = io.BytesIO()
                    scaled.save(output, format='WEBP', quality=80, method=4)
                    sizes[scaled.size] = self.store(output.getvalue(), scaled.size)
                variants[name] = sizes[scaled.size]
        entry = {**variants['full'], 'variants': variants}
        self.converted[identity] = entry
        return entry
