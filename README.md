# NPPS4 Base Assets

Thin public repository (`NPPS4-base-assets`) containing the extraction pipelines, deterministic builders, verifiers, and compact curated metadata used to publish immutable official SIF `59.4` baseline GitHub Releases.

No bulk extracted master JSON, compiled SQLite databases, beatmap/audio payloads, WebP preview blobs, or release ZIP archives are tracked in Git.

## Release Lines

This repository publishes two immutable, tag-driven release lines:

### `v*-resources` (initial tag: `v59.4.0-resources`)

Pre-compiled official `59.4` server and admin catalog baseline consumed by downstream server and deployment workflows:

| Artifact | Contents |
| --- | --- |
| `manifest.json` | Schema v2 release manifest (`release_tag`, `base_client_version: "59.4"`, `built_at`, `source_commit_sha`, and per-module `bundle`, `size`, `sha256`, `input_hash`, plus preview `shards`) |
| `SHA256SUMS` | SHA-256 digests for `manifest.json`, all module bundles, and every `previews-shard-NNN.zip` |
| `units-bundle.zip` | Lossless `unit.db_`, pre-compiled `unit_catalog.sqlite` (all 4,003 official units including unit `3989` metadata), `editor-rules.json`, `custom-rules.json`, `catalog_meta.json`, `assets_manifest.json` |
| `items-bundle.zip` | Lossless `item.db_`, `catalog_meta.json`, `assets_manifest.json` |
| `songs-bundle.zip` | Lossless `live.db_`, `beatmaps/`, `official_audio_index.json`, `catalog_meta.json`, `assets_manifest.json` |
| `events-bundle.zip` | `config.json`, `presets/`, `rewards/`, `shared/` (plus top-level shared JSON copies), baseline `event_catalog.sqlite`, and empty official `schedule.json`, `installed.json`, `event_home.json`, `event_presentation.json`, `score_match_presentation.json` |
| `previews-bundle.zip` | Preview `manifest.json` (`schema_version: 1`, `variant_schema_version: 2`, `max_shard_bytes: 104857600`) and `module.json` |
| `previews-shard-NNN.zip` | Content-addressed WebP blobs (`images/<sha256[:2]>/<sha256>.webp`), bounded by `100 MiB` (`104,857,600` bytes) per shard by default |

### `v*-client-base` (initial tag: `v0.6.1-client-base`)

Client APK/IPA build overlay baseline archives consumed by `client` CI (`NPPS4-base-assets`, `ASSETS_TAG=v0.6.1-client-base`):

- `android-assets.zip`
- `common-assets.zip`
- `ios-assets.zip`
- `SHA256SUMS`

## Repository Layout & Thin-Repo Boundary

- **Tracked in Git**:
  - `scripts/`: extraction, KLab decoding/composition, baseline module builders, release packagers, verifiers, and hygiene checker.
  - `metadata/`: compact curated non-DB metadata (~1.3 MB total on disk):
    - `metadata/events/`: `config.json`, `presets/`, `rewards/`, and `shared/` (zero saved/published events).
    - `metadata/units/`: `aliases.json` (~4 KB), `relationships.json` (~20 KB), and `curated_catalog.json` (~1.1 MB; omits DB-derived `growth`, `limitGrowth`, and `skillLevels`, plus DB-derived card fields that are reconstructed from `59.4/unit.db_` during build).
  - `tests/`: offline `unittest` suite using synthetic fixtures and mocks.
  - `.github/workflows/ci.yml`: offline validation workflow.
- **Ignored / untracked**: `build/`, `cache/`, `.cache/`, `dist/`, `.venv/`, and generated `*.db_`, `*.sqlite`, `*.sqlite3`, `*.webp`, `*.zip` files.

