import struct
import unittest
from unittest.mock import patch
import zipfile
import zlib
from pathlib import Path

from scripts.previews import klab_images as decoder
from scripts.previews.extract_official import ImageSources

ROOT = Path(__file__).resolve().parents[1]


def container(signature, body):
    return signature + struct.pack('>I', len(body)) + body


def resource(prefix, name):
    value = prefix + name.encode() + b'\0'
    return struct.pack('>H', len(value)) + value


def synthetic_texture(compact=False, attributes=False, compressed=False, flags=None, pixels=None):
    atlas_width, atlas_height = 4, 4
    coords = [(2, 1, 1, 1), (4, 1, 3, 1), (4, 4, 3, 4), (2, 4, 1, 4)]
    tile = 0xfffe if compact else 1
    prefix = struct.pack('>H', tile)
    if attributes:
        prefix = struct.pack('>HHBBH', 0xffff, 1, 7, 2, 3) + b'abc' + prefix
    geometry = prefix + struct.pack('>BB4H', 4, 6, 6, 6, 0, 0)
    for x, y, u, v in coords:
        geometry += struct.pack('>ii', x * 65536, y * 65536)
        geometry += struct.pack('>HH' if compact else '>II', u * (32768 if compact else 65536) // atlas_width, v * (32768 if compact else 65536) // atlas_height)
    geometry += bytes((0, 1, 2, 0, 2, 3))
    record = resource(b'I', 'sample.png.imag') + geometry
    if flags is None:
        flags = 3 * 64 + 4
    if pixels is None:
        pixels = b''.join(bytes((x * 50, y * 50, 17, 255)) for y in range(4) for x in range(4))
    if compressed:
        flags |= 8
        pixels = b'\0\0\0\0' + zlib.compress(pixels)
    header = resource(b'T', 'atlas') + struct.pack('>6H', atlas_width, atlas_height, flags, 4, 6, 1)
    return container(b'TEXB', header + b'TIMG' + struct.pack('>H', len(record)) + record + pixels)


class TextureTests(unittest.TestCase):
    def raster(self, data):
        return decoder.decode_members('sample.png.imag', data, lambda _: ())

    def test_trimmed_standard_compact_attributes_and_zlib(self):
        pixels = b''.join(bytes((x * 50, y * 50, 17, 255)) for y in range(4) for x in range(4))
        for compact in (False, True):
            for attributes in (False, True):
                with self.subTest(compact=compact, attributes=attributes):
                    raster = self.raster(synthetic_texture(compact, attributes, True, pixels=pixels))
                    self.assertEqual((raster.width, raster.height), (6, 6))
                    self.assertEqual(raster.pixels[:4], b'\0' * 4)
                    self.assertEqual(raster.pixels[(1 * 6 + 2) * 4:(1 * 6 + 3) * 4], bytes((50, 50, 17, 255)))
                    self.assertEqual(raster.pixels[(3 * 6 + 3) * 4:(3 * 6 + 4) * 4], bytes((100, 150, 17, 255)))

    def test_packed_and_byte_pixels(self):
        for flags, packed, expected in ((0, b'\x00\xf8', (255, 0, 0, 255)), (64, b'\x01\xf8', (255, 0, 0, 255)), (128, b'\x0f\xf0', (255, 0, 0, 255)), (192, b'\x7f', (255, 255, 255, 127))):
            raster = self.raster(synthetic_texture(flags=flags, pixels=packed * 16))
            index = (1 * 6 + 2) * 4
            self.assertEqual(tuple(raster.pixels[index:index + 4]), expected)

    def test_link_chains(self):
        image = synthetic_texture(pixels=b'\xff\x00\x00\xff' * 16)
        link = container(b'LINK', b'next.imag\0')
        middle = container(b'LINK', b'final.texb\0')
        values = {'next.imag': [middle], 'final.texb': [image]}
        raster = decoder.decode_members('sample.png.imag', link, lambda path: values.get(path, ()))
        self.assertEqual((raster.width, raster.height), (6, 6))
        with self.assertRaisesRegex(ValueError, 'Cyclic'):
            decoder.decode_members('loop', container(b'LINK', b'loop\0'), lambda _: ())

    def test_imag_explicit_crop(self):
        image = synthetic_texture(pixels=b'\x7f\x20\x10\xff' * 16)
        reference = container(b'IMAG', b'atlas.texb\0' + struct.pack('>4H', 1, 1, 2, 2))
        raster = decoder.decode_members('sample.png.imag', reference, lambda path: [image])
        self.assertEqual((raster.width, raster.height), (2, 2))
        self.assertEqual(raster.pixels[:4], b'\x7f\x20\x10\xff')

    def test_honokamiku_v3_compatibility_fallback(self):
        from types import SimpleNamespace
        class Context:
            HEADER_SIZE = 16
            VERSION = 3
            def decrypt_block(self, data): return b'decoded:' + data
        setup_calls = []
        def setup(*args, **kwargs):
            setup_calls.append((args, kwargs))
            return Context()
        module = SimpleNamespace(decrypt_setup_probe=lambda name, header: (Context(), 'JP'),
                                 NAME_PREFIX_JP=b'jp', KEY_TABLES_JP=(1,), setup_v3=setup,
                                 HonkyPyError=ValueError)
        with patch.object(decoder.importlib, 'import_module', return_value=module):
            self.assertEqual(decoder.decrypt('folder/test.texb', b'x' * 16 + b'payload'), b'decoded:payload')
        self.assertEqual(setup_calls[0][1], {'enforce_ns_v3': False})

    def test_rejects_truncated_and_malformed(self):
        image = synthetic_texture(pixels=b'\xff' * 64)
        for data in (b'', image[:-1], b'NOPE\0\0\0\0', container(b'LINK', b'no-terminator')):
            with self.subTest(size=len(data)), self.assertRaises(ValueError):
                self.raster(data)

    def test_real_local_textures(self):
        archive = ROOT.parent / 'tmp/assets/common-assets.zip'
        if not archive.is_file():
            self.skipTest('Local common-assets.zip unavailable')
        class Offline:
            base_url = 'https://unused.invalid'
        source = ImageSources(Offline(), {}, {}, archive)
        try:
            for path, expected in (
                ('assets/image/units/u_normal_navi_11011001.png', (1024, 1024)),
                ('assets/image/units/u_normal_icon_11011001.png', (128, 128)),
                ('assets/image/cards/frame/f_N_1.png', (512, 720)),
                ('assets/image/cards/background/b_smile_N_001.png', (512, 720)),
                ('assets/image/cards/star/s_001.png', (512, 720)),
            ):
                with self.subTest(path=path):
                    self.assertEqual(source.image(path).size, expected)
        finally:
            source.close()
