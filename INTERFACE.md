# INTERFACE.md — frozen contracts for F0

Every writer codes against THIS file, not against the files on disk (another writer may be mid-write
in the same repo). Names here are final; do not rename anything.

## Runtime

- Python 3.12, single container, `uvicorn app.main:app --host 0.0.0.0 --port $PORT`, `PORT` default `7860`.
- Local venv at `.venv` (uv). Install: `uv pip install -r requirements.txt`.
- HF Space: Docker SDK, `app_port: 7860`, public, CPU Basic.

## Environment variables (names are frozen)

| Name | Used by | Notes |
|---|---|---|
| `DATABASE_URL` | `app/db.py` | Postgres DSN, `postgresql+psycopg://...`. No default; absent → `/health/db` reports `db: "unconfigured"`, the app still boots. |
| `PORT` | `Dockerfile`, `app/config.py` | default `7860` |
| `APP_ENV` | `app/config.py` | `dev` or `prod`, default `dev` |
| `GATE_OPEN` | `app/main.py` | `"true"` opens the app to `/register`; anything else keeps the public gate page. Default `false`. |
| `SESSION_SECRET`, `HF_TOKEN`, `RESEND_API_KEY` | later phases | listed in `.env.example` only, unused in F0 |

## HTTP routes (F0)

| Route | Method | Behaviour |
|---|---|---|
| `/` | GET | renders `gate.html` while `GATE_OPEN` is not `true`. 200, no database call. |
| `/health` | GET | `{"status":"ok","version":"<APP_VERSION>","commit":"<short sha or 'dev'>"}`. No database call, no template. |
| `/health/db` | GET | `{"db":"ok"}` after `SELECT 1`, `{"db":"unconfigured"}` when `DATABASE_URL` is missing, `{"db":"error"}` on failure (the driver message goes to the log only). Always HTTP 200 so a monitor can read the body. |
| `/static/*` | GET | static files from `app/static` |

## Python module contracts

- `app/config.py`: `class Settings` with attributes `database_url: str | None`, `port: int`, `app_env: str`, `gate_open: bool`, `app_version: str`, and a module-level `settings = Settings.from_env()`.
- `app/db.py`: `engine` (created lazily so a missing DSN does not crash import), `SessionLocal`, `def get_session()` FastAPI dependency, `def check_db() -> str` returning the status.
- `app/main.py`: `app = FastAPI(...)`, includes `StaticFiles` at `/static`, defines the four routes above, and `APP_VERSION = "0.1.0"`.

## Templates (Jinja2, `app/templates/`)

- `base.html` blocks a child may override: `title`, `head`, `content`, `footer`. It links `/static/tokens.css` itself.
- `gate.html` extends `base.html`; the visible copy must contain the exact sentence
  `Aplikasi ini belum dibuka untuk umum.` (verification greps for it).

## CSS contract

`app/static/tokens.css` defines exactly these custom properties, values verbatim from `DESIGN.md`:

```
--paper --surface --raised --ink --muted --rule --scale --fit --warn --misfit
--font-ui --font-mono
--step-12 --step-13 --step-14 --step-16 --step-20 --step-24 --step-32 --step-44
--space-1 --space-2 --space-3 --space-4 --space-6 --space-8 --space-12
--radius-sm --radius-md --radius-lg --shadow-1 --shadow-2 --dur-1 --dur-2
```

The same names are redefined for dark in `[data-theme="dark"]` plus a `@media (prefers-color-scheme: dark)`
block for `:root:not([data-theme="light"])`. Beyond the token blocks the file holds only:
`*{box-sizing:border-box}`, a base `body` rule, `:focus-visible`, and `.tick-rule` (the measure-scale
motif). Layout styles live in a later phase, not here.
Fonts: IBM Plex Sans + IBM Plex Mono via Google Fonts `preconnect` links in `base.html` for F0
(self-hosted subset in `app/static/fonts/` is the F5 task).

## Database (F0 migration only)

Table `app_meta` (`key TEXT PRIMARY KEY`, `value TEXT NOT NULL`), plus an Alembic revision that
inserts `("schema_version","1")`. No other table in F0.

## File tree created in F0

```
raschlab-web/
  app/{__init__.py,main.py,config.py,db.py}
  app/templates/{base.html,gate.html}
  app/static/tokens.css
  alembic/{env.py,script.py.mako,versions/0001_init.py}
  alembic.ini
  {Dockerfile,requirements.txt,README.md,.gitignore,.env.example}
  DESIGN.md  INTERFACE.md
```

## Verification commands (a writer must run the cheap ones and paste raw output)

```bash
cd /root/projects/raschlab-web
.venv/bin/python -c "import ast,pathlib;[ast.parse(p.read_text()) for p in pathlib.Path('app').rglob('*.py')];print('AST OK')"
.venv/bin/python -c "from app.main import app;print(sorted(r.path for r in app.routes))"
.venv/bin/python -m alembic upgrade head --sql > /tmp/alembic_offline.sql && grep -c app_meta /tmp/alembic_offline.sql
```

## F2 routes

### HTTP routes

| Route | Method | Behaviour |
|---|---|---|
| `/datasets` | GET | Lists user datasets with upload form; returns HTML (`datasets.html`, 200) or redirect to `/login` (303). |
| `/datasets` | POST | Accepts multipart upload, validates and stages dataset; returns redirect to `/datasets/{id}` (303) or renders upload error (`datasets.html`, 200/429). |
| `/datasets/{id}` | GET | Displays preview and mapping form for staged datasets, or summary for ready datasets; returns HTML (`dataset_detail.html`, 200) or 404. |
| `/datasets/{id}/commit` | POST | Validates mapping, reparses stored raw data, marks status as ready; returns redirect to `/datasets/{id}` (303) or error page (`dataset_detail.html`, 422). |
| `/datasets/{id}/discard` | POST | Deletes dataset record from database; returns redirect to `/datasets` (303) or 404. |

### Multipart form fields and accepted extensions

| Field | Requirement | Accepted extensions | Description |
|---|---|---|---|
| `data` | Required | `.csv`, `.xlsx`, `.prn` | Primary measurement data file. |
| `con` | Optional | `.con` | Winsteps control file, required when data format is `.prn`. |

### Storage size caps (app/storage.py)

| Constant | Value | Description |
|---|---|---|
| `MAX_UPLOAD_BYTES` | `16 * 1024 * 1024` (16,777,216 bytes / 16 MiB) | Maximum per-file upload size cap. |
| `MAX_CELLS` | `1_000_000` (1,000,000 cells) | Maximum total matrix cell limit. |

### Datasets table columns (column names are FROZEN)

| Column (FROZEN) | Type | Meaning |
|---|---|---|
| `id` | INTEGER | Primary key identifier for the dataset (FROZEN). |
| `user_id` | INTEGER | Foreign key referencing users(id) with CASCADE deletion (FROZEN). |
| `filename` | TEXT | Original upload filename (FROZEN). |
| `kind` | TEXT | Ingest path category: delimited or winsteps (FROZEN). |
| `format` | TEXT | Ingest file format: csv, xlsx, or prn (FROZEN). |
| `status` | TEXT | Lifecycle stage: staged (preview) or ready (committed) (FROZEN). |
| `n_persons` | INTEGER | Total count of respondents or persons (rows) (FROZEN). |
| `n_items` | INTEGER | Total count of measurement items (columns) (FROZEN). |
| `item_labels_json` | TEXT | JSON array of item column labels (FROZEN). |
| `mapping_json` | TEXT | JSON object of token classification mapping or control parameters (FROZEN). |
| `summary_json` | TEXT | JSON object containing shape, preview rows, distinct tokens, and missing counts (FROZEN). |
| `raw_gzip` | BYTEA | Gzip-compressed raw uploaded file bytes with mtime=0 (FROZEN). |
| `raw_bytes` | BIGINT | Size in bytes of original uncompressed uploaded data (FROZEN). |
| `created_at` | BIGINT | Unix epoch timestamp in seconds when uploaded (FROZEN). |
## F2.5 — UI redesign, frozen names (24 Sep 2026)

Design authority is `DESIGN.md` (rewritten: light "Instrumen" + dark "Sinematik", dials ENERGY 3 /
RHYTHM 3 / MOTION 2). These names are final; a writer must not invent alternatives.

### Static files (names frozen)

| File | Holds |
|---|---|
| `app/static/tokens.css` | Tokens only: the light block in `:root`, the dark block in `[data-theme="dark"]`, plus `@media (prefers-color-scheme: dark)` for `:root:not([data-theme="light"])`. No layout, no components. |
| `app/static/app.css` | All layout and components (shell, bands, buttons, inputs, chips, tables, dropzone, capacity band, motion + `prefers-reduced-motion` fallbacks). |
| `app/static/app.js` | Vanilla JS only, no dependencies: theme toggle, table sorting, dropzone drag-over/file-name display. Must be loaded with `defer`. |
| `app/static/favicon.svg` | Existing mark; keep. A `/favicon.ico` route is **not** added (browsers fall back to the svg link). |

**No `<style>` block inside any template.** All CSS lives in the two files above.

### Theme mechanism (frozen)

