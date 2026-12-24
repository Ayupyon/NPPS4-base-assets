"""Item ownership and client icon fields shared by item tools."""

TABLES = {
    "general": ("kg_item_m", "item_id", 1000),
    "recovery": ("recovery_item_m", "recovery_item_id", 8000),
}
SUBTABLES = {
    "buff": "buff_item_m",
    "unit_reinforce": "unit_reinforce_item_m",
    "unit_reinforce_target_units": "unit_reinforce_item_target_unit_m",
    "unit_enhance": "unit_enhance_item_m",
    "change_delegate": "change_delegate_item_m",
    "user_rank_up": "user_rank_up_item_m",
    "item_exchange": "item_exchange_m",
    "lottery_ticket": "lottery_ticket_item_m",
}
ICON_FIELDS = tuple(
    field + suffix
    for field in (
        "image_asset",
        "icon_image_asset",
        "small_asset",
        "middle_asset",
        "large_asset",
    )
    for suffix in ("", "_en")
)
MINIMUM_ID = 1000001
PROTECTED_IDS = (2, 3, 4)


def document(database, kind: str, identity: int) -> dict:
    """Reconstruct a source document from a master SQLite connection."""
    table, key, add_type = TABLES[kind]

    def rows(name: str, where: str, parameters: tuple) -> list[dict]:
        cursor = database.execute(f'SELECT * FROM "{name}" WHERE {where}', parameters)
        columns = [column[0] for column in cursor.description]
        return [dict(zip(columns, row)) for row in cursor]

    found = rows(table, f'"{key}" = ?', (identity,))
    if not found:
        raise KeyError(identity)
    result = {
        "origin": "official",
        "archived": False,
        "item": found[0],
        "asset_overrides": {},
    }
    if kind == "general":
        for field, name in SUBTABLES.items():
            values = rows(name, "item_id = ?", (identity,))
            if values:
                result[field] = (
                    values if field == "unit_reinforce_target_units" else values[0]
                )
    expires = rows(
        "item_expire_m", "add_type = ? AND item_id = ?", (add_type, identity)
    )
    if expires:
        result["expire"] = expires[0]
    return result
