"""Acquire and compose official previews from microdl, ZIP ranges, and a local bundle."""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import io
import json
import os
import shutil
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import zipfile
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import asdict
from pathlib import Path, PurePosixPath

from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import unpad
from PIL import Image

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import common
from scripts.previews import http_pool, klab_images, range_zip, unit_compositor
from scripts.previews.progress import Progress

DEFAULT_DLAPI = 'https://ll.sif.moe/npps4_dlapi'
GAME_VERSION = '59.4'
USER_AGENT = 'sif-official-previews/1'
ROOT = Path(__file__).resolve().parents[2]


def image_candidates(target: str) -> tuple[str, ...]:
    path = PurePosixPath(common.relative_path(target.removeprefix('external/')))
    stem = str(path.with_suffix(''))
    return tuple(dict.fromkeys((str(path), str(path) + '.imag', stem + '.imag', str(path) + '.texb', stem + '.texb', str(path.with_name(f'tx_{path.stem}.texb')))))


def decrypt_row(row: dict, release_info: dict) -> dict:
    row = dict(row)
    tag = row.get('release_tag')
    if not tag:
        return row
    identity = str(row.get('_encryption_release_id'))
    if identity not in release_info:
        raise ValueError(f'Missing release key {identity}')
    try:
        key = base64.b64decode(release_info[identity], validate=True)
        data = base64.b64decode(tag, validate=True)
        value = json.loads(unpad(AES.new(key, AES.MODE_CBC, iv=data[:16]).decrypt(data[16:]), AES.block_size))
        if not isinstance(value, dict):
            raise ValueError('release row is not an object')
        row.update(value)
        return row
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        raise ValueError(f'Invalid encrypted release row {identity}') from error


def rows(database: sqlite3.Connection, table: str, release_info: dict) -> list[dict]:
    return [decrypt_row(dict(row), release_info) for row in database.execute(f'SELECT * FROM "{table}"')]


def card_database(data: bytes) -> sqlite3.Connection:
    database = sqlite3.connect(':memory:')
    database.deserialize(data)
    database.row_factory = sqlite3.Row
    if database.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        database.close()
        raise ValueError('Invalid card database')
    return database


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.part-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def retry(operation, attempts: int = 4):
    for attempt in range(attempts):
        try:
            return operation()
        except ssl.SSLCertVerificationError:
            raise
        except urllib.error.HTTPError as error:
            if 400 <= error.code < 500 and error.code not in (408, 429):
                raise
            if attempt + 1 == attempts:
                raise
            time.sleep(0.25 * 2**attempt)
        except (OSError, ValueError, http.client.HTTPException, zipfile.BadZipFile, zlib.error):
            if attempt + 1 == attempts:
                raise
            time.sleep(0.25 * 2**attempt)


def verified(data: bytes, metadata: dict) -> bool:
    checksums = metadata.get('checksums', metadata)
    return (bool(checksums.get('sha256') or checksums.get('md5')) and len(data) == metadata.get('size') and
            (not checksums.get('sha256') or hashlib.sha256(data).hexdigest() == checksums['sha256']) and
            (not checksums.get('md5') or hashlib.md5(data).hexdigest() == checksums['md5']))


