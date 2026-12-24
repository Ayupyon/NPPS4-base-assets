import json
import unittest
from pathlib import Path

from scripts.units.curated_metadata import extract_curated_catalog, reconstruct_catalog

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent


class MetadataTests(unittest.TestCase):
    def test_structure_and_json(self):
        events = ROOT / 'metadata/events'
        self.assertEqual({path.name for path in events.iterdir()}, {'config.json', 'presets', 'rewards', 'shared'})
        self.assertEqual({path.name for path in (ROOT / 'metadata/units').iterdir()}, {'aliases.json', 'relationships.json', 'curated_catalog.json'})
        for path in (ROOT / 'metadata').rglob('*.json'):
            with self.subTest(path=path):
                json.loads(path.read_text(encoding='utf-8'))
        path = ROOT / 'metadata/units/curated_catalog.json'
        self.assertLess(path.stat().st_size, 1_500_000)
        curated = json.loads(path.read_text(encoding='utf-8'))
        identities = [card['id'] for card in curated['cards']]
        self.assertEqual(len(identities), 4003)
        self.assertEqual(len(set(identities)), 4003)
        self.assertIn(3989, identities)
        self.assertFalse({'growth', 'limitGrowth', 'skillLevels'} & set(curated))

    def test_reconstruction_matches_reference(self):
        database = WORKSPACE / 'server/data/db/59.4/unit.db_'
        baseline = WORKSPACE / 'static-resources/units/catalog/catalog.json'
        if not database.is_file() or not baseline.is_file():
            self.skipTest('Local reference database and catalog are unavailable')
        path = ROOT / 'metadata/units/curated_catalog.json'
        expected = json.loads(baseline.read_text(encoding='utf-8'))
        self.assertEqual(reconstruct_catalog(database, path), expected)
        self.assertEqual(extract_curated_catalog(database, baseline), json.loads(path.read_text(encoding='utf-8')))
