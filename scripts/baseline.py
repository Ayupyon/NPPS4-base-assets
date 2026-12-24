"""Shared helpers for compiling immutable baseline modules."""
from __future__ import annotations

import datetime
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts import common


def built_at() -> str:
    seconds = int(os.environ.get('SOURCE_DATE_EPOCH', '0'))
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).isoformat().replace('+00:00', 'Z')


def copy_database(source: Path, target: Path) -> None:
    if not source.is_file():
        raise FileNotFoundError(source)
    shutil.copyfile(source, target)
    differences = common.verify_databases(source, target)
    if differences:
        raise ValueError('Database copy differs: ' + '; '.join(differences))


def integrity(path: Path) -> None:
    with closing(common.open_read_only(path)) as database:
        if [tuple(row) for row in database.execute('PRAGMA integrity_check')] != [('ok',)]:
            raise ValueError(f'Invalid SQLite database: {path}')


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(common.json_bytes(value))


def prepare(output: Path, name: str) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    directory = output / name
    if directory.exists():
        raise FileExistsError(f'Module output already exists: {directory}')
    directory.mkdir()
    return directory


def package(output: Path, name: str) -> dict:
    directory = output / name
    files = {path.relative_to(directory).as_posix(): path for path in directory.rglob('*') if path.is_file()}
    bundle = output / f'{name}-bundle.zip'
    common.write_zip(bundle, files)
    return {'bundle': bundle.name, 'size': bundle.stat().st_size, 'sha256': common.checksum(bundle)}