class Downloader:
    def __init__(self, base_url: str, cache_dir: Path):
        self.base_url = base_url.rstrip('/')
        self.cache = cache_dir / hashlib.sha256(self.base_url.encode()).hexdigest()[:16]
        self.cache.mkdir(parents=True, exist_ok=True)
        self.pool = http_pool.HTTPPool()

    def close(self) -> None:
        self.pool.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def request(self, url: str, payload: dict | None = None) -> bytes:
        data = None if payload is None else json.dumps(payload).encode()
        headers = {'User-Agent': USER_AGENT}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        return retry(lambda: self.pool.request(url, data=data, headers=headers, timeout=30))

    def metadata(self, filename: str, url: str) -> bytes:
        path = self.cache / filename
        if path.is_file():
            data = path.read_bytes()
            try:
                self.validate_metadata(filename, data)
                return data
            except (ValueError, sqlite3.Error):
                pass
        data = self.request(url)
        self.validate_metadata(filename, data)
        atomic_write(path, data)
        return data

    @staticmethod
    def validate_metadata(filename: str, data: bytes) -> None:
        if filename.endswith('.json'):
            if not isinstance(json.loads(data), dict):
                raise ValueError(f'Invalid metadata: {filename}')
        elif filename == 'card.db_':
            with closing(card_database(data)):
                pass

    def api(self, endpoint: str, payload: dict | None = None):
        return json.loads(self.request(f'{self.base_url}/{endpoint}', payload))

    def raw(self, name: str, url: str, metadata: dict) -> bytes:
        key = common.sha256_bytes((name + json.dumps(metadata, sort_keys=True)).encode())
        path = self.cache / 'raw' / key[:2] / key
        if path.is_file():
            data = path.read_bytes()
            if verified(data, metadata):
                return data
        data = self.request(url)
        if not verified(data, metadata):
            raise ValueError(f'Download checksum or size mismatch: {name}')
        atomic_write(path, data)
        return data

    def archive_members(self, url: str) -> dict[str, range_zip.Member]:
        path = self.cache / 'directories' / (common.sha256_bytes(url.encode()) + '.json')
        if path.is_file():
            try:
                return {name: range_zip.Member(**entry) for name, entry in json.loads(path.read_bytes()).items()}
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        members = retry(lambda: range_zip.scan_zip(url, pool=self.pool))
        atomic_write(path, common.json_bytes({name: asdict(entry) for name, entry in members.items()}))
        return members

    def archive_file(self, member: range_zip.Member) -> bytes:
        key = common.sha256_bytes(common.json_bytes(asdict(member)))
        path = self.cache / 'raw-zip' / key[:2] / key
        if path.is_file():
            data = path.read_bytes()
            if len(data) == member.uncompressed_size and zlib.crc32(data) == member.crc32:
                return data
        data = retry(lambda: range_zip.extract_member(member, pool=self.pool))
        atomic_write(path, data)
        return data

    def package_urls(self) -> list[str]:
        updates = self.api('api/v1/update', {'version': '0.0', 'platform': 1})
        updates.sort(key=lambda row: tuple(map(int, row['version'].split('.'))), reverse=True)
        batch_zero = self.api('api/v1/batch', {'package_type': 0, 'platform': 1, 'exclude': []})
        batch_one = self.api('api/v1/batch', {'package_type': 1, 'platform': 1, 'exclude': []})
        result, seen = [], set()
        provider = urllib.parse.urlsplit(self.base_url)
        for row in [*updates, *batch_zero, *batch_one]:
            url = urllib.parse.urlsplit(urllib.parse.urljoin(self.base_url + '/', row['url']))
            if url.scheme == 'http' and provider.scheme == 'https' and url.netloc == provider.netloc:
                url = url._replace(scheme='https')
            value = url.geturl()
            if value not in seen:
                seen.add(value)
                result.append(value)
        return result


class ImageSources:
    def __init__(self, downloader: Downloader, microdl: dict, archives: dict[str, list], common_zip: Path | None):
        self.downloader = downloader
        self.microdl = microdl
        self.archives = archives
        self.bundle = zipfile.ZipFile(common_zip) if common_zip else None
        self.bundle_lock = threading.Lock()
        self.common_names = {name.removeprefix('external/'): name for name in self.bundle.namelist()} if self.bundle else {}

    def close(self):
        if self.bundle:
            self.bundle.close()

    def read_common(self, name: str) -> bytes:
        if self.bundle is None:
            raise ValueError('No common-assets archive is open')
        with self.bundle_lock:
            return self.bundle.read(name)

    def candidates(self, virtual: str):
        names = image_candidates(virtual)
        for name in names:
            if name in self.microdl:
                url = self.downloader.base_url + '/archive-root/iOS/package/59.4/microdl/' + urllib.parse.quote(name, safe='/')
                yield name, lambda name=name, url=url: self.downloader.raw(name, url, self.microdl[name])
        for name in names:
            for member in self.archives.get(name, []):
                yield member.member, lambda member=member: self.downloader.archive_file(member)
        if self.bundle:
            for name in names:
                if name in self.common_names:
                    actual = self.common_names[name]
                    yield actual, lambda actual=actual: self.read_common(actual)

    def image(self, virtual: str) -> Image.Image:
        errors = []
        for name, fetch in self.candidates(virtual):
            try:
                data = fetch()
                if name.endswith(('.texb', '.imag')):
                    def references(path):
                        for reference_name, reference_fetch in self.candidates(path):
                            try:
                                yield klab_images.decrypt(reference_name, reference_fetch())
                            except (ValueError, OSError, http.client.HTTPException, zipfile.BadZipFile, zlib.error) as error:
                                errors.append(f'{reference_name}: {error}')
                    raster = klab_images.decode_members(virtual + '.imag', klab_images.decrypt(name, data), references)
                    return Image.frombytes('RGBA', (raster.width, raster.height), raster.pixels)
                with Image.open(io.BytesIO(data)) as image:
                    image.load()
                    return image.convert('RGBA')
            except (ValueError, OSError, http.client.HTTPException, zipfile.BadZipFile, zlib.error) as error:
                errors.append(f'{name}: {error}')
        raise ValueError(f"{virtual}: " + ('; '.join(errors) if errors else 'not found in any source'))