- The active theme is the `data-theme` attribute on `<html>`, values `light` or `dark`.
- Persisted in a **cookie named `rl_theme`** (values `light` / `dark`; absent = follow the OS).
- The toggle button lives in the app bar, has a text label, `aria-label` naming the target theme, and is
  keyboard operable. Both themes must be fully verified (no mode may break layout, contrast or fonts).

### CSS custom property names (frozen)

```
--paper --surface --surface-2 --ink --muted --line --control --accent --accent-soft
--fit --warn --misfit
--font-ui --font-mono
--step-12 --step-14 --step-16 --step-18 --step-22 --step-28 --step-40 --step-56
--space-1 --space-2 --space-3 --space-4 --space-6 --space-8 --space-12 --space-16 --space-24
--radius-sm --radius-md --radius-lg --shadow-1 --shadow-2 --dur-1 --dur-2 --dur-3
--band-h --shell-max
```

Retired names (must not appear anywhere): `--raised`, `--rule`, `--scale`, `--step-13`,
`--step-20`, `--step-24`, `--step-32`, `--step-44`, `--space-24` as a raw pixel value, `.tick-rule`.
The motif is class `band-scale` (a labelled measured band with real numbers).

### Template blocks (frozen)

- `base.html` blocks: `title`, `head`, `content`, `footer`, plus a new `appbar_actions` (extra buttons in
  the app bar, right of the theme toggle). `base.html` renders the app bar (navigation: `Berkas` and `Hasil Analisis`) and links the three static
  files itself.
- `gate.html` keeps the exact sentence `Aplikasi ini belum dibuka untuk umum.` (verification greps it).
- `datasets.html` must contain both limit numbers verbatim: `16 MB` and `6.000.000 sel`.

### Storage caps (updated — the pair must agree)

| Constant | Value |
|---|---|
| `MAX_UPLOAD_BYTES` | `16 * 1024 * 1024` (unchanged) |
| `MAX_CELLS` | `8_000_000` (was `1_000_000`; the old value bound at ~1,9 MB, making the byte cap decorative — see `DESIGN.md` for the measured cost table) |

### Verification commands (F2.5 additions)

```bash
# token names present and retired names gone
grep -c 'band-scale' app/static/tokens.css app/static/app.css
grep -rn 'tick-rule\|--rule\|--raised\|--scale' app/templates app/static || echo "retired names: none"

# the two limit numbers reach the rendered page (constants -> copy)
.venv/bin/python -m pytest -q tests/test_ui_contract.py

# no debug routes outside dev
APP_ENV=prod .venv/bin/python -c "from app.main import app; print([r.path for r in app.routes if 'docs' in r.path or 'openapi' in r.path.lower()])"
```

## F3: Engine execution, result storage, and presentation

### Storage size caps (updated)

| Constant | Value | Description |
|---|---|---|
| `MAX_UPLOAD_BYTES` | `16 * 1024 * 1024` (16 MiB) | Maximum per-file upload size cap (unchanged). |
| `MAX_CELLS` | `6_000_000` (6,000,000 cells) | Maximum total matrix cell limit. The instance was raised to 2 GiB (deploy_ui.sh) because memory, never time, sets this ceiling: for a 45.833-person matrix the measured peak RSS is 0,31 GiB at 0,69 M cells, 0,70 GiB at 2,29 M, 0,71 GiB at 2,52 M, 0,83 GiB at 2,98 M and 0,94 GiB at 3,90 M, while the engine needs 11 s at 3,9 M cells against a 120 s request timeout. 6 M lands near 1,4 GiB of 2 GiB. Raise the instance memory before raising this number; never tune the engine, whose numbers are frozen. |

### HTTP routes (F3)

| Route | Method | Behaviour |
|---|---|---|
| `/analyses` | GET | Lists user's finished analyses (newest first). Unauthenticated redirects to `/login` (303); renders `analyses.html` (200). |
| `/datasets/{id}/analyze` | POST | Triggers Rasch analysis on a ready dataset. Closed gate redirects to `/` (303); unauthenticated redirects to `/login` (303); non-owner returns 404; dataset status not ready redirects to `/datasets/{id}` (303); rate-limited to 12 per hour per IP/user (429 with `Retry-After`); double-submit guard redirects to active running analysis (303) if started within `STALE_RUN_S` (900 s); synchronous thread execution runs engine; on `AnalysisError` before analysis record creation, renders `dataset_detail.html` (422) with Indonesian error message; on success, redirects to `/analyses/{id}` (303). **F12 form fields** `misfit`, `mode`, `digits` (all optional: an absent or empty field means the default) are validated by `parse_settings_form` **before** the rate limit is consulted; invalid input re-renders `analysis_settings.html` (422) with the submitted values and the Indonesian error copy. |
| `/datasets/{id}/analysis-settings` | GET | The settings step (F12). Same gate/user/owner checks as the POST; a dataset whose status is not `ready` redirects to `/datasets/{id}` (303); renders `analysis_settings.html` (200) prefilled from the dataset's newest analysis row merged over the defaults, so a user who has never configured anything sees pure defaults. |
| `/analyses/{id}` | GET | Displays analysis view or progress state. Closed gate or unauthenticated returns 404; non-owner returns 404; stale running or queued analyses older than `STALE_RUN_S` (900 s) flip to `failed` status with retry option; status `done` returns a **303 redirect to `/analyses/{id}/explore`** with the query string preserved (F20: the dashboard is the single reading surface), so this route renders `analysis.html` (200) only for running (in-progress notice) and failed (error alert with retry form) states. |

### Analysis settings (F12, FROZEN)

The settings step exists so a user who has no `.CON` of their own can still choose, and so a user who does have one
gets its directives honoured. Defaults are complete: an untouched form must run exactly what ran before F12.

| field | kind | default | allowed | invalid input |
|---|---|---|---|---|
| `misfit` | number, step 0.05 | `1.50` | 0.5 to 5.0 | 422 + `Ambang misfit harus berada antara 0,5 dan 5,0.` |
| `mode` | select | `compat` | `compat` (the reference-calibrated mode), `exact` | 422 + `Mode kalibrasi harus compat atau exact.` |
| `digits` | select | `2` | 1 to 4 | 422 + `Desimal harus berada antara 1 dan 4.` |

- Single source: `MISFIT_THRESHOLD_DEFAULT = 1.5` in `app/analysis.py`, carried into `PARAMS_DEFAULT["misfit"]`. Every
  reader (results page, explorer, item flag, chart band, misfit count) reads the analysis's own stored value; no
  other literal may exist. Three deliberate LAST-RESORT fallbacks remain, all of them for a value that is absent
  because it predates F12 or because the payload is malformed, never as a second source: the explorer JavaScript
  (`explorer-charts.js`, `explorer.js`) falls back to `1.5` / `1,50`, `app/explore.py` falls back for an analysis with
  no stored key, and the retry form in `analysis.html` falls back to `1.5` for an analysis created before this feature.
  A test asserts the island always carries `misfit_value` and `misfit_threshold`, so the JavaScript fallback cannot
  fire on any page this application renders, and the settings screen's hint copy is derived from the constants rather
  than spelled out.
- `<ambang>` renders through one formatter as `1,50` (comma decimal separator, two decimals) so a default run
  renders byte-identically to the pre-F12 copy.
- Runs are immutable: changing a setting creates a NEW analysis row. An existing analysis keeps its `params_json`
  and re-renders with the settings it actually ran with; a retry form carries the failed run's own settings as
  hidden fields.

**Uploaded `.CON` next to tabular data (F12, FROZEN).** For `delimited` datasets an uploaded control file is no
longer ignored: its directives are read and stored as `Dataset.summary_json["control"]` (the same shape the Winsteps
path already writes), and `write_inputs()` emits into the generated `analyze.CON`:

