"""Build or verify a complete official baseline resources release."""
from __future__ import annotations
import argparse
import json
import re
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import baseline, client_base, common, release_validation
from scripts.events import build_events
from scripts.items import build_items
from scripts.previews import build_previews, coverage, extract_official, validate_previews
from scripts.songs import build_songs
from scripts.units import build_units

MODULES = ('units', 'items', 'songs', 'events', 'previews')
DATABASES = {'units': ('unit.db_', 'unit_catalog.sqlite'), 'items': ('item.db_',),
             'songs': ('live.db_',), 'events': ('event_catalog.sqlite',)}
ROOT = Path(__file__).resolve().parents[1]


def input_hash(paths: list[Path | None]) -> str:
    records = []
    for number, path in enumerate(paths):
        if path is None:
            records.append([number, None])
        elif path.is_dir():
            records.extend([number, relative, common.checksum(child)]
                           for relative, child in common.contained_files(path))
        elif path.is_file():
            records.append([number, path.name, common.checksum(path)])
        else:
            raise FileNotFoundError(path)
    return common.sha256_bytes(common.json_bytes(records))


def sources(directory: Path) -> dict[str, Path]:
    files = dict(common.contained_files(directory))
    index = files.get('index.json')
    if index is not None:
        values = json.loads(index.read_bytes())
        if not isinstance(values, dict):
            raise ValueError('Invalid preview index')
        return {common.relative_path(key): common.contained_path(directory, value) for key, value in values.items()}
    return {relative: path for relative, path in files.items() if relative.endswith('.png')}


def build_release(*, release_tag: str, out_dir: Path, unit_db: Path, item_db: Path, live_db: Path,
                  beatmaps_dir: Path, previews_dir: Path | None, metadata_dir: Path, live_overlay: Path | None = None,
                  audio_index: Path | None = None, max_shard_bytes: int = build_previews.DEFAULT_MAX_SHARD_BYTES,
                  source_commit_sha: str = '', extract_previews: bool = False, common_assets: Path | None = None,
                  cache_dir: Path | None = None, dlapi_url: str = extract_official.DEFAULT_DLAPI, workers: int = 8,
                  allow_missing_beatmaps: bool = False) -> dict:
    if not re.fullmatch(r'v[^/\s]+-resources', release_tag):
        raise ValueError('Expected a v*-resources release tag')
    if extract_previews == (previews_dir is not None):
        raise ValueError('Provide exactly one of --previews-dir or --extract-previews')
    if not extract_previews and audio_index is None:
        raise ValueError('An official audio index is required: provide --audio-index')
    common.contained_files(metadata_dir)
    with closing(common.open_read_only(live_db)) as database:
        build_songs.require_beatmaps(build_songs.missing_beatmaps(database, beatmaps_dir), allow_missing_beatmaps)
    out_dir.mkdir(parents=True, exist_ok=True)
    existing = [p for p in out_dir.iterdir() if p.name in {'manifest.json', 'SHA256SUMS', *MODULES} or p.name.endswith('-bundle.zip') or re.fullmatch(r'previews-shard-\d+\.zip', p.name)]
    if existing:
        raise FileExistsError(f'Release output already exists: {existing[0]}')
    with tempfile.TemporaryDirectory(prefix='.release-', dir=out_dir) as temporary:
        stage = Path(temporary)
        if extract_previews:
            previews_dir = stage / 'raw-previews'
            generated_audio = stage / 'official_audio_index.json'
            extract_official.extract(SimpleNamespace(unit_db=unit_db, item_db=item_db, live_db=live_db,
                out_dir=previews_dir, audio_index_out=generated_audio, relationships=metadata_dir / 'units/relationships.json',
                common_assets=common_assets, cache_dir=cache_dir or ROOT / 'cache', dlapi_url=dlapi_url, workers=workers))
            if audio_index is None:
                audio_index = generated_audio
        assert previews_dir is not None
        modules = {}
        modules['units'] = build_units.build(stage, unit_db, metadata_dir / 'units', revision=release_tag)
        modules['items'] = build_items.build(stage, item_db, revision=release_tag)
        modules['songs'] = build_songs.build(stage, live_db, beatmaps_dir, live_overlay, audio_index,
            revision=release_tag, allow_missing_beatmaps=allow_missing_beatmaps)
        modules['events'] = build_events.build(stage, metadata_dir / 'events')
        preview_sources = sources(previews_dir)
        with (closing(common.open_read_only(stage / 'units/unit.db_')) as units,
              closing(common.open_read_only(stage / 'items/item.db_')) as items,
              closing(common.open_read_only(stage / 'songs/live.db_')) as songs,
              closing(common.open_read_only(stage / 'units/unit_catalog.sqlite')) as catalog):
            required, _ = coverage.required_paths(units, items, songs, catalog)
        coverage.check_paths(preview_sources, required)
        preview_manifest = build_previews.build(preview_sources, stage, max_shard_bytes)
        preview_bundle = stage / 'previews-bundle.zip'
        modules['previews'] = {'bundle': preview_bundle.name, 'size': preview_bundle.stat().st_size,
                               'sha256': common.checksum(preview_bundle), 'shards': preview_manifest['shards']}
        inputs = {'units': [unit_db, metadata_dir / 'units'], 'items': [item_db],
                  'songs': [live_db, live_overlay, beatmaps_dir, audio_index], 'events': [metadata_dir / 'events'],
                  'previews': [previews_dir]}
        for name in MODULES:
            modules[name]['input_hash'] = input_hash(inputs[name])
        manifest = {'schema_version': 2, 'release_tag': release_tag, 'base_client_version': '59.4',
                    'built_at': baseline.built_at(), 'source_commit_sha': source_commit_sha, 'modules': modules}
        baseline.write_json(stage / 'manifest.json', manifest)
        names = ['manifest.json', *(modules[name]['bundle'] for name in MODULES),
                 *(shard['bundle'] for shard in preview_manifest['shards'])]
        client_base.write_checksums(stage, names)
        verify_resources_release(stage, expected_tag=release_tag)
        for name in [*names, 'SHA256SUMS']:
            (stage / name).replace(out_dir / name)
    return manifest


