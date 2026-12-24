"""Small, fully offline inputs for the baseline builders."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from PIL import Image
from scripts import common
from scripts.items import item_documents
from scripts.previews import unit_compositor

ROOT = Path(__file__).resolve().parents[1]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(common.json_bytes(value))


def create_inputs(root: Path) -> dict:
    unit_db, item_db, live_db = (root / f'{name}.db_' for name in ('unit', 'item', 'live'))
    with closing(sqlite3.connect(unit_db)) as db, db:
        db.executescript('''
        CREATE TABLE unit_level_up_pattern_m (unit_level_up_pattern_id INTEGER, unit_level INTEGER, hp_diff INTEGER, smile_diff INTEGER, pure_diff INTEGER, cool_diff INTEGER);
        CREATE TABLE unit_level_limit_pattern_m (unit_level_limit_id INTEGER, unit_level INTEGER, hp_diff INTEGER, smile_diff INTEGER, pure_diff INTEGER, cool_diff INTEGER);
        CREATE TABLE unit_skill_level_m (unit_skill_id INTEGER, skill_level INTEGER, trigger_value INTEGER, activation_rate INTEGER, effect_value INTEGER, discharge_time INTEGER, trigger_limit INTEGER, grant_exp INTEGER);
        CREATE TABLE unit_skill_m (unit_skill_id INTEGER);
        CREATE TABLE unit_leader_skill_m (unit_leader_skill_id INTEGER);
        CREATE TABLE unit_leader_skill_extra_m (unit_leader_skill_id INTEGER, member_tag_id INTEGER, leader_skill_effect_type INTEGER, effect_value INTEGER);
        CREATE TABLE unit_rarity_m (rarity INTEGER, before_level_max INTEGER, after_level_max INTEGER);
        CREATE TABLE unit_member_tag_m (unit_id INTEGER, member_tag_id INTEGER);
        CREATE TABLE unit_type_member_tag_m (unit_type_id INTEGER, member_tag_id INTEGER);
        CREATE TABLE unit_m (unit_id INTEGER PRIMARY KEY, release_tag TEXT, default_unit_skill_id INTEGER, default_leader_skill_id INTEGER,
         rarity INTEGER, disable_rank_up INTEGER, unit_level_up_pattern_id INTEGER, unit_number INTEGER, name TEXT, eponym TEXT,
         unit_type_id INTEGER, album_series_id INTEGER, normal_card_id INTEGER, rank_max_card_id INTEGER, attribute_id INTEGER,
         rank_min INTEGER, normal_icon_asset TEXT, hp_max INTEGER, smile_max INTEGER, pure_max INTEGER, cool_max INTEGER,
         rank_max_icon_asset TEXT);
        CREATE TABLE unit_type_m (unit_type_id INTEGER, name_image_asset TEXT);
        CREATE TABLE multi_unit_asset_m (still_asset TEXT);
        INSERT INTO unit_level_up_pattern_m VALUES (1,1,0,0,0,0);
        INSERT INTO unit_rarity_m VALUES (1,1,1);
        INSERT INTO unit_type_m VALUES (1,'assets/image/cards/name/n_001.png');
        INSERT INTO multi_unit_asset_m VALUES ('assets/image/multi_unit/still/still_1.png');
        INSERT INTO unit_m VALUES (1,NULL,0,0,1,1,1,1,'Name','Title',1,0,1,1,1,1,'assets/image/unit/icon1.png',1,2,3,4,'assets/image/unit/max1.png');
        INSERT INTO unit_m VALUES (2,NULL,0,0,1,1,1,2,'Name2','Title',1,0,2,3,1,2,'assets/image/unit/icon2.png',1,2,3,4,'assets/image/unit/max2.png');
        INSERT INTO unit_m VALUES (3,NULL,0,0,1,1,1,3,'Name3','Title',1,0,4,4,1,2,'assets/image/unit/icon3.png',1,2,3,4,'assets/image/unit/max3.png');
        ''')
    metadata = root / 'metadata'
    unit_meta = metadata / 'units'
    curated = {'cards': [{'id': 1}, {'id': 2}, {'id': 3}], 'categories': {'1': [1, 2, 3]}, 'overrides': {},
        'document_overrides': {'growth': {}, 'limitGrowth': {}, 'skillLevels': {}},
        'zh': {'people': {}, 'titles': {}, 'skills': {}, 'tags': {}}, 'en': {'skills': {}, 'tags': {}},
        'people': {}, 'series': {}, 'tags': {}, 'centers': {'ja': {'description': {}}}}
    write(unit_meta / 'curated_catalog.json', curated)
    write(unit_meta / 'aliases.json', {})
    write(unit_meta / 'relationships.json', {'duos': [
        [{'ids': [1, 2], 'path': 'pair/v4/1/2.png'}, {'ids': [1, 2], 'path': 'pair/v4/2/1.png'}],
        [{'ids': [3], 'path': 'asset/assets/image/multi_unit/still/still_1.png'}]]})
    import shutil
    shutil.copytree(ROOT / 'metadata/events', metadata / 'events')
    with closing(sqlite3.connect(item_db)) as db, db:
        db.execute('CREATE TABLE kg_item_m (item_id INTEGER PRIMARY KEY, name TEXT, image_asset TEXT, image_asset_en TEXT)')
        db.execute('CREATE TABLE recovery_item_m (recovery_item_id INTEGER PRIMARY KEY, name TEXT, small_asset TEXT)')
        db.execute("INSERT INTO kg_item_m VALUES (1, 'Item', 'assets/image/item.png', 'en/assets/image/item.png')")
        db.execute("INSERT INTO recovery_item_m VALUES (2, 'Recovery', 'assets/image/recovery.png')")
        for table in item_documents.SUBTABLES.values():
            db.execute(f'CREATE TABLE {table} (item_id INTEGER, amount INTEGER)')
        db.execute('CREATE TABLE item_expire_m (add_type INTEGER, item_id INTEGER, expire_date INTEGER)')
        db.execute('INSERT INTO buff_item_m VALUES (1, 3)')
    with closing(sqlite3.connect(live_db)) as db, db:
        db.executescript('''
        CREATE TABLE live_track_m (live_track_id INTEGER PRIMARY KEY, sound_asset TEXT, title_asset TEXT, title_asset_en TEXT);
        CREATE TABLE live_setting_m (live_setting_id INTEGER PRIMARY KEY, notes_setting_asset TEXT, notes_setting_asset_en TEXT, live_icon_asset TEXT);
        CREATE TABLE normal_live_m (id INTEGER PRIMARY KEY);
        CREATE TABLE special_live_m (id INTEGER PRIMARY KEY);
        CREATE TABLE free_live_m (id INTEGER PRIMARY KEY);
        CREATE TABLE live_goal_reward_m (live_goal_reward_id INTEGER PRIMARY KEY, value INTEGER);
        CREATE TABLE special_live_rotation_m (rotation_group_id INTEGER, base_date TEXT, value INTEGER, PRIMARY KEY(rotation_group_id,base_date));
        INSERT INTO live_track_m VALUES (1, 'assets/sound/music/fixture.mp3', 'assets/image/title.png', 'en/assets/image/title.png');
        INSERT INTO live_setting_m VALUES (1, 'Live_0001.json', NULL, 'assets/image/cover.png');
        INSERT INTO normal_live_m VALUES (1);
        INSERT INTO live_goal_reward_m VALUES (1, 42);
        ''')
    overlay = root / 'overlay.json'
    write(overlay, {'schema_version': 1, 'client_master_version': '59.4', 'operations': {
        'live_goal_reward_m': {'remove_exact_rows': [{'live_goal_reward_id': 1, 'value': 42}], 'insert_rows': [{'live_goal_reward_id': 2, 'value': 43}]},
        'special_live_rotation_m': {'remove_exact_rows': [], 'insert_rows': [{'rotation_group_id': 1, 'base_date': '2020-01-01', 'value': 1}]}}})
    beatmaps = root / 'beatmaps'
    write(beatmaps / 'Live_0001.json', [{'timing_sec': 1}])
    write(beatmaps / 'extra.json', [])
    previews = root / 'previews'
    previews.mkdir()
    Image.new('RGB', (16, 16), (25, 80, 125)).save(previews / 'image.png')
    required = set(unit_compositor.frame_preview_paths())
    required.update({'assets/image/multi_unit/still/still_1.png',
        'assets/image/item.png', 'en/assets/image/item.png', 'assets/image/recovery.png',
        'assets/image/title.png', 'en/assets/image/title.png', 'assets/image/cover.png'})
    for identity in (1, 2, 3):
        required.update({f'assets/image/unit/icon{identity}.png', f'assets/image/unit/max{identity}.png'})
        roles = ('avatar', 'avatar_normal', 'avatar_rank_max', 'rank_max', 'pair', 'pair_rank_max')
        required.update(f'units/official/{identity}/{role}.png' for role in roles)
    required.update({'units/official/1/normal.png', 'units/official/2/normal.png'})
    write(previews / 'index.json', {name: 'image.png' for name in required})
    audio = root / 'official_audio_index.json'
    write(audio, {'schema_version': 1, 'base_url': 'https://fixture.invalid', 'entries': {
        'assets/sound/music/fixture.mp3': {'url': 'https://fixture.invalid/archive.zip',
            'member': 'assets/sound/music/fixture.mp3', 'local_header_offset': 0,
            'compressed_size': 10, 'uncompressed_size': 10, 'compress_type': 0, 'crc32': 1}}})
    return {'unit_db': unit_db, 'item_db': item_db, 'live_db': live_db, 'live_overlay': overlay,
            'beatmaps_dir': beatmaps, 'previews_dir': previews, 'metadata_dir': metadata, 'audio_index': audio}
