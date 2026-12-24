"""Extract curated catalog information and rebuild the full editor catalog."""
from __future__ import annotations

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.common import json_bytes, open_read_only

CURATED_FIELDS = ('en', 'team', 'sub', 'subTeam', 'subSource', 'subReason', 'originalSub', 'usage', 'year', 'album', 'who', 'tag')
RARITIES = {1: 'N', 2: 'R', 3: 'SR', 4: 'UR', 5: 'SSR'}
COLORS = {1: 'Smile', 2: 'Pure', 3: 'Cool', 5: 'All'}
STAT_NAMES = ('hp', 'smile', 'pure', 'cool')


def read_documents(database):
    result = {}
    for name, table, identity, ordering, fields in (
        ('growth', 'unit_level_up_pattern_m', 'unit_level_up_pattern_id', 'unit_level', ('hp_diff', 'smile_diff', 'pure_diff', 'cool_diff')),
        ('limitGrowth', 'unit_level_limit_pattern_m', 'unit_level_limit_id', 'unit_level', ('hp_diff', 'smile_diff', 'pure_diff', 'cool_diff')),
        ('skillLevels', 'unit_skill_level_m', 'unit_skill_id', 'skill_level', ('trigger_value', 'activation_rate', 'effect_value', 'discharge_time', 'trigger_limit', 'grant_exp')),
    ):
        values = {}
        sql = f"SELECT {identity}, {', '.join(fields)} FROM {table} ORDER BY {identity}, {ordering}"
        for row in database.execute(sql):
            values.setdefault(str(row[0]), []).append(list(row)[1:])
        result[name] = values
    return result


def derive_cards(database, documents):
    skills = {row['unit_skill_id']: dict(row) for row in database.execute('SELECT * FROM unit_skill_m')}
    leaders = {row['unit_leader_skill_id']: dict(row) for row in database.execute('SELECT * FROM unit_leader_skill_m')}
    extras = {}
    for row in database.execute('SELECT * FROM unit_leader_skill_extra_m ORDER BY unit_leader_skill_id, rowid'):
        extras.setdefault(row['unit_leader_skill_id'], []).append([row['member_tag_id'], row['leader_skill_effect_type'], row['effect_value']])
    rarities = {row['rarity']: dict(row) for row in database.execute('SELECT * FROM unit_rarity_m')}
    unit_tags, type_tags = {}, {}
    for row in database.execute('SELECT unit_id, member_tag_id FROM unit_member_tag_m'):
        unit_tags.setdefault(row['unit_id'], set()).add(row['member_tag_id'])
    for row in database.execute('SELECT unit_type_id, member_tag_id FROM unit_type_member_tag_m'):
        type_tags.setdefault(row['unit_type_id'], set()).add(row['member_tag_id'])
    result = {}
    for source in database.execute('SELECT * FROM unit_m'):
        unit = dict(source)
        if unit.get('release_tag'):
            continue
        skill = skills.get(unit['default_unit_skill_id']) or {}
        leader = leaders.get(unit['default_leader_skill_id']) or {}
        rarity = rarities[unit['rarity']]
        levels = [1] if unit['disable_rank_up'] in (1, 3, 5, 6) else [1, rarity['before_level_max'], rarity['after_level_max']]
        offsets = documents['growth'][str(unit['unit_level_up_pattern_id'])]
        stats = [[level, *[unit[f'{name}_max'] - offset for name, offset in zip(STAT_NAMES, offsets[level - 1])]] for level in levels]
        result[unit['unit_id']] = {
            'id': unit['unit_id'], 'no': unit['unit_number'], 'name': unit['name'] or '', 'title': unit['eponym'] or '',
            'who': unit['unit_type_id'], 'album': [unit['album_series_id']] if unit['album_series_id'] else [],
            'tag': sorted(unit_tags.get(unit['unit_id'], set()) | type_tags.get(unit['unit_type_id'], set())),
            'art': [unit['normal_card_id'], unit['rank_max_card_id']], 'color': COLORS.get(unit['attribute_id'], 'All'),
            'rarity': RARITIES[unit['rarity']], 'rank': unit['rank_min'], 'icon': unit['normal_icon_asset'],
            'pattern': unit['unit_level_up_pattern_id'], 'sid': unit['default_unit_skill_id'], 'lid': unit['default_leader_skill_id'],
            'skill': skill.get('name') or '', 'skillCap': skill.get('max_level') or 0, 'trigger': skill.get('trigger_type') or 0,
            'effect': 2200 if skill.get('skill_effect_type') == 2201 else (skill.get('skill_effect_type') if skill.get('skill_effect_type') is not None else -1),
            'lead': leader.get('leader_skill_effect_type') or 0, 'rate': leader.get('effect_value') or 0,
            'extra': extras.get(unit['default_leader_skill_id'], []), 'stats': stats,
        }
    return result


def extract_curated_catalog(unit_db_path, full_catalog_json_path) -> dict:
    catalog = json.loads(Path(full_catalog_json_path).read_text(encoding='utf-8'))
    with closing(open_read_only(Path(unit_db_path))) as database:
        documents = read_documents(database)
        derived = derive_cards(database, documents)
    curated = {key: value for key, value in catalog.items() if key not in ('cards', 'growth', 'limitGrowth', 'skillLevels')}
    curated['cards'] = []
    curated['categories'] = {}
    curated['overrides'] = {}
    for card in catalog['cards']:
        identity = card['id']
        curated['categories'].setdefault(str(card['kind']), []).append(identity)
        base = derived.get(identity, {})
        entry = {'id': identity, **{key: card[key] for key in CURATED_FIELDS if key in card and base.get(key, object()) != card[key]}}
        curated['cards'].append(entry)
        difference = {key: value for key, value in card.items() if key not in CURATED_FIELDS and key not in ('id', 'kind') and base.get(key, object()) != value}
        if difference:
            curated['overrides'][str(identity)] = difference
    curated['document_overrides'] = {key: {identity: value for identity, value in catalog[key].items() if documents[key].get(identity) != value} for key in documents}
    return curated


def reconstruct_catalog(unit_db_path, curated_catalog_path) -> dict:
    curated = json.loads(Path(curated_catalog_path).read_text(encoding='utf-8'))
    with closing(open_read_only(Path(unit_db_path))) as database:
        documents = read_documents(database)
        derived = derive_cards(database, documents)
    for key, overrides in curated['document_overrides'].items():
        documents[key].update(overrides)
    categories = {identity: int(kind) for kind, ids in curated['categories'].items() for identity in ids}
    cards = []
    for entry in curated['cards']:
        identity = entry['id']
        card = {**derived.get(identity, {}), **entry, 'kind': categories[identity], **curated['overrides'].get(str(identity), {})}
        cards.append(card)
    return {**{key: value for key, value in curated.items() if key not in ('cards', 'categories', 'overrides', 'document_overrides')}, **documents, 'cards': cards}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('extract', 'reconstruct'))
    parser.add_argument('--unit-db', type=Path, required=True)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    value = extract_curated_catalog(args.unit_db, args.input) if args.mode == 'extract' else reconstruct_catalog(args.unit_db, args.input)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(json_bytes(value))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
