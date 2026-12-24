"""Compose the official card layers using the SIF client asset paths."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import PurePosixPath

from PIL import Image

from scripts.common import relative_path

CARD_SIZE = (512, 720)
PAIR_SIZE = (1024, 720)
STILL_SIZE = (1386, 640)
AVATAR_SIZE = (128, 128)
RARITIES = {1: 'N', 2: 'R', 3: 'SR', 4: 'UR', 5: 'SSR'}
ATTRIBUTES = {1: 'smile', 2: 'pure', 3: 'cool', 5: 'all'}
AssetLoader = Callable[[str], Image.Image]


def asset_path(path: str) -> str:
    return relative_path(path.removeprefix('external/'))


def layer_paths(unit: dict, card: dict, name_asset: str, awakened: bool) -> dict[str, str]:
    """Resolve the same artwork names as CardAsset.get in the 59.4 client."""
    rarity = RARITIES[unit['rarity']]
    attribute = ATTRIBUTES[unit['attribute_id']]
    color_number = unit['attribute_id'] if attribute != 'all' else 9
    ribbon = color_number if rarity in ('N', 'R') else 4
    number = ('N', 'R', 'SR', 'SSR', 'UR').index(rarity) * 2 + 1 + awakened
    background_rank = 1 if not awakened or attribute == 'all' else 2
    root = 'assets/image/cards'
    paths = {
        'frame': f'{root}/frame/f_{rarity}_{ribbon}.png',
        'name': asset_path(name_asset),
        'star': f'{root}/star/s_{number:03d}.png',
        'rarity': f'{root}/rarity/r_{attribute}_{rarity}.png',
    }
    if card.get('flash_asset'):
        paths['unit'] = asset_path(card['flash_asset'])
    else:
        paths['background'] = f'{root}/background/b_{attribute}_{rarity}_{background_rank:03d}.png'
        paths['unit'] = asset_path(card['unit_navi_asset'])
    if awakened and unit['disable_rank_up'] == 0:
        paths['evolution'] = f'{root}/evolution/ev_01.png'
    return paths


def _image(load: AssetLoader, path: str, expected: tuple[int, int] | None = None) -> Image.Image:
    image = load(path).convert('RGBA')
    if expected is not None and image.size != expected:
        raise ValueError(f'{path}: expected {expected}, got {image.size}')
    return image


def render_art(card: dict, load: AssetLoader) -> Image.Image:
    """Render the artwork layer in card coordinates, with clipping."""
    result = Image.new('RGBA', CARD_SIZE)
    if card.get('flash_asset'):
        result.alpha_composite(_image(load, asset_path(card['flash_asset']), CARD_SIZE))
    else:
        source = _image(load, asset_path(card['unit_navi_asset']))
        ratio = card['navi_size_ratio']
        if not isinstance(ratio, (int, float)) or ratio <= 0:
            raise ValueError('Invalid navi_size_ratio')
        if card.get('navi_rotation', 0) != 0:
            raise ValueError('Rotated navi assets are not supported')
        scaled_size = (round(source.width * ratio), round(source.height * ratio))
        if min(scaled_size) <= 0:
            raise ValueError('Navi image scales to zero')
        source = source.resize(scaled_size, Image.Resampling.LANCZOS)
        result.alpha_composite(source, (round(card['navi_move_x']), round(card['navi_move_y'])))
    return result


def render_card(unit: dict, card: dict, name_asset: str, awakened: bool, load: AssetLoader) -> Image.Image:
    paths = layer_paths(unit, card, name_asset, awakened)
    output = Image.new('RGBA', CARD_SIZE)
    if 'background' in paths:
        output.alpha_composite(_image(load, paths['background'], CARD_SIZE))
    output.alpha_composite(render_art(card, load))
    for role in ('frame', 'name', 'star', 'rarity', 'evolution'):
        if role in paths:
            output.alpha_composite(_image(load, paths[role], CARD_SIZE))
    return output


def render_pair(left_card: dict, right_card: dict, load: AssetLoader) -> Image.Image:
    """Place the pair's left and right artwork in the pair_form order."""
    result = Image.new('RGBA', PAIR_SIZE)
    result.alpha_composite(render_art(left_card, load), (0, 0))
    result.alpha_composite(render_art(right_card, load), (512, 0))
    return result


def render_still(path: str, load: AssetLoader) -> Image.Image:
    return _image(load, asset_path(path), STILL_SIZE)


def render_avatar(path: str, load: AssetLoader) -> Image.Image:
    return _image(load, asset_path(path), AVATAR_SIZE)


def avatar_paths(unit: dict) -> dict[str, str]:
    normal = asset_path(unit['normal_icon_asset'])
    maximum = asset_path(unit['rank_max_icon_asset'])
    default = maximum if unit['rank_min'] == 2 else normal
    return {'avatar': default, 'avatar_normal': default, 'avatar_rank_max': maximum}


def unit_virtual_paths(unit: dict) -> dict[str, str]:
    """Map avatar virtual paths to their underlying native icon paths."""
    base = f"units/official/{unit['unit_id']}"
    icons = avatar_paths(unit)
    result = {f'{base}/{role}.png': path for role, path in icons.items()}
    for path in (unit['normal_icon_asset'], unit['rank_max_icon_asset']):
        normalized = asset_path(path)
        result[normalized] = normalized
    return result


def include_normal(unit: dict) -> bool:
    return unit['rank_min'] == 1 or unit['normal_card_id'] != unit['rank_max_card_id']


def background_paths() -> set[str]:
    """Include every background referenced by the client CardAsset table."""
    return {
        f'assets/image/cards/background/b_{attribute}_{rarity}_{rank:03d}.png'
        for attribute in ('smile', 'pure', 'cool', 'all')
        for rarity in ('N', 'R', 'SR', 'SSR', 'UR')
        for rank in ((1,) if attribute == 'all' else (1, 2))
    }


def frame_preview_paths() -> dict[str, str]:
    """Map CustomPortrait's framePreview names to native textures."""
    root = 'assets/image/cards'
    result = {}
    for rarity in ('N', 'R', 'SR', 'SSR', 'UR'):
        for color, number in (('smile', 1), ('pure', 2), ('cool', 3), ('all', 9)):
            result[f'frames/r_{color}_{rarity}.png'] = f'{root}/rarity/r_{color}_{rarity}.png'
            ribbon = number if rarity in ('N', 'R') else 4
            result[f'frames/f_{rarity}_{ribbon}.png'] = f'{root}/frame/f_{rarity}_{ribbon}.png'
    for number in range(1, 11):
        result[f'frames/s_{number:03d}.png'] = f'{root}/star/s_{number:03d}.png'
    result['frames/ev_01.png'] = f'{root}/evolution/ev_01.png'
    return result
