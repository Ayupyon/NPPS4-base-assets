import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
import warnings
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from builder_fixtures import create_inputs
from scripts import build_resources_release, client_base, common
from scripts.songs import audio_index

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / 'build'
BUILD.mkdir(exist_ok=True)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=BUILD)
        self.root = Path(self.temporary.name)
        self.inputs = create_inputs(self.root)
        self.output = self.root / 'release'
        self.environment = patch.dict(os.environ, {'SOURCE_DATE_EPOCH': '1600000000'})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.addCleanup(self.temporary.cleanup)

    def build(self, output=None):
        return build_resources_release.build_release(release_tag='v59.4.0-resources', out_dir=output or self.output,
            source_commit_sha='test-commit', **self.inputs)

    def rechecksum(self):
        names = [path.name for path in self.output.iterdir() if path.name == 'manifest.json' or path.suffix == '.zip']
        client_base.write_checksums(self.output, names)

    def update_record(self, module):
        path = self.output / 'manifest.json'
        manifest = json.loads(path.read_bytes())
        bundle = self.output / manifest['modules'][module]['bundle']
        manifest['modules'][module]['sha256'] = common.checksum(bundle)
        manifest['modules'][module]['size'] = bundle.stat().st_size
        path.write_bytes(common.json_bytes(manifest))
        self.rechecksum()

    def test_reproducible_release_and_validation(self):
        manifest = self.build()
        self.assertTrue(manifest['modules']['previews']['shards'])
        self.assertEqual(build_resources_release.verify_resources_release(self.output, expected_tag='v59.4.0-resources'), manifest)
        second = self.root / 'release2'
        self.build(second)
        self.assertEqual({p.name: p.read_bytes() for p in self.output.iterdir()}, {p.name: p.read_bytes() for p in second.iterdir()})

    def test_missing_bundles_shards_and_tampering(self):
        manifest = self.build()
        bundle = self.output / 'items-bundle.zip'
        original = bundle.read_bytes()
        bundle.unlink()
        with self.assertRaisesRegex(ValueError, 'bundle'):
            build_resources_release.verify_resources_release(self.output)
        bundle.write_bytes(original)
        shard = self.output / manifest['modules']['previews']['shards'][0]['bundle']
        data = shard.read_bytes()
        shard.unlink()
        with self.assertRaisesRegex(ValueError, 'shard'):
            build_resources_release.verify_resources_release(self.output)
        shard.write_bytes(data)
        bundle.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, 'digest'):
            build_resources_release.verify_resources_release(self.output)
        bundle.write_bytes(original)
        (self.output / 'SHA256SUMS').write_text('0' * 64 + '  manifest.json\n')
        with self.assertRaisesRegex(ValueError, 'Checksum'):
            build_resources_release.verify_resources_release(self.output)
        self.rechecksum()
        path = self.output / 'manifest.json'
        altered = json.loads(path.read_bytes())
        altered['modules']['items']['sha256'] = '0' * 64
        path.write_bytes(common.json_bytes(altered))
        self.rechecksum()
        with self.assertRaisesRegex(ValueError, 'digest'):
            build_resources_release.verify_resources_release(self.output)

    def test_sqlite_corruption_rejected_after_digests_are_updated(self):
        self.build()
        path = self.output / 'units-bundle.zip'
        with zipfile.ZipFile(path) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        files['unit_catalog.sqlite'] = b'this is not sqlite'
        common.write_zip(path, files)
        self.update_record('units')
        with self.assertRaisesRegex(ValueError, 'SQLite'):
            build_resources_release.verify_resources_release(self.output)

    def test_extraction_wiring_uses_generated_audio_index(self):
        def extract(arguments):
            self.assertEqual(arguments.unit_db, self.inputs['unit_db'])
            self.assertEqual(arguments.relationships, self.inputs['metadata_dir'] / 'units/relationships.json')
            shutil.copytree(self.inputs['previews_dir'], arguments.out_dir)
            shutil.copyfile(self.inputs['audio_index'], arguments.audio_index_out)

        inputs = dict(self.inputs)
        inputs['previews_dir'] = None
        inputs['audio_index'] = None
        with patch.object(build_resources_release.extract_official, 'extract', side_effect=extract):
            build_resources_release.build_release(release_tag='v59.4.0-resources', out_dir=self.output,
                extract_previews=True, **inputs)
        with zipfile.ZipFile(self.output / 'songs-bundle.zip') as archive:
            self.assertIn('official_audio_index.json', archive.namelist())
        build_resources_release.verify_resources_release(self.output)

    def test_missing_beatmaps_stop_release_before_extraction(self):
        with closing(sqlite3.connect(self.inputs['live_db'])) as database, database:
            database.execute("UPDATE live_setting_m SET notes_setting_asset='missing.json'")
        inputs = dict(self.inputs)
        inputs['previews_dir'] = None
        with patch.object(build_resources_release.extract_official, 'extract') as extract:
            with self.assertRaisesRegex(ValueError, 'Missing referenced beatmaps'):
                build_resources_release.build_release(release_tag='v59.4.0-resources', out_dir=self.output,
                    extract_previews=True, **inputs)
            extract.assert_not_called()

    def test_extraction_output_must_cover_official_previews(self):
        def extract(arguments):
            shutil.copytree(self.inputs['previews_dir'], arguments.out_dir)
            index = arguments.out_dir / 'index.json'
            entries = json.loads(index.read_bytes())
            del entries['units/official/3/pair.png']
            index.write_bytes(common.json_bytes(entries))
            shutil.copyfile(self.inputs['audio_index'], arguments.audio_index_out)

        inputs = dict(self.inputs)
        inputs['previews_dir'] = None
        inputs['audio_index'] = None
        with patch.object(build_resources_release.extract_official, 'extract', side_effect=extract):
            with self.assertRaisesRegex(ValueError, 'units/official/3/pair.png'):
                build_resources_release.build_release(release_tag='v59.4.0-resources', out_dir=self.output,
                    extract_previews=True, **inputs)

    def test_build_requires_complete_official_previews(self):
        index_path = self.inputs['previews_dir'] / 'index.json'
        original = json.loads(index_path.read_bytes())
        required = ('units/official/2/normal.png', 'units/official/3/pair_rank_max.png',
                    'frames/ev_01.png', 'en/assets/image/item.png', 'assets/image/cover.png')
        for number, name in enumerate(required):
            with self.subTest(name=name):
                entries = dict(original)
                del entries[name]
                index_path.write_bytes(common.json_bytes(entries))
                with self.assertRaisesRegex(ValueError, 'Missing required official previews') as caught:
                    self.build(self.root / f'incomplete-{number}')
                self.assertIn(name, str(caught.exception))
        index_path.write_bytes(common.json_bytes(original))
        self.build()
        # Identical rank-two cards have no normal preview; distinct cards need one.
        manifest = build_resources_release.verify_resources_release(self.output)
        self.assertEqual(manifest['release_tag'], 'v59.4.0-resources')

    def test_verify_rejects_missing_preview_even_after_checksums_are_updated(self):
        self.build()
        path = self.output / 'previews-bundle.zip'
        with zipfile.ZipFile(path) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        preview = json.loads(files['manifest.json'])
        del preview['items']['units/official/2/normal.png']
        files['manifest.json'] = common.json_bytes(preview)
        common.write_zip(path, files)
        self.update_record('previews')
        with self.assertRaisesRegex(ValueError, 'Missing required official previews'):
            build_resources_release.verify_resources_release(self.output)

    def test_rank_two_avatar_alias_is_verified(self):
        other = self.inputs['previews_dir'] / 'other.png'
        from PIL import Image
        Image.new('RGB', (16, 16), (255, 0, 0)).save(other)
        index = self.inputs['previews_dir'] / 'index.json'
        original = json.loads(index.read_bytes())
        for role in ('avatar', 'avatar_normal'):
            with self.subTest(role=role):
                entries = dict(original)
                entries[f'units/official/2/{role}.png'] = 'other.png'
                index.write_bytes(common.json_bytes(entries))
                with self.assertRaisesRegex(ValueError, 'avatar aliases differ'):
                    self.build()

    def test_missing_and_invalid_audio_index_is_rejected(self):
        original = self.inputs['audio_index']
        self.inputs['audio_index'] = None
        with self.assertRaisesRegex(ValueError, 'audio index is required'):
            self.build()
        self.inputs['audio_index'] = original
        audio = json.loads(original.read_bytes())
        entry = audio['entries']['assets/sound/music/fixture.mp3']
        entry['local_header_offset'] = -1
        original.write_bytes(common.json_bytes(audio))
        with self.assertRaisesRegex(ValueError, 'local_header_offset'):
            self.build()
        entry['local_header_offset'] = 0
        entry['member'] = 'assets/sound/music/other.mp3'
        original.write_bytes(common.json_bytes(audio))
        with self.assertRaisesRegex(ValueError, 'member path differs'):
            self.build()
        audio['entries'].clear()
        original.write_bytes(common.json_bytes(audio))
        with self.assertRaisesRegex(ValueError, 'Missing official audio index entries'):
            self.build()

    def test_audio_coverage_allows_only_the_known_common_asset(self):
        index = {'schema_version': 1, 'base_url': 'https://fixture.invalid', 'entries': {}}
        with closing(sqlite3.connect(self.inputs['live_db'])) as database, database:
            with self.assertRaisesRegex(ValueError, 'fixture.mp3'):
                audio_index.validate(index, database)
            database.execute("UPDATE live_track_m SET sound_asset='assets/sound/music/m_001.mp3'")
            audio_index.validate(index, database)

    def test_local_reference_audio_index_when_available(self):
        workspace = ROOT.parent
        reference = workspace / 'static-resources/songs/global/official_audio_index.json'
        native = workspace / 'server/data/db/59.4/live.db_'
        if not reference.is_file() or not native.is_file():
            self.skipTest('Local official audio index fixture unavailable')
        with closing(common.open_read_only(native)) as database:
            index = audio_index.load(reference, database)
            self.assertEqual(len(index['entries']), 400)
            self.assertNotIn('assets/sound/music/m_001.mp3', index['entries'])

    def test_ci_grants_only_read_access_to_contents(self):
        workflow = (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8')
        self.assertIn('permissions: { contents: read }', workflow)

    def test_required_module_files_are_checked_after_rehash(self):
        self.build()
        required = {
            'units': ('unit.db_', 'unit_catalog.sqlite', 'editor-rules.json', 'custom-rules.json', 'catalog_meta.json', 'assets_manifest.json'),
            'items': ('item.db_', 'catalog_meta.json', 'assets_manifest.json'),
            'songs': ('live.db_', 'catalog_meta.json', 'assets_manifest.json', 'official_audio_index.json', 'beatmaps/Live_0001.json'),
            'events': ('event_catalog.sqlite', 'config.json', 'presets/marathon/default.json', 'rewards/marathon.json',
                       'shared/score_match_scoring.json', 'schedule.json', 'installed.json', 'event_home.json',
                       'event_presentation.json', 'score_match_presentation.json'),
            'previews': ('manifest.json', 'module.json'),
        }
        for module, members in required.items():
            path = self.output / f'{module}-bundle.zip'
            original = path.read_bytes()
            with zipfile.ZipFile(path) as archive:
                content = {name: archive.read(name) for name in archive.namelist()}
            for member in members:
                with self.subTest(module=module, member=member):
                    changed = dict(content)
                    del changed[member]
                    common.write_zip(path, changed)
                    self.update_record(module)
                    with self.assertRaises(ValueError):
                        build_resources_release.verify_resources_release(self.output)
                    path.write_bytes(original)
                    self.update_record(module)

    def test_invalid_module_json_and_audio_are_checked_after_rehash(self):
        self.build()
        invalid = {
            'units': ('editor-rules.json', lambda value: value.update(schema_version=7)),
            'items': ('catalog_meta.json', lambda value: value.update(documents=[])),
            'songs': ('official_audio_index.json', lambda value: value['entries']['assets/sound/music/fixture.mp3'].update(crc32=-1)),
            'events': ('schedule.json', lambda value: value.update(events={})),
        }
        for module, (member, change) in invalid.items():
            with self.subTest(module=module):
                path = self.output / f'{module}-bundle.zip'
                original = path.read_bytes()
                with zipfile.ZipFile(path) as archive:
                    content = {name: archive.read(name) for name in archive.namelist()}
                value = json.loads(content[member])
                change(value)
                content[member] = common.json_bytes(value)
                common.write_zip(path, content)
                self.update_record(module)
                with self.assertRaises(ValueError):
                    build_resources_release.verify_resources_release(self.output)
                path.write_bytes(original)
                self.update_record(module)

    def test_catalog_schema_is_checked_after_rehash(self):
        self.build()
        path = self.output / 'events-bundle.zip'
        with zipfile.ZipFile(path) as archive:
            content = {name: archive.read(name) for name in archive.namelist()}
        with closing(sqlite3.connect(':memory:')) as database:
            database.deserialize(content['event_catalog.sqlite'])
            database.execute('CREATE TABLE unexpected (value TEXT)')
            content['event_catalog.sqlite'] = database.serialize()
        common.write_zip(path, content)
        self.update_record('events')
        with self.assertRaisesRegex(ValueError, 'unexpected SQLite tables'):
            build_resources_release.verify_resources_release(self.output)

    def test_declared_missing_beatmaps_are_consistent_with_bundle(self):
        with closing(sqlite3.connect(self.inputs['live_db'])) as database, database:
            database.execute("UPDATE live_setting_m SET notes_setting_asset='absent.json'")
        build_resources_release.build_release(release_tag='v59.4.0-resources', out_dir=self.output,
            allow_missing_beatmaps=True, **self.inputs)
        build_resources_release.verify_resources_release(self.output)

    def test_symlinks_escaping_preview_and_beatmap_roots_fail(self):
        outside = self.root / 'outside.png'
        outside.write_bytes(b'not used')
        link = self.inputs['previews_dir'] / 'leak.png'
        link.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'escapes root'):
            self.build()
        link.unlink()
        link = self.inputs['beatmaps_dir'] / 'leak.json'
        link.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'escapes root'):
            self.build()
        link.unlink()
        link = self.inputs['metadata_dir'] / 'events/shared/leak.json'
        link.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'escapes root'):
            self.build()

    def test_release_and_client_directories_reject_escaping_symlinks(self):
        self.build()
        outside = self.root / 'external-items.zip'
        bundle = self.output / 'items-bundle.zip'
        outside.write_bytes(bundle.read_bytes())
        bundle.unlink()
        bundle.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'escapes root'):
            build_resources_release.verify_resources_release(self.output)
        archives = self.root / 'client-archives'
        archives.mkdir()
        for name in client_base.ARCHIVES:
            common.write_zip(archives / name, {'file': b'fixture'})
        target = archives / client_base.ARCHIVES[0]
        outside_archive = self.root / 'external-client.zip'
        outside_archive.write_bytes(target.read_bytes())
        target.unlink()
        target.symlink_to(outside_archive)
        with self.assertRaisesRegex(ValueError, 'escapes root'):
            client_base.package(archives, self.root / 'client-output')
        with self.assertRaisesRegex(ValueError, 'escapes root'):
            client_base.verify(archives)

    def test_client_archives_reject_unsafe_members_during_package_and_verify(self):
        scenarios = [
            ([('../escape', 0)], False), ([('/absolute', 0)], False), ([('C:/file', 0)], False),
            ([('folder\\file', 0)], False), ([('file#name', 0)], True),
            ([('link', stat.S_IFLNK)], False), ([('fifo', stat.S_IFIFO)], False),
            ([('socket', stat.S_IFSOCK)], False), ([('device', stat.S_IFCHR)], False),
            ([('same', 0), ('same', 0)], False), ([('folder//file', 0), ('folder/file', 0)], False),
            ([('file', 0), ('file/child', 0)], False),
        ]
        for number, (members, add_nul) in enumerate(scenarios):
            with self.subTest(members=members):
                source = self.root / f'bad-{number}'
                source.mkdir()
                for name in client_base.ARCHIVES:
                    common.write_zip(source / name, {'ok': b'fixture'})
                path = source / client_base.ARCHIVES[0]
                with warnings.catch_warnings(), zipfile.ZipFile(path, 'w') as archive:
                    warnings.simplefilter('ignore', UserWarning)
                    for name, mode in members:
                        entry = zipfile.ZipInfo(name)
                        entry.create_system = 3
                        entry.external_attr = (mode | 0o644) << 16
                        archive.writestr(entry, b'fixture')
                if add_nul:
                    path.write_bytes(path.read_bytes().replace(b'file#name', b'file\x00name'))
                with self.assertRaises(ValueError):
                    client_base.package(source, self.root / f'out-{number}')
                client_base.write_checksums(source, client_base.ARCHIVES)
                with self.assertRaises(ValueError):
                    client_base.verify(source)

    def test_client_base_package_and_invalid_releases(self):
        source, output = self.root / 'archives', self.root / 'client-release'
        source.mkdir()
        for name in client_base.ARCHIVES:
            common.write_zip(source / name, {'fixture.txt': b'test'})
        client_base.package(source, output)
        client_base.verify(output)
        missing = output / client_base.ARCHIVES[0]
        data = missing.read_bytes()
        missing.unlink()
        with self.assertRaisesRegex(ValueError, 'Missing archive'):
            client_base.verify(output)
        missing.write_bytes(b'not a zip')
        with self.assertRaisesRegex(ValueError, 'corrupt ZIP'):
            client_base.verify(output)
        missing.write_bytes(data)
        sums = output / 'SHA256SUMS'
        lines = sums.read_text().splitlines()
        lines[0] = '0' * 64 + lines[0][64:]
        sums.write_text('\n'.join(lines) + '\n')
        with self.assertRaisesRegex(ValueError, 'Checksum mismatch'):
            client_base.verify(output)
        client_base.write_checksums(output, client_base.ARCHIVES)
        (output / 'unexpected.zip').write_bytes(b'corrupt')
        with self.assertRaisesRegex(ValueError, 'Unexpected ZIP'):
            client_base.verify(output)

    def test_cli_smoke(self):
        command = [sys.executable, 'scripts/build_resources_release.py', '--release-tag', 'v59.4.0-resources', '--out-dir', str(self.output)]
        for name, value in self.inputs.items():
            command.extend(['--' + name.replace('_', '-'), str(value)])
        subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True)
        subprocess.run([sys.executable, 'scripts/build_resources_release.py', '--verify-only', str(self.output)], cwd=ROOT, check=True, capture_output=True, text=True)
        archives = self.root / 'archives'
        archives.mkdir()
        for name in client_base.ARCHIVES:
            common.write_zip(archives / name, {'fixture.txt': b'test'})
        client_out = self.root / 'client-out'
        subprocess.run([sys.executable, 'scripts/client_base.py', '--package', '--input-dir', str(archives), '--out-dir', str(client_out)], cwd=ROOT, check=True, capture_output=True, text=True)
        subprocess.run([sys.executable, 'scripts/client_base.py', '--verify', str(client_out)], cwd=ROOT, check=True, capture_output=True, text=True)

if __name__ == '__main__':
    unittest.main()
