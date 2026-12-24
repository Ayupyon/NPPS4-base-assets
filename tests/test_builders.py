import json
import os
import sqlite3
import tempfile
import unittest
import shutil
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from builder_fixtures import create_inputs
from scripts import common
from scripts.events import build_events
from scripts.items import build_items
from scripts.previews import coverage, unit_compositor
from scripts.songs import build_songs
from scripts.units import build_units

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / 'build'
BUILD.mkdir(exist_ok=True)


class BuilderTests(unittest.TestCase):
    def test_synthetic_builders_reproducible_and_queryable(self):
        with tempfile.TemporaryDirectory(dir=BUILD) as temporary, patch.dict(os.environ, {'SOURCE_DATE_EPOCH': '1600000000'}):
            root = Path(temporary)
            data = create_inputs(root)
            outputs = [root / 'first', root / 'second']
            for output in outputs:
                build_units.build(output, data['unit_db'], data['metadata_dir'] / 'units')
                build_items.build(output, data['item_db'])
                build_songs.build(output, data['live_db'], data['beatmaps_dir'], data['live_overlay'])
                build_events.build(output, data['metadata_dir'] / 'events')
            for name in ('units', 'items', 'songs', 'events'):
                self.assertEqual((outputs[0] / f'{name}-bundle.zip').read_bytes(), (outputs[1] / f'{name}-bundle.zip').read_bytes())
            self.assertEqual(common.verify_databases(data['unit_db'], outputs[0] / 'units/unit.db_'), [])
            self.assertEqual(common.verify_databases(data['item_db'], outputs[0] / 'items/item.db_'), [])
            build_songs.build(root / 'verified', data['live_db'], data['beatmaps_dir'], data['live_overlay'],
                verify_against_db=outputs[0] / 'songs/live.db_')
            with closing(sqlite3.connect(outputs[0] / 'songs/live.db_')) as database:
                self.assertEqual(database.execute('select * from live_goal_reward_m').fetchall(), [(2, 43)])
                self.assertEqual(database.execute('pragma integrity_check').fetchone(), ('ok',))
                build_songs.apply_overlay(database, json.loads(data['live_overlay'].read_bytes()))
            with closing(sqlite3.connect(outputs[0] / 'units/unit_catalog.sqlite')) as database:
                self.assertEqual(database.execute('select unit_id from units order by unit_id').fetchall(), [(1,), (2,), (3,)])
                self.assertIn('growth', dict(database.execute('select * from catalog_documents')))
            with (closing(common.open_read_only(data['unit_db'])) as native_units,
                  closing(common.open_read_only(data['item_db'])) as native_items,
                  closing(common.open_read_only(data['live_db'])) as native_songs,
                  closing(common.open_read_only(outputs[0] / 'units/unit_catalog.sqlite')) as catalog):
                required, rank_two = coverage.required_paths(native_units, native_items, native_songs, catalog)
            fixture_index = json.loads((data['previews_dir'] / 'index.json').read_bytes())
            self.assertEqual(required, set(fixture_index))
            self.assertEqual(rank_two, {2, 3})
            self.assertIn('units/official/2/normal.png', required)
            self.assertNotIn('units/official/3/normal.png', required)
            self.assertNotIn('assets/image/cards/name/n_001.png', required)
            self.assertFalse(required.intersection(unit_compositor.background_paths()))
            self.assertFalse(required.intersection(unit_compositor.frame_preview_paths().values()))
            with closing(sqlite3.connect(outputs[0] / 'events/event_catalog.sqlite')) as database:
                self.assertEqual(database.execute('select count(*) from events').fetchone()[0], 0)
                self.assertEqual(database.execute('select count(*) from presets').fetchone()[0], 5)
                self.assertGreater(database.execute('select count(*) from templates').fetchone()[0], 0)
                self.assertEqual(database.execute('select count(*) from reward_references').fetchone()[0], 7)
                self.assertEqual(database.execute("select count(*) from catalog_meta where key like 'shared:%'").fetchone()[0], 3)
            self.assertEqual(json.loads((outputs[0] / 'items/catalog_meta.json').read_bytes())['documents']['general']['1']['buff']['amount'], 3)
            self.assertTrue((outputs[0] / 'songs/beatmaps/extra.json').exists())

    def test_local_official_parity_when_available(self):
        workspace = ROOT.parent
        unit = workspace / 'server/data/db/59.4/unit.db_'
        item = workspace / 'server/data/db/59.4/item.db_'
        live = workspace / 'server/data/db/59.4/live.db_'
        overlay = workspace / 'server/resources/master-overlays/live-59.4.json'
        beatmaps = workspace / 'server/resources/beatmaps'
        reference = workspace / 'static-resources/units'
        if not all(path.exists() for path in (unit, item, live, overlay, beatmaps, reference / 'editor-rules.json', reference / 'custom-rules.json', reference / 'catalog/catalog.json', workspace / 'static-resources/scripts/songs/extract_from_server.py')):
            self.skipTest('Local official reference fixtures unavailable')
        with tempfile.TemporaryDirectory(dir=BUILD) as temporary:
            output = Path(temporary)
            build_units.build(output, unit, ROOT / 'metadata/units')
            build_items.build(output, item)
            build_songs.build(output, live, beatmaps, overlay, allow_missing_beatmaps=True)
            for name, source, count in (('units/unit.db_', unit, 67), ('items/item.db_', item, 22)):
                target = output / name
                self.assertEqual(common.verify_databases(source, target), [])
                with closing(sqlite3.connect(target)) as database:
                    self.assertEqual(database.execute("select count(*) from sqlite_master where type='table' and name not like 'sqlite_%'").fetchone()[0], count)
            for name in ('editor-rules.json', 'custom-rules.json'):
                self.assertEqual((output / 'units' / name).read_bytes(), (reference / name).read_bytes())
            original_catalog = json.loads((reference / 'catalog/catalog.json').read_bytes())
            expected_cards = {card['id']: card for card in original_catalog['cards']}
            with closing(sqlite3.connect(output / 'units/unit_catalog.sqlite')) as database:
                actual_cards = {identity: json.loads(value) for identity, value in database.execute('select unit_id, card_json from units')}
                self.assertEqual(len(actual_cards), 4003)
                self.assertIn(3989, actual_cards)
                self.assertEqual(actual_cards, expected_cards)
                documents = dict(database.execute('select name, document_json from catalog_documents'))
                for name, value in original_catalog.items():
                    if name != 'cards':
                        self.assertEqual(documents[name], json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False))
            with (closing(common.open_read_only(unit)) as native_units,
                  closing(common.open_read_only(item)) as native_items,
                  closing(common.open_read_only(live)) as native_songs,
                  closing(common.open_read_only(output / 'units/unit_catalog.sqlite')) as catalog):
                previews, rank_two = coverage.required_paths(native_units, native_items, native_songs, catalog)
                self.assertIn('units/official/3989/rank_max.png', previews)
                self.assertNotIn('units/official/3989/normal.png', previews)
                self.assertIn('units/official/1767/normal.png', previews)
                self.assertIn('units/official/1768/normal.png', previews)
                self.assertIn('units/official/3989/avatar_normal.png', previews)
                self.assertIn(3989, rank_two)
            reference_live = output / 'reference-live.db_'
            shutil.copyfile(live, reference_live)
            command = [sys.executable, '-c',
                'import json,sqlite3,sys; from songs.extract_from_server import apply_overlay; '
                'db=sqlite3.connect(sys.argv[1]); apply_overlay(db,json.load(open(sys.argv[2]))); db.commit(); db.close()',
                str(reference_live), str(overlay)]
            subprocess.run(command, cwd=workspace / 'static-resources/scripts', check=True)
            self.assertEqual(common.verify_databases(output / 'songs/live.db_', reference_live), [])
            with closing(sqlite3.connect(output / 'songs/live.db_')) as database:
                self.assertEqual(database.execute('pragma integrity_check').fetchone(), ('ok',))
                build_songs.apply_overlay(database, json.loads(overlay.read_bytes()))
            self.assertEqual(common.verify_databases(output / 'songs/live.db_', reference_live), [])

    def test_missing_referenced_beatmaps_require_explicit_opt_in(self):
        with tempfile.TemporaryDirectory(dir=BUILD) as temporary:
            root = Path(temporary)
            data = create_inputs(root)
            with closing(sqlite3.connect(data['live_db'])) as database, database:
                database.execute("UPDATE live_setting_m SET notes_setting_asset='missing.json'")
            with self.assertRaisesRegex(ValueError, 'Missing referenced beatmaps: missing.json'):
                build_songs.build(root / 'incomplete', data['live_db'], data['beatmaps_dir'])
            output = root / 'acknowledged'
            build_songs.build(output, data['live_db'], data['beatmaps_dir'], allow_missing_beatmaps=True)
            metadata = json.loads((output / 'songs/catalog_meta.json').read_bytes())
            self.assertEqual(metadata['missing_beatmaps'], ['missing.json'])

if __name__ == '__main__':
    unittest.main()
