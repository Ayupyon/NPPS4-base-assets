"""Derive the official preview contract from bundled masters and catalog data."""
from __future__ import annotations

import json
import sqlite3

from scripts import common
from scripts.previews import unit_compositor

IMAGE_COLUMNS = {
    'kg_item_m': ('image_asset', 'image_asset_en', 'icon_image_asset', 'icon_image_asset_en'),
    'recovery_item_m': ('small_asset', 'small_asset_en', 'middle_asset', 'middle_asset_en', 'large_asset', 'large_asset_en'),
    'live_track_m': ('title_asset', 'title_asset_en'),
    'live_setting_m': ('live_icon_asset', 'live_icon_asset_en'),
}


def table_rows(database: sqlite3.Connection, table: str) -> list[dict]:
    cursor = database.execute(f'SELECT * FROM "{table}"')
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


def add_images(required: set[str], rows: list[dict], fields: tuple[str, ...]) -> None:
    for row in rows:
        for field in fields:
            value = row.get(field)
            if value:
                if not isinstance(value, str):
                    raise ValueError(f'Invalid preview asset in {field}')
                required.add(unit_compositor.asset_path(value))


def required_paths(unit_db: sqlite3.Connection, item_db: sqlite3.Connection, live_db: sqlite3.Connection,
                   catalog_db: sqlite3.Connection) -> tuple[set[str], set[int]]:
    """Return required paths and rank-two IDs whose avatars must alias."""
    units = table_rows(unit_db, 'unit_m')
    cards = {row[0]: json.loads(row[1]) for row in catalog_db.execute('SELECT unit_id, card_json FROM units')}
    identities = {unit['unit_id'] for unit in units}
    if not units or len(identities) != len(units) or identities != cards.keys():
        raise ValueError('Native units and unit catalog identities differ')
    required = set(unit_compositor.frame_preview_paths())
    rank_two = set()
    for unit in units:
        identity = unit['unit_id']
        if type(identity) is not int or identity <= 0:
            raise ValueError(f'Invalid unit identity: {identity!r}')
        card = cards[identity]
        if not isinstance(card, dict) or card.get('id') != identity:
            raise ValueError(f'Invalid catalog card: {identity}')
        rank = unit.get('rank_min')
        art = [unit.get('normal_card_id'), unit.get('rank_max_card_id')]
        if unit.get('release_tag'):
            rank, art = card.get('rank'), card.get('art')
            icon = card.get('icon')
            if icon:
                required.add(unit_compositor.asset_path(icon))
        if rank not in (1, 2) or not isinstance(art, list) or len(art) != 2 or any(type(value) is not int or value <= 0 for value in art):
            raise ValueError(f'Invalid rank or card references: {identity}')
        prefix = f'units/official/{identity}'
        required.update(f'{prefix}/{role}.png' for role in ('avatar', 'avatar_normal', 'avatar_rank_max', 'rank_max'))
        if rank == 1 or art[0] != art[1]:
            required.add(f'{prefix}/normal.png')
        if rank == 2:
            rank_two.add(identity)
    add_images(required, units, ('normal_icon_asset', 'normal_icon_asset_en', 'rank_max_icon_asset', 'rank_max_icon_asset_en'))
    add_images(required, table_rows(unit_db, 'multi_unit_asset_m'), ('still_asset', 'still_asset_en'))
    for database, tables in ((item_db, ('kg_item_m', 'recovery_item_m')), (live_db, ('live_track_m', 'live_setting_m'))):
        for table in tables:
            add_images(required, table_rows(database, table), IMAGE_COLUMNS[table])
    row = catalog_db.execute("SELECT document_json FROM catalog_documents WHERE name='relationships'").fetchone()
    if row is None:
        raise ValueError('Missing unit relationships document')
    relationships = json.loads(row[0])
    if not isinstance(relationships, dict) or not isinstance(relationships.get('duos'), list):
        raise ValueError('Invalid unit relationships document')
    for views in relationships['duos']:
        if not isinstance(views, list) or len(views) not in (1, 2):
            raise ValueError('Invalid pair views')
        for view in views:
            if not isinstance(view, dict) or not isinstance(view.get('ids'), list) or not view['ids']:
                raise ValueError('Invalid pair view')
            path = common.relative_path(view.get('path'))
            if path.startswith('asset/'):
                required.add(common.relative_path(path.removeprefix('asset/')))
            elif not path.startswith('pair/v4/'):
                raise ValueError(f'Invalid pair preview source: {path}')
            for identity in view['ids']:
                if type(identity) is not int or identity not in identities:
                    raise ValueError(f'Unknown pair unit: {identity!r}')
                required.update((f'units/official/{identity}/pair.png', f'units/official/{identity}/pair_rank_max.png'))
    return required, rank_two


def check_paths(items: dict, required: set[str], rank_two: set[int] | None = None) -> None:
    missing = required - items.keys()
    if missing:
        raise ValueError(f'Missing required official previews ({len(missing)}): {", ".join(sorted(missing)[:10])}')
    if rank_two is not None:
        for identity in rank_two:
            prefix = f'units/official/{identity}'
            if not (items[f'{prefix}/avatar.png'] == items[f'{prefix}/avatar_normal.png'] == items[f'{prefix}/avatar_rank_max.png']):
                raise ValueError(f'Rank-two avatar aliases differ: {identity}')
