"""Build the official units database and administration catalog."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import baseline, common
from scripts.units import curated_metadata, export_rules

SCHEMA = '''
CREATE TABLE units (
 unit_id INTEGER PRIMARY KEY, unit_number INTEGER NOT NULL, rarity TEXT NOT NULL,
 color TEXT NOT NULL, kind INTEGER NOT NULL, unit_type_id INTEGER NOT NULL,
 name TEXT NOT NULL, title TEXT NOT NULL, skill_id INTEGER, leader_type INTEGER,
 is_custom INTEGER NOT NULL, unit_level_limit_id INTEGER, search_text TEXT NOT NULL,
 card_json TEXT NOT NULL, override_json TEXT NOT NULL, native_json TEXT NOT NULL
);
CREATE INDEX units_number ON units(unit_number, unit_id);
CREATE INDEX units_facets ON units(rarity, color, kind, unit_id);
CREATE INDEX units_person ON units(unit_type_id, unit_id);
CREATE INDEX units_name ON units(name, unit_id);
CREATE TABLE unit_limit_curves (unit_id INTEGER PRIMARY KEY, unit_level_limit_id INTEGER NOT NULL);
CREATE INDEX unit_limit_curves_id ON unit_limit_curves(unit_level_limit_id);
CREATE TABLE unit_tags (unit_id INTEGER NOT NULL, tag_id INTEGER NOT NULL, PRIMARY KEY(unit_id, tag_id));
CREATE INDEX unit_tags_tag ON unit_tags(tag_id, unit_id);
CREATE TABLE unit_albums (unit_id INTEGER NOT NULL, album_id INTEGER NOT NULL, PRIMARY KEY(unit_id, album_id));
CREATE INDEX unit_albums_album ON unit_albums(album_id, unit_id);
CREATE TABLE catalog_documents (name TEXT PRIMARY KEY, document_json TEXT NOT NULL);
'''


def text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)


def normalize_skill_levels(catalog: dict) -> None:
    """Match the editor catalog's integer representation for integral values."""
    for rows in catalog['skillLevels'].values():
        for row in rows:
            for index, value in enumerate(row):
                if isinstance(value, float) and value.is_integer():
                    row[index] = int(value)


def search_text(card: dict, aliases: dict, metadata: dict) -> str:
    person, identity, skill = str(card.get('who', '')), str(card['id']), str(card.get('sid') or '')
    values = [card['id'], card.get('no'), card.get('name'), card.get('title'), card.get('en'),
              card.get('skill'), card.get('team'), card.get('sub'), aliases.get(person, ''),
              *metadata.get('people', {}).get(person, []), metadata.get('zh', {}).get('people', {}).get(person, ''),
              metadata.get('zh', {}).get('titles', {}).get(identity, ''), metadata.get('zh', {}).get('skills', {}).get(skill, ''),
              metadata.get('en', {}).get('skills', {}).get(skill, '')]
    for tag in card.get('tag', []):
        for names in (metadata.get('tags', {}), metadata.get('zh', {}).get('tags', {}), metadata.get('en', {}).get('tags', {})):
            values.append(names.get(str(tag), ''))
    return ' '.join(str(value) for value in values if value is not None).casefold()


def write_catalog(path: Path, native_path: Path, catalog: dict, aliases: dict, relationships: dict, rules: dict, custom: dict) -> None:
    documents = {key: value for key, value in catalog.items() if key != 'cards'}
    documents.update({'aliases': aliases, 'relationships': relationships, 'editor-rules': rules, 'custom-rules': custom})
    with closing(sqlite3.connect(path)) as database, closing(common.open_read_only(native_path)) as native:
        database.executescript(SCHEMA)
        rows = {row['unit_id']: dict(row) for row in native.execute('SELECT * FROM unit_m')}
        cards = catalog['cards']
        identities = [card['id'] for card in cards]
        if len(identities) != len(set(identities)) or set(identities) != set(rows):
            raise ValueError('Curated catalog and native unit IDs differ')
        for card in sorted(cards, key=lambda value: value['id']):
            identity = card['id']
            database.execute('INSERT INTO units VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (identity, card['no'], card['rarity'], card['color'], card['kind'], card['who'], card['name'],
                 card['title'], card['sid'], card['lead'], 0, None, search_text(card, aliases, documents),
                 text(card), text({}), text(rows[identity])))
            database.executemany('INSERT OR IGNORE INTO unit_tags VALUES (?,?)', [(identity, tag) for tag in card.get('tag', [])])
            database.executemany('INSERT OR IGNORE INTO unit_albums VALUES (?,?)', [(identity, album) for album in card.get('album', [])])
        database.executemany('INSERT INTO catalog_documents VALUES (?,?)', [(name, text(value)) for name, value in sorted(documents.items())])
        database.commit()
    baseline.integrity(path)


def build(output: Path, unit_db: Path, metadata_dir: Path, *, revision: str = 'baseline-59.4') -> dict:
    directory = baseline.prepare(output, 'units')
    native = directory / 'unit.db_'
    baseline.copy_database(unit_db, native)
    catalog = curated_metadata.reconstruct_catalog(native, metadata_dir / 'curated_catalog.json')
    normalize_skill_levels(catalog)
    aliases = json.loads((metadata_dir / 'aliases.json').read_bytes())
    relationships = json.loads((metadata_dir / 'relationships.json').read_bytes())
    rules, custom = export_rules.extract(catalog), export_rules.custom_rules(catalog)
    # Preserve the original editor exports' ordering and serialization.
    (directory / 'editor-rules.json').write_text(json.dumps(rules, separators=(',', ':')) + '\n', encoding='utf-8')
    (directory / 'custom-rules.json').write_text(json.dumps(custom, indent=2) + '\n', encoding='utf-8')
    write_catalog(directory / 'unit_catalog.sqlite', native, catalog, aliases, relationships, rules, custom)
    baseline.write_json(directory / 'catalog_meta.json', {'schema_version': 1, 'base_client_version': '59.4',
        'revision': revision, 'built_at': baseline.built_at(),
        'unit_count': len(catalog['cards']), 'custom_unit_ids': [], 'overridden_unit_ids': [],
        'unit_level_limit_curves': {}, 'unit_level_limit_ids': {}, 'native_db_sha256': common.checksum(native),
        'catalog_db_sha256': common.checksum(directory / 'unit_catalog.sqlite')})
    baseline.write_json(directory / 'assets_manifest.json', {'assets': {}})
    return baseline.package(output, 'units')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--unit-db', type=Path, required=True)
    parser.add_argument('--metadata-dir', type=Path, default=Path(__file__).resolve().parents[2] / 'metadata/units')
    parser.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args()
    build(args.out_dir, args.unit_db, args.metadata_dir)
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
