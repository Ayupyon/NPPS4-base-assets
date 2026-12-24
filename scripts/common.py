"""Shared deterministic serialization, path, ZIP and SQLite helpers."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import zipfile
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path, PurePosixPath

ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


def relative_path(value: str) -> str:
    if not isinstance(value, str) or not value or any(ord(character) < 32 or ord(character) == 127 or character in "\\:" for character in value):
        raise ValueError(f"Invalid relative path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError(f"Invalid relative path: {value!r}")
    return value


def contained_path(root: Path, relative: str) -> Path:
    root = root.resolve()
    result = (root / relative_path(relative)).resolve()
    if not result.is_relative_to(root):
        raise ValueError(f"Path escapes root: {relative}")
    return result


def contained_files(root: Path) -> list[tuple[str, Path]]:
    """Enumerate input files while rejecting escaping links and directory cycles."""
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f'Expected directory: {root}')
    files = []

    def visit(directory: Path, ancestors: set[Path]) -> None:
        for child in sorted(directory.iterdir()):
            relative = child.relative_to(root).as_posix()
            resolved = contained_path(root, relative)
            if resolved.is_dir():
                if resolved in ancestors:
                    raise ValueError(f'Directory symlink cycle: {relative}')
                visit(child, ancestors | {resolved})
            elif resolved.is_file():
                files.append((relative, resolved))
            elif child.is_symlink():
                raise ValueError(f'Broken input symlink: {relative}')

    visit(root, {root})
    return files


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def zip_timestamp() -> tuple[int, int, int, int, int, int]:
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    if epoch is None:
        return ZIP_TIMESTAMP
    try:
        seconds = max(315532800, min(int(epoch), 4354819198))
        return time.gmtime(seconds)[:6]
    except (ValueError, OverflowError, OSError) as error:
        raise ValueError("Invalid SOURCE_DATE_EPOCH") from error


def write_zip(path: Path, files: Mapping[str, Path | bytes], *, compression: int = zipfile.ZIP_STORED) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=compression) as archive:
        for name, source in sorted(files.items()):
            info = zipfile.ZipInfo(relative_path(name), date_time=zip_timestamp())
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            info.compress_type = compression
            data = source.read_bytes() if isinstance(source, Path) else source
            archive.writestr(info, data)


def open_read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def verify_databases(first: Path, second: Path) -> list[str]:
    """Compare schema, integrity, and unordered rows in two SQLite databases."""
    differences = []
    with closing(open_read_only(first)) as left, closing(open_read_only(second)) as right:
        if left.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or right.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            differences.append("integrity_check failed")
        query = "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        left_schema, right_schema = [tuple(row) for row in left.execute(query)], [tuple(row) for row in right.execute(query)]
        if left_schema != right_schema:
            differences.append("schema differs")
        for kind, name, _ in left_schema:
            if kind != "table" or (kind, name) not in {(k, n) for k, n, _ in right_schema}:
                continue
            quoted = '"' + name.replace('"', '""') + '"'
            left_rows = sorted((tuple(row) for row in left.execute(f"SELECT * FROM {quoted}")), key=repr)
            right_rows = sorted((tuple(row) for row in right.execute(f"SELECT * FROM {quoted}")), key=repr)
            if left_rows != right_rows:
                differences.append(f"rows differ: {name}")
    return differences