`scripts/check_hygiene.py` rejects forbidden extensions (`.db_`, `.sqlite`, `.sqlite3`, `.webp`, `.zip`, `.mp3`, `.acb`, `.texb`, `.imag`, `.apk`, `.ipa`, `.png`, `.jpg`, `.jpeg`), forbidden directory prefixes (`units/official/`, `items/general/`, `items/recovery/`, `songs/tracks/`, `previews/images/`, `build/`, `dist/`, `cache/`), and files larger than `2 MiB` (`2,097,152` bytes) by default.

## Local Setup & Verification

Requires Python `3.12+` and the packages in `requirements.txt` (`Pillow`, `honkypy`, `pycryptodomex`).

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Run the same offline checks executed by `.github/workflows/ci.yml`:

```bash
python3 scripts/check_hygiene.py --root .
python3 -m unittest discover -s tests -v
PYTHONPATH=tests python3 -m unittest test_release.ReleaseTests.test_cli_smoke -v
```

`scripts/check_hygiene.py` CLI options:

```text
python3 scripts/check_hygiene.py [--root ROOT] [--max-bytes MAX_BYTES] [paths ...]
```

- `--root`: repository root (default: `base-assets/`).
- `--max-bytes`: maximum allowed file size in bytes (default: `2097152`).
- `paths`: optional files or directories to inspect (default: Git tracked files via `git ls-files -z`).

## Curated Unit Metadata Helper

`scripts/units/curated_metadata.py` extracts compact curated unit metadata from a full editor catalog JSON or reconstructs the full catalog against `59.4/unit.db_`:

```text
python3 scripts/units/curated_metadata.py {extract,reconstruct} \
  --unit-db UNIT_DB --input INPUT --output OUTPUT
```

## Official Preview Extraction (`extract_official.py`)

`scripts/previews/extract_official.py` acquires and composes official unit, item, and song cover artwork across all 4,003 official units (`12,480` required unit assets) from three disjoint sources:

1. **`n4dlapi` `microdl` iOS** (`12,319` assets): fetched via `archive-root/iOS/package/59.4/microdl/info.json` and `archive-root/iOS/package/59.4/microdl/<path>`, verifying size and MD5/SHA-256 checksums.
2. **`n4dlapi` `update` / `batch(0)` / `batch(1)` Range ZIPs** (`34` image assets): scanned and extracted member-by-member via HTTP Range requests. `batch(1)` supplies the remaining 163 MP3s so `official_audio_index.json` indexes all 400 official MP3 tracks.
3. **`common-assets.zip`** (`127` assets): read from the local `--common-assets` archive (from `v*-client-base`).

Key extraction and rendering behaviors:

- **In-memory protected row decryption**: Downloads `card.db_` (`/api/v1/getdb/card`) and `release_info.json` (`/api/v1/release_info`) into the local git-ignored `--cache-dir`, opens `card.db_` in `:memory:`, and AES-CBC decrypts `release_tag` rows (IV = first 16 bytes, PKCS7 unpad) including unit `3989`. Neither `card.db_` nor `release_info.json` is written to release output.
- **KLab `TIMG` logical canvas restoration**: Decrypts `.texb` / `.imag` resources via `honkypy`, parses the 8-byte `(logical_w, logical_h, origin_x, origin_y)` header and per-vertex 16.16 fixed-point `(lx, ly)` coordinates, and pastes the cropped UV sub-rectangle onto a transparent `(logical_w, logical_h)` RGBA canvas at `(round(min_lx), round(min_ly))` before compositing.
- **7-layer SIF single-card composition (`512x720`)**:
  1. `BACKGROUND` (`b_<attribute>_<rarity>_001/002.png`, skipped when `flash_asset` exists)
  2. `UNIT` (`flash_asset` at `512x720`, or restored `unit_navi_asset` scaled by `navi_size_ratio` and placed at `(round(navi_move_x), round(navi_move_y))`, clipped to `512x720`)
  3. `FRAME` (`f_<rarity>_<ribbon>.png`)
  4. `NAME` (`name_image_asset`)
  5. `STAR` (`s_001.png`–`s_010.png`)
  6. `RARITY` (`r_<attribute>_<rarity>.png`)
  7. `EVOLUTION` (`ev_01.png`, drawn only when awakened and `disable_rank_up == 0`)
