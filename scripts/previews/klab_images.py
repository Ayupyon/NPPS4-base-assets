"""Decode KLab preview textures and their atlas references."""

import importlib
import struct
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import IntEnum
from pathlib import PurePosixPath

from scripts import common

# Container fields and UV coordinates follow KLab Playground's TEXB/TIMG
# stream format. Packed OpenGL pixel words in the bitmap are little-endian.
_CHUNK_HEADER = struct.Struct(">4sI")
_MAX_PIXELS = 4096**2
_MAX_LINKS = 12


class MissingDecoder(ImportError):
    """An offline dependency required by the current KLab asset is missing."""


class PixelFormat(IntEnum):
    """Encoding of each pixel word."""

    RGB565 = 0
    RGBA5551 = 1
    RGBA4444 = 2
    BYTE = 3


@dataclass(frozen=True)
class Raster:
    """Row-major RGBA pixels returned to the preview encoder."""

    width: int
    height: int
    pixels: bytes

    def crop(self, rectangle: tuple[int, int, int, int]) -> "Raster":
        """Copy an axis-aligned sub-image from the atlas."""
        left, top, right, bottom = rectangle
        if not (0 <= left < right <= self.width and 0 <= top < bottom <= self.height):
            raise ValueError(f"Texture crop outside atlas: {rectangle}")
        stride = 4 * self.width
        pixels = b"".join(
            self.pixels[row * stride + left * 4 : row * stride + right * 4]
            for row in range(top, bottom)
        )
        return Raster(right - left, bottom - top, pixels)


@dataclass
class Reader:
    """Read sized, big-endian KLab container fields."""

    remaining: bytes

    def take(self, size: int) -> bytes:
        if size < 0 or size > len(self.remaining):
            raise ValueError("Truncated KLab image record")
        result = self.remaining[:size]
        self.remaining = self.remaining[size:]
        return result

    def number(self, size: int = 2) -> int:
        return int.from_bytes(self.take(size), "big")

    def resource_name(self, prefix: bytes) -> str:
        name = self.take(self.number())
        if not name.startswith(prefix):
            raise ValueError("Unexpected KLab resource name")
        return _asset_path(name[len(prefix) :].rstrip(b"\0"))


def _asset_path(name: bytes) -> str:
    return common.relative_path(name.decode("utf-8").removeprefix("external/"))


def decrypt(member_name: str, data: bytes) -> bytes:
    """Unwrap a KLab resource using the ZIP member basename."""
    if data.startswith((b"LINK", b"IMAG", b"TEXB")):
        return data
    try:
        honkypy = importlib.import_module("honkypy")
    except ImportError as error:
        raise MissingDecoder(
            "Install honkypy in the extractor's Python environment to decode SIF images"
        ) from error
    try:
        filename = PurePosixPath(member_name).name
        context, region = honkypy.decrypt_setup_probe(filename, data[:16])
        if getattr(context, "VERSION", None) == 3:
            prefix = getattr(honkypy, "NAME_PREFIX_" + region)
            tables = getattr(honkypy, "KEY_TABLES_" + region)
            context = honkypy.setup_v3(prefix, filename.encode("utf-8"), tables, data[:16], enforce_ns_v3=False)
        return bytes(context.decrypt_block(data[context.HEADER_SIZE :]))
    except (ValueError, honkypy.HonkyPyError) as error:
        raise ValueError(f"Could not decrypt KLab image {member_name}") from error


def _body(data: bytes) -> tuple[bytes, Reader]:
    reader = Reader(data)
    signature, size = _CHUNK_HEADER.unpack(reader.take(_CHUNK_HEADER.size))
    # Some versions include the outer header in the TEXB length.
    if signature == b"TEXB" and size == len(data):
        size -= _CHUNK_HEADER.size
    body = Reader(reader.take(size))
    if reader.remaining:
        raise ValueError("Unexpected data after KLab image container")
    return signature, body


def _pixel_layout(flags: int) -> tuple[PixelFormat, int, int]:
    channels = flags & 7
    pixel_format = PixelFormat((flags >> 6) & 3)
    if channels > 4:
        raise ValueError(f"Unsupported TEXB channel layout: {channels}")
    return (
        pixel_format,
        channels,
        max(channels, 1) if pixel_format == PixelFormat.BYTE else 2,
    )


