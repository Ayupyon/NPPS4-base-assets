"""Build an empty official runtime and the reference event catalog."""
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

KINDS = ('marathon', 'score_match', 'medley_festival', 'team_duty', 'challenge_festival', 'adventure_stroll')
VARIANTS = {'sr': 0, 'two_sr': 1, 'ur': 3, 'two_sr_transfer': 4, 'seven_sr': 7, 'three_ur': 8, 'no_card': 9}
LABELS = {
    0: ('1 张 SR', '累计 PT 与 PT 排名使用同一张焦点 SR。'),
    1: ('2 张 SR', '累计 PT 使用焦点卡 1，PT 排名使用焦点卡 2。'),
    3: ('1 张 UR', '累计 PT 和 PT 排名使用同一张 UR。神秘 SSR 和复刻 SR 单独绑定。'),
    4: ('2 张 SR ＋ 转校生 SSR', '累计 PT 和 PT 排名分别使用焦点卡 1、2，各附一张转校生 SSR。'),
    7: ('7 张 SR', '按首次发放顺序绑定。累计 PT 使用焦点卡 1–5，PT 排名使用焦点卡 6、7。'),
    8: ('3 张 UR', '累计 PT 依次发放焦点卡 1、2、3，PT 排名包含三张 UR。复刻 SR 单独绑定。'),
    9: ('0 张 · 无活动卡', '大感谢祭特别场景，累计 PT 和排名奖励均不需要活动卡。'),
}
SCHEMA = '''
PRAGMA foreign_keys = ON;
CREATE TABLE catalog_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE events (event_id TEXT PRIMARY KEY, name TEXT NOT NULL, k INTEGER NOT NULL,
 kind TEXT NOT NULL, saved_revision INTEGER NOT NULL, state TEXT NOT NULL,
 published_event_id INTEGER, published_revision INTEGER, published_saved_revision INTEGER,
 start_at INTEGER NOT NULL, end_at INTEGER NOT NULL, settle_until INTEGER NOT NULL,
 close_at INTEGER NOT NULL, updated_at TEXT, asset_hashes TEXT NOT NULL,
 summary_json TEXT NOT NULL, publication_json TEXT);
CREATE INDEX events_kind_state ON events(kind, state);
CREATE INDEX events_name ON events(name COLLATE NOCASE);
CREATE INDEX events_start_at ON events(start_at);
CREATE INDEX events_published_id ON events(published_event_id);
CREATE TABLE event_details (event_id TEXT PRIMARY KEY REFERENCES events(event_id),
 songs_json TEXT NOT NULL, rewards_json TEXT NOT NULL, rules_json TEXT NOT NULL,
 preset_json TEXT NOT NULL, event_json TEXT NOT NULL);
CREATE TABLE event_assets (event_id TEXT NOT NULL REFERENCES events(event_id), role TEXT NOT NULL,
 path TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, width INTEGER NOT NULL,
 height INTEGER NOT NULL, PRIMARY KEY(event_id, role));
CREATE TABLE templates (template_id TEXT PRIMARY KEY, kind INTEGER NOT NULL, version INTEGER NOT NULL,
 source TEXT NOT NULL, template_json TEXT NOT NULL, builtin_json TEXT);
CREATE INDEX templates_kind ON templates(kind);
CREATE TABLE presets (kind TEXT PRIMARY KEY, preset_json TEXT NOT NULL);
CREATE TABLE reward_references (reference_id TEXT PRIMARY KEY, reference_json TEXT NOT NULL);
'''


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n'


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(encode(value), encoding='utf-8')


def templates(references: dict) -> dict:
    result = {}
    for kind_id, kind in enumerate(KINDS):
        for schedule in references[kind]['schedules']:
            variant = VARIANTS[schedule['scenario']]
            identity = f'jp-{kind_id}-{variant}'
            if identity in result:
                raise ValueError(f'Duplicate template: {identity}')
            name, note = LABELS[variant]
            rows = [[0, str(start), '0', prize, str(amount)] for start, prize, amount in schedule['pt']]
            rows.extend([1, str(first), str(last), prize, str(amount)] for first, last, prize, amount in schedule['rank'])
            result[identity] = {'id': identity, 'k': kind_id, 'variant': variant, 'name': name, 'note': note, 'v': 1, 'rows': rows}
    return result


def build(output: Path, metadata_dir: Path) -> dict:
    directory = baseline.prepare(output, 'events')
    for filename, source in common.contained_files(metadata_dir):
        if not filename.endswith('.json'):
            continue
        relative = Path(filename)
        if relative.parts[0] not in ('config.json', 'presets', 'rewards', 'shared'):
            raise ValueError(f'Unexpected event metadata: {relative}')
        write_json(directory / relative, json.loads(source.read_bytes()))
    config = json.loads((directory / 'config.json').read_bytes())
    if config.get('definitions') or config.get('events') or config.get('templates'):
        raise ValueError('Event baseline must have no saved events or templates')
    references = {path.stem: json.loads(path.read_bytes()) for path in sorted((directory / 'rewards').glob('*.json'))}
    preset_paths = sorted((directory / 'presets').glob('*/default.json'))
    presets = {path.parent.name: json.loads(path.read_bytes()) for path in preset_paths}
    if set(presets) != set(KINDS[:5]) or set(references) != set(KINDS) | {'prizes'}:
        raise ValueError('Incomplete event presets or rewards')
    builtin_templates = templates(references)
    shared = {path.stem: json.loads(path.read_bytes()) for path in sorted((directory / 'shared').glob('*.json'))}
    with closing(sqlite3.connect(directory / 'event_catalog.sqlite')) as database:
        database.executescript(SCHEMA)
        metadata = [('base_client_version', '59.4'), ('schema_version', '1')]
        metadata.extend((f'shared:{name}', encode(value)) for name, value in shared.items())
        database.executemany('INSERT INTO catalog_meta VALUES (?,?)', metadata)
        database.executemany('INSERT INTO templates VALUES (?,?,?,?,?,?)', [(key, value['k'], value['v'], 'builtin', encode(value), encode(value)) for key, value in sorted(builtin_templates.items())])
        database.executemany('INSERT INTO presets VALUES (?,?)', [(key, encode(value)) for key, value in sorted(presets.items())])
        database.executemany('INSERT INTO reward_references VALUES (?,?)', [(key, encode(value)) for key, value in sorted(references.items())])
        database.commit()
        database.execute('VACUUM')
    baseline.integrity(directory / 'event_catalog.sqlite')
    write_json(directory / 'schedule.json', {'schema_version': 1, 'events': []})
    write_json(directory / 'installed.json', {'schema_version': 1, 'next_event_id': 103, 'entries': {}})
    write_json(directory / 'event_home.json', {'schema_version': 1, 'enabled': True, 'bindings': {}})
    for name in ('event_presentation', 'score_match_presentation'):
        write_json(directory / f'{name}.json', {'schema_version': 1, 'bindings': {}, 'releases': {}})
    for source in sorted((directory / 'shared').glob('*.json')):
        (directory / source.name).write_bytes(source.read_bytes())
    return baseline.package(output, 'events')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--metadata-dir', type=Path, default=Path(__file__).resolve().parents[2] / 'metadata/events')
    parser.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args()
    build(args.out_dir, args.metadata_dir)
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
