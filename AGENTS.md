# NPPS4 Base Assets Guide

Guidelines for working in `base-assets/` (`NPPS4-base-assets`).

## Repository Role

`base-assets` is the thin, public, immutable official baseline repository for SIF `59.4`. It publishes two strictly tag-driven GitHub Release lines:

- `v*-resources` (initial tag: `v59.4.0-resources`): pre-compiled official `59.4` baseline module bundles (`units-bundle.zip`, `items-bundle.zip`, `songs-bundle.zip`, `events-bundle.zip`, `previews-bundle.zip`, `previews-shard-NNN.zip`), `manifest.json`, and `SHA256SUMS`. Publish with `--latest`.
- `v*-client-base` (initial tag: `v0.6.1-client-base`): client build overlay baseline archives (`android-assets.zip`, `common-assets.zip`, `ios-assets.zip`, and `SHA256SUMS`). Publish with `--latest=false` (archival only; must not displace repository `latest`).

Mutable per-deployment overrides and custom entities do not belong in this repository.

## Thin-Repository Hygiene Rules

Only source code, tests, CI workflows, documentation, and compact curated non-database metadata belong in Git. `scripts/check_hygiene.py` enforces the following rules against tracked files:

- **Allowed**: `scripts/`, `metadata/` (compact non-DB-derivable JSON only, ~1.3 MB total), `tests/`, `.github/workflows/`, `requirements.txt`, `README.md`, `AGENTS.md`, `.gitignore`.
- **Forbidden extensions**: `.db_`, `.sqlite`, `.sqlite3`, `.webp`, `.zip`, `.mp3`, `.acb`, `.texb`, `.imag`, `.apk`, `.ipa`, `.png`, `.jpg`, `.jpeg`.
- **Forbidden directory prefixes**: `units/official/`, `items/general/`, `items/recovery/`, `songs/tracks/`, `previews/images/`, `build/`, `dist/`, `cache/`.
- **Per-file size limit**: `2 MiB` (`2,097,152` bytes) by default.

Keep downloaded raw caches, extracted previews, intermediate builds, and release archives under git-ignored directories such as `cache/`, `build/`, or `dist/`. Never commit `card.db_`, `release_info.json`, or extracted official media.

## Directory Structure

```text
base-assets/
├── .github/workflows/
│   └── ci.yml                 # Offline checks: hygiene, unit tests, CLI smoke test
├── metadata/                  # Compact curated non-DB metadata tracked in Git
│   ├── events/                # config.json, presets/, rewards/, shared/ (empty schedule baseline)
│   └── units/                 # aliases.json, relationships.json, curated_catalog.json
├── scripts/
│   ├── baseline.py            # Shared deterministic module packaging helpers
│   ├── build_resources_release.py  # Build/verify v*-resources release directories
│   ├── check_hygiene.py       # Reject forbidden bulk/generated files in Git
│   ├── client_base.py         # Package/checksum/verify v*-client-base archives
│   ├── common.py              # Deterministic JSON/ZIP/SHA-256/SQLite helpers
│   ├── release_validation.py  # Cross-module schema, digest, and coverage checks
│   ├── events/                # Baseline event catalog builder
│   ├── items/                 # Item DB and catalog builder
│   ├── previews/              # 3-source official extractor, KLab TIMG decoder, compositor, sharder, validator
│   ├── songs/                 # Live DB, beatmap, and audio index builder
│   └── units/                 # Unit DB, catalog, rules, and curated metadata CLI
├── tests/                     # Offline unittest suite and synthetic fixtures
├── .gitignore
├── requirements.txt           # Pillow, honkypy, pycryptodomex
├── AGENTS.md
└── README.md
```

## Development & Verification

- **Python version**: Python `3.12+` (matches `.github/workflows/ci.yml`).
- **Dependencies**: Install from `requirements.txt` (`Pillow>=10.0,<14`, `honkypy` `0.2.0` release wheel, `pycryptodomex>=3.20,<4`).
- **Determinism**: Use `scripts/common.py` (`json_bytes`, `write_zip`, `zip_timestamp`) and `scripts/baseline.py` (`built_at`) so builds honor `SOURCE_DATE_EPOCH`.
- **Offline CI boundary**: Do not add live `n4dlapi` scraping or large binary fixtures to GitHub Actions CI or `tests/`; test network acquisition and KLab decoding with mocked responses and synthetic fixtures.
- **Fail closed**: Release builders, extractors, and verifiers must reject missing assets, corrupt ZIPs/CRCs, invalid SQLite databases, and checksum mismatches rather than emitting partial outputs.

Run these checks locally before committing (mirroring `.github/workflows/ci.yml`):

```bash
python3 scripts/check_hygiene.py --root .
python3 -m unittest discover -s tests -v
PYTHONPATH=tests python3 -m unittest test_release.ReleaseTests.test_cli_smoke -v
```

## Workspace Governance

- **OpenSpec**: All OpenSpec specifications, active changes, and archives live exclusively in the parent workspace's `openspec/` directory. **Never** run `openspec init` or create an `openspec/` tree inside `base-assets/`.
- **Git workflow & commits**: Follow the parent workspace's `git-dev-workflow` and `conventional-commits` skills for branching, selective staging, atomic commits, submodule pointer updates, and pull requests.