| directive | rule (the engine's own rules, from `raschlab/docs/format.md`) |
|---|---|
| `KEY1` | used when present; its length must equal the dataset's item count AND every character must appear in the effective `CODES`, else the upload is rejected with an Indonesian message naming the count or the offending characters |
| `CODES` | used when present; it is a response ALPHABET, NOT a subset of `ABCDE`: `01` (binary) and `1234` (rating scale) are legitimate. Rejected only when malformed (contains whitespace or repeated characters) or when it does not cover every code present in the data |
| `MISSCORE` | emitted between `CODES` and `DATA` only when present and non-empty; it may be NUMERIC (a score value) or NON-NUMERIC (a character list whose characters count as missing), so a value like `E` is valid. Rejected only when it is neither a number nor a set of characters declared in `CODES` |
| anything else (`NAME1`, `ITEM1`, `NI`, `NAMLEN`) | ignored: the web derives the layout from the uploaded data |

Without a key (no `KEY1`, no key row) the matrix is stored re-lettered (A correct, B to E incorrect), so
`write_inputs()` ignores `CODES` and a non-numeric `MISSCORE` there: they name characters that are no longer in the data.

These rules live in ONE helper, `validate_control_directives()` in `app/analysis.py`, called by the upload route and by
`write_inputs()`, so what the user is told at upload and what the analysis writes cannot drift apart. **Do not tighten
`CODES` to `ABCDE` and do not force `MISSCORE` to numeric: both would reject control files the engine accepts.**

**Misfit column resolution (F12, FROZEN).** The results page decides `n_item` and `n_misfit` by locating the INFIT MNSQ
column, and two header layouts exist: the engine writes the name across two rows (`INFIT`, then `MNSQ` in the same
column) while older hand-built tables carry one cell reading `INFIT MNSQ`. `_infit_mnsq_column()` accepts both, and a
test drives both, because accepting only the single-cell spelling silently hid the whole misfit section on production
for every real analysis.



- Addendum (6 Oct 2026): the three optional settings inputs gained an in-page picker; the frozen rows above are unchanged. See the F21 section at the end of this file.

### F13 — control files, keyed numeric data, and one-file export (27 Sep 2026, FROZEN)

**Control-file directives keep the engine's types.** `app/parsers.py::parse_control` coerces to a number ONLY
the directives `raschlab.control.NUMERIC_DIRECTIVES` declares (NAME1, ITEM1, NI, NAMLEN, MISSCORE); every other
value stays the string it is, so `CODES = 01` keeps its leading zero and `CODES = 1234` stays text. `KEY1` is
always a string. Failures from that parser are Indonesian: no `&INST` gives "Berkas kontrol tidak memuat blok
&INST.", no `&END` gives "Berkas kontrol tidak memuat &END setelah &INST.", a KEY1/NI mismatch gives "Panjang
kunci jawaban pada berkas kontrol (N) tidak sama dengan NI (M)." The library's English sentences must never
reach a page.

**The effective alphabet may be numeric.** In the key branch of the delimited builder, a response token is valid
when it is a single character present in the effective alphabet: the honoured `CODES` when the upload carried a
`.con`, otherwise the codes the data itself uses. That same alphabet is what gets written as `CODES` into the
generated `analyze.CON`, so the engine's validity and our check cannot disagree. Cells outside it stay missing.

**`GET /analyses/{id}/export` accepts one more table key: `semua`**, a single XLSX whose sheets are named like
the engine's own workbook (`15.1`, `person`, `15.3`, `summary`, `wright_measure`, `wright_frequency`), plus `subsubtes` when the run stored it. It obeys
the same caps (`EXPORT_MAX_ROWS`, `EXPORT_MAX_CELLS`, measured as the sum over the sheets actually written) and the same rate
limit: 413 with the real numbers, 429 with `Retry-After`. Any other unknown key keeps the 404, and every
existing per-table key and its output are unchanged.

**The dataset page renders the honoured directives** (`summary["control"]`) as a list of directive names, with
the value for CODES and MISSCORE and only the length for KEY1, plus one line stating that other directives were
ignored. Nothing renders for an upload without a `.con`.

**The settings screen gains three preset chips** (1,00 ketat, 1,20 teliti, 1,50 bawaan) that fill the threshold
field without submitting; the field stays editable, keeps `step=0.05`, and the page works with JavaScript off.

**The commit screen suggests a classification per token** (`1`/`B` -> Benar, `0`/`A` -> Salah, anything else and
the empty token -> Data Hilang) with one line saying the suggestion must be checked. When a key was detected, no
suggestion appears.

**New CSS classes, deliberate (the pin in `tests/test_ui_contract.py` moves with this reason):** `alert--info`
for the honoured-directives block, `chip` and `chip-row` for the presets.

### Database schema additions (column names are FROZEN)

#### Datasets table modification (FROZEN)

| Column (FROZEN) | Type | Meaning |
|---|---|---|
| `matrix_gzip` | BYTEA | Gzip-compressed deterministic JSON container (`v=1`, `namlen`, `key`, `codes`, `prn`) with mtime=0, built at commit or lazily backfilled on analysis (FROZEN). |

#### Analyses table columns (column names are FROZEN)

| Column (FROZEN) | Type | Meaning |
|---|---|---|
| `id` | INTEGER | Primary key identifier for the analysis run (SERIAL, FROZEN). |
| `user_id` | INTEGER | Foreign key referencing users(id) with CASCADE deletion, indexed (`ix_analyses_user_id`) (FROZEN). |
| `dataset_id` | INTEGER | Foreign key referencing datasets(id) with CASCADE deletion, indexed (`ix_analyses_dataset_id`) (FROZEN). |
| `status` | TEXT | Analysis execution state: `queued`, `running`, `done`, or `failed` (FROZEN). |
| `params_json` | TEXT | JSON object of analysis parameters (`mode`, `digits`, `lconv`, `person_order`, `anchors`, `pdfile`, and from F12 `misfit` = the INFIT MNSQ threshold that flags a misfitting item; from F19 `anchors` = `{name, requested, used, anchors {position: value}, by_position, by_label}` for the optional item-anchor upload, where `used` counts the anchors the engine really applied after the item delete list dropped some) (FROZEN). |
| `engine_ref` | TEXT | Git commit hash reference of the pinned raschlab engine (FROZEN). |
| `error` | TEXT | Indonesian error message string if analysis execution failed, nullable (FROZEN). |
| `elapsed_ms` | INTEGER | Total engine execution time in milliseconds, nullable (FROZEN). |
| `created_at` | BIGINT | Unix epoch timestamp in seconds when the analysis was queued (FROZEN). |
| `started_at` | BIGINT | Unix epoch timestamp in seconds when engine processing began, nullable (FROZEN). |
| `finished_at` | BIGINT | Unix epoch timestamp in seconds when execution finished or failed, nullable (FROZEN). |
| `expires_at` | BIGINT | Unix epoch timestamp in seconds for data retention cleanup (`created_at` + 180 days), indexed (`ix_analyses_expires_at`) (FROZEN). |
| `notice_sent_at` | BIGINT | Unix epoch timestamp in seconds when expiry warning email was sent, nullable (FROZEN). |

#### Analysis files table columns (column names are FROZEN)

| Column (FROZEN) | Type | Meaning |
|---|---|---|
| `id` | INTEGER | Primary key identifier for the stored file (SERIAL, FROZEN). |
| `analysis_id` | INTEGER | Foreign key referencing analyses(id) with CASCADE deletion, indexed (`ix_analysis_files_analysis_id`) (FROZEN). |
| `filename` | TEXT | Engine output filename (`item_table_15.1.csv`, etc.) (FROZEN). |
| `content_gzip` | BYTEA | Gzip-compressed raw engine output bytes with mtime=0 (FROZEN). |
| `sha256` | TEXT | SHA-256 hex digest of the uncompressed output bytes (FROZEN). |
| `bytes` | BIGINT | Size in bytes of the uncompressed output content (FROZEN). |

Table constraints: `UNIQUE (analysis_id, filename)`.

### Output files (`OUTPUT_FILES`)

The engine produces these authoritative output files stored verbatim as deterministic gzip bytes:

```python
OUTPUT_FILES = (
    "item_table_15.1.csv",
    "option_table_15.3.csv",
    "person_table.csv",
    "summary_table.csv",
    "wright_map_measure.csv",
    "wright_map_frequency.csv",
    "subsubtes_summary.csv",
)
```

### CSS component additions

- `.pager`: Navigation flex container for paginated table navigation (`<nav class="pager">`). Displays flex row, wrapping, right-aligned, with gap `var(--space-3)` and top margin `var(--space-4)`. Contains previous/next secondary button controls and mono page position text.

### Jinja filter rule (`id_num`)

- `id_num(value) -> str`: String transformation filter for Indonesian numeric formatting without parsing to float.
- Rules:
  - Non-numeric strings (e.g. respondent IDs like `P0001`, headers, status labels) are passed through unmodified.
  - Plain integer numbers: thousands grouped with period `.` (`1234 -> 1.234`).
  - Decimal numbers: integer portion grouped with period `.`, decimal portion joined with comma `,` (`0.65 -> 0,65`, `-1.23 -> -1,23`, `1000000.5 -> 1.000.000,5`).
- Application:
  - All numeric cells in analysis tables pass through `{{ cell | id_num }}` at render time.
  - Raw identifier and count columns bypass `id_num` and render untouched: item table col 13; person table cols 13 and 14; option table col 11; summary table cols 0 and 1.

### Retention lifecycle constants

- `RETENTION_DAYS = 180`: Analysis records and their output files expire 180 days after creation.
- `NOTICE_DAYS = 14`: Warning notification email is dispatched 14 days before expiration for completed analyses where `notice_sent_at` is null.
- `STALE_RUN_S = 900`: Active runs exceeding 900 seconds (15 minutes) are marked failed upon inspection or prevent redundant duplicate execution within the window.
- Background retention worker runs 30 seconds after application startup and sweeps every 6 hours: purges expired analyses and dispatches pending notice emails.

## F4: Explorer (2026-09-25)

Interactive explorer for ONE finished analysis (one analysis = one explorer page), plus a comparison panel that may span two analyses. Read-only: no route in this section writes anything.

### Design read and dials (FROZEN)

Reading this as: an analysis explorer for a psychometrician reviewing one finished run, in a warm instrument language with one measured accent, dial **ENERGY 3 / RHYTHM 3 / MOTION 2** (DESIGN.md).

- Each panel has exactly one focal point: the Wright chart with its readout (Peta Wright), the item table (Butir), the person table (Partisipan), the statistic grid (Ringkasan), the delta chart (Bandingkan). The active tab is the page's single primary-styled element and nothing else may compete with it.
- Composition varies by panel on purpose (RHYTHM 3): a full-width chart beside a readout rail, a search row above a paginated table, a figure grid above the verbatim summary table, and a two-select control strip above the delta chart. No two panels repeat the same internal layout.
- Motion (MOTION 2): hover, focus and state changes use the 120ms duration token, and every transition and animation is paired inside the `prefers-reduced-motion: reduce` block in `app.css`.
- The person histogram carries a count scale: three numeric labels (maximum, half of the maximum, and zero) drawn in the muted token left of the plot area, right-aligned, with no gridlines and no new class or id. Bar heights are readable without hovering; hovering still exposes the exact count through the SVG title.
- The tab strip shares the `.band` container geometry (`width: 100%`, `max-width: var(--shell-max)`, centred, `padding-inline: var(--space-6)`), so the first tab lines up with the page heading rather than with the viewport edge.
- The misfit toggle is a 20x20 control coloured with `accent-color: var(--accent)` inside a row at least 44px tall, with its label linked by `for` and a 2px accent focus ring. The misfit item ticks always carry `.is-misfit`; the toggle adds and removes `.is-misfit-highlight`.

### HTTP routes (F4)

| Route | Method | Behaviour |
|---|---|---|
| `/analyses/{id}/explore` | GET | Closed gate → 404; unauthenticated → 404; non-owner of the analysis or of its dataset → 404; unknown analysis id → 404; analysis status `queued`, `running`, or `failed` → 303 to `/analyses/{id}`; status `done` → 200 rendering `explore.html`. When the `fragment` query parameter is present, the same guards apply but the response body is `explore/fragment.html` alone (panel HTML: no `<html>`, no `<head>`, no tablist). |

### Query parameters (column names and values are FROZEN)

| Parameter | Values | Behaviour |
|---|---|---|
| `view` | `wright`, `butir`, `partisipan`, `ringkasan`, `opsi`, `subsubtes`, `tabulasi`, `bandingkan` | Selects the active panel. Absent → `wright`. Unknown → `wright`. |
| `fragment` | `butir`, `partisipan`, `ringkasan`, `opsi`, `subsubtes`, `tabulasi`, `bandingkan` | Absent → full page. Present → panel fragment only. `wright` or any unknown value → 404 (the Wright panel is always server-rendered with its payload). |
| `q_item` | free text | Case-insensitive substring over the item table's ENTRY and ITEM label. Absent/empty → no filter. |
| `q_person` | free text | Case-insensitive substring over the person table's identifier and entry columns. Absent/empty → no filter. |
| `page_item` | positive integer | Item table page, default 1, via the existing `paginate()` / `RENDER_PAGE` contract. |
| `page_person` | positive integer | Person table page, default 1, same helper. |
| `from`, `to` | analysis ids | If EITHER is present BOTH are required; must be distinct; both `status = done`; both owned by the caller. **Datasets MAY differ** (owner decision, 25 Sep 2026: cross-dataset comparison is allowed). Any violation (missing, nonexistent, foreign, not-done, equal) → 404. Absent → the compare panel renders its selection prompt. |

### Comparison semantics (FROZEN)

- Pairing keys, in this order: (1) the item table's **LABEL** column (index 13) when BOTH sides carry at least one non-empty label; (2) otherwise the **ENTRY** position, but only when both sides have the same number of items (the revision case: the same instrument re-analysed, labels absent from the export); (3) otherwise nothing is paired: `pairs` is empty, `matched` is 0, and `empty_reason` explains that the two files carry neither labels nor equal item counts.
- ENTRY is a per-dataset row number, so it is never used as a key while labels exist on both sides, and never used when the item counts differ. The panel always discloses the key actually used (`key_used` is `label` or `entry`); no pair is ever created silently.
- Delta = `Decimal(to_measure) - Decimal(from_measure)`, quantized to 2 decimals with `ROUND_HALF_UP`, rendered as a signed string (`+0.25`, `-0.10`, `0.00`). It is the only derived number in the feature; every other number is CSV-verbatim.
- The panel reports `matched`, `unmatched_from`, and `unmatched_to` counts of the key actually used (labels, or ENTRY positions). Partial overlap is normal and is never an error.
- The panel always carries the disclosure sentence (see copy below): a delta between two different datasets is only interpretable when both calibrations share linking items (anchors); otherwise the difference mixes two scales.

### Source columns (FROZEN: the payload mirrors the stored files)

`wright_map_measure.csv`: row 0 header, row 1 second header, data from row 2. Columns: 0 `MEASURE`, 1 `NR_PERSON`, 2 `PERSON_HIST`, 3 `NR_ITEM`, 4 `ITEMS`, 5 `ITEM_HIST`, 6 `PERSON_ENTRIES`, 7 `ITEM_ENTRIES`. A bin is projected as `[col0, col1, col3, col7]`.

`item_table_15.1.csv`: rows 0-1 headers, data from row 2, ENTRY 1..N. Columns: 0 `ENTRY`, 1 `SCORE`, 2 `COUNT`, 3 `MEASURE`, 4 `S.E.`, 5 `INFIT MNSQ`, 6 `INFIT ZSTD`, 7 `OUTFIT MNSQ`, 8 `OUTFIT ZSTD`, 9 `PTMEASUR-AL CORR.`, 10 `EXP.`, 11 `EXACT OBS%`, 12 `EXACT EXPECTED%`, 13 `ITEM` label. An item row is projected as `[0, 13, 3, 4, 5, 6, 7, 8, 9, 11]`.

### View context keys built by `app/explore.py` (FROZEN)

`active_view`, `render_view`, `views`, `payload_json` (JSON string; omitted when the Wright data cannot be read), `wright_error` (`str | None`), `rekap`, `item_ctx`, `person_ctx`, `summary_headers`, `summary_rows`, `sum_headers`, `sum_data`, `compare_ctx` (`options`, `from_id`, `to_id`, `statement`, `means`, `matched`, `unmatched_from`, `unmatched_to`, `key_used`, `caveat`, `empty_reason`), `params`.

### JSON payloads (FROZEN)

`#explorer-data`, embedded as `<script type="application/json" id="explorer-data">{{ payload_json | safe }}</script>` with `</` escaped to `<\/`:

```
{"schema":1,
 "bins":[["MEASURE","NR_PERSON","NR_ITEM","ITEM_ENTRIES"], ...],
 "items":[[ENTRY,"LABEL","MEASURE","S.E.","INFIT MNSQ","INFIT ZSTD","OUTFIT MNSQ","OUTFIT ZSTD","PTMEA CORR.","EXACT OBS%"], ...]}
```

All values are strings exactly as stored in the CSVs; `ENTRY` is the only integer. `ITEM_ENTRIES` is a space-separated list of ENTRY numbers; the client resolves each to its item row.

`#cmp-data`, embedded inside the compare panel as `<script type="application/json" id="cmp-data">`:

```
{"schema":1,"from_id":[int],"to_id":[int],"from_label":"...","to_label":"...",
 "pairs":[[ENTRY,"LABEL","mFrom","mTo","deltaStr"], ...]}
```

### Frozen element ids (FROZEN)

`tablist`, `tab-wright`, `tab-butir`, `tab-partisipan`, `tab-ringkasan`, `tab-bandingkan`, `panel-wright`, `panel-butir`, `panel-partisipan`, `panel-ringkasan`, `panel-bandingkan`, `explorer-data`, `explorer-error`, `explorer-error-reason`, `explorer-fetch-error`, `wright-scale`, `wright-readout`, `wright-meta`, `wright-misfit-toggle`, `butir-search`, `butir-count`, `butir-empty`, `partisipan-search`, `partisipan-count`, `partisipan-empty`, `summary-counts`, `summary-note`, `cmp-from`, `cmp-to`, `cmp-statement`, `cmp-caveat`, `cmp-counts`, `cmp-means`, `cmp-chart`, `cmp-tbody`, `cmp-delta-only`, `cmp-empty`, `cmp-data`.

`explorer-fetch-error` is injected by JavaScript at runtime and therefore does not appear in any template source.

### Frozen class names (FROZEN)

- Templates: `tabs`, `tab`, `explorer-panel`, `chart-scroll`, `readout`, `search-bar`, `compare-strip`, `header-actions`.
- JavaScript/CSS only (never in a template): `wright-item-tick`, `tick-mark`, `focus-ring`, `label-leader`, `delta-row`.
- Wright item label layout (frozen; a change here is a contract change, not a style tweak):
  - `LABEL_BOX_W = 38`, `LABEL_PITCH = 46`, `ITEM_TOP = 54`, `LABEL_ROWS_MAX = 12` (viewBox units; the
    row limit grows only when the items outnumber the grid, so every item is drawn).
    The pitch is wider than a box, so two label boxes can never overlap however tightly the item
    measures cluster. A full column spills to the nearest column with room instead of running down.
  - The canvas height derives from the tallest column after placement, so the strip never clips.
  - A label may sit off the item's own x only while its box still covers that x (offset <= half a
    box). Past that the group carries a `label-leader` line from the box edge to `data-bin-x` on the
    group. `data-bin-x` is the item's own bin centre in viewBox units; the invariant is checked by
    `scripts/verify_explorer.py` (E29).
  - The `Batas misfit 1,50` legend sits at the top-right of the plot (y 32/36), never inside the
    item strip. Gridlines sit at the count levels behind the bars.
  - A label box is a target, not decoration: `.focus-ring` is transparent at rest and takes
    `--accent` (or `--misfit` when highlighted) on hover, focus-visible or selection. Painting all
    label boxes at once turned a 59-item strip into a mesh of borders.
  - Chart text renders at `--step-12` (the pinned micro label) and never shrinks below it: the SVG
    keeps a 1:1 minimum width (`min-width: <svgWidth>px`), scales up with the container, and scrolls
    inside `.chart-scroll` when the viewport is narrower. A chart whose text scales down with the
    viewport is a defect (measured once: 11px labels rendered at 6,4px on a 390px screen).
  - Colours are resolved from CSS tokens at draw time, so both charts repaint when the theme
    changes: `drawWright` and `drawDelta` remember their last call and a `data-theme`
    MutationObserver (plus the `prefers-color-scheme` listener) re-runs it. A chart that keeps its
    light-theme fills in the dark theme is a defect (measured once: item labels at 1,22:1 contrast
    on the dark panel, against a 4,5:1 requirement).
