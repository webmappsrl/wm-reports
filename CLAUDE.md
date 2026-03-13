# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the report

```bash
# Full run: fetch all data + generate PDF
.venv-claude-reports/bin/python3 genera_report.py

# Discover apps + fetch extra API endpoints only (no PDF, no download data)
.venv-claude-reports/bin/python3 genera_report.py --only-apis
```

**Always use `.venv-claude-reports/bin/python3`**, not the system Python. The required packages (`PyJWT`, `cryptography`, `requests`, `google-api-python-client`, `google-auth`, `reportlab`, `matplotlib`, `google-cloud-storage`) are installed in this venv.

Output: `webmapp_report_YYYY-MM.pdf` in the project root.

## Architecture

### Single-file design
All logic lives in `genera_report.py`. No external modules or packages.

### Configuration (top of file)
- `ASC` dict: App Store Connect credentials, vendor number, allowed product types (`1`, `1F`, `1T`), extra API endpoints.
- `GPLAY` dict: Google Play service account path, GCS bucket name, installs metric, per-package mode overrides, fallback package list.
- `N_QUARTERS = 4`: how many quarters to include (current + 3 previous).
- `FETCH_EXTRA_APIS = True`: whether to also call extra iOS/Google endpoints and cache raw JSON.

### Data flow
1. **`fetch_ios_data(quarters)`** → discovers all apps via `fetch_all_asc_apps()` (App Store Connect `/v1/apps`), then downloads monthly Sales Reports (MONTHLY/SALES/SUMMARY, gzipped TSV) via `fetch_ios_downloads_by_quarter()`.
2. **`fetch_android_data(quarters)`** → discovers packages via `fetch_all_android_packages()` (`playdeveloperreporting` `apps().search()`; falls back to `GPLAY["packages"]`), then downloads `stats/installs/installs_{pkg}_{YYYYMM}_overview.csv` from GCS.
3. **`build_rows(ios_data, android_data, quarters)`** → merges iOS and Android into unified rows with two-pass matching:
   - Pass 1: case-insensitive app name
   - Pass 2: iOS `bundle_id` vs Android package name (handles name mismatches like "Cammini di Italia" ↔ "Cammini d'Italia")
4. **`genera_pdf(...)`** → builds a ReportLab PDF with cover KPIs, stacked bar chart, top-10 horizontal bar, trend lines, and per-app detail table.

### Caching
The cache is organized **per app** with human-readable folder names:

```
cache/
  data_cache.json                       ← full run snapshot (overwritten every run)
  _global/
    ios_sales/sales_YYYYMM_summary.tsv  ← iOS Sales Reports (multi-app, per month)
    ios/{endpoint}.json                 ← global iOS extra API endpoints
    index.json / coverage.md            ← API raw index
  {App Name}/
    ios/{endpoint}.json                 ← per-app iOS extra API endpoints
    android/
      installs_{pkg}_{YYYYMM}_overview.csv  ← Android GCS CSVs
      {endpoint}.json                   ← per-app Android extra API endpoints
```

Re-fetch rules: past months are read from disk; current month always re-fetched (partial data). Extra API JSON has a TTL (`EXTRA_API_CACHE_TTL_HOURS`, default 24 h).

Key constants: `CACHE_ROOT = "cache"`, `IOS_SALES_CACHE_DIR`, `IOS_API_RAW_CACHE_DIR`. Path helpers: `_app_folder_name(name)` strips only filesystem-unsafe chars (`/\:*?"<>|`), keeping spaces and accented letters.

### Credentials
Stored in `credentials/` (not committed):
- `credentials/AuthKey_Y28CRPWQBW.p8` — Apple ES256 private key
- `credentials/ethereal-aria-490012-g1-6ed974f9a433.json` — Google service account (needs `playdeveloperreporting` + `devstorage.read_only` scopes)

### Tests
```bash
.venv-claude-reports/bin/python3 test/test_android_downloads.py
```
Validates: Android `apps:search` discovery, GCS bucket access, CSV structure.

### Regenerating PDF from cache (without re-fetching APIs)
```python
import json
from genera_report import genera_pdf, get_quarters

with open("cache/data_cache.json") as f:
    d = json.load(f)

quarters = get_quarters(4)
genera_pdf(d["ios"], d["android"], quarters, "webmapp_report_debug.pdf")
```