- **Pairs, party stills, and avatars**: Renders `unit_pair_m` pairs (`102` pairs) as frameless side-by-side `1024x720` composites, validates `multi_unit` party stills (`75` stills) at `1386x640`, and keeps avatars as raw `128x128` icon textures without baked frames.
- **`rank_min == 2` dual-card and avatar aliasing rules**: Omits `units/official/<id>/normal.png` only when `rank_min == 2` and `normal_card_id == rank_max_card_id` (preserving both `normal.png` and `rank_max.png` for units `1767` and `1768`). For all `rank_min == 2` units, aliases `avatar_normal.png` (and `avatar.png`) to `rank_max_icon_asset` (`avatar_rank_max.png`) with zero extra WebP blob bytes.
- **Published-only preview export**: Intermediate compositing textures (`unit_navi_asset`, `flash_asset`, backgrounds, and nameplates) remain in the temporary staging directory and are not written to `--out-dir` or `index.json`. Only published catalog paths are exported: composed official units, unit icons, stills, official item icons, official song covers/titles, and all 42 `frames/*.png` overlays (`28,160` virtual preview paths across 4,003 units).
- **Official audio index**: Writes `official_audio_index.json` (`schema_version: 1`) referencing `assets/sound/music/*.mp3` members found across the scanned `update`, `batch(0)`, and `batch(1)` ZIPs (all 400 official MP3 tracks, with `batch(1)` supplying the remaining 163). `assets/sound/music/m_001.mp3` resides in `common-assets.zip`, so `scripts/songs/audio_index.py` explicitly exempts it from the ZIP-range index check.
- **Resumable cache & fail-closed checks**: `--cache-dir` caches metadata, ZIP central directories, and checksum-verified raw downloads across runs (and must be separate from `--out-dir`). Extraction fails closed if any required asset is missing or fails decoding.

### CLI Usage

```text
python3 scripts/previews/extract_official.py \
  --unit-db UNIT_DB --item-db ITEM_DB --live-db LIVE_DB \
  --out-dir OUT_DIR --audio-index-out AUDIO_INDEX_OUT \
  [--dlapi-url DLAPI_URL] [--cache-dir CACHE_DIR] [--workers WORKERS] \
  [--common-assets COMMON_ASSETS] [--relationships RELATIONSHIPS]
```

| Flag | Required | Default |
| --- | --- | --- |
| `--dlapi-url` | No | `https://ll.sif.moe/npps4_dlapi` |
| `--cache-dir` | No | `<repo-root>/cache` |
| `--workers` | No | `8` |
| `--common-assets` | No | `None` (recommended: path to `common-assets.zip`) |
| `--unit-db` | Yes | — |
| `--item-db` | Yes | — |
| `--live-db` | Yes | — |
| `--out-dir` | Yes | — |
| `--audio-index-out` | Yes | — |
| `--relationships` | No | `<repo-root>/metadata/units/relationships.json` |

Example:

```bash
python3 scripts/previews/extract_official.py \
  --unit-db /path/to/59.4/unit.db_ \
  --item-db /path/to/59.4/item.db_ \
  --live-db /path/to/59.4/live.db_ \
  --common-assets /path/to/assets/common-assets.zip \
  --cache-dir cache \
  --out-dir build/raw-previews \
  --audio-index-out build/official_audio_index.json
```

## Preview Sharding & Validation

`scripts/previews/build_previews.py` converts preview images into 3-tier content-addressed WebP blobs (`thumb <= 200px`, `medium <= 512px`, `full`, `quality=80`, `method=4`), deduplicated under `images/<sha256[:2]>/<sha256>.webp`, and shards them deterministically into `previews-shard-NNN.zip` archives bounded by `100 MiB` (`104857600` bytes) by default.