def verify_archive(path: Path, databases: tuple[str, ...] = ()) -> None:
    client_base.verify_zip(path)
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError(f'Duplicate ZIP members in {path.name}')
        for name in names:
            common.relative_path(name.rstrip('/'))
        for name in databases:
            if name not in names:
                raise ValueError(f'Missing SQLite database {name} in {path.name}')
            connection = sqlite3.connect(':memory:')
            try:
                connection.deserialize(archive.read(name))
                if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise ValueError(f'Corrupt SQLite database {name} in {path.name}')
            except sqlite3.DatabaseError as error:
                raise ValueError(f'Corrupt SQLite database {name} in {path.name}: {error}') from error
            finally:
                connection.close()


def verify_resources_release(dist_dir: Path, *, expected_tag: str | None = None) -> dict:
    manifest_path = common.contained_path(dist_dir, 'manifest.json')
    if not manifest_path.is_file():
        raise ValueError('Missing manifest.json')
    try:
        manifest = json.loads(manifest_path.read_bytes())
        tag = manifest['release_tag']
        if (manifest['schema_version'] != 2 or manifest['base_client_version'] != '59.4'
                or not isinstance(tag, str) or not re.fullmatch(r'v[^/\s]+-resources', tag)
                or not isinstance(manifest['built_at'], str) or not isinstance(manifest['source_commit_sha'], str)):
            raise ValueError('Invalid release manifest header')
        if expected_tag is not None and tag != expected_tag:
            raise ValueError(f'Release tag mismatch: {tag}')
        modules = manifest['modules']
        if not isinstance(modules, dict) or set(modules) != set(MODULES):
            raise ValueError('Invalid release modules')
        names = {'manifest.json'}
        for name in MODULES:
            record = modules[name]
            expected = f'{name}-bundle.zip'
            if (record['bundle'] != expected or type(record['size']) is not int or record['size'] < 0
                    or not re.fullmatch(r'[a-f0-9]{64}', record['sha256'])
                    or not re.fullmatch(r'[a-f0-9]{64}', record['input_hash'])):
                raise ValueError(f'Invalid manifest entry: {name}')
            path = common.contained_path(dist_dir, expected)
            if not path.is_file() or path.stat().st_size != record['size'] or common.checksum(path) != record['sha256']:
                raise ValueError(f'Missing bundle or digest mismatch: {expected}')
            names.add(expected)
        preview_manifest = validate_previews.validate(dist_dir)
        if modules['previews']['shards'] != preview_manifest['shards']:
            raise ValueError('Preview shard manifest mismatch')
        names.update(shard['bundle'] for shard in preview_manifest['shards'])
        archive_names = set()
        for path in dist_dir.glob('*.zip'):
            common.contained_path(dist_dir, path.name)
            archive_names.add(path.name)
        extra_archives = archive_names - names
        if extra_archives:
            raise ValueError(f'Unexpected ZIP archives: {sorted(extra_archives)}')
        client_base.verify_checksums(dist_dir, names)
        for name in MODULES:
            verify_archive(common.contained_path(dist_dir, modules[name]['bundle']), DATABASES.get(name, ()))
        for shard in preview_manifest['shards']:
            verify_archive(common.contained_path(dist_dir, shard['bundle']))
        release_validation.verify_modules(dist_dir, preview_manifest)
        return manifest
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError, OSError, sqlite3.Error, zipfile.BadZipFile) as error:
        raise ValueError(f'Invalid resources release: {error}') from error


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify-only', type=Path, metavar='DIST_DIR')
    parser.add_argument('--release-tag')
    parser.add_argument('--out-dir', type=Path)
    parser.add_argument('--unit-db', type=Path)
    parser.add_argument('--item-db', type=Path)
    parser.add_argument('--live-db', type=Path)
    parser.add_argument('--live-overlay', type=Path)
    parser.add_argument('--beatmaps-dir', type=Path)
    previews = parser.add_mutually_exclusive_group()
    previews.add_argument('--previews-dir', type=Path)
    previews.add_argument('--extract-previews', action='store_true')
    parser.add_argument('--audio-index', type=Path)
    parser.add_argument('--max-shard-bytes', type=int, default=build_previews.DEFAULT_MAX_SHARD_BYTES)
    parser.add_argument('--metadata-dir', type=Path, default=ROOT / 'metadata')
    parser.add_argument('--source-commit-sha', default='')
    parser.add_argument('--common-assets', type=Path)
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--dlapi-url', default=extract_official.DEFAULT_DLAPI)
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--allow-missing-beatmaps', action='store_true', help='Record missing referenced charts in metadata')
    args = parser.parse_args()
    try:
        if args.verify_only:
            verify_resources_release(args.verify_only, expected_tag=args.release_tag)
        else:
            required = ('release_tag', 'out_dir', 'unit_db', 'item_db', 'live_db', 'beatmaps_dir')
            if any(getattr(args, name) is None for name in required):
                parser.error('Building requires --release-tag, --out-dir, --unit-db, --item-db, --live-db and --beatmaps-dir')
            values = vars(args)
            values.pop('verify_only')
            build_release(**values)
    except (ValueError, OSError, sqlite3.Error, zipfile.BadZipFile) as error:
        print(f'Resources release failed: {error}', file=sys.stderr)
        return 1
    print('Resources release verified')
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