def collect_published_unit_images(units: dict, stills: list) -> set[str]:
    """Collect native unit icons and stills that have public preview paths."""
    images = set()
    for unit in units.values():
        for field in ('normal_icon_asset', 'normal_icon_asset_en', 'rank_max_icon_asset', 'rank_max_icon_asset_en'):
            if unit.get(field):
                images.add(unit_compositor.asset_path(unit[field]))
    images.update(unit_compositor.asset_path(still[field]) for still in stills for field in ('still_asset', 'still_asset_en') if still.get(field))
    return images


def collect_unit_images(units: dict, cards: dict, types: dict, stills: list) -> set[str]:
    images = collect_published_unit_images(units, stills)
    for unit in units.values():
        for awakened in (False, True):
            card = cards[unit['rank_max_card_id'] if awakened else unit['normal_card_id']]
            images.update(unit_compositor.layer_paths(unit, card, types[unit['unit_type_id']]['name_image_asset'], awakened).values())
    images.update(unit_compositor.frame_preview_paths().values())
    images.update(unit_compositor.background_paths())
    images.update(unit_compositor.asset_path(row[field]) for row in types.values() for field in ('name_image_asset', 'name_image_asset_en') if row.get(field))
    return images


def load_inputs(unit_db: Path, item_db: Path, live_db: Path, card_bytes: bytes, release_info: dict):
    with closing(common.open_read_only(unit_db)) as db:
        units = {row['unit_id']: row for row in rows(db, 'unit_m', release_info)}
        types = {row['unit_type_id']: row for row in rows(db, 'unit_type_m', release_info)}
        navis = {row['unit_navi_asset_id']: row for row in rows(db, 'unit_navi_asset_m', release_info)}
        stills = rows(db, 'multi_unit_asset_m', release_info)
    with closing(card_database(card_bytes)) as db:
        cards = {row['card_id']: row for row in rows(db, 'card_m', release_info)}
    for unit in units.values():
        for identity in (unit['normal_card_id'], unit['rank_max_card_id']):
            if identity not in cards:
                raise ValueError(f"unit {unit['unit_id']}: missing card {identity}")
            card = cards[identity]
            if not card['flash_asset']:
                navi = navis.get(card['unit_navi_asset_id'])
                if not navi or not navi['unit_navi_asset']:
                    raise ValueError(f'card {identity}: missing navi asset')
                card['unit_navi_asset'] = navi['unit_navi_asset']
        if unit['unit_type_id'] not in types or not types[unit['unit_type_id']]['name_image_asset']:
            raise ValueError(f"unit {unit['unit_id']}: missing name plate")
    images = set()
    for database_path, tables in ((item_db, {'kg_item_m': ('image_asset', 'image_asset_en', 'icon_image_asset', 'icon_image_asset_en'), 'recovery_item_m': ('small_asset', 'small_asset_en', 'middle_asset', 'middle_asset_en', 'large_asset', 'large_asset_en')}), (live_db, {'live_track_m': ('title_asset', 'title_asset_en'), 'live_setting_m': ('live_icon_asset', 'live_icon_asset_en')})):
        with closing(common.open_read_only(database_path)) as db:
            for table, fields in tables.items():
                for row in rows(db, table, release_info):
                    for field in fields:
                        if row.get(field):
                            images.add(unit_compositor.asset_path(row[field]))
    published = images | collect_published_unit_images(units, stills)
    images.update(collect_unit_images(units, cards, types, stills))
    return units, cards, types, stills, images, published


