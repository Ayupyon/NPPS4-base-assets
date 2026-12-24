"""Validate the official ZIP-range audio index against the live master."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from scripts import common

# The official 59.4 index omits this track because it is in common-assets.zip.
COMMON_ASSET_AUDIO = frozenset({'assets/sound/music/m_001.mp3'})
MAX_AUDIO_BYTES = 20 * 1024 * 1024


def validate_url(value: object) -> None:
    if not isinstance(value, str) or any(ord(char) <= 32 or char == '\\' for char in value):
        raise ValueError(f'Invalid audio index URL: {value!r}')
    parsed = urlsplit(value)
    try:
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None or parsed.port == 0:
            raise ValueError(f'Invalid audio index URL: {value!r}')
    except ValueError as error:
        raise ValueError(f'Invalid audio index URL: {value!r}') from error


def sound_paths(database: sqlite3.Connection) -> set[str]:
    columns = {row[1] for row in database.execute('PRAGMA table_info(live_track_m)')}
    if 'sound_asset' not in columns:
        raise ValueError('live_track_m lacks sound_asset')
    return {common.relative_path(row[0].removeprefix('external/'))
            for row in database.execute('SELECT sound_asset FROM live_track_m') if row[0]}


def validate(index: object, database: sqlite3.Connection) -> dict:
    if not isinstance(index, dict) or type(index.get('schema_version')) is not int or index['schema_version'] != 1:
        raise ValueError('Invalid official audio index schema_version')
    validate_url(index.get('base_url'))
    entries = index.get('entries')
    if not isinstance(entries, dict):
        raise ValueError('Invalid official audio index entries')
    for path, entry in entries.items():
        if not common.relative_path(path).startswith('assets/sound/') or not isinstance(entry, dict):
            raise ValueError(f'Invalid audio index entry: {path!r}')
        validate_url(entry.get('url'))
        member = common.relative_path(entry.get('member'))
        if member.removeprefix('external/') != path:
            raise ValueError(f'{path}: audio member path differs from index key')
        for field in ('local_header_offset', 'compressed_size', 'uncompressed_size', 'compress_type', 'crc32'):
            value = entry.get(field)
            if type(value) is not int or value < 0 or value > 2**64 - 1:
                raise ValueError(f'{path}: invalid {field}')
        if (entry['compress_type'] not in (0, 8) or entry['crc32'] > 0xffffffff
                or not entry['compressed_size'] or not entry['uncompressed_size']
                or max(entry['compressed_size'], entry['uncompressed_size']) > MAX_AUDIO_BYTES):
            raise ValueError(f'{path}: unsupported audio ZIP member metadata')
    missing = sound_paths(database) - entries.keys() - COMMON_ASSET_AUDIO
    if missing:
        raise ValueError(f'Missing official audio index entries ({len(missing)}): {", ".join(sorted(missing)[:10])}')
    return index


def load(path: Path, database: sqlite3.Connection) -> dict:
    try:
        return validate(json.loads(path.read_bytes()), database)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError(f'Invalid official audio index {path}: {error}') from error