### `build_previews.py`

```text
python3 scripts/previews/build_previews.py \
  --input-dir INPUT_DIR --out-dir OUT_DIR \
  [--max-shard-bytes MAX_SHARD_BYTES] [--index INDEX]
```

| Flag | Required | Default |
| --- | --- | --- |
| `--input-dir` | Yes | — |
| `--out-dir` | Yes | — |
| `--max-shard-bytes` | No | `104857600` (`100 MiB`) |
| `--index` | No | `None` (JSON mapping virtual paths to paths under `--input-dir`; defaults to all `.png` files under `--input-dir`) |

### `validate_previews.py`

Checks `previews-bundle.zip`, shard ordering/sizes/checksums, WebP magic bytes, dimensions, content addresses, and exact blob coverage:

```bash
python3 scripts/previews/validate_previews.py --previews-dir dist/v59.4.0-resources
```

| Flag | Required | Default |
| --- | --- | --- |
| `--previews-dir` | Yes | — |

## Building & Verifying `v*-resources` Releases

`scripts/build_resources_release.py` compiles all four baseline modules (`units`, `items`, `songs`, `events`), checks preview coverage, builds sharded WebP previews, writes `manifest.json` and `SHA256SUMS`, and runs full release verification before moving outputs into `--out-dir`.

- **Deterministic builds**: Set `SOURCE_DATE_EPOCH` (integer Unix timestamp). `built_at` defaults to `1970-01-01T00:00:00Z` when unset; ZIP entry timestamps default to `1980-01-01 00:00:00` (and are clamped to `[315532800, 4354819198]` when `SOURCE_DATE_EPOCH` is set).
- **Missing upstream beatmaps**: Official `59.4/live.db_` references 23 charts that are historically absent from upstream archives. Pass `--allow-missing-beatmaps` when building `v59.4.0-resources` so those missing paths are recorded in `songs/catalog_meta.json` (`missing_beatmaps`) and verified consistently by `release_validation.py`.

### CLI Usage

```text
python3 scripts/build_resources_release.py \
  [--verify-only DIST_DIR] [--release-tag RELEASE_TAG] [--out-dir OUT_DIR] \
  [--unit-db UNIT_DB] [--item-db ITEM_DB] [--live-db LIVE_DB] \
  [--live-overlay LIVE_OVERLAY] [--beatmaps-dir BEATMAPS_DIR] \
  (--previews-dir PREVIEWS_DIR | --extract-previews) \
  [--audio-index AUDIO_INDEX] [--max-shard-bytes MAX_SHARD_BYTES] \
  [--metadata-dir METADATA_DIR] [--source-commit-sha SOURCE_COMMIT_SHA] \
  [--common-assets COMMON_ASSETS] [--cache-dir CACHE_DIR] \
  [--dlapi-url DLAPI_URL] [--workers WORKERS] [--allow-missing-beatmaps]
```

| Flag | Required | Default |
| --- | --- | --- |
| `--verify-only` | No | `None` (verify an existing release directory instead of building) |
| `--release-tag` | When building | `None` (must match `v*-resources`; optional with `--verify-only` to assert exact tag) |
| `--out-dir` | When building | `None` |
| `--unit-db` | When building | `None` |
| `--item-db` | When building | `None` |
| `--live-db` | When building | `None` |
| `--live-overlay` | No | `None` |
| `--beatmaps-dir` | When building | `None` |
| `--previews-dir` | One of two | `None` (mutually exclusive with `--extract-previews`; requires `--audio-index`) |
| `--extract-previews` | One of two | `False` (mutually exclusive with `--previews-dir`; runs `extract_official.py`) |
| `--audio-index` | With `--previews-dir` | `None` (generated automatically with `--extract-previews` if omitted) |
| `--max-shard-bytes` | No | `104857600` (`100 MiB`) |
| `--metadata-dir` | No | `<repo-root>/metadata` |
| `--source-commit-sha` | No | `""` |
| `--common-assets` | No | `None` |
| `--cache-dir` | No | `None` (falls back to `<repo-root>/cache` when `--extract-previews` is set) |
| `--dlapi-url` | No | `https://ll.sif.moe/npps4_dlapi` |
| `--workers` | No | `8` |
| `--allow-missing-beatmaps` | No | `False` |