def save_png(path: Path, image: Image.Image) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format='PNG', compress_level=6)


def render_outputs(stage: Path, units: dict, cards: dict, types: dict, stills: list, relationships: dict) -> dict:
    index = {}
    failures = []

    def load(path):
        with Image.open(common.contained_path(stage, path)) as image:
            return image.copy()

    def write(virtual, image):
        common.relative_path(virtual)
        save_png(common.contained_path(stage, virtual), image)
        index[virtual] = virtual

    progress = Progress('Rendering units', len(units))
    for completed, unit in enumerate(units.values(), 1):
        identity = unit['unit_id']
        prefix = f'units/official/{identity}'
        name = types[unit['unit_type_id']]['name_image_asset']
        for awakened, role in ((False, 'normal'), (True, 'rank_max')):
            if not awakened and not unit_compositor.include_normal(unit):
                continue
            virtual = f'{prefix}/{role}.png'
            card = cards[unit['rank_max_card_id'] if awakened else unit['normal_card_id']]
            try:
                write(virtual, unit_compositor.render_card(unit, card, name, awakened, load))
            except (OSError, ValueError, KeyError) as error:
                failures.append(f'{virtual}: {error}')
        for virtual, source in unit_compositor.unit_virtual_paths(unit).items():
            try:
                unit_compositor.render_avatar(source, load)
                index[virtual] = source
            except (OSError, ValueError) as error:
                failures.append(f'{virtual}: {error}')
        progress.update(completed)
    for virtual, source in unit_compositor.frame_preview_paths().items():
        try:
            target = common.contained_path(stage, virtual)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(common.contained_path(stage, source), target)
            index[virtual] = virtual
        except (OSError, ValueError) as error:
            failures.append(f'{virtual}: {error}')
    for still in stills:
        if still.get('still_asset'):
            path = unit_compositor.asset_path(still['still_asset'])
            try:
                unit_compositor.render_still(path, load)
            except (OSError, ValueError) as error:
                failures.append(f'{path}: {error}')
    for views in relationships.get('duos', []):
        for view_number, view in enumerate(views):
            try:
                virtual = common.relative_path(view['path'])
                parts = PurePosixPath(virtual).parts
                if parts[0] == 'asset':
                    source = common.relative_path(virtual.removeprefix('asset/'))
                    unit_compositor.render_still(source, load)
                elif len(parts) == 4 and parts[:2] == ('pair', 'v4'):
                    left, right = int(parts[2]), int(PurePosixPath(parts[3]).stem)
                    role = 'pair' if view_number == 0 else 'pair_rank_max'
                    source = f"units/official/{view['ids'][0]}/{role}.png"
                    write(source, unit_compositor.render_pair(cards[left], cards[right], load))
                else:
                    raise ValueError(f"Invalid pair path: {virtual}")
                for identity in view['ids']:
                    prefix = f'units/official/{identity}'
                    role = 'pair' if view_number == 0 else 'pair_rank_max'
                    index[f'{prefix}/{role}.png'] = source
                    if len(views) == 1:
                        index[f'{prefix}/pair_rank_max.png'] = source
            except (OSError, ValueError, KeyError, IndexError) as error:
                failures.append(f"{view.get('path', '<missing path>')}: {error}")
    if failures:
        raise ValueError('Invalid composite assets:\n' + '\n'.join(failures))
    return index


def scan_packages(downloader: Downloader, urls: list[str], workers: int, workload_total: int) -> list[dict]:
    """Scan concurrently while retaining source priority in the returned list."""
    # Full extractions can have fewer than 500 archives but still scan for thousands of images.
    progress = Progress('Scanning packages', len(urls), interval=100, workload_total=workload_total)
    directories: list[dict] = [{} for _ in urls]
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(downloader.archive_members, url): index for index, url in enumerate(urls)}
        for completed, future in enumerate(as_completed(futures), 1):
            directories[futures[future]] = future.result()
            progress.update(completed)
    return directories


