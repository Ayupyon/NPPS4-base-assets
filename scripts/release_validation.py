"""Validate baseline module contents and cross-module preview coverage."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import zipfile
from contextlib import ExitStack, closing
from pathlib import Path

from scripts import common
from scripts.events import build_events
from scripts.previews import coverage
from scripts.songs import audio_index
from scripts.units import build_units

REQUIRED = {
    'units': {'unit.db_', 'unit_catalog.sqlite', 'editor-rules.json', 'custom-rules.json', 'catalog_meta.json', 'assets_manifest.json'},
    'items': {'item.db_', 'catalog_meta.json', 'assets_manifest.json'},
    'songs': {'live.db_', 'catalog_meta.json', 'assets_manifest.json', 'official_audio_index.json'},
    'events': {'config.json', 'event_catalog.sqlite', 'schedule.json', 'installed.json', 'event_home.json',
               'event_presentation.json', 'score_match_presentation.json'},
}
SHARED = ('score_match_play_options.json', 'score_match_scoring.json', 'team_duty_mission_drops.json')
DOCUMENTS = {'growth', 'limitGrowth', 'skillLevels', 'zh', 'en', 'centers', 'people', 'series', 'tags',
             'aliases', 'relationships', 'editor-rules', 'custom-rules'}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def schema_version_one(value: object) -> bool:
    return isinstance(value, dict) and type(value.get('schema_version')) is int and value['schema_version'] == 1


def read_json(archive: zipfile.ZipFile, name: str):
    try:
        def invalid(value):
            raise ValueError(f'Invalid JSON number: {value}')
        return json.loads(archive.read(name), parse_constant=invalid)
    except (KeyError, ValueError, UnicodeError) as error:
        raise ValueError(f'Invalid JSON {name}: {error}') from error


def database(archive: zipfile.ZipFile, name: str) -> sqlite3.Connection:
    connection = sqlite3.connect(':memory:')
    try:
        connection.deserialize(archive.read(name))
        require(connection.execute('PRAGMA integrity_check').fetchall() == [('ok',)], f'Invalid SQLite database: {name}')
        return connection
    except Exception:
        connection.close()
        raise


def require_tables(connection: sqlite3.Connection, tables: set[str], label: str) -> None:
    actual = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    require(tables <= actual, f'{label}: missing SQLite tables {sorted(tables - actual)}')


def require_schema(connection: sqlite3.Connection, schema: str, label: str) -> None:
    with closing(sqlite3.connect(':memory:')) as reference:
        reference.executescript(schema)
        query = "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index') ORDER BY type, name"
        expected = reference.execute(query).fetchall()
        actual = connection.execute(query).fetchall()
        require(actual == expected, f'{label}: unexpected SQLite tables or indexes')
        for kind, name in expected:
            if kind == 'table':
                escaped = '"' + name.replace('"', '""') + '"'
                expected_columns = reference.execute(f'PRAGMA table_info({escaped})').fetchall()
                actual_columns = connection.execute(f'PRAGMA table_info({escaped})').fetchall()
                require(actual_columns == expected_columns, f'{label}: unexpected columns in {name}')


def base_meta(value: object, label: str) -> dict:
    require(isinstance(value, dict) and type(value.get('schema_version')) is int and value['schema_version'] == 1
            and value.get('base_client_version') == '59.4' and isinstance(value.get('revision'), str)
            and isinstance(value.get('built_at'), str), f'{label}: invalid catalog metadata')
    return value


def verify_digest(archive: zipfile.ZipFile, member: str, expected: object) -> None:
    require(isinstance(expected, str) and expected == hashlib.sha256(archive.read(member)).hexdigest(),
            f'{member}: catalog digest mismatch')


def verify_assets(archive: zipfile.ZipFile) -> None:
    require(read_json(archive, 'assets_manifest.json') == {'assets': {}}, 'Invalid official assets manifest')


def verify_units(archive: zipfile.ZipFile, native: sqlite3.Connection, catalog: sqlite3.Connection) -> None:
    require_tables(native, {'unit_m', 'unit_type_m', 'multi_unit_asset_m'}, 'units')
    require_tables(catalog, {'units', 'unit_limit_curves', 'unit_tags', 'unit_albums', 'catalog_documents'}, 'unit catalog')
    require_schema(catalog, build_units.SCHEMA, 'unit catalog')
    metadata = base_meta(read_json(archive, 'catalog_meta.json'), 'units')
    for key in ('custom_unit_ids', 'overridden_unit_ids'):
        require(metadata.get(key) == [], f'Invalid unit metadata: {key}')
    require(metadata.get('unit_level_limit_ids') == {} and metadata.get('unit_level_limit_curves') == {}, 'Invalid unit curve metadata')
    identities = {row[0] for row in native.execute('SELECT unit_id FROM unit_m')}
    require(type(metadata.get('unit_count')) is int and metadata['unit_count'] == len(identities), 'Invalid unit count')
    verify_digest(archive, 'unit.db_', metadata.get('native_db_sha256'))
    verify_digest(archive, 'unit_catalog.sqlite', metadata.get('catalog_db_sha256'))
    documents = {name: json.loads(value) for name, value in catalog.execute('SELECT name, document_json FROM catalog_documents')}
    require(DOCUMENTS <= documents.keys() and all(isinstance(documents[name], dict) for name in DOCUMENTS), 'Invalid unit catalog documents')
    editor, custom = read_json(archive, 'editor-rules.json'), read_json(archive, 'custom-rules.json')
    require(isinstance(editor, dict) and type(editor.get('schema_version')) is int and editor['schema_version'] == 1 and editor.get('base_client_version') == '59.4'
            and isinstance(editor.get('units'), dict) and set(editor['units']) == {str(identity) for identity in identities}
            and all(isinstance(value, list) and len(value) == 6 for value in editor['units'].values())
            and isinstance(editor.get('skills'), dict)
            and all(isinstance(value, list) and len(value) == 4 for value in editor['skills'].values()), 'Invalid editor rules schema')
    require(isinstance(custom, dict) and type(custom.get('schema_version')) is int and custom['schema_version'] == 1 and custom.get('base_client_version') == '59.4'
            and isinstance(custom.get('bases'), dict) and isinstance(custom.get('tags'), list)
            and isinstance(custom.get('leaders'), list) and all(type(value) is int for value in custom['tags'] + custom['leaders']), 'Invalid custom rules schema')
    require(documents['editor-rules'] == editor and documents['custom-rules'] == custom, 'Catalog rules do not match rule files')
    verify_assets(archive)


def verify_items(archive: zipfile.ZipFile, native: sqlite3.Connection) -> None:
    require_tables(native, {'kg_item_m', 'recovery_item_m'}, 'items')
    metadata = base_meta(read_json(archive, 'catalog_meta.json'), 'items')
    documents = metadata.get('documents')
    require(isinstance(documents, dict), 'Invalid item documents')
    for kind, table, key in (('general', 'kg_item_m', 'item_id'), ('recovery', 'recovery_item_m', 'recovery_item_id')):
        rows = coverage.table_rows(native, table)
        identities = {str(row[key]) for row in rows}
        require(isinstance(documents.get(kind), dict) and set(documents[kind]) == identities, f'Invalid {kind} item documents')
        require(all(isinstance(documents[kind][str(row[key])], dict)
                    and documents[kind][str(row[key])].get('origin') == 'official'
                    and documents[kind][str(row[key])].get('archived') is False
                    and documents[kind][str(row[key])].get('asset_overrides') == {}
                    and documents[kind][str(row[key])].get('item') == row for row in rows), f'Invalid {kind} item metadata')
    count = sum(len(documents[kind]) for kind in ('general', 'recovery'))
    require(type(metadata.get('item_count')) is int and metadata['item_count'] == count
            and metadata.get('item_origins') == {'official': count} and isinstance(metadata.get('table_counts'), dict), 'Invalid item counts')
    table_names = {row[0] for row in native.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    require(set(metadata['table_counts']) == table_names, 'Invalid item table counts')
    for table, expected in metadata['table_counts'].items():
        require(isinstance(table, str) and type(expected) is int, 'Invalid item table counts')
        escaped = '"' + table.replace('"', '""') + '"'
        require(native.execute(f'SELECT count(*) FROM {escaped}').fetchone()[0] == expected, f'Invalid item table count: {table}')
    verify_digest(archive, 'item.db_', metadata.get('db_sha256'))
    verify_assets(archive)


def verify_songs(archive: zipfile.ZipFile, native: sqlite3.Connection) -> None:
    require_tables(native, {'live_track_m', 'live_setting_m', 'normal_live_m', 'special_live_m', 'free_live_m'}, 'songs')
    metadata = base_meta(read_json(archive, 'catalog_meta.json'), 'songs')
    for key in ('archived_track_ids', 'disabled_track_ids', 'disabled_difficulty_ids'):
        require(metadata.get(key) == [], f'Invalid song metadata: {key}')
    track_ids = {str(row[0]) for row in native.execute('SELECT live_track_id FROM live_track_m')}
    require(isinstance(metadata.get('track_origins'), dict) and set(metadata['track_origins']) == track_ids
            and all(value == 'official' for value in metadata['track_origins'].values()), 'Invalid track origins')
    for key, expected in (('track_count', native.execute('SELECT count(*) FROM live_track_m').fetchone()[0]),
                          ('setting_count', native.execute('SELECT count(*) FROM live_setting_m').fetchone()[0]),
                          ('difficulty_count', sum(native.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in ('normal_live_m', 'special_live_m', 'free_live_m')))):
        require(type(metadata.get(key)) is int and metadata[key] == expected, f'Invalid song {key}')
    verify_digest(archive, 'live.db_', metadata.get('db_sha256'))
    verify_assets(archive)
    audio_index.validate(read_json(archive, 'official_audio_index.json'), native)
    columns = {row[1] for row in native.execute('PRAGMA table_info(live_setting_m)')}
    chart_columns = [column for column in ('notes_setting_asset', 'notes_setting_asset_en') if column in columns]
    referenced = set()
    if chart_columns:
        query = 'SELECT ' + ','.join('"' + column + '"' for column in chart_columns) + ' FROM live_setting_m'
        for row in native.execute(query):
            referenced.update(common.relative_path(value) for value in row if value)
    names = set(archive.namelist())
    missing = metadata.get('missing_beatmaps')
    require(isinstance(missing, list) and all(isinstance(name, str) for name in missing)
            and len(missing) == len(set(missing)), 'Invalid missing beatmap list')
    for name in missing:
        common.relative_path(name)
    actual_missing = {name for name in referenced if f'beatmaps/{name}' not in names}
    require(set(missing) == actual_missing, f'Missing referenced beatmaps: {sorted(actual_missing)}')
    beatmaps = [name for name in names if name.startswith('beatmaps/') and name.endswith('.json')]
    require(bool(beatmaps), 'Missing beatmap files')
    for name in beatmaps:
        require(isinstance(read_json(archive, name), list), f'Invalid beatmap JSON: {name}')


def verify_events(archive: zipfile.ZipFile, catalog: sqlite3.Connection) -> None:
    require_tables(catalog, {'catalog_meta', 'events', 'event_details', 'event_assets', 'templates', 'presets', 'reward_references'}, 'events')
    require_schema(catalog, build_events.SCHEMA, 'event catalog')
    for table in ('events', 'event_details', 'event_assets'):
        require(catalog.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0, f'Nonempty baseline {table}')
    config = read_json(archive, 'config.json')
    require(schema_version_one(config) and config.get('base_client_version') == '59.4'
            and config.get('definitions') == [] and config.get('events') == {} and config.get('templates') == {}, 'Invalid event config')
    schedule = read_json(archive, 'schedule.json')
    require(schema_version_one(schedule) and schedule == {'schema_version': 1, 'events': []}, 'Invalid event schedule')
    installed = read_json(archive, 'installed.json')
    require(schema_version_one(installed) and type(installed.get('next_event_id')) is int
            and installed['next_event_id'] > 0 and installed.get('entries') == {}, 'Invalid installed events')
    home = read_json(archive, 'event_home.json')
    require(schema_version_one(home) and home == {'schema_version': 1, 'enabled': True, 'bindings': {}}
            and type(home.get('enabled')) is bool, 'Invalid event home')
    for name in ('event_presentation.json', 'score_match_presentation.json'):
        value = read_json(archive, name)
        require(schema_version_one(value) and value == {'schema_version': 1, 'bindings': {}, 'releases': {}}, f'Invalid {name}')
    names = set(archive.namelist())
    presets = {}
    for kind in build_events.KINDS[:5]:
        name = f'presets/{kind}/default.json'
        require(name in names, f'Missing required event preset: {name}')
        value = read_json(archive, name)
        require(isinstance(value, dict) and value.get('event_type') == kind and isinstance(value.get('rules'), dict), f'Invalid event preset: {name}')
        presets[kind] = value
    rewards = {}
    for kind in build_events.KINDS:
        name = f'rewards/{kind}.json'
        require(name in names, f'Missing required event rewards: {name}')
        value = read_json(archive, name)
        require(schema_version_one(value) and value.get('kind') == kind
                and isinstance(value.get('schedules'), list) and value['schedules'], f'Invalid event rewards: {name}')
        rewards[kind] = value
    require('rewards/prizes.json' in names, 'Missing event prizes')
    rewards['prizes'] = read_json(archive, 'rewards/prizes.json')
    require(isinstance(rewards['prizes'], list) and all(isinstance(value, str) for value in rewards['prizes']), 'Invalid event prizes')
    shared = {}
    for name in SHARED:
        require(name in names and f'shared/{name}' in names, f'Missing event shared config: {name}')
        value = read_json(archive, name)
        require(isinstance(value, dict) and value == read_json(archive, f'shared/{name}'), f'Invalid event shared config: {name}')
        shared[Path(name).stem] = value
    catalog_presets = {key: json.loads(value) for key, value in catalog.execute('SELECT kind, preset_json FROM presets')}
    catalog_rewards = {key: json.loads(value) for key, value in catalog.execute('SELECT reference_id, reference_json FROM reward_references')}
    catalog_shared = {key.removeprefix('shared:'): json.loads(value) for key, value in catalog.execute("SELECT key, value FROM catalog_meta WHERE key LIKE 'shared:%'")}
    require(catalog_presets == presets and catalog_rewards == rewards and catalog_shared == shared, 'Event catalog differs from bundled metadata')
    templates = list(catalog.execute('SELECT template_id, kind, version, source, template_json, builtin_json FROM templates'))
    require(bool(templates), 'Missing event catalog templates')
    for identity, kind, version, source, encoded, builtin in templates:
        value = json.loads(encoded)
        require(isinstance(value, dict) and value.get('id') == identity and type(value.get('k')) is int and value['k'] == kind
                and type(value.get('v')) is int and value['v'] == version and source == 'builtin' and isinstance(value.get('rows'), list)
                and json.loads(builtin) == value, f'Invalid event template: {identity}')
    for name in names:
        if name.endswith('.json'):
            read_json(archive, name)


def verify_modules(directory: Path, preview_manifest: dict) -> None:
    with ExitStack() as stack:
        archives = {name: stack.enter_context(zipfile.ZipFile(common.contained_path(directory, f'{name}-bundle.zip'))) for name in REQUIRED}
        for name, archive in archives.items():
            missing = REQUIRED[name] - set(archive.namelist())
            require(not missing, f'{name}: missing required members {sorted(missing)}')
        units = stack.enter_context(closing(database(archives['units'], 'unit.db_')))
        unit_catalog = stack.enter_context(closing(database(archives['units'], 'unit_catalog.sqlite')))
        items = stack.enter_context(closing(database(archives['items'], 'item.db_')))
        songs = stack.enter_context(closing(database(archives['songs'], 'live.db_')))
        events = stack.enter_context(closing(database(archives['events'], 'event_catalog.sqlite')))
        verify_units(archives['units'], units, unit_catalog)
        verify_items(archives['items'], items)
        verify_songs(archives['songs'], songs)
        verify_events(archives['events'], events)
        required, rank_two = coverage.required_paths(units, items, songs, unit_catalog)
        coverage.check_paths(preview_manifest['items'], required, rank_two)