def _packed_rgba(pixel_format: PixelFormat, pixels: bytes) -> bytes:
    # (bit offset, width) per RGBA channel. A zero width supplies opaque alpha.
    layouts = {
        PixelFormat.RGB565: ((11, 5), (5, 6), (0, 5), (0, 0)),
        PixelFormat.RGBA5551: ((11, 5), (6, 5), (1, 5), (0, 1)),
        PixelFormat.RGBA4444: ((12, 4), (8, 4), (4, 4), (0, 4)),
    }
    layout = layouts[pixel_format]
    rgba = bytearray()
    for (word,) in struct.iter_unpack("<H", pixels):
        for shift, bits in layout:
            mask = (1 << bits) - 1
            rgba.append(((word >> shift) & mask) * 255 // mask if mask else 255)
    return bytes(rgba)


def _byte_rgba(channels: int, pixels: bytes) -> bytes:
    if channels == 4:
        return pixels
    rgba = bytearray()
    for pixel in struct.iter_unpack(f"{max(channels, 1)}B", pixels):
        if channels == 0:
            rgba.extend((255, 255, 255, pixel[0]))
        elif channels in (1, 2):
            rgba.extend((pixel[0],) * 3 + (pixel[1] if channels == 2 else 255,))
        else:
            rgba.extend((*pixel, 255))
    return bytes(rgba)


def _bitmap(width: int, height: int, flags: int, reader: Reader) -> Raster:
    if not (width and height and width * height <= _MAX_PIXELS):
        raise ValueError(f"Invalid TEXB dimensions: {width}x{height}")
    pixel_format, channels, stride = _pixel_layout(flags)
    size = width * height * stride
    pixels = reader.remaining
    if flags & 8:
        codec = reader.number(4)
        if codec:
            raise ValueError(f"Unsupported TEXB GPU compression format: 0x{codec:04x}")
        decoder = zlib.decompressobj()
        pixels = decoder.decompress(reader.remaining, size + 1)
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError("Invalid or oversized TEXB zlib stream")
    if len(pixels) != size:
        raise ValueError("TEXB bitmap size does not match dimensions")
    if pixel_format == PixelFormat.BYTE:
        rgba = _byte_rgba(channels, pixels)
    else:
        rgba = _packed_rgba(pixel_format, pixels)
    return Raster(width, height, rgba)


@dataclass(frozen=True)
class Sprite:
    crop: tuple[int, int, int, int]
    logical_width: int
    logical_height: int
    left: int
    top: int


def _sub_image(reader: Reader, width: int, height: int) -> Sprite:
    tiles = reader.number()
    if tiles == 0xFFFF:
        for _ in range(reader.number()):
            reader.take(1)
            kind = reader.number(1)
            if kind in (0, 1):
                reader.take(4)
            elif kind == 2:
                reader.take(reader.number())
            else:
                raise ValueError(f"Unsupported TIMG attribute type: {kind}")
        tiles = reader.number()
    compact_uv = tiles == 0xFFFE
    if not compact_uv and tiles != 1:
        raise ValueError("Preview TIMG must define one sub-image")
    vertex_count = reader.number(1)
    index_count = reader.number(1)
    logical_width, logical_height, origin_x, origin_y = struct.unpack(">4H", reader.take(8))
    if not logical_width or not logical_height or logical_width * logical_height > _MAX_PIXELS:
        raise ValueError("Invalid TIMG logical dimensions")
    if vertex_count < 3 or index_count < 3:
        raise ValueError("Missing TIMG geometry")
    uv_size = 2 if compact_uv else 4
    denominator = 32768 if compact_uv else 65536
    horizontal, vertical, logical_x, logical_y = [], [], [], []
    for _ in range(vertex_count):
        x, y = struct.unpack(">ii", reader.take(8))
        logical_x.append(x / 65536)
        logical_y.append(y / 65536)
        horizontal.append(round(reader.number(uv_size) * width / denominator))
        vertical.append(round(reader.number(uv_size) * height / denominator))
    reader.take(index_count)
    crop = (min(horizontal), min(vertical), max(horizontal), max(vertical))
    left, top = round(min(logical_x)), round(min(logical_y))
    if round(max(logical_x) - min(logical_x)) != crop[2] - crop[0] or round(max(logical_y) - min(logical_y)) != crop[3] - crop[1]:
        raise ValueError("TIMG logical and texture geometry disagree")
    if left >= logical_width or top >= logical_height or left + crop[2] - crop[0] <= 0 or top + crop[3] - crop[1] <= 0:
        raise ValueError("TIMG sprite is outside its logical canvas")
    return Sprite(crop, logical_width, logical_height, left, top)


def _restore_canvas(atlas: Raster, sprite: Sprite) -> Raster:
    cropped = atlas.crop(sprite.crop)
    result = bytearray(sprite.logical_width * sprite.logical_height * 4)
    source_left, source_top = max(-sprite.left, 0), max(-sprite.top, 0)
    target_left, target_top = max(sprite.left, 0), max(sprite.top, 0)
    copy_width = min(cropped.width - source_left, sprite.logical_width - target_left)
    copy_height = min(cropped.height - source_top, sprite.logical_height - target_top)
    for row in range(copy_height):
        source = ((source_top + row) * cropped.width + source_left) * 4
        target = ((target_top + row) * sprite.logical_width + target_left) * 4
        result[target:target + copy_width * 4] = cropped.pixels[source:source + copy_width * 4]
    return Raster(sprite.logical_width, sprite.logical_height, bytes(result))


def _texture(
    reader: Reader,
    names: tuple[str, ...],
    explicit_crop: tuple[int, int, int, int] | None,
) -> Raster:
    reader.resource_name(b"T")
    width, height, flags = (reader.number() for _ in range(3))
    for _ in range(2):  # Total vertex and triangle-index counts.
        if reader.number() == 0xFFFF:
            reader.take(4)
    image_count = reader.number()
    if flags & 0x8000:
        reader.take(4)  # UV offset for extended vertex buffers.

    sub_images = {}
    for _ in range(image_count):
        tag = reader.take(4)
        size = reader.number()
        record = Reader(reader.take(reader.number(4) if size == 0xFFFF else size))
        if tag == b"TIMG":
            name = record.resource_name(b"I")
            if name in names or image_count == 1:
                sub_images[name] = _sub_image(record, width, height)
    sprite = next((sub_images[name] for name in names if name in sub_images), None)
    if sprite is None and image_count == 1 and len(sub_images) == 1:
        sprite = next(iter(sub_images.values()))
    if explicit_crop is None and sprite is None and image_count:
        raise ValueError("Image is missing from its TEXB atlas")
    raster = _bitmap(width, height, flags, reader)
    if explicit_crop is not None:
        return raster.crop(explicit_crop)
    return _restore_canvas(raster, sprite) if sprite is not None else raster


def _reference(
    body: Reader, signature: bytes
) -> tuple[str, tuple[int, int, int, int] | None]:
    path, separator, geometry = body.remaining.partition(b"\0")
    if not separator:
        raise ValueError("Unterminated KLab texture path")
    crop = None
    if geometry and signature == b"IMAG":
        # Standalone IMAG can provide a pixel crop after its atlas path.
        if len(geometry) != 8:
            raise ValueError("Invalid standalone IMAG crop")
        left, top, width, height = struct.unpack(">4H", geometry)
        crop = (left, top, left + width, top + height)
    elif geometry.strip(b"\0"):
        raise ValueError("Invalid KLab LINK padding")
    return _asset_path(path), crop


def decode_members(
    name: str, data: bytes, read_reference: Callable[[str], Iterable[bytes]]
) -> Raster:
    """Resolve LINK/IMAG members and decode the matching atlas sprite."""

    def visit(
        names: tuple[str, ...],
        data: bytes,
        crop: tuple[int, int, int, int] | None = None,
    ) -> Raster:
        if len(names) > _MAX_LINKS:
            raise ValueError("KLab texture reference chain is too long")
        signature, body = _body(data)
        if signature == b"TEXB":
            return _texture(body, names, crop)
        if signature not in (b"LINK", b"IMAG"):
            raise ValueError(f"Unsupported KLab image signature: {signature!r}")
        reference, new_crop = _reference(body, signature)
        if reference in names:
            raise ValueError(f"Cyclic KLab texture reference: {reference}")
        if crop is not None and new_crop is not None:
            raise ValueError("Multiple explicit crops in KLab image chain")
        failure = None
        for candidate in read_reference(reference):
            try:
                return visit((*names, reference), candidate, crop or new_crop)
            except (ValueError, zlib.error) as error:
                failure = error
        if failure is not None:
            raise failure
        raise ValueError(f"Missing KLab texture reference: {reference}")

    return visit((name,), data)
