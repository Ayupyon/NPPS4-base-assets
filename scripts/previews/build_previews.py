"""Build deterministic, sharded official preview bundles."""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import common
from scripts.previews import pipeline
from scripts.previews.progress import Progress

DEFAULT_MAX_SHARD_BYTES = 104_857_600
BUNDLE_NAME = 'previews-bundle.zip'


def shard_groups(files: dict[str, Path], limit: int) -> list[dict[str, Path]]:
    if limit <= 22:
        raise ValueError('Shard size limit is too small')
    groups, current, size = [], {}, 22
    for name, source in sorted(files.items()):
        length = len(name.encode('utf-8'))
        member_size = source.stat().st_size + 76 + 2 * length
        if member_size + 22 > limit:
            raise ValueError(f'Preview image exceeds shard limit: {name}')
        if current and size + member_size > limit:
            groups.append(current)
            current, size = {}, 22
        current[name] = source
        size += member_size
    if current:
        groups.append(current)
    return groups


def build(sources: dict[str, Path], output: Path, max_shard_bytes: int = DEFAULT_MAX_SHARD_BYTES) -> dict:
    if not sources:
        raise ValueError('Preview sources must not be empty')
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.previews-', dir=output) as temporary:
        stage = Path(temporary)
        writer = pipeline.PreviewWriter(stage)
        progress = Progress('Encoding previews', len(sources))
        items = {}
        for completed, (virtual, source) in enumerate(sorted(sources.items()), 1):
            items[common.relative_path(virtual)] = writer.image(source)
            progress.update(completed)
        shards = []
        for number, group in enumerate(shard_groups(writer.files, max_shard_bytes), 1):
            path = stage / f'previews-shard-{number:03d}.zip'
            common.write_zip(path, group)
            if path.stat().st_size > max_shard_bytes:
                raise ValueError(f'Shard exceeds size budget: {path.name}')
            shards.append({'bundle': path.name, 'size': path.stat().st_size, 'sha256': common.checksum(path), 'files': sorted(group)})
        manifest = {'schema_version': 1, 'variant_schema_version': 2, 'max_shard_bytes': max_shard_bytes, 'shards': shards, 'items': items}
        module = {'schema_version': 1, 'module': 'previews', 'base_client_version': '59.4', 'max_shard_bytes': max_shard_bytes}
        common.write_zip(stage / BUNDLE_NAME, {'manifest.json': common.json_bytes(manifest), 'module.json': common.json_bytes(module)})
        for path in [*(stage / shard['bundle'] for shard in shards), stage / BUNDLE_NAME]:
            path.replace(output / path.name)
        current = {shard['bundle'] for shard in shards}
        for path in output.iterdir():
            if re.fullmatch(r'previews-shard-\d{3,}\.zip', path.name) and path.name not in current:
                path.unlink()
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-dir', type=Path, required=True)
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--max-shard-bytes', type=int, default=DEFAULT_MAX_SHARD_BYTES)
    parser.add_argument('--index', type=Path, help='JSON mapping virtual paths to paths under input-dir')
    args = parser.parse_args()
    if args.index:
        index = json.loads(args.index.read_text(encoding='utf-8'))
        sources = {key: common.contained_path(args.input_dir, value) for key, value in index.items()}
    else:
        sources = {relative: path for relative, path in common.contained_files(args.input_dir) if relative.endswith('.png')}
    try:
        manifest = build(sources, args.out_dir, args.max_shard_bytes)
    except (OSError, ValueError) as error:
        print(f'Preview build failed: {error}', file=sys.stderr)
        return 1
    print(f"Built {len(manifest['items'])} previews in {len(manifest['shards'])} shards")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
