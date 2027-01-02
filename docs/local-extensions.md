# Local extensions: batch magnet import & Quark share support

Two **optional and decoupled** features are added on top of Cue. Neither modifies native
magnet search results, native watchlist rows, or native `app.js` code paths. Both are
controlled by independent master switches in the Web UI (Settings → bottom section
**扩展功能（本地定制）**) and both default to **enabled** (the maintainer can change the
default value of `ext_batch_import_enabled` / `ext_quark_enabled` in `app.py` if desired).

## 1. Batch magnet import

- Module: `cinebridge/batch_import.py` (pure parsing, deduplication by InfoHash, `dn=` title extraction).
- Endpoint: `POST /api/import/batch` (reuses native `/api/import` storage semantics via `store.cache_resource`).
- Frontend: standalone `cinebridge/static/custom_features.js`, which renders its own `<dialog>` for batch import.
- Master toggle: `batch_import_enabled` (stored as `ext_batch_import_enabled` in `Store` settings).
  - Turning it off hides the top-bar button and blocks `/api/import/batch`, while native `/api/import` remains unaffected.

## 2. Quark share search & one-click save

Built from two external runtimes, neither bundled in this repository:

1. **PanSou** (for searching public Quark share links across channels/plugins and batch link validity checks).
   - Runs as a separate HTTP service, default `http://127.0.0.1:8888`.
   - Configurable via environment variable `CUE_PANSOU_URL` or the `pansou_url` field of `/api/ext/config`.
   - If PanSou is unreachable, `/api/quark/search` returns `{"ok": false, "error": ...}` gracefully without affecting native magnet search.

2. **Official `quarkclouddrive` CLI** (for browser OAuth login and official Open Platform `saveas` transfers).
   - Not bundled here. Install it from the official Quark skill package (run its official `scripts/install.sh`) into any directory containing `scripts/quark-drive.cjs`, or set `CUE_QUARK_CLI_DIR` to that directory.
   - Default lookup directory: `CUE_QUARK_CLI_DIR` or `~/.local/share/cinebridge/quark-cli`.
   - Node lookup: `CUE_NODE_BIN` environment variable or standard paths (`/opt/homebrew/bin/node`, `/usr/local/bin/node`, `PATH`).
   - OAuth flow (`quark_official.py`): clicking "连接夸克账号（一键授权）" in Cue settings runs the official CLI `login` in a child process. On macOS a small local `open` wrapper both launches the system browser and records the authorization URL so the Cue Web UI can display a fallback link. Users never need to copy browser Cookies; tokens are stored by the official CLI under `CUE_QUARK_CLI_DIR` and auto-refreshed.
   - Manual fallback: `login --token <agent_auth_code>` via the UI's collapsed "粘贴授权码" section. Legacy manual Cookie is still supported behind an advanced collapsed section and stored encrypted via `Store.cipher` (`quark_cookie_enc`), never echoed back.

### Decoupling & data isolation

- Native `app.js` is unchanged; `index.html` adds one `<script src="/static/custom_features.js">` tag.
- `app.py` changes are additive only: isolated models, one extra daemon worker thread in `lifespan`, and an isolated route block.
- PanSou share matches for watchlist items are written to a separate SQLite table `quark_watch_matches`, never to native `watchlist` rows.
- `/api/cue/state` contains no extension fields. The "已找到夸克资源 / 已转存到夸克" labels shown on native cards/rows are pure display-layer updates by `custom_features.js` from `/api/quark/watch-matches`; turning the Quark master switch off restores the native labels immediately and stops the background match worker loop (checked every cycle).
- All new routes go through Cue's normal FastAPI middleware (CSRF / origin / auth checks); `custom_features.js` sends `X-Cue-Csrf` and retries once on HTTP 403 like `app.js`.

## Configuration reference

| Env / setting | Default | Description |
|---|---|---|
| `CUE_PANSOU_URL` | `http://127.0.0.1:8888` | PanSou service base URL |
| `CUE_QUARK_CLI_DIR` | `~/.local/share/cinebridge/quark-cli` | Directory containing official CLI `scripts/quark-drive.cjs` |
| `CUE_NODE_BIN` | auto | Path to `node` binary for official CLI |
| `ext_batch_import_enabled` | `1` (ON) | Master toggle for batch import |
| `ext_quark_enabled` | `1` (ON) | Master toggle for Quark search/save extensions |

## Testing notes

- Automated tests: `pytest -q`, `ruff check cinebridge tests`, `node --check cinebridge/static/app.js`, `python scripts/audit_release.py`.
- External services (PanSou and official CLI) are mocked in `tests/test_local_extensions.py`.
- Manually exercised on macOS (Apple Silicon; full OAuth and real save flow also verified by the account owner):
  - PanSou share search and active `/api/check/links` validity checks returned live Quark share URLs and filtered expired ones.
  - Official CLI `v1.0.26` `login` startup, OAuth URL generation, cancellation, and `login --token` invalid/expired code responses were exercised against the real Quark OAuth endpoints; the account owner also completed full browser OAuth "Allow" authorization and a real `saveas` write into their personal Quark drive (`code=0` / CLI success message confirmed by the user).
