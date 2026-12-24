import tempfile
import unittest
from pathlib import Path

from scripts.check_hygiene import FORBIDDEN_EXTENSIONS, FORBIDDEN_PREFIXES, inspect

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / 'build'
BUILD.mkdir(exist_ok=True)


class HygieneTests(unittest.TestCase):
    def test_clean_sources(self):
        files = [path.relative_to(ROOT).as_posix() for directory in ('scripts', 'metadata', 'tests', '.github') for path in (ROOT / directory).rglob('*') if path.is_file() and '__pycache__' not in path.parts]
        files += ['.gitignore', 'requirements.txt']
        self.assertEqual(inspect(ROOT, files), [])

    def test_every_forbidden_extension(self):
        with tempfile.TemporaryDirectory(dir=BUILD) as temporary:
            root = Path(temporary)
            for extension in FORBIDDEN_EXTENSIONS:
                path = root / ('asset' + extension)
                path.write_bytes(b'x')
                self.assertTrue(inspect(root, [path.name]), extension)

    def test_every_forbidden_prefix_and_size(self):
        with tempfile.TemporaryDirectory(dir=BUILD) as temporary:
            root = Path(temporary)
            for prefix in FORBIDDEN_PREFIXES:
                path = root / prefix / 'asset.json'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'{}')
                self.assertTrue(inspect(root, [path.relative_to(root).as_posix()]), prefix)
            (root / 'large.json').write_bytes(b'x' * 11)
            self.assertIn('exceeds', inspect(root, ['large.json'], 10)[0])

    def test_rejects_missing_and_outside(self):
        self.assertTrue(inspect(ROOT, ['../outside.txt']))
        self.assertTrue(inspect(ROOT, ['missing.txt']))
