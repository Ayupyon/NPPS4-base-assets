"""Verify a preview bundle, detached shards, and every indexed WebP."""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
import zipfile
from pathlib import Path

from PIL import Image

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import common
from scripts.previews.pipeline import VARIANT_LIMITS


class PreviewError(ValueError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise PreviewError(message)


def verify_blob(name: str, data: bytes, entry: dict) -> None:
    digest = common.sha256_bytes(data)
    require(name == f'images/{digest[:2]}/{digest}.webp', f'{name}: invalid content address or SHA-256')
    require(entry.get('sha256') == digest and entry.get('size') == len(data), f'{name}: digest or size mismatch')
    require(data[:4] == b'RIFF' and data[8:12] == b'WEBP' and entry.get('content_type') == 'image/webp', f'{name}: invalid WebP magic')
    with Image.open(io.BytesIO(data)) as image:
        require(image.format == 'WEBP' and image.size == (entry.get('width'), entry.get('height')) and min(image.size) > 0, f'{name}: dimensions mismatch')
        image.load()


def validate(directory: Path) -> dict:
    bundle = common.contained_path(directory, 'previews-bundle.zip')
    try:
        with zipfile.ZipFile(bundle) as archive:
            require(sorted(archive.namelist()) == ['manifest.json', 'module.json'], 'Invalid preview bundle contents')
            require(archive.testzip() is None, 'Preview bundle CRC failure')
            manifest = json.loads(archive.read('manifest.json'))
            module = json.loads(archive.read('module.json'))
        require(type(manifest.get('schema_version')) is int and manifest['schema_version'] == 1
                and type(manifest.get('variant_schema_version')) is int and manifest['variant_schema_version'] == 2, 'Unsupported preview schema')
        limit = manifest.get('max_shard_bytes')
        require(type(limit) is int and limit > 22, 'Invalid shard size limit')
        require(module.get('module') == 'previews' and type(module.get('schema_version')) is int and module['schema_version'] == 1
                and module.get('base_client_version') == '59.4' and type(module.get('max_shard_bytes')) is int
                and module['max_shard_bytes'] == limit, 'Invalid preview module')
        items = manifest.get('items')
        require(isinstance(items, dict) and bool(items), 'Preview items must not be empty')
        needed = {}
        default_fields = ('file', 'sha256', 'size', 'content_type', 'width', 'height')
        for virtual, item in items.items():
            common.relative_path(virtual)
            require(isinstance(item, dict), f'{virtual}: invalid item')
            variants = item.get('variants')
            require(isinstance(variants, dict) and set(variants) == set(VARIANT_LIMITS), f'{virtual}: invalid variants')
            require(all(isinstance(entry, dict) for entry in variants.values()), f'{virtual}: invalid variant')
            require(all(item.get(key) == variants['full'].get(key) for key in default_fields), f'{virtual}: default differs from full')
            for tier, entry in variants.items():
                name = common.relative_path(entry['file'])
                require(re.fullmatch(r'images/[0-9a-f]{2}/[0-9a-f]{64}\.webp', name) is not None, f'{virtual}: invalid image path')
                require(type(entry.get('width')) is int and type(entry.get('height')) is int and min(entry['width'], entry['height']) > 0, f'{virtual}: invalid dimensions')
                bound = VARIANT_LIMITS[tier]
                require(bound is None or max(entry['width'], entry['height']) <= bound, f'{virtual}: {tier} exceeds limit')
                if name in needed:
                    require(all(needed[name].get(k) == entry.get(k) for k in default_fields), f'{name}: conflicting entries')
                needed[name] = entry
        shards = manifest.get('shards')
        require(isinstance(shards, list) and bool(shards), 'Preview shard list must not be empty')
        seen = set()
        for index, shard in enumerate(shards, 1):
            name = f'previews-shard-{index:03d}.zip'
            require(shard.get('bundle') == name, f'Invalid shard name or order: {name}')
            path = common.contained_path(directory, name)
            require(path.is_file(), f'Missing shard: {name}')
            require(path.stat().st_size == shard.get('size') and path.stat().st_size <= limit and common.checksum(path) == shard.get('sha256'), f'{name}: checksum or size mismatch')
            files = shard.get('files')
            require(isinstance(files, list) and files == sorted(set(files)) and not seen.intersection(files), f'{name}: invalid file list')
            with zipfile.ZipFile(path) as archive:
                require(archive.namelist() == files, f'{name}: unexpected ZIP members')
                for filename in files:
                    require(filename in needed, f'{name}: unindexed member {filename}')
                    verify_blob(filename, archive.read(filename), needed[filename])
            seen.update(files)
        require(seen == set(needed), f'Preview shards missing blobs: {sorted(set(needed) - seen)}')
        return manifest
    except (AttributeError, KeyError, TypeError, OSError, zipfile.BadZipFile, json.JSONDecodeError) as error:
        raise PreviewError(str(error)) from error


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--previews-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        manifest = validate(args.previews_dir)
    except (PreviewError, ValueError) as error:
        print(f'Preview validation failed: {error}', file=sys.stderr)
        return 1
    print(f"Validated {len(manifest['items'])} preview entries")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
