import unittest
from PIL import Image
from scripts.previews import unit_compositor as compositor


class CompositorTests(unittest.TestCase):
    def setUp(self):
        self.unit = {'unit_id': 10, 'rarity': 3, 'attribute_id': 1, 'rank_min': 1, 'disable_rank_up': 0,
                     'normal_card_id': 1, 'rank_max_card_id': 2, 'normal_icon_asset': 'external/assets/image/icon1.png', 'rank_max_icon_asset': 'assets/image/icon2.png'}
        self.card = {'flash_asset': 'assets/image/flash.png', 'navi_move_x': 0, 'navi_move_y': 0, 'navi_size_ratio': 1, 'navi_rotation': 0}
        self.name = 'assets/image/name.png'

    def test_layer_order_and_evolution_gating(self):
        paths = compositor.layer_paths(self.unit, self.card, self.name, True)
        self.assertNotIn('background', paths)
        colors = {'unit': (10, 0, 0, 255), 'frame': (20, 0, 0, 255), 'name': (30, 0, 0, 255), 'star': (40, 0, 0, 255), 'rarity': (50, 0, 0, 255), 'evolution': (60, 0, 0, 255)}
        calls = []
        def load(path):
            calls.append(path)
            role = next(role for role, value in paths.items() if value == path)
            return Image.new('RGBA', compositor.CARD_SIZE, colors[role])
        image = compositor.render_card(self.unit, self.card, self.name, True, load)
        self.assertEqual(image.getpixel((0, 0)), colors['evolution'])
        self.assertEqual(calls, [paths[role] for role in ('unit', 'frame', 'name', 'star', 'rarity', 'evolution')])
        for awakened, disabled in ((False, 0), (True, 1), (True, 3), (True, 5), (True, 6)):
            self.unit['disable_rank_up'] = disabled
            self.assertNotIn('evolution', compositor.layer_paths(self.unit, self.card, self.name, awakened))

    def test_navi_offset_scaling_and_background(self):
        self.card.update(flash_asset=None, unit_navi_asset='assets/image/navi.png', navi_size_ratio=0.5, navi_move_x=12, navi_move_y=20)
        paths = compositor.layer_paths(self.unit, self.card, self.name, False)
        self.assertEqual(paths['background'], 'assets/image/cards/background/b_smile_SR_001.png')
        def load(path):
            if path == self.card['unit_navi_asset']:
                return Image.new('RGBA', (20, 20), (255, 0, 0, 255))
            if path == paths['background']:
                return Image.new('RGBA', compositor.CARD_SIZE, (0, 0, 255, 255))
            return Image.new('RGBA', compositor.CARD_SIZE)
        image = compositor.render_card(self.unit, self.card, self.name, False, load)
        self.assertEqual(image.getpixel((12, 20)), (255, 0, 0, 255))
        self.assertEqual(image.getpixel((11, 20)), (0, 0, 255, 255))
        self.assertEqual(image.getpixel((22, 20)), (0, 0, 255, 255))

    def test_client_asset_paths_and_all_attribute(self):
        self.unit['attribute_id'] = 5
        paths = compositor.layer_paths(self.unit, self.card, self.name, True)
        self.assertEqual(paths['frame'], 'assets/image/cards/frame/f_SR_4.png')
        self.assertEqual(paths['star'], 'assets/image/cards/star/s_006.png')
        self.assertEqual(paths['rarity'], 'assets/image/cards/rarity/r_all_SR.png')
        self.assertEqual(compositor.frame_preview_paths()['frames/f_SR_4.png'], paths['frame'])
        self.assertEqual(len(compositor.background_paths()), 35)
        self.unit['rarity'] = 1
        self.assertEqual(compositor.layer_paths(self.unit, self.card, self.name, False)['frame'], 'assets/image/cards/frame/f_N_9.png')

    def test_pair_still_avatar(self):
        left = dict(self.card, flash_asset='left.png')
        right = dict(self.card, flash_asset='right.png')
        def load(path):
            if path == 'still.png': return Image.new('RGBA', compositor.STILL_SIZE, (1, 2, 3, 255))
            if path == 'icon.png': return Image.new('RGBA', compositor.AVATAR_SIZE, (1, 2, 3, 255))
            return Image.new('RGBA', compositor.CARD_SIZE, (255, 0, 0, 255) if path == 'left.png' else (0, 255, 0, 255))
        pair = compositor.render_pair(left, right, load)
        self.assertEqual(pair.size, (1024, 720))
        self.assertEqual(pair.getpixel((0, 0)), (255, 0, 0, 255))
        self.assertEqual(pair.getpixel((512, 0)), (0, 255, 0, 255))
        self.assertEqual(compositor.render_still('still.png', load).size, (1386, 640))
        self.assertEqual(compositor.render_avatar('icon.png', load).size, (128, 128))

    def test_rank_two_distinct_cards_and_avatar_alias(self):
        for identity in (1767, 1768):
            unit = dict(self.unit, unit_id=identity, rank_min=2)
            self.assertTrue(compositor.include_normal(unit))
            paths = compositor.unit_virtual_paths(unit)
            base = f'units/official/{identity}/'
            self.assertEqual(paths[base + 'avatar_normal.png'], paths[base + 'avatar_rank_max.png'])
            self.assertEqual(paths[base + 'avatar.png'], paths[base + 'avatar_rank_max.png'])
            self.assertEqual(paths['assets/image/icon1.png'], 'assets/image/icon1.png')
            unit['normal_card_id'] = unit['rank_max_card_id']
            self.assertFalse(compositor.include_normal(unit))

    def test_local_pair_paths_match_client_database_order(self):
        import json
        import sqlite3
        from collections import defaultdict
        from contextlib import closing
        from pathlib import Path, PurePosixPath

        root = Path(__file__).resolve().parents[1]
        database = root.parent / 'server/data/db/59.4/unit.db_'
        if not database.is_file():
            self.skipTest('Local unit database unavailable')
        relationships = json.loads((root / 'metadata/units/relationships.json').read_text())
        paths = set()
        for group in relationships['duos']:
            for view in group:
                parts = PurePosixPath(view['path']).parts
                if parts[:2] == ('pair', 'v4'):
                    paths.add((int(parts[2]), int(PurePosixPath(parts[3]).stem)))
        with closing(sqlite3.connect(f'file:{database}?mode=ro', uri=True)) as db:
            units = {identity: (normal, awakened) for identity, normal, awakened in db.execute('select unit_id, normal_card_id, rank_max_card_id from unit_m')}
            groups = defaultdict(list)
            for pair, identity, position, rank in db.execute('select pair, unit_id, position, rank from unit_pair_m'):
                groups[pair].append((position, identity, rank))
        for pair, members in groups.items():
            with self.subTest(pair=pair):
                self.assertEqual(len(members), 2)
                ordered = sorted(members)
                cards = tuple(units[identity][rank - 1] for _, identity, rank in ordered)
                self.assertIn(cards, paths)
