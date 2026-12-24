import io
import json
import os
import random
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from scripts import common
from scripts.previews import build_previews, pipeline, validate_previews
from scripts.previews.progress import Progress

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / 'build'
BUILD.mkdir(exist_ok=True)


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=BUILD)
        self.root = Path(self.temporary.name)
        self.sources = {}
        for number in range(3):
            rng = random.Random(number)
            image = Image.frombytes('RGB', (270, 220), rng.randbytes(270 * 220 * 3))
            path = self.root / f'{number}.png'
            image.save(path)
            self.sources[f'assets/image/{number}.png'] = path
        self.sources['units/official/1767/avatar_normal.png'] = self.sources['assets/image/0.png']
        self.sources['units/official/1767/avatar_rank_max.png'] = self.sources['assets/image/0.png']
        writer = pipeline.PreviewWriter(self.root / 'measure')
        for path in self.sources.values(): writer.image(path)
        self.limit = max(path.stat().st_size + 76 + len(name.encode()) * 2 + 22 for name, path in writer.files.items())
        self.output = self.root / 'out'

    def tearDown(self):
        self.temporary.cleanup()

    def build(self):
        with patch.dict(os.environ, {'SOURCE_DATE_EPOCH': '1600000000'}):
            return build_previews.build(self.sources, self.output, self.limit)

    def test_variants_sharding_aliases_and_reproducibility(self):
        manifest = self.build()
        self.assertGreater(len(manifest['shards']), 1)
        self.assertTrue(all(shard['size'] <= self.limit for shard in manifest['shards']))
        self.assertEqual(manifest['items']['units/official/1767/avatar_normal.png'], manifest['items']['units/official/1767/avatar_rank_max.png'])
        self.assertEqual(validate_previews.validate(self.output), manifest)
        checksums = {path.name: common.checksum(path) for path in self.output.glob('*.zip')}
        self.build()
        self.assertEqual(checksums, {path.name: common.checksum(path) for path in self.output.glob('*.zip')})
        with zipfile.ZipFile(self.output / 'previews-bundle.zip') as archive:
            self.assertEqual(set(archive.namelist()), {'manifest.json', 'module.json'})
            self.assertEqual(json.loads(archive.read('module.json'))['base_client_version'], '59.4')
            self.assertEqual(archive.infolist()[0].date_time[:3], (2020, 9, 13))

    def test_missing_and_tampered_shards_fail(self):
        manifest = self.build()
        shard = self.output / manifest['shards'][0]['bundle']
        original = shard.read_bytes()
        shard.unlink()
        with self.assertRaisesRegex(ValueError, 'Missing shard'):
            validate_previews.validate(self.output)
        shard.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, 'checksum'):
            validate_previews.validate(self.output)

    def test_shard_crc_is_checked_after_archive_digest(self):
        manifest = self.build()
        record = manifest['shards'][0]
        shard = self.output / record['bundle']
        with zipfile.ZipFile(shard) as archive:
            info = archive.infolist()[0]
            offset = info.header_offset + 30 + len(info.filename.encode('utf-8')) + len(info.extra)
        data = bytearray(shard.read_bytes())
        data[offset] ^= 1
        shard.write_bytes(data)
        record['sha256'] = common.checksum(shard)
        bundle = self.output / 'previews-bundle.zip'
        with zipfile.ZipFile(bundle) as archive:
            module = archive.read('module.json')
        common.write_zip(bundle, {'manifest.json': common.json_bytes(manifest), 'module.json': module})
        with self.assertRaisesRegex(ValueError, 'CRC'):
            validate_previews.validate(self.output)

    def test_invalid_magic_and_dimensions_fail(self):
        with self.assertRaisesRegex(ValueError, 'magic'):
            data = b'x' * 20
            digest = common.sha256_bytes(data)
            validate_previews.verify_blob(f'images/{digest[:2]}/{digest}.webp', data, {'sha256': digest, 'size': len(data), 'content_type': 'image/webp'})
        image = Image.new('RGB', (10, 10))
        stream = io.BytesIO(); image.save(stream, format='WEBP')
        data = stream.getvalue(); digest = common.sha256_bytes(data)
        with self.assertRaisesRegex(ValueError, 'dimensions'):
            validate_previews.verify_blob(f'images/{digest[:2]}/{digest}.webp', data, {'sha256': digest, 'size': len(data), 'content_type': 'image/webp', 'width': 11, 'height': 10})

    def test_empty_items_and_shards_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'sources must not be empty'):
            build_previews.build({}, self.output)
        manifest = self.build()
        bundle = self.output / 'previews-bundle.zip'
        with zipfile.ZipFile(bundle) as archive:
            module = archive.read('module.json')
        empty = dict(manifest, items={}, shards=[])
        common.write_zip(bundle, {'manifest.json': common.json_bytes(empty), 'module.json': module})
        with self.assertRaisesRegex(ValueError, 'items must not be empty'):
            validate_previews.validate(self.output)
        empty = dict(manifest, shards=[])
        common.write_zip(bundle, {'manifest.json': common.json_bytes(empty), 'module.json': module})
        with self.assertRaisesRegex(ValueError, 'shard list must not be empty'):
            validate_previews.validate(self.output)

    def test_rebuild_prunes_obsolete_shards_only_after_success(self):
        original = self.build()
        self.assertGreater(len(original['shards']), 1)
        before = {path.name: path.read_bytes() for path in self.output.glob('*.zip')}
        with self.assertRaises(FileNotFoundError):
            build_previews.build({'bad.png': self.root / 'missing.png'}, self.output)
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.output.glob('*.zip')})
        rebuilt = build_previews.build({'one.png': next(iter(self.sources.values()))}, self.output)
        self.assertEqual(len(rebuilt['shards']), 1)
        self.assertEqual({path.name for path in self.output.glob('previews-shard-*.zip')}, {'previews-shard-001.zip'})
        self.assertEqual(validate_previews.validate(self.output), rebuilt)

    def test_progress_reports_only_large_jobs_and_flushes(self):
        source = next(iter(self.sources.values()))
        with patch('builtins.print') as output:
            small = {f'assets/image/{number}.png': source for number in range(499)}
            build_previews.build(small, self.root / 'small')
            output.assert_not_called()
            large = {f'assets/image/{number}.png': source for number in range(501)}
            build_previews.build(large, self.root / 'large')
            self.assertEqual([call.args[0] for call in output.call_args_list],
                             ['Encoding previews: 0/501', 'Encoding previews: 501/501'])
            self.assertTrue(all(call.kwargs == {'flush': True} for call in output.call_args_list))
        with patch('builtins.print') as output:
            progress = Progress('Rendering units', 2001)
            for completed in (1, 999, 1000, 2000, 2001):
                progress.update(completed)
            self.assertEqual([call.args[0] for call in output.call_args_list],
                ['Rendering units: 0/2001', 'Rendering units: 1000/2001',
                 'Rendering units: 2000/2001', 'Rendering units: 2001/2001'])
