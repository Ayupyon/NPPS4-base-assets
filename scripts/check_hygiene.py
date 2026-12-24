"""Reject bulk and generated assets in the source tree."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

FORBIDDEN_EXTENSIONS = {'.db_', '.sqlite', '.sqlite3', '.webp', '.zip', '.mp3', '.acb', '.texb', '.imag', '.apk', '.ipa', '.png', '.jpg', '.jpeg'}
FORBIDDEN_PREFIXES = ('units/official/', 'items/general/', 'items/recovery/', 'songs/tracks/', 'previews/images/', 'build/', 'dist/', 'cache/')
MAX_FILE_BYTES = 2 * 1024 * 1024


def inspect(root: Path, paths: list[str], max_bytes: int = MAX_FILE_BYTES) -> list[str]:
    errors = []
    root = root.resolve()
    for name in sorted(paths):
        candidate = Path(name)
        path = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        if not path.is_relative_to(root):
            errors.append(f'{name}: outside root')
            continue
        relative = path.relative_to(root).as_posix()
        if any(relative.startswith(prefix) for prefix in FORBIDDEN_PREFIXES):
            errors.append(f'{relative}: forbidden directory')
        if path.suffix.lower() in FORBIDDEN_EXTENSIONS:
            errors.append(f'{relative}: forbidden extension')
        if not path.is_file():
            errors.append(f'{relative}: missing file')
        elif path.stat().st_size > max_bytes:
            errors.append(f'{relative}: exceeds {max_bytes} bytes')
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--max-bytes', type=int, default=MAX_FILE_BYTES)
    parser.add_argument('paths', nargs='*', help='Files or directories to inspect; default: Git tracked files')
    args = parser.parse_args()
    if args.max_bytes < 1:
        parser.error('--max-bytes must be positive')
    if args.paths:
        paths = []
        for name in args.paths:
            candidate = Path(name)
            path = candidate if candidate.is_absolute() else args.root / candidate
            if path.is_dir():
                paths.extend(str(child.resolve()) for child in path.rglob('*') if child.is_file())
            else:
                paths.append(name)
    else:
        result = subprocess.run(['git', '-C', str(args.root), 'ls-files', '-z'], check=True, stdout=subprocess.PIPE)
        paths = [name.decode('utf-8') for name in result.stdout.split(b'\0') if name]
    errors = inspect(args.root, paths, args.max_bytes)
    if errors:
        print('\n'.join(errors), file=sys.stderr)
        return 1
    print(f'Hygiene OK ({len(paths)} files)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