def acquire_images(source: ImageSources, stage: Path, targets: set[str], workers: int) -> None:
    """Decode every input before publishing any previews."""
    def acquire(path):
        try:
            save_png(common.contained_path(stage, path), source.image(path))
            return None
        except (ValueError, OSError, http.client.HTTPException, zipfile.BadZipFile, zlib.error) as error:
            return f'{path}: {error}'

    progress = Progress('Acquiring images', len(targets))
    failures = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(acquire, path): path for path in sorted(targets)}
        for completed, future in enumerate(as_completed(futures), 1):
            error = future.result()
            if error:
                failures.append((futures[future], error))
            progress.update(completed)
    if failures:
        raise ValueError('Missing or corrupt assets:\n' + '\n'.join(error for _, error in sorted(failures)))


def extract(args) -> dict:
    if args.workers < 1:
        raise ValueError('--workers must be positive')
    if args.cache_dir.resolve().is_relative_to(args.out_dir.resolve()):
        raise ValueError('Cache directory must be separate from output')
    downloader = Downloader(args.dlapi_url, args.cache_dir)
    try:
        return extract_with_downloader(args, downloader)
    finally:
        downloader.close()


def extract_with_downloader(args, downloader: Downloader) -> dict:
    release_info = json.loads(downloader.metadata('release_info.json', downloader.base_url + '/api/v1/release_info'))
    card_data = downloader.metadata('card.db_', downloader.base_url + '/api/v1/getdb/card')
    microdl = json.loads(downloader.metadata('microdl_ios.json', downloader.base_url + '/archive-root/iOS/package/59.4/microdl/info.json'))
    units, cards, types, stills, targets, published = load_inputs(args.unit_db, args.item_db, args.live_db, card_data, release_info)
    urls = downloader.package_urls()
    directories = scan_packages(downloader, urls, args.workers, len(targets))
    archives = defaultdict(list)
    audio = {}
    for directory in directories:
        for name, member in directory.items():
            if name.startswith('assets/sound/music/') and name.endswith('.mp3'):
                audio.setdefault(name, asdict(member))
            elif name.endswith(('.png', '.imag', '.texb', '.jpg', '.jpeg')):
                archives[name].append(member)
    source = ImageSources(downloader, microdl, archives, args.common_assets)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix='.extract-', dir=args.out_dir) as temporary:
            stage = Path(temporary)
            acquire_images(source, stage, targets, args.workers)
            relationships = json.loads(args.relationships.read_text(encoding='utf-8'))
            index = {path: path for path in published}
            index.update(render_outputs(stage, units, cards, types, stills, relationships))
            for relative in sorted(set(index.values())):
                source_path = common.contained_path(stage, relative)
                target = common.contained_path(args.out_dir, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                source_path.replace(target)
            atomic_write(args.out_dir / 'index.json', common.json_bytes(index))
            atomic_write(args.audio_index_out, common.json_bytes({'schema_version': 1, 'base_url': downloader.base_url, 'entries': audio}))
            return index
    finally:
        source.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dlapi-url', default=DEFAULT_DLAPI)
    parser.add_argument('--cache-dir', type=Path, default=ROOT / 'cache')
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--common-assets', type=Path)
    parser.add_argument('--unit-db', type=Path, required=True)
    parser.add_argument('--item-db', type=Path, required=True)
    parser.add_argument('--live-db', type=Path, required=True)
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--audio-index-out', type=Path, required=True)
    parser.add_argument('--relationships', type=Path, default=ROOT / 'metadata/units/relationships.json')
    args = parser.parse_args()
    try:
        index = extract(args)
    except (ValueError, OSError, http.client.HTTPException, sqlite3.Error, zipfile.BadZipFile, zlib.error) as error:
        print(f'Extraction failed: {error}', file=sys.stderr)
        return 1
    print(f'Extracted {len(index)} preview paths')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