- State classes: `is-active`, `is-loaded`, `is-misfit`, `is-misfit-highlight`, `is-prominent`, `is-muted`.

Rule: a class used in a template must be in this list or already defined in `app/static/app.css`; the exhaustive class and template counts are pinned by `tests/test_ui_contract.py`.

### JavaScript contracts (FROZEN)

- `window.RaschExplorerCharts.drawWright(container, payload)`, `.drawDelta(container, cmpData)`, `.writeReadout(container, itemRow)`.
- `window.RaschExplorer.boot()`: idempotent, runs on `DOMContentLoaded`, no-op when `#explorer-data` is absent. It appends the misfit count segment (frozen copy, counted from the embedded payload's items) to the server-rendered `#wright-meta` line; the server-rendered part alone stays meaningful without JavaScript.
- `window.RaschExplorer.formatIdNum(s)`: JavaScript mirror of the Jinja `id_num` filter. The Python rule is: a value whose text fully matches `[+-]?\d+(\.\d+)?` gets its integer part grouped with `.` and its decimal separator turned into `,`, with the stored decimal digits preserved exactly (so `73.5` renders `73,5` and `9.90` renders `9,90`); every other string passes through untouched, and `None` renders empty. Note the one boundary the mirror cannot cross: a JavaScript `Number` that had trailing zeros in its source text loses them (`0.0` becomes `0`), because JS numbers carry no scale. Every number this explorer renders comes from a stored CSV string or from an integer count, so no rendered value is affected; do not "fix" this by padding decimals, that would break the verbatim rule. Every client-rendered number passes through it.
- Fetch rule: `explorer.js` may fetch ONLY same-origin `/analyses/<id>/explore?fragment=...&view=...` HTML. Never JSON, never another path.
- Sort contract: `data-explorer-table` on `<table>`, `.th-sort` buttons, `data-sort="number|text"`, `aria-sort` starting at `none`, `<tr data-order="N">` holding the engine order used to restore it.
- Bands rewritten from a fragment must preserve: `view`, `q_item` / `q_person`, `page_item` / `page_person`.

### Copy strings (FROZEN, exact)

`Jelajahi hasil` · tab labels `Peta Wright`, `Butir`, `Partisipan`, `Ringkasan`, `Bandingkan` · `Fokus pada butir di peta untuk melihat rincian.` · `Sorot butir misfit (INFIT MNSQ ≥ 1,50)` · `Memuat data…` (U+2026 since 5 Oct 2026, was three dots) · `Tidak ada baris yang cocok dengan pencarian.` · `Hapus pencarian` · `Belum ada analisis lain yang sudah selesai untuk dibandingkan. Jalankan analisis pada berkas ini atau berkas lain untuk membandingkan.` · `Pilih dua analisis untuk dibandingkan.` · `Selisih lintas berkas hanya bermakna bila kedua analisis memakai butir penghubung (anchor) yang sama.` · `Cocok: <n> butir. Hanya di analisis pertama: <n>. Hanya di analisis kedua: <n>.` · `Dipasangkan berdasarkan label butir.` · `Dipasangkan berdasarkan nomor butir (kedua berkas tidak memuat label butir).` · `Butir tidak dapat dipasangkan: berkas tanpa label butir hanya dapat dibandingkan bila jumlah butirnya sama.` · `Membandingkan Analisis #<id> (<YYYY-MM-DD HH:MM>) dengan Analisis #<id> (<YYYY-MM-DD HH:MM>).` · `Tampilkan hanya perubahan ≥ 0,30 (ambang tampilan, bukan uji statistik).` · `Data peta Wright tidak dapat dibaca untuk analisis ini.` · meta line `Partisipan: <n> · Butir: <n> · Dikecualikan (skor sempurna/nol): <n>` · `Butir misfit (INFIT MNSQ ≥ 1,50): <n>.` · `Gagal memuat data. Muat ulang halaman dan coba lagi.` · noscript: `Halaman penjelajah ini membutuhkan JavaScript. Buka halaman hasil analisis untuk melihat tabel lengkap.` plus a link back to `/analyses/{id}`.

**F12 makes four of those strings threshold-dependent:** `Sorot butir misfit (INFIT MNSQ ≥ 1,50)`,
`Butir misfit (INFIT MNSQ ≥ 1,50): <n>.`, `Batas misfit 1,50` and `Infit tinggi (MNSQ ≥ 1,50)` now render the
analysis's own stored threshold through the same `1,50` formatter. On a default run the rendered text is
byte-identical to the strings above, which is what keeps `scripts/verify_explorer.py:941` matching.

Fragment-only copy (also frozen, exact): `Cari butir` · `Cari partisipan` · `Cari` · `Menampilkan <n> dari <n> butir.` · `Menampilkan <n> dari <n> responden.` · `Memuat estimasi measure, S.E., dan statistik kecocokan untuk <n> butir sesuai urutan bawaan mesin.` · `Memuat estimasi ability measure, S.E., dan statistik kecocokan untuk <n> responden sesuai urutan misfit.` · `Sortir hanya berlaku pada halaman yang terlihat.` · `Memuat statistik agregat dari mesin untuk keseluruhan proses analisis.` · `Angka partisipan di tabel ini mencakup skor sempurna dan nol; peta Wright hanya memakai partisipan non-ekstrem.` · `Analisis pertama` · `Analisis kedua` · compare table headers `Butir`, `Measure analisis pertama`, `Measure analisis kedua`, `Selisih` · compare option format `Analisis #<id> · <dataset filename> · <YYYY-MM-DD HH:MM>` · `Rata-rata measure butir: <a> (analisis pertama) vs <b> (analisis kedua).` · pager labels `Sebelumnya` / `Selanjutnya` · the compare trigger reuses the tab label `Bandingkan`.

Chart copy (also frozen, exact): `skala logit` · `Partisipan` · `Butir soal (tingkat kesulitan)` · `Histogram sebaran partisipan` · `Batas misfit 1,50` · `Grafik selisih butir` · readout labels `Measure`, `S.E.`, `INFIT MNSQ`, `INFIT ZSTD`, `OUTFIT MNSQ`, `OUTFIT ZSTD`, `Korelasi butir-total`, `Kesesuaian jawaban`, `Infit tinggi (MNSQ ≥ 1,50)` · item title format `Butir <entry> <label>` (the label part omitted when the stored label is empty). `Partisipan` is the axis label of the count scale (it sits above the three count labels and names what they count), not a second title for the chart.

### Rendering rules (FROZEN)

No `<style>` block and no `style="..."` attribute in any explorer template; all styling lives in `app.css`. No raw hex colour outside `tokens.css`. No external URL beyond `base.html`'s pre-existing font links. No em dash in copy. The active tab is the page's single primary-styled element. No information carried by colour alone: misfit also changes weight and appears in counts, prominence also changes weight. Empty, error, and loading states are rendered text, never a hidden placeholder.

### Verification (F4)

- `python3 -c` key grep over this file → `INTERFACE OK` (keys: `/analyses/{id}/explore`, `fragment=`, `explorer-data`, `cmp-data`, `explorer-charts.js`, `RaschExplorer`, `q_item`, `q_person`, `explore/fragment.html`, `render_view`, `data-explorer-table`, `Jelajahi hasil`, `190`).
- `tests/test_explorer_routes.py` (21 tests) plus the pre-existing suite → `149 passed`.
- `python3 scripts/verify_explorer.py` → 190 browser checks in 11 groups, `190/190 PASS`, `rc=0`; budgets: `loadEventEnd ≤ 400 ms`, first `butir` activation ≤ 150 ms, cached re-activation ≤ 50 ms, 147-row sort ≤ 100 ms, search round-trip ≤ 250 ms, zero long tasks > 100 ms, initial HTML ≤ 120,000 B, embedded payload ≤ 60,000 B.

## F5 — Identity columns, answer keys, and render budgets (25 Sep 2026, frozen)

Why: a 45.832 x 15 upload (identity column named `username`, an answer-key row named
`kunci`) rendered the mapping page as a 33 MiB response because every distinct cell value
became a token. The platform rejected it as "Response size was too large" (HTTP 500). The
names below are frozen; the budgets are hard requirements for any future feature.

### Parser contract (`app/parsers.py`)

- `PERSON_LABEL_HEADERS` is the frozen set of column-0 headers that name the person column.
  It includes `username`, `user`, `user_id`, `uname`, `login`, `akun`, `peserta_id`,
  `id_peserta`, `nomor`, `nomor_peserta`, `no_peserta`, `nopes`, `kode_peserta`, `nis`,
  `nisn`, `nip`, `kandidat`, `testee`, `uid`, `subject`, `subject_id`, `respondent_id`,
  `person_id`, `sample`, `sampel`. A column-0 header outside this set is read as an item
  column (and then the guard below rejects it when it cannot hold answer codes).
- `KEY_ROW_LABELS` = `{kunci, kunci_jawaban, kunci_jawaban_benar, jawaban, key, answer_key,
  answerkey}`. A row whose first cell normalises into this set, with **every** item cell
  filled, is the answer key: `ParsedDataset.key` holds those cells and the row is **not**
  added to `person_labels`. A person genuinely named `kunci` with a blank cell stays a person.
- `DEFAULT_MISSING_TOKENS` = `{"", "na", "n/a", "x", ".", "-"}`. The engine accepts only
  A-E, so `X` can never be a response letter and is missing by default.
- `MAX_DISTINCT_TOKENS_PER_ITEM = 64` and `UNIQUE_COLUMN_RATIO = 0.5`.
  `implausible_item_columns(parsed)` returns `(label, distinct, rows)` for item columns whose
  distinct values exceed the cap and are at least half of the row count: those are identity
  columns that were not recognised. The upload refuses such a file with a written reason
  instead of building an unrenderable page.
- `ParsedDataset` gained the optional field `key: list[str] | None`.
- **Upload audit, round 2 (24 Dec 2026).** CSV and XLSX share one table builder (`_build_table`), so the key
  row works in both. A blank first header cell above named columns is the identity column. A row with values
  beyond the header is refused. Text falls back to Windows-1252. `PERSON_LABEL_HEADERS` gained `nama_siswa`,
  `nama_peserta`, `nama_lengkap`, `nama_murid`, `no.`, and the `no_urut` / `no_absen` / `no._peserta` spellings.
  For PRN, `NAME1` (default 1) places the label, and `NI`, `ITEM1`, `NAME1`, `NAMLEN` must be integers >= 1.
  Caps: `MAX_ITEM_COLUMNS = 16384`, and the `XLSX_MAX_*` limits checked before openpyxl opens the file.
  Only the first worksheet is opened. Formulas on it without a calculated result (openpyxl stores none, xlsxwriter
  stores 0) are refused, not scored. `tests/fixtures/unggahan` holds one table as each program saves it.

### Scoring (`app/analysis.py`)

- `build_matrix_gzip(..., key: str | None = None)`. With a key of length `n_items`, the
  response letters travel through unchanged and `KEY1` carries the key, so the same letter
  can be correct for one item and wrong for another. Without a key the existing token-mapping
  path is byte-identical to before (that path emits `KEY1 = "A" * n_items`).
- `_is_missing_token(token, mapping)` is the single definition of "no response": blank,
  declared `missing` in the mapping, or a default missing token.
- At commit the submitted `key` field decides, an emptied field included; an edited key replaces `KEY1` from an
  uploaded `.CON`. Without a key the matrix is re-encoded, so the control directives are dropped. Answers that
  differ from the key only by letter case are folded to uppercase unless the `.CON` declares `CODES`.

### Form field and pages (`app/ingest.py`, `app/templates/dataset_detail.html`)

- The delimited commit form has an optional `key` field (frozen name `key`, same name as the
  Winsteps form). It is prefilled from a detected key row. Length must equal `dataset.n_items`;
  when it is present the per-token classification selects are not `required`.
- `TOKEN_RENDER_CAP = 64`: the mapping page renders at most this many token rows. A stored
  summary with more tokens renders a notice and **blocks** confirmation with a re-upload
  instruction; it never renders an unbounded list.
- Frozen copy: `Kunci Jawaban Terdeteksi`, `Kolom Butir Tidak Terbaca Sebagai Kode Jawaban`,
  `Isi kunci jawaban sepanjang tepat N karakter`, `Unggah ulang berkas dengan nama kolom
  identitas yang dikenali (mis. id, username, peserta), atau hapus kolom identitas itu.`

### Render and run budgets (measured on the largest real dataset, 45.832 x 15)

- Any HTML response rendered for one dataset or analysis: **< 2 MB** (`tests/test_render_budget.py`
  enforces this on a 12.000 x 15 fixture, and the frozen cap is checked for the dataset,
  analysis, and all explorer views).
- The person table stays **server-side paginated** (`RENDER_PAGE = 500`); the token table is
  capped by `TOKEN_RENDER_CAP`.
- Upload (parse + summary + store) of a 1,7 MB / 45.833-row CSV: **1,1 s** (budget 20 s).
- Engine run for 45.832 x 15 in-process: **8,4 s**, peak RSS **0,3 GiB** of the 1 GiB instance;
  Cloud Run request timeout is 120 s, so the engine keeps a 14x time margin. Do not move the
  engine run off the request path without also revisiting the UI polling contract.
- Measured pages at 45.832 persons: dataset page 64 ms / 20 KB, analysis page 199 ms / 816 KB,
  explorer wright 90 ms / 8 KB, butir 102 ms / 30 KB, partisipan 105 ms / 619 KB, ringkasan
  71 ms / 44 KB.

### F5 caps follow-up (25 Sep 2026)

- `MAX_CELLS = 2_500_000`. A matrix over the cap is refused with a message that carries the
  file's own size: `Berkas memuat <N> sel, melebihi batas maksimal <cap> sel.` The parser
  projects the whole file (`rows * n_items` from the raw line count) rather than reporting the
  partial count at the moment the cap tripped.
- `app/templates/datasets.html` renders every occurrence of the limit and the capacity
  percentage from the `max_cells` context value. A literal limit in that template is a defect:
  the page would advertise a number the upload route does not enforce.
- `MAX_CELLS = 6_000_000` with the instance at 2 GiB. The result page grows with items per row,
  not only rows: 500 person rows cost 816 KB at 15 items and 1,27 MB at 85 items, which is why
  the per-page budget is 2 MB. Data cleaning is not a substitute for this ceiling: a file whose
  cells are real responses cannot be shrunk without dropping respondents or items, and that
  not only rows: 500 person rows cost 816 KB at 15 items and 1,27 MB at 85 items, which is why
  the per-page budget is 2 MB. Data cleaning is not a substitute for this ceiling: a file whose
  cells are real responses cannot be shrunk without dropping respondents or items, and that
  changes the calibration.

## F8 — Participant distribution in the partisipan view (25 Sep 2026, frozen)

The artifact pairs its participant table with a score histogram; this product showed only the table. The
chart is ported, and these names are part of the interface: change them only with the tests and the
harness updated in the same commit.

| name | kind | contract |
|---|---|---|
| `#partisipan-chart` | element (div) | container the renderer fills. A **div**, not an `svg`: the renderer creates its own root, and an `svg` nested inside an `svg` silently drops its `viewBox` and renders at 300x150 |
| `#partisipan-hist-data` | `script[type=application/json]` | histogram payload, `schema` 1: `bins` `[[measure, persons], ...]` sorted ascending, plus `total`, `filled`, `step`, `min`, `max` |
| `#partisipan-chart-error` | element | rendered instead of the chart when the analysis files cannot be binned, carrying `HIST_ERROR_MSG` |
| `.chart-block`, `.chart-caption` | class | the chart plus its caption, above the search strip |
| `rect[data-hist-bar]` | attribute | one bar per non-empty bin, carrying that bin's measure |
| `RaschExplorerCharts.drawPersonHistogram(container, payload)` | function | draws the distribution; registers itself with `rememberDraw('person-hist', container, payload)` |
| `build_person_histogram(payload)` | backend helper | projects the Wright payload's bins onto person counts, so map and histogram share one binning and cannot disagree about an edge or a count |
| `HIST_ERROR_MSG` | constant | `Sebaran partisipan tidak dapat digambar dari berkas analisis ini.` |

**Repaint contract, changed in the same commit.** `explorer-charts.js` now keeps a list of every chart drawn
on the page and repaints all of them on a theme swap. It previously kept only the most recent draw, so on a
page that also draws the map the histogram stayed in the light palette while the rest of the page switched
(the measured symptom: bar `rgb(14,90,71)` under `data-theme="dark"` with `--accent` already `#63D8A8`).

**Invariant the tests enforce.** The histogram repeats the map payload's person counts, bin for bin. Those are
the persons of the bin whose MEASURE is filled in the person table, which can be fewer than `NR_PERSON`, so
`build_person_histogram` must never re-bin.
## F10: audit-fix batch — the listed rows are read-only (2026-09-26)

Frozen here so a later writer does not re-add tab stops to a table nobody can act on.

| element | rule |
|---|---|
| `tr[data-order]` in `explore/fragment.html` (Butir table) | carries **no** `tabindex` |
| `tr[data-order]` in `explore/fragment.html` (Partisipan table) | carries **no** `tabindex` |
| keyboard path through a table | the column sort buttons (`.th-sort`, real `<button>`) and the pager links |
| row selection, arrow-key row navigation | does not exist; do not add `tabindex`, `role="grid"` or a roving tabindex until a row has a real action |

- reason | measured 26 Sep 2026 with the app booted on the Android fixture: **147 of 147** Butir rows carried `tabindex="0"`, and activating one (mouse click or `Enter`) changed nothing, identical URL and identical `#panel-butir` digest, `cursor: auto`. That is 147 dead tab stops (Hallmark R-26, a control that does nothing). The Partisipan table already had 0 tab stops over 500 rows, which is correct and stays. If a row ever gains a real action, that action decides the pattern; roving tabindex only comes back with a grid to navigate.

## F11 — Excel export per table (26 Sep 2026, frozen)

One XLSX per request, holding the FULL stored table behind the table on screen. Every name below is part of the
interface: change it only with the tests and the harness in the same commit.

### HTTP route

| name | kind | contract |
|---|---|---|
| `GET /analyses/{id}/export` | route | query `table`, required |
| `table` | value | one of `butir`, `opsi`, `responden`, `ringkasan`, `wright`, `frekuensi`, `bandingkan` |
| `from`, `to` | value | analysis ids, read **only** for `table=bandingkan` |

`table` is declared in the route signature as an OPTIONAL query parameter, so the API schema carries it while a
missing or unknown key still answers `404 EXPORT_TABLE_NOT_FOUND_MSG` (a required declaration would make FastAPI
answer `422` and change the frozen contract).

`q_item`, `q_person`, `page_item`, `page_person`, `page_option` are ignored on purpose: an export that narrowed
itself to the current search or page would be a silent truncation, and the stored file is the unit of truth.

### Table key -> stored file -> sheet

| key | `analysis_files.filename` | sheet title | header rows |
|---|---|---|---|
| `butir` | `item_table_15.1.csv` | `butir` | 2 |
| `opsi` | `option_table_15.3.csv` | `opsi` | 2 |
| `responden` | `person_table.csv` | `responden` | 2 |
| `ringkasan` | `summary_table.csv` | `ringkasan` | 1, then the blank spacer row |
| `wright` | `wright_map_measure.csv` | `wright` | 2 |
| `frekuensi` | `wright_map_frequency.csv` | `frekuensi` | 2 |
| `bandingkan` | derived from two `item_table_15.1.csv` | `bandingkan` | 1 |
| `subsubtes` | `subsubtes_summary.csv` | `subsubtes` | 1 |

`frekuensi` is the one key whose table no page renders: it is the engine's equal-frequency view of the same map,
stored for every run and reachable nowhere else, so the download is the only way it leaves the web. The wright panel
therefore carries TWO controls, which is why their labels name their side (`Unduh measure`, `Unduh frekuensi`) and
why the frozen single label `Unduh Excel` no longer appears there (it cannot name two tables at once).

### Sheet rules

- **One measured deviation, on sheet `frekuensi` only.** The engine's OWN workbook writes every cell of
  `wright_frequency` as TEXT with format `General` (measured on the engine CLI's `analysis_report.xlsx`, key from
  `raschlab.report.FREQ_HEADER_ROW_2`), because it resolves a column's format from the label in the LAST header row:
  that row is empty for columns 1-8 and `PERSON_ENTRIES` / `ITEM_ENTRIES` are absent from `raschlab.report.NUMBER_FORMATS`.
  Shipping that verbatim would hand the owner a file whose counts cannot be summed, which is the reason this feature
  exists. So the four numeric columns are typed on purpose: `FREQ_NUMERIC = {0: "float", 1: "int", 2: "int", 5: "int"}`
  (that is `MEASURE`, `NR_PERSON`, `NR_PERSON_PRESENT`, `NR_ITEM`), while `ITEMS`, both histograms and
  `PERSON_ENTRIES` / `ITEM_ENTRIES` stay TEXT (an entry cell can hold several numbers, e.g. `924 1237`).
  **VALUES still match the engine byte for byte; only the type and the number format deviate**, and the parity test
  enforces both halves: every cell must equal the raw stored value, the four columns must be `int`/`float`, and the
  remaining columns must be `str`. This is the only place where this document's "delegated to the engine" rule is
  overridden, and it is overridden because the engine's own answer here contradicts the feature's purpose.

- Rows are the engine's rows verbatim. Header rows and fully blank rows stay text exactly as stored.
- The numeric decision is **delegated to the engine**, never re-derived: the column label is the cell's label in
  the LAST header row (`raschlab.report.number_format_for_header`), then `raschlab.report.coerce_cell(value, fmt)`.
  The format is applied only when the engine returns one for that column, and it is applied to BLANK data cells
  too: the engine's `coerce_cell("", fmt)` returns `(None, fmt)`, so a blank cell in a numeric column keeps `0`
  or `0.00` while its value stays empty. Non-numeric columns stay strings, which is what keeps `PERSON` and `ITEM`
  identifiers text even when they are all digits. `ringkasan` uses `raschlab.report.summary_value_format` on the
  `VALUE` column.
- `wright` carries one extra rule, because its second header row has NO labels for `MEASURE`, `NR_PERSON` and
  `NR_ITEM` (columns 0, 1, 3): the engine's `fill_sheet` finds no format for those names and leaves the cell
  alone, so they hold **real numbers in a `General` cell**. Read from CSV text without a rule they would ship as
  text and Excel could not calculate or sort them, so the export coerces exactly those three columns to numbers
  and leaves the format unset. The histogram columns (2, 4, 5) stay text and the labelled columns (6, 7) follow
  the header-name rule, both matching the engine.
- `bandingkan` is the one derived sheet. Its header row is `Nomor`, `Butir`, `Measure analisis pertama`,
  `Measure analisis kedua`, `Selisih (kedua − pertama)` — the labels the table renders — and its numeric columns
  are 0, 2, 3, 4. Its rows come from the same server-side chain the view renders (`build_compare_pairs`,
  `Decimal`, `ROUND_HALF_UP`, 2dp), so file and screen cannot disagree.

### Guards (order is part of the contract)

| # | condition | answer |
|---|---|---|
| 1 | `_gate_closed()` | 404 `PAGE_NOT_FOUND_MSG` |
| 2 | no session user | 404 `PAGE_NOT_FOUND_MSG` |
| 3 | analysis missing or not owned | 404 `ANALYSIS_NOT_FOUND_MSG` |
| 4 | dataset missing or not owned | 404 `DATASET_NOT_FOUND_MSG` |
| 5 | `status != "done"` | 303 `/analyses/{id}` |
| 6 | unknown `table` key | 404 `EXPORT_TABLE_NOT_FOUND_MSG` |
| 7 | rate limit exceeded (`30`/hour/user, key `export:<ip>:<user_id>`) | 429 + `Retry-After` |
| 8 | table over `EXPORT_MAX_ROWS` / `EXPORT_MAX_CELLS` | 413, message names the numbers |
| 9 | stored file absent or empty | 404 `EXPORT_TABLE_NOT_FOUND_MSG` |
| 10 | otherwise | 200 `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` |

The stale-run status flip in `get_explore` is NOT copied here: a download must not mutate state.

### Response headers

- `Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`
- `Content-Disposition: attachment; filename="raschlab-{id}-{table}.xlsx"; filename*=UTF-8''raschlab-{id}-{table}.xlsx`
- `Cache-Control: no-store`

### Export caps (measured)

`EXPORT_MAX_ROWS = 1_048_000` (Excel's own sheet limit is 1.048.576) and `EXPORT_MAX_CELLS = 2_500_000`.
Measured through this writer path: 687.540 cells -> 10,3 s / 76,5 MiB / 2,29 MB; 1.500.030 cells -> 28,4 s /
122,7 MiB / 4,99 MB. Raising a cap is an instance/memory decision like `MAX_CELLS`, never a code-only change.

### Controls (frozen inventory)

| page | keys and anchors |
|---|---|
| `/analyses/{id}/explore` view `wright` | `wright`, inside `#panel-wright` after `#wright-meta` |
| `/analyses/{id}/explore` view `butir` | `butir`, inside `#panel-butir` |
| `/analyses/{id}/explore` view `partisipan` | `responden`, inside `#panel-partisipan` |
| `/analyses/{id}/explore` view `ringkasan` | `ringkasan`, inside `#rekap` (the tab also carries the `#kebersihan` and `#bermasalah` sections moved from the old result page) |
| `/analyses/{id}/explore` view `opsi` | `opsi`, inside `#panel-opsi` |
| `/analyses/{id}/explore` view `subsubtes` | `subsubtes`, inside `#panel-subsubtes` |
| `/analyses/{id}/explore` view `tabulasi` | `tabulasi` (summary) and `tabulasi_butir` (per item), inside `#panel-tabulasi` |
| `/analyses/{id}/explore` view `bandingkan` | `bandingkan` (only when both ids are set), inside `#panel-bandingkan` |
| `/analyses` | per row and per mobile card: `butir`, `opsi`, `responden`, `ringkasan` |

Markup reuses existing classes only (`.action-bar`, `.btn .btn--secondary`, `.text-link`): F11 adds no class, so
the class-count pins in `tests/test_ui_contract.py` stay 145 / 159. Visible text is `Unduh Excel` with an
`aria-label` that names the table. No JS, no CSS, no pagination change.

## F20: Single analysis reading surface (3 Oct 2026)

Consolidation of analysis results into a single reading surface (`/analyses/{id}/explore`).

### HTTP routes and redirects
- `GET /analyses/{id}`: returns HTTP 303 redirect to `/analyses/{id}/explore` for `status=done` with the query string preserved (e.g. `?msg=analyzed`). Still renders `analysis.html` (HTTP 200) for `queued`, `running`, and `failed`.
- Both back-links point at the dataset (`/datasets/{dataset.id}`). The back-link "Kembali ke Hasil Analisis" is removed.

### Explorer views and fragment lists
- The `view` and `fragment` value lists become the 8 names: `wright`, `ringkasan`, `butir`, `partisipan`, `opsi`, `subsubtes`, `tabulasi`, `bandingkan`. (`wright` fragment still returns 404 because the Wright panel is always server-rendered with its payload).

### Query parameters
- New query params: `q_tab` (search filter for tabulasi per-item table), `page_tab` (page number for tabulasi per-item table), `page_option` (page number for opsi table).

### Frozen element IDs
- Tab and panel IDs: `tab-opsi`, `panel-opsi`, `tab-subsubtes`, `panel-subsubtes`, `tab-tabulasi`, `panel-tabulasi`.
- Section IDs: `kebersihan`, `bermasalah`, `rekap`, `subsubtes`, `tabulasi`, `opsi`.
- Tabulasi filter, count, and empty-state IDs: `tab-search`, `tabulasi-count`, `tabulasi-empty`.

### Noscript copy
- Old frozen noscript copy retired (`Halaman penjelajah ini membutuhkan JavaScript. Buka halaman hasil analisis untuk melihat tabel lengkap.`).
- New frozen noscript copy: `Halaman ini membutuhkan JavaScript untuk tampilan interaktif. Tanpa JavaScript, setiap tab tetap dapat dibuka lewat tautannya dan tabel dapat diunduh lewat Unduh Excel.`

### Per-view export keys
- Per-view export keys: `opsi`, `subsubtes`, `tabulasi`, `tabulasi_butir`, `ringkasan`, `butir`, `responden`, `bandingkan`, and on the wright panel `wright` (`Unduh measure`), `frekuensi` (`Unduh frekuensi`), and `semua` (`Unduh semua`).

### Dashboard header
- Header now carries mark controls, anchor blocks, Urutan Responden, and delete-list rows.

## F21: analysis-settings optional-input picker (6 Oct 2026)

- GET `/datasets/{id}/analysis-settings`: new template context keys `person_labels` (list[str], read from the stored matrix, `[]` when absent) and `picker_item_labels` (equals `effective_item_labels`). [Superseded in F22: person_labels and picker_item_labels are no longer dumped into the template; lookups query the new route GET /datasets/{id}/picker on demand].
- POST `/datasets/{id}/analyze`: new optional form fields `pd_pick` (1..n_persons, checkbox value), `id_pick` (1..n_items), `anchor_pos` + `anchor_value` (parallel lists, blank value = no anchor for that row), all validated with Indonesian copy by `delete_list_from_positions` / `anchors_from_positions` in `app/analysis.py` BEFORE the rate limit; invalid input re-renders `analysis_settings.html` (422). [Preserved byte for byte in F22].
- Precedence: per delete-list key upload > picker; anchors upload > picker > `inherit_anchors`. [Preserved in F22].
- Synthetic record names: `peserta-dipilih.txt`, `butir-dipilih.txt`, `jangkar-dipilih.txt`. [Preserved in F22].
- Record shapes and `params_json` keys: identical to the upload path (frozen `params_json` row therefore unchanged). [Preserved in F22].
- Static assets and DOM: static file `/static/settings-picker.js`, element ids `#pd-picker`, `#pd-picker-data`, `#pd-filter` (created by JS). [Superseded in F22: #pd-picker, #pd-picker-data, #pd-filter are removed; replaced by three .pick-field rows and one reusable #picker-dialog].
- Schema & engine: no schema, no migration, no engine change, anchor `used`/warning path unchanged. [Preserved in F22].
- Verification commands: the full suite plus `tests/test_settings_picker.py`.

## F22: Unified search popup picker and bounded DOM (7 Oct 2026)

Replaces the F21 DOM description while preserving the POST contract byte for byte.

### 1. New route: `GET /datasets/{id}/picker`
- Parameters: `kind=persons|items`, `q=<search string>`, `offset=<integer>`.
- Response (200 JSON):
  `{"kind":"persons|items","total":<int>,"offset":<int>,"limit":5,"has_more":<bool>,"items":[{"pos":<int>,"label":<str>}]}`
- `limit`: server-side fixed at 5.
- Guards: same authentication and ownership checks as `/datasets/{id}/analysis-settings` (gate closed, anonymous, or non-owner produces 303/404); rate-limited using standard IP helper; invalid `kind` returns 400.
- Source of truth: `effective_person_labels` / `effective_item_labels` from stored matrix.

### 2. DOM structure
- Three compact one-line rows on `analysis_settings.html`:
  `.pick-field[data-kind="persons"]`, `.pick-field[data-kind="items"]`, `.pick-field[data-kind="anchors"]`.
  Each row contains `.field-label`, `.pick-summary[data-summary="..."]`, and `.btn.btn--quiet.pick-open[data-kind="..."]`.
- Single reusable dialog `#picker-dialog`:
  Contains `#picker-title`, close button `[data-close]`, search input `#picker-search`, live status `#picker-status`,
  results container `#picker-results` (holds at most 25 `.pick-row` items across five pages; "Muat 5 lagi" appends 5 per click up to the cap, then hides and displays the hint "Persempit pencarian untuk melihat yang lain." in `#picker-status`; a new search resets to an empty list and 5 rows again), load-more button `#picker-more`, chosen
  chips container `#picker-chosen`, file upload section `#picker-file` (`#pdfile`, `#idfile`, `#anchors`), and hidden
  form carriers `#picker-carriers` (`pd_pick`, `id_pick`, `anchor_pos`, `anchor_value`).
- Retired IDs: `#pd-picker`, `#pd-picker-data`, `#pd-filter` are gone.

### 3. Interaction and accessibility contract
- Trigger: clicking `.pick-open` opens `#picker-dialog` via `showModal()`, focuses `#picker-search` (carrying an `aria-label` following the active kind: `Pilih Peserta`, `Pilih Butir`, `Pilih Jangkar Butir`), and loads first 5 items.
- Dismiss: Escape, `[data-close]` button, or backdrop click closes dialog without submitting; focus returns to the opening trigger button.
- Result rows: 44px minimum touch target, keyboard reachable by Tab, focus-visible outline retained, selected rows visually distinguishable by both `--accent-soft` background and a 3px `--accent` left boundary.
- Chosen chips: chips in `#picker-chosen` contain 44px removal buttons (`.chip-remove`); anchors chip row carries number inputs for anchor values with direct synchronization to `anchor_value` hidden carriers.
- Anchor marked without value: an anchor chip whose value is empty displays "belum ada nilai" and is not counted in `.pick-summary` (the summary counts anchors with values only), but retains the item in the list so the user can enter a value.

## F23: Two-page PDF summary (24 Dec 2026)

- Route: `GET /analyses/{id}/ringkasan.pdf`, owner only. Closed gate, anonymous or non-owner gives 404; an analysis that is
  not `done` gives 303 to `/analyses/{id}`. Not offered on share links or the public demo.
- `app/summary_pdf.py` builds every number and variable sentence from the stored tables (`load_tables`) and the
  analysis's own `misfit` setting. The engine is never run again. `app/summary_pdf.typ` holds layout and fixed text.
- Rendering uses the `typst` wheel with the bundled fonts in `app/fonts/`; no system package, no network.
- Tables written by older engines (no `STATUS`, no `SUBSUBTES`, unmeasured persons absent) give the same summary.
- Options come from the characters in the stored option table. One counts as an option when it is a key or at least 5% of
  one item's answers chose it; the rest are reported as answers outside the options. An option letter that nobody chose on
  any item is not in the stored tables and so is not listed.
- At most two pages: `render_pdf` uses smaller text, then drops the page break before the map, until it fits.
- Without an answer key the matrix is stored re-lettered, so the summary makes no claim about distractors.
- 422 with the reason on `summary_unavailable.html`: fewer than 30 measured persons, an item without a finite difficulty
  (everybody right, everybody wrong, nobody answered), or incomplete stored tables. 429 after 30 downloads per hour.
- `tests/fixtures/summary_demo_expected.json` is the content produced by the original report script for the synthetic
  demo data. Do not regenerate it from the app.
- Verification: the full suite plus `tests/test_summary_pdf.py`.
