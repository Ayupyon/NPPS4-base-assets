"""Build the official live master and beatmap baseline."""
from __future__ import annotations
import argparse
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import baseline, common
from scripts.songs import audio_index as audio_validation

OVERLAY_KEYS = {'live_goal_reward_m': ('live_goal_reward_id',), 'special_live_rotation_m': ('rotation_group_id', 'base_date')}


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def missing_beatmaps(database: sqlite3.Connection, beatmaps_dir: Path) -> list[str]:
    if not beatmaps_dir.is_dir():
        raise FileNotFoundError(beatmaps_dir)
    columns = {row[1] for row in database.execute('PRAGMA table_info(live_setting_m)')}
    chart_columns = [name for name in ('notes_setting_asset', 'notes_setting_asset_en') if name in columns]
    referenced = set()
    if chart_columns:
        for row in database.execute('SELECT ' + ','.join(map(quote, chart_columns)) + ' FROM live_setting_m'):
            referenced.update(common.relative_path(name) for name in row if name)
    available = {relative for relative, _ in common.contained_files(beatmaps_dir)}
    return sorted(name for name in referenced if name not in available)


def require_beatmaps(missing: list[str], allow_missing: bool) -> None:
    if missing and not allow_missing:
        raise ValueError('Missing referenced beatmaps: ' + ', '.join(missing))


def apply_overlay(database: sqlite3.Connection, patch: dict) -> None:
    if patch.get('schema_version') != 1 or patch.get('client_master_version') != '59.4' or set(patch['operations']) != set(OVERLAY_KEYS):
        raise ValueError('Unsupported live master overlay')
    for table, operation in patch['operations'].items():
        columns = [row[1] for row in database.execute(f'PRAGMA table_info({quote(table)})')]
        keys = OVERLAY_KEYS[table]
        where = ' AND '.join(f'{quote(key)}=?' for key in keys)
        for action in ('remove_exact_rows', 'insert_rows'):
            for row in operation[action]:
                if set(row) != set(columns):
                    raise ValueError(f'Unexpected columns in {table}')
                identity, expected = tuple(row[key] for key in keys), tuple(row[column] for column in columns)
                previous = database.execute(f'SELECT * FROM {quote(table)} WHERE {where}', identity).fetchone()
                if previous is not None and tuple(previous) != expected:
                    raise ValueError(f'Conflicting reference row in {table}: {identity}')
                if action == 'remove_exact_rows' and previous is not None:
                    database.execute(f'DELETE FROM {quote(table)} WHERE {where}', identity)
                elif action == 'insert_rows' and previous is None:
                    names = ','.join(map(quote, columns))
                    database.execute(f'INSERT INTO {quote(table)} ({names}) VALUES ({",".join("?" for _ in columns)})', expected)
    database.commit()


def build(output: Path, live_db: Path, beatmaps_dir: Path, live_overlay: Path | None = None,
          audio_index: Path | None = None, verify_against_db: Path | None = None, *,
          revision: str = 'baseline-59.4', allow_missing_beatmaps: bool = False) -> dict:
    directory = baseline.prepare(output, 'songs')
    native = directory / 'live.db_'
    baseline.copy_database(live_db, native)
    if live_overlay:
        with closing(sqlite3.connect(native)) as database:
            apply_overlay(database, json.loads(live_overlay.read_bytes()))
    baseline.integrity(native)
    if verify_against_db:
        differences = common.verify_databases(native, verify_against_db)
        if differences:
            raise ValueError('Reference live database differs: ' + '; '.join(differences))
    with closing(common.open_read_only(native)) as database:
        count = lambda table: database.execute(f'SELECT count(*) FROM {quote(table)}').fetchone()[0]
        track_ids = [str(row[0]) for row in database.execute('SELECT live_track_id FROM live_track_m ORDER BY live_track_id')]
        if audio_index is not None:
            audio_validation.load(audio_index, database)
        missing = missing_beatmaps(database, beatmaps_dir)
        require_beatmaps(missing, allow_missing_beatmaps)
        metadata = {'schema_version': 1, 'base_client_version': '59.4', 'revision': revision, 'built_at': baseline.built_at(), 'archived_track_ids': [],
            'disabled_track_ids': [], 'disabled_difficulty_ids': [], 'track_origins': {identity: 'official' for identity in track_ids},
            'track_count': count('live_track_m'), 'setting_count': count('live_setting_m'),
            'difficulty_count': sum(count(table) for table in ('normal_live_m', 'special_live_m', 'free_live_m')),
            'missing_beatmaps': missing, 'db_sha256': common.checksum(native)}
    for relative, source in common.contained_files(beatmaps_dir):
        if not relative.endswith('.json'):
            continue
        target = directory / 'beatmaps' / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    if audio_index:
        shutil.copyfile(audio_index, directory / 'official_audio_index.json')
    baseline.write_json(directory / 'catalog_meta.json', metadata)
    baseline.write_json(directory / 'assets_manifest.json', {'assets': {}})
    return baseline.package(output, 'songs')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live-db', type=Path, required=True)
    parser.add_argument('--live-overlay', type=Path)
    parser.add_argument('--beatmaps-dir', type=Path, required=True)
    parser.add_argument('--audio-index', type=Path)
    parser.add_argument('--verify-against-db', type=Path)
    parser.add_argument('--allow-missing-beatmaps', action='store_true', help='Record missing referenced charts in metadata')
    parser.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args()
    build(args.out_dir, args.live_db, args.beatmaps_dir, args.live_overlay, args.audio_index, args.verify_against_db,
          allow_missing_beatmaps=args.allow_missing_beatmaps)
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
