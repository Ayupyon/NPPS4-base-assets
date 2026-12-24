"""Build the official item baseline."""
from __future__ import annotations
import argparse
import sys
from contextlib import closing
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import baseline, common
from scripts.items import item_documents


def build(output: Path, item_db: Path, *, revision: str = 'baseline-59.4') -> dict:
    directory = baseline.prepare(output, 'items')
    native = directory / 'item.db_'
    baseline.copy_database(item_db, native)
    with closing(common.open_read_only(native)) as database:
        tables = [row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {table: database.execute('SELECT count(*) FROM "' + table.replace('"', '""') + '"').fetchone()[0] for table in tables}
        documents = {}
        for kind, (table, key, _) in item_documents.TABLES.items():
            identities = [row[0] for row in database.execute(f'SELECT "{key}" FROM "{table}" ORDER BY "{key}"')]
            documents[kind] = {str(identity): item_documents.document(database, kind, identity) for identity in identities}
    baseline.write_json(directory / 'catalog_meta.json', {'schema_version': 1, 'base_client_version': '59.4',
        'revision': revision, 'built_at': baseline.built_at(),
        'documents': documents, 'table_counts': counts, 'item_count': counts.get('kg_item_m', 0) + counts.get('recovery_item_m', 0),
        'item_origins': {'official': counts.get('kg_item_m', 0) + counts.get('recovery_item_m', 0)}, 'db_sha256': common.checksum(native)})
    baseline.write_json(directory / 'assets_manifest.json', {'assets': {}})
    return baseline.package(output, 'items')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--item-db', type=Path, required=True)
    parser.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args()
    build(args.out_dir, args.item_db)
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
