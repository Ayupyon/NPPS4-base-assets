"""Extract the 59.4 editor's field bounds without distributing names or artwork."""


def extract(data: dict) -> dict:
    units = {}
    skills = {}
    for card in data["cards"]:
        growth = data["growth"][str(card["pattern"])]
        cap = len(growth)
        if card["rarity"] == "UR" and len(card["stats"]) > 1:
            cap = 99 + len(data["limitGrowth"]["1"])
        sid = card["sid"] or 0
        units[str(card["id"])] = [
            sid,
            card["rarity"],
            card["kind"],
            cap,
            [1 + max(column) for column in zip(*growth)],
            len(card["extra"]) if card["lead"] else -1,
        ]
        if not sid:
            continue
        rows = data["skillLevels"][str(sid)]
        trigger, effect = card["trigger"], card["effect"]
        shapes = set()
        for row in rows:
            enabled = [
                trigger in (1, 3, 4, 5, 6, 12),
                bool(trigger),
                bool(row[2]) and effect not in (2100, 2400),
                bool(row[3]),
                row[4] is not None,
            ]
            shapes.add("".join(str(i) for i, on in enumerate(enabled) if on))
        if len(shapes) != 1:
            raise ValueError(f"Inconsistent parameter layout: {sid}")
        profile = [effect, trigger, len(rows), shapes.pop()]
        if skills.setdefault(str(sid), profile) != profile:
            raise ValueError(f"Inconsistent shared skill: {sid}")
    return {
        "schema_version": 1,
        "base_client_version": "59.4",
        "units": units,
        "skills": skills,
    }


def custom_rules(data: dict) -> dict:
    bases = {}
    for card in data["cards"]:
        kind = card["kind"]
        if kind == 1 and card["rank"] != 1:
            continue
        # Preserve existing keys for regular cards, then namespace the other kinds.
        prefix = "" if kind == 1 else f"{kind}."
        key = prefix + card["rarity"] + "." + card["color"]
        bases.setdefault(key, card["id"])
    return {
        "schema_version": 1,
        "base_client_version": "59.4",
        "bases": bases,
        "tags": sorted(map(int, data["tags"])),
        "leaders": sorted(map(int, data["centers"]["ja"]["description"])),
    }

