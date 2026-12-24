"""Package and verify the immutable client baseline archives."""
from __future__ import annotations
import argparse
import posixpath
import re
import shutil
import stat
import sys
import zipfile
import zlib
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import common

ARCHIVES = ('android-assets.zip', 'common-assets.zip', 'ios-assets.zip')


def verify_members(archive: zipfile.ZipFile) -> None:
    """Reject archive paths and Unix file types that are unsafe to extract."""
    seen = {}
    for entry in archive.infolist():
        name = entry.orig_filename
        if ('\x00' in name or '\\' in name or name.startswith('/') or re.match(r'^[A-Za-z]:', name)
                or not name or any(part == '..' for part in name.split('/'))):
            raise ValueError(f'Unsafe ZIP member path: {name!r}')
        normalized = posixpath.normpath(name.rstrip('/'))
        if normalized in ('', '.') or normalized in seen:
            raise ValueError(f'Duplicate or colliding ZIP member: {name!r}')
        file_type = stat.S_IFMT(entry.external_attr >> 16)
        if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise ValueError(f'Unsupported ZIP member type: {name!r}')
        if (file_type == stat.S_IFDIR and not entry.is_dir()) or (file_type == stat.S_IFREG and entry.is_dir()):
            raise ValueError(f'Inconsistent ZIP member type: {name!r}')
        seen[normalized] = entry.is_dir()
    for name in seen:
        parent = posixpath.dirname(name)
        while parent:
            if parent in seen and not seen[parent]:
                raise ValueError(f'ZIP file conflicts with directory: {parent!r}')
            parent = posixpath.dirname(parent)


def verify_zip(path: Path) -> None:
    if not path.is_file():
        raise ValueError(f'Missing archive: {path}')
    try:
        with zipfile.ZipFile(path) as archive:
            verify_members(archive)
            bad = archive.testzip()
            if bad is not None:
                raise ValueError(f'CRC failure in {path.name}: {bad}')
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error) as error:
        raise ValueError(f'Unreadable or corrupt ZIP {path}: {error}') from error


def write_checksums(directory: Path, names: list[str] | tuple[str, ...]) -> None:
    target = common.contained_path(directory, 'SHA256SUMS')
    target.write_text(''.join(f'{common.checksum(common.contained_path(directory, name))}  {name}\n' for name in sorted(names)), encoding='utf-8')


def read_checksums(directory: Path) -> dict[str, str]:
    path = common.contained_path(directory, 'SHA256SUMS')
    if not path.is_file():
        raise ValueError(f'Missing checksums: {path}')
    result = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        match = re.fullmatch(r'([a-f0-9]{64})  ([^\s/\\]+)', line)
        if not match or match[2] in result:
            raise ValueError(f'Invalid checksum line in {path}: {line!r}')
        result[match[2]] = match[1]
    return result


def verify_checksums(directory: Path, names: set[str]) -> None:
    entries = read_checksums(directory)
    if set(entries) != names:
        raise ValueError(f'Checksum entries differ: missing={sorted(names - entries.keys())}, extra={sorted(entries.keys() - names)}')
    for name, digest in entries.items():
        path = common.contained_path(directory, name)
        if not path.is_file():
            raise ValueError(f'Missing file: {path}')
        if common.checksum(path) != digest:
            raise ValueError(f'Checksum mismatch: {name}')


def package(input_dir: Path, out_dir: Path) -> None:
    common.contained_files(input_dir)
    for name in ARCHIVES:
        verify_zip(common.contained_path(input_dir, name))
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in ARCHIVES:
        source, destination = common.contained_path(input_dir, name), common.contained_path(out_dir, name)
        if source.resolve() != destination.resolve():
            shutil.copyfile(source, destination)
    write_checksums(out_dir, ARCHIVES)


def verify(directory: Path) -> None:
    files = common.contained_files(directory)
    extras = {name for name, _ in files if '/' not in name and name.endswith('.zip')} - set(ARCHIVES)
    if extras:
        raise ValueError(f'Unexpected ZIP archives: {sorted(extras)}')
    for name in ARCHIVES:
        verify_zip(common.contained_path(directory, name))
    verify_checksums(directory, set(ARCHIVES))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--package', action='store_true')
    action.add_argument('--generate-checksums', action='store_true')
    action.add_argument('--verify', type=Path, metavar='DIR')
    parser.add_argument('--input-dir', type=Path)
    parser.add_argument('--out-dir', type=Path)
    args = parser.parse_args()
    try:
        if args.verify:
            verify(args.verify)
        else:
            source = args.input_dir or (args.out_dir if args.generate_checksums else None)
            destination = args.out_dir or (source if args.generate_checksums else None)
            if source is None or destination is None:
                parser.error('--package needs --input-dir and --out-dir')
            package(source, destination)
    except (ValueError, OSError, UnicodeError) as error:
        print(f'Client baseline verification failed: {error}', file=sys.stderr)
        return 1
    print('Client baseline verified')
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
