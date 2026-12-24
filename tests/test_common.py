import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts import common

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / 'build'
BUILD.mkdir(exist_ok=True)


class CommonTests(unittest.TestCase):
    def test_canonical_json_and_nonfinite_rejection(self):
        self.assertEqual(common.json_bytes({'b': 2, 'a': 'é'}), '{"a":"é","b":2}\n'.encode())
        with self.assertRaises(ValueError):
            common.json_bytes({'x': float('nan')})

    def test_safe_paths(self):
        with tempfile.TemporaryDirectory(dir=BUILD) as temporary:
            root = Path(temporary)
            self.assertEqual(common.contained_path(root, 'child/a.png'), root / 'child/a.png')
            for path in ('../escape', '/absolute', 'a/../b', 'a\\b', 'a:b', 'a//b'):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    common.contained_path(root, path)
            (root / 'link').symlink_to(ROOT, target_is_directory=True)
            with self.assertRaises(ValueError):
                common.contained_path(root, 'link/escape')

    def test_database_parity_reports_row_differences(self):
        with tempfile.TemporaryDirectory(dir=BUILD) as temporary:
            first, second = Path(temporary)/'first.db_', Path(temporary)/'second.db_'
            for path in (first, second):
                database = sqlite3.connect(path)
                database.execute('create table sample (id integer)')
                database.execute('insert into sample values (1)')
                database.commit()
                database.close()
            self.assertEqual(common.verify_databases(first, second), [])
            database = sqlite3.connect(second)
            database.execute('insert into sample values (2)')
            database.commit()
            database.close()
            self.assertEqual(common.verify_databases(first, second), ['rows differ: sample'])