Example end-to-end build and standalone verification:

```bash
SOURCE_DATE_EPOCH=1700000000 \
python3 scripts/build_resources_release.py \
  --release-tag v59.4.0-resources \
  --out-dir dist/v59.4.0-resources \
  --unit-db /path/to/59.4/unit.db_ \
  --item-db /path/to/59.4/item.db_ \
  --live-db /path/to/59.4/live.db_ \
  --beatmaps-dir /path/to/beatmaps \
  --common-assets /path/to/assets/common-assets.zip \
  --cache-dir cache \
  --source-commit-sha "$(git rev-parse HEAD)" \
  --extract-previews \
  --allow-missing-beatmaps

python3 scripts/build_resources_release.py \
  --verify-only dist/v59.4.0-resources \
  --release-tag v59.4.0-resources
```

## Packaging & Verifying `v*-client-base` Releases

`scripts/client_base.py` validates ZIP safety (no path traversal, symlinks, duplicate members, or file/directory collisions) and CRCs for `android-assets.zip`, `common-assets.zip`, and `ios-assets.zip`, and generates or verifies `SHA256SUMS`.

```text
python3 scripts/client_base.py (--package | --generate-checksums | --verify DIR) \
  [--input-dir INPUT_DIR] [--out-dir OUT_DIR]
```

| Mode | Required flags | Behavior |
| --- | --- | --- |
| `--package` | `--input-dir`, `--out-dir` | Verifies the three archives, copies them to `--out-dir`, and writes `SHA256SUMS` |
| `--generate-checksums` | `--input-dir` or `--out-dir` | Verifies the three archives and writes `SHA256SUMS` (defaults destination to source) |
| `--verify DIR` | `DIR` | Rejects unexpected top-level `.zip` files, verifies ZIP safety/CRCs, and checks `SHA256SUMS` |

Example:

```bash
python3 scripts/client_base.py \
  --package \
  --input-dir /path/to/assets \
  --out-dir dist/v0.6.1-client-base

python3 scripts/client_base.py --verify dist/v0.6.1-client-base
```

## Publishing Immutable GitHub Releases

Always verify artifacts locally before creating an immutable tag or GitHub Release. Never overwrite or force-move an existing `v*-client-base` or `v*-resources` tag.

- `v*-resources` releases **must** be published with `--latest` so `releases/latest` resolves to the newest official server resource baseline.
- `v*-client-base` releases **must** be published with `--latest=false` (archived for client builds only; must not displace the repository `latest` release).

```bash
# Publish v0.6.1-client-base (archival only; never set as latest)
python3 scripts/client_base.py --verify dist/v0.6.1-client-base
gh release create v0.6.1-client-base \
  dist/v0.6.1-client-base/android-assets.zip \
  dist/v0.6.1-client-base/common-assets.zip \
  dist/v0.6.1-client-base/ios-assets.zip \
  dist/v0.6.1-client-base/SHA256SUMS \
  --latest=false \
  --title "v0.6.1-client-base" \
  --notes "Immutable official client overlay baseline archives (android/common/ios) with SHA256SUMS."

# Publish v59.4.0-resources (updates repository latest)
python3 scripts/build_resources_release.py \
  --verify-only dist/v59.4.0-resources \
  --release-tag v59.4.0-resources
gh release create v59.4.0-resources \
  dist/v59.4.0-resources/* \
  --latest \
  --title "v59.4.0-resources" \
  --notes "Immutable pre-compiled official SIF 59.4 baseline modules and sharded WebP previews."
```
