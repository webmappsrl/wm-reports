"""
store_api.py — Shared API/cache layer for Webmapp Mobile App Download Reports.

Contains all API-calling functions and shared utilities used by both
genera_report.py and genera_report_app.py.

Covers:
- Configuration: ASC, GPLAY, N_QUARTERS, FETCH_EXTRA_APIS
- Style constants: C_PRIMARY, C_ACCENT, etc.
- Cache constants and path helpers
- Utility functions: get_quarters, _fmt, _safe_name, _read_nested
- Cache IO: _write_json, _load_cached_payload, _result_count
- Index builders: build_api_raw_index, build_api_raw_coverage_markdown, cleanup_stale_raw_files
- iOS API: get_asc_token, fetch_all_asc_apps, fetch_ios_downloads_by_quarter,
           fetch_ios_data, discover_ios_apps_only
- iOS extra/analytics: _fetch_ios_extra_for_app, fetch_ios_extra_data,
                       _get_or_create_analytics_request, _fetch_ios_analytics_for_app
- Android API: fetch_all_android_packages, fetch_android_downloads_by_quarter,
               fetch_android_data, discover_android_apps_only
- Google auth+fetch: _get_google_access_token, _fetch_google_paginated
- Android extra: _fetch_android_publisher_extra_for_package,
                 _fetch_android_reporting_extra_for_package, fetch_google_extra_data
- OpenAI: fetch_analysis (analisi su dati download/installazioni)
"""

import jwt
import time
import json
import os
import requests
import io
import gzip
import csv
from datetime import datetime

# ═══════════════════════════════════════════════════════════
# CONFIGURAZIONE
# ═══════════════════════════════════════════════════════════

ASC = {
    "key_id":        "Y28CRPWQBW",
    "issuer_id":     "69a6de8e-f769-47e3-e053-5b8c7c11a4d1",
    "key_file":      "credentials/AuthKey_Y28CRPWQBW.p8",
    "vendor_number": "87872021",
    # Tipi prodotto iOS da contare come download:
    # 1/1F = first download (paid/free), 1T = redownload.
    "allowed_product_types": {"1", "1F", "1T"},
    # Lascia vuoto {} per auto-scoperta da App Store Connect.
    "apps": {},
    # Endpoint extra App Store Connect da salvare in cache raw JSON.
    # Nota: alcuni endpoint potrebbero non essere disponibili in base ai permessi.
    "extra_endpoints": [
        {
            "name": "apps",
            "path": "/v1/apps",
            "params": {"limit": 200, "fields[apps]": "name,bundleId,sku,primaryLocale,averageUserRating,userRatingCount"},
            "paginated": True,
        },
        {
            "name": "users",
            "path": "/v1/users",
            "params": {"limit": 200},
            "paginated": True,
        },
    ],
    "extra_app_endpoints": [
        {
            "name": "appInfos",
            "path": "/v1/apps/{app_id}/appInfos",
            "params": {"limit": 200},
            "paginated": True,
        },
        {
            "name": "appStoreVersions",
            "path": "/v1/apps/{app_id}/appStoreVersions",
            "params": {"limit": 200},
            "paginated": True,
        },
        {
            "name": "customerReviews",
            "path": "/v1/apps/{app_id}/customerReviews",
            "params": {"limit": 200},
            "paginated": True,
        },
        {
            "name": "betaGroups",
            "path": "/v1/apps/{app_id}/betaGroups",
            "params": {"limit": 200},
            "paginated": True,
        },
        {
            "name": "betaAppLocalizations",
            "path": "/v1/apps/{app_id}/betaAppLocalizations",
            "params": {"limit": 200},
            "paginated": True,
        },
        {
            "name": "preReleaseVersions",
            "path": "/v1/apps/{app_id}/preReleaseVersions",
            "params": {"limit": 200},
            "paginated": True,
        },
    ],
}

GPLAY = {
    "credentials_file":    "credentials/ethereal-aria-490012-g1-6ed974f9a433.json",
    "gcs_bucket":          "pubsite_prod_rev_06226380571864391430",
    "developer_account_id": "9195418803839573255",
    # Metrica installazioni Android da usare nei CSV "overview".
    # Per allinearsi meglio ai "download utenti" usare Daily User Installs.
    "installs_metric": "Daily User Installs",
    # Fallback se la colonna principale non è presente nel CSV.
    "installs_metric_fallbacks": ["Daily Device Installs", "Install events"],
    # Override modalità per package specifici:
    # - "sum_metric": somma giornaliera della metrica configurata (default)
    # - "active_growth": crescita netta mensile di Active Device Installs (solo delta positivi)
    "installs_mode_overrides": {
        # ITINERA ROMANICA+: usa la regola standard basata su Daily User Installs.
        "it.webmapp.ir": "sum_metric",
    },
    # Endpoint extra Google Play da salvare in cache raw JSON.
    # Nota: alcuni endpoint richiedono permessi specifici lato Play Console.
    "extra_androidpublisher_endpoints": [
        {
            "name": "reviews",
            "enabled": True,
            "path": "/androidpublisher/v3/applications/{package}/reviews",
            "params": {"maxResults": 100},
            "page_token_param": "token",
            "next_page_field": "tokenPagination.nextPageToken",
            "item_field": "reviews",
        },
    ],
    "extra_play_reporting_endpoints": [
        {
            "name": "anomalies",
            "enabled": True,
            "path": "/v1beta1/apps/{package}/anomalies",
            "params": {"pageSize": 100},
            "page_token_param": "pageToken",
            "next_page_field": "nextPageToken",
            "item_field": "anomalies",
        },
    ],
    # Fallback manuale se developer_account_id è vuoto.
    "packages": {
        "it.webmapp.sicai":               "Mappa Digitale Sentiero Italia",
        "it.net7.parcoforestecasentinesi": "PNFC Trekking Map",
        "it.webmapp.pnab":                "Adamello Brenta",
        "it.webmapp.osm2cai":             "App del Sentierista",
        "it.webmapp.sardegnasentieri":    "Sardegna Sentieri",
        "it.webmapp.apuane":              "Parco Apuane",
        "it.webmapp.fie":                 "FIE Maps",
        "it.webmapp.vdc":                 "Valdicecina Outdoor",
        "it.webmapp.outcropedia":         "Outcropedia",
    }
}

# Numero di quarter storici da mostrare (incluso il corrente)
N_QUARTERS = 4
# Se True, scarica anche endpoint extra iOS/Google e salva raw JSON.
FETCH_EXTRA_APIS = True
# TTL cache endpoint extra API raw (ore). Evita riscarichi inutili.
EXTRA_API_CACHE_TTL_HOURS = 24
# Path chiave OpenAI (come ASC key_file: relativo a cwd). Prima riga = API key.
OPENAI_API_KEY_FILE = "credentials/openai_api_key.txt"

# ═══════════════════════════════════════════════════════════
# COSTANTI DI STILE
# ═══════════════════════════════════════════════════════════

C_PRIMARY = "#1B3A5C"
C_ACCENT  = "#1565C0"
C_SUCCESS = "#2E7D32"
C_WARNING = "#E65100"
C_NEUTRAL = "#546E7A"
C_LIGHT   = "#ECEFF1"

# ═══════════════════════════════════════════════════════════
# CACHE CONSTANTS
# ═══════════════════════════════════════════════════════════

CACHE_ROOT = "cache"
IOS_SALES_CACHE_DIR = os.path.join(CACHE_ROOT, "_global", "ios_sales")
IOS_SALES_YEARLY_CACHE_DIR = os.path.join(CACHE_ROOT, "_global", "ios_sales_yearly")
IOS_API_RAW_CACHE_DIR = os.path.join(CACHE_ROOT, "_global", "ios")
API_RAW_CACHE_DIR = CACHE_ROOT

# ═══════════════════════════════════════════════════════════
# HELPER: QUARTER
# ═══════════════════════════════════════════════════════════

def get_quarters(n=N_QUARTERS):
    """
    Restituisce gli ultimi n quarter (incluso il corrente), dal più recente al più vecchio.
    Ogni elemento: (year, q_num, months, label)
      - months: lista di mesi (1-12) che compongono il quarter
      - Per il quarter corrente, include solo i mesi fino ad oggi.
    """
    now = datetime.now()
    current_q = (now.month - 1) // 3 + 1
    y, q = now.year, current_q
    result = []
    for i in range(n):
        all_months = list(range((q - 1) * 3 + 1, q * 3 + 1))
        if i == 0:
            # Quarter corrente: solo mesi già iniziati
            months = [m for m in all_months if m <= now.month]
        else:
            months = all_months
        label = f"Q{q} {y}"
        result.append((y, q, months, label))
        q -= 1
        if q == 0:
            q, y = 4, y - 1
    return result


def _fmt(n):
    """Formatta numero con punti come separatori delle migliaia."""
    if not n:
        return "–"
    return f"{n:,}".replace(",", ".")


def _safe_name(value):
    s = str(value or "").strip()
    if not s:
        return "unknown"
    return "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in s)


def _read_nested(data, dotted_path):
    cur = data
    for part in dotted_path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


def _resolve_vendor_numbers(vendor_numbers=None):
    """
    Normalizza vendor number iOS da config/argomento.
    Supporta:
      - stringa singola ("87872021")
      - stringa multipla separata da virgola/spazio ("87872021,12345678")
      - lista/tuple/set di stringhe o numeri
      - ASC["vendor_numbers"] (preferito) o ASC["vendor_number"] (legacy)
    """
    raw = vendor_numbers
    if raw is None:
        raw = ASC.get("vendor_numbers", ASC.get("vendor_number", ""))

    items = []
    if isinstance(raw, (list, tuple, set)):
        for x in raw:
            v = str(x).strip()
            if v:
                items.append(v)
    else:
        text = str(raw or "").strip()
        if text:
            text = text.replace(";", ",")
            for part in text.split(","):
                part = part.strip()
                if not part:
                    continue
                for token in part.split():
                    token = token.strip()
                    if token:
                        items.append(token)

    seen = set()
    out = []
    for v in items:
        if v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


def _write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def _load_cached_payload(path, ttl_hours=EXTRA_API_CACHE_TTL_HOURS):
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return None
    fetched_at = payload.get("fetched_at")
    if not fetched_at:
        return payload
    try:
        age_hours = (datetime.now() - datetime.fromisoformat(fetched_at)).total_seconds() / 3600.0
    except Exception:
        return None
    if age_hours <= float(ttl_hours):
        return payload
    return None


def _result_count(res):
    if isinstance(res.get("data"), list):
        return len(res["data"])
    if isinstance(res.get("items"), list):
        return len(res["items"])
    return 0


def _configured_endpoint_names():
    names = set()
    for spec in ASC.get("extra_endpoints", []):
        if (spec or {}).get("enabled", True) is False:
            continue
        name = (spec or {}).get("name")
        if name:
            names.add(str(name))
    for spec in ASC.get("extra_app_endpoints", []):
        if (spec or {}).get("enabled", True) is False:
            continue
        name = (spec or {}).get("name")
        if name:
            names.add(str(name))
    for spec in GPLAY.get("extra_androidpublisher_endpoints", []):
        if (spec or {}).get("enabled", True) is False:
            continue
        name = (spec or {}).get("name")
        if name:
            names.add(str(name))
    for spec in GPLAY.get("extra_play_reporting_endpoints", []):
        if (spec or {}).get("enabled", True) is False:
            continue
        name = (spec or {}).get("name")
        if name:
            names.add(str(name))
    return names


def build_api_raw_index():
    """Costruisce un indice dei payload raw in cache/{app}/ios/ e cache/{app}/android/."""
    index = {
        "generated_at": datetime.now().isoformat(),
        "root": CACHE_ROOT,
        "stats": {
            "total_files": 0,
            "ok_files": 0,
            "ko_files": 0,
            "stale_files": 0,
            "ios_files": 0,
            "google_files": 0,
        },
        "files": [],
    }
    if not os.path.exists(CACHE_ROOT):
        return index

    enabled_names = _configured_endpoint_names()

    for root, dirs, files in os.walk(CACHE_ROOT):
        # Considera solo cartelle ios/ e android/ (non file nella root di cache)
        parent = os.path.basename(root)
        if parent not in ("ios", "android"):
            continue
        is_ios = parent == "ios"
        for fn in files:
            if not fn.lower().endswith(".json") or fn in ("index.json", "data_cache.json"):
                continue
            full_path = os.path.join(root, fn)
            rel_path = os.path.relpath(full_path, CACHE_ROOT)
            entry = {"path": rel_path}
            index["stats"]["total_files"] += 1
            if is_ios:
                index["stats"]["ios_files"] += 1
            else:
                index["stats"]["google_files"] += 1

            try:
                with open(full_path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                result = payload.get("result", {}) if isinstance(payload, dict) else {}
                ep_name = ((payload.get("endpoint") or {}).get("name")
                           if isinstance(payload, dict) else None)
                is_stale = False
                if ep_name and ep_name not in enabled_names:
                    entry["stale"] = True
                    entry["endpoint"] = ep_name
                    is_stale = True
                    index["stats"]["stale_files"] += 1
                if isinstance(result, dict):
                    ok = bool(result.get("ok", True))
                    entry["ok"] = ok
                    entry["status"] = result.get("status")
                    if isinstance(result.get("data"), list):
                        entry["count"] = len(result["data"])
                    elif isinstance(result.get("items"), list):
                        entry["count"] = len(result["items"])
                    if not is_stale:
                        if ok:
                            index["stats"]["ok_files"] += 1
                        else:
                            index["stats"]["ko_files"] += 1
                else:
                    entry["ok"] = True
                    if not is_stale:
                        index["stats"]["ok_files"] += 1
            except Exception as e:
                entry["ok"] = False
                entry["error"] = str(e)
                index["stats"]["ko_files"] += 1
            index["files"].append(entry)

    index["files"].sort(key=lambda x: x["path"])
    return index


def build_api_raw_coverage_markdown(index):
    """Genera un riepilogo markdown coverage endpoint raw API."""
    stats = index.get("stats", {})
    lines = [
        "# API Raw Coverage",
        "",
        f"- Generated at: {index.get('generated_at', 'n/a')}",
        f"- Total files: {stats.get('total_files', 0)}",
        f"- OK files: {stats.get('ok_files', 0)}",
        f"- KO files: {stats.get('ko_files', 0)}",
        f"- Stale files: {stats.get('stale_files', 0)}",
        "",
        "## Endpoint Coverage",
        "",
        "| Endpoint | Total | OK | KO |",
        "|---|---:|---:|---:|",
    ]
    coverage = {}
    for f in index.get("files", []):
        if f.get("stale"):
            continue
        ep = f.get("endpoint")
        if not ep:
            ep = os.path.basename(f.get("path", "")).replace(".json", "")
        c = coverage.setdefault(ep, {"tot": 0, "ok": 0, "ko": 0})
        c["tot"] += 1
        if f.get("ok") is False:
            c["ko"] += 1
        else:
            c["ok"] += 1
    for ep in sorted(coverage):
        c = coverage[ep]
        lines.append(f"| {ep} | {c['tot']} | {c['ok']} | {c['ko']} |")

    ko_paths = [f for f in index.get("files", []) if (not f.get("stale")) and f.get("ok") is False]
    lines.append("")
    lines.append("## KO Active Files")
    lines.append("")
    if not ko_paths:
        lines.append("- Nessun KO attivo.")
    else:
        for f in ko_paths[:200]:
            lines.append(f"- `{f.get('path')}` (status={f.get('status')})")
        if len(ko_paths) > 200:
            lines.append(f"- ... altri {len(ko_paths)-200} KO non mostrati")
    lines.append("")
    return "\n".join(lines)


def cleanup_stale_raw_files(index):
    """Elimina file raw marcati come stale dall'indice."""
    removed = 0
    failed = 0
    for f in index.get("files", []):
        if not f.get("stale"):
            continue
        full = os.path.join(CACHE_ROOT, f.get("path", ""))
        try:
            if os.path.exists(full):
                os.remove(full)
                removed += 1
        except Exception:
            failed += 1
    return {"removed": removed, "failed": failed}


# ═══════════════════════════════════════════════════════════
# CACHE PATH HELPERS
# ═══════════════════════════════════════════════════════════

def _app_folder_name(name):
    """Folder name human-readable: rimuove solo i char non sicuri per filesystem."""
    s = str(name or "unknown_app").strip()
    return "".join(c if c not in '/\\:*?"<>|' else "_" for c in s).strip() or "unknown_app"


def _csv_local_path(pkg, year, month, app_name=None):
    folder = _app_folder_name(app_name) if app_name else _safe_name(pkg)
    return os.path.join(CACHE_ROOT, folder, "android",
                        f"installs_{pkg}_{year}{month:02d}_overview.csv")


def _ios_sales_local_path(year, month, vendor_number=None, include_vendor=False):
    suffix = ""
    if include_vendor and vendor_number:
        suffix = f"_{_safe_name(vendor_number)}"
    return os.path.join(IOS_SALES_CACHE_DIR, f"sales_{year}{month:02d}{suffix}_summary.tsv")


def _ios_sales_yearly_local_path(year, vendor_number=None, include_vendor=False):
    """Path cache per report Sales YEARLY (un file per anno, eventualmente per vendor)."""
    suffix = ""
    if include_vendor and vendor_number:
        suffix = f"_{_safe_name(vendor_number)}"
    return os.path.join(IOS_SALES_YEARLY_CACHE_DIR, f"sales_{year}{suffix}_yearly_summary.tsv")


def _ios_api_local_path(endpoint_name):
    return os.path.join(IOS_API_RAW_CACHE_DIR, f"{_safe_name(endpoint_name)}.json")


def _ios_app_api_local_path(app_id, endpoint_name, app_name=None):
    folder = _app_folder_name(app_name) if app_name else _safe_name(app_id)
    return os.path.join(CACHE_ROOT, folder, "ios", f"{_safe_name(endpoint_name)}.json")


def _gplay_api_local_path(package, endpoint_name, app_name=None):
    folder = _app_folder_name(app_name) if app_name else _safe_name(package)
    return os.path.join(CACHE_ROOT, folder, "android", f"{_safe_name(endpoint_name)}.json")


# ═══════════════════════════════════════════════════════════
# FETCH APP STORE CONNECT
# ═══════════════════════════════════════════════════════════

def get_openai_api_key():
    """Restituisce la chiave OpenAI: prima dal file (OPENAI_API_KEY_FILE), poi da OPENAI_API_KEY (env)."""
    path = OPENAI_API_KEY_FILE
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                key = (f.readline() or "").strip()
            if key:
                return key
        except Exception:
            pass
    return (os.environ.get("OPENAI_API_KEY") or "").strip()


def get_asc_token():
    with open(ASC["key_file"], "r", encoding="utf-8") as f:
        private_key = f.read()
    return jwt.encode(
        payload={
            "iss": ASC["issuer_id"],
            "iat": int(time.time()),
            "exp": int(time.time()) + 1200,
            "aud": "appstoreconnect-v1",
        },
        key=private_key, algorithm="ES256",
        headers={"kid": ASC["key_id"]}
    )


def fetch_all_asc_apps(token):
    """Auto-scoperta app da App Store Connect.
    Restituisce: {app_id: {"name": str, "bundle_id": str}}
    """
    headers = {"Authorization": f"Bearer {token}"}
    apps, next_url, first = {}, "https://api.appstoreconnect.apple.com/v1/apps", True
    while next_url:
        r = requests.get(
            next_url, headers=headers,
            params={"limit": 200, "fields[apps]": "name,bundleId"} if first else {}
        )
        first = False
        if not r.ok:
            print(f"\n   ❌ Auto-scoperta iOS fallita ({r.status_code})")
            break
        data = r.json()
        for app in data.get("data", []):
            attrs = app["attributes"]
            apps[app["id"]] = {
                "name":      attrs["name"],
                "bundle_id": attrs.get("bundleId", ""),
            }
        next_url = data.get("links", {}).get("next")
        time.sleep(0.1)
    return apps


def fetch_ios_downloads_by_quarter(token, vendor_number, quarters):
    """
    Scarica i Sales Reports MONTHLY da App Store Connect per i mesi necessari
    a coprire tutti i quarter richiesti.
    Restituisce: {apple_id_str: {quarter_label: download_count, ...}}
    """
    vendors = _resolve_vendor_numbers(vendor_number)
    if not vendors:
        return {}

    headers  = {"Authorization": f"Bearer {token}"}
    base_url = "https://api.appstoreconnect.apple.com/v1/salesReports"
    os.makedirs(IOS_SALES_CACHE_DIR, exist_ok=True)

    # Mappa (year, month) -> quarter_label
    month_to_q = {}
    for y, q_num, months, label in quarters:
        for m in months:
            month_to_q[(y, m)] = label

    totals = {}  # apple_id -> {label: count}
    allowed_types = {
        str(x).strip().upper()
        for x in ASC.get("allowed_product_types", {"1", "1F", "1T"})
        if str(x).strip()
    }
    now = datetime.now()
    downloaded, cached, missing = 0, 0, 0

    include_vendor_in_cache = len(vendors) > 1

    for (year, month), label in sorted(month_to_q.items()):
        is_current_month = (year == now.year and month == now.month)
        texts = []

        for vendor in vendors:
            local_path = _ios_sales_local_path(
                year, month,
                vendor_number=vendor,
                include_vendor=include_vendor_in_cache,
            )
            text = None

            if not is_current_month and os.path.exists(local_path):
                try:
                    with open(local_path, "r", encoding="utf-8") as f:
                        text = f.read()
                    cached += 1
                except Exception:
                    text = None

            if text is None:
                report_date = f"{year}-{month:02d}"
                r = requests.get(base_url, headers=headers, params={
                    "filter[frequency]":      "MONTHLY",
                    "filter[reportDate]":     report_date,
                    "filter[reportType]":     "SALES",
                    "filter[reportSubType]":  "SUMMARY",
                    "filter[vendorNumber]":   vendor,
                })
                if not r.ok or not r.content:
                    missing += 1
                    continue
                try:
                    text = gzip.decompress(r.content).decode("utf-8")
                except Exception:
                    missing += 1
                    continue

                if not is_current_month:
                    try:
                        with open(local_path, "w", encoding="utf-8") as f:
                            f.write(text)
                    except Exception:
                        pass
                downloaded += 1
                time.sleep(0.2)

            texts.append(text)

        for text in texts:
            reader = csv.DictReader(text.splitlines(), delimiter="\t")
            for row in reader:
                apple_id = (row.get("Apple Identifier") or "").strip()
                if not apple_id:
                    continue
                product_type = (row.get("Product Type Identifier") or "").strip().upper()
                if allowed_types and product_type not in allowed_types:
                    continue
                try:
                    units = int(row.get("Units", "0"))
                except ValueError:
                    units = 0
                if units <= 0:
                    continue
                if apple_id not in totals:
                    totals[apple_id] = {}
                totals[apple_id][label] = totals[apple_id].get(label, 0) + units

    vendor_info = f", vendor={len(vendors)}"
    print(f"cache iOS: scaricati={downloaded}, da cache={cached}, non trovati={missing}{vendor_info}")
    return totals


def fetch_ios_downloads_by_year(token, vendor_number, years):
    """
    Scarica i Sales Reports YEARLY da App Store Connect per gli anni richiesti.
    Restituisce: {apple_id_str: {year: download_count, ...}}
    """
    vendors = _resolve_vendor_numbers(vendor_number)
    if not vendors:
        return {}

    headers = {"Authorization": f"Bearer {token}"}
    base_url = "https://api.appstoreconnect.apple.com/v1/salesReports"
    os.makedirs(IOS_SALES_YEARLY_CACHE_DIR, exist_ok=True)

    totals = {}
    allowed_types = {
        str(x).strip().upper()
        for x in ASC.get("allowed_product_types", {"1", "1F", "1T"})
        if str(x).strip()
    }
    downloaded, cached, missing = 0, 0, 0
    include_vendor_in_cache = len(vendors) > 1

    for year in sorted(years):
        texts = []
        for vendor in vendors:
            local_path = _ios_sales_yearly_local_path(
                year,
                vendor_number=vendor,
                include_vendor=include_vendor_in_cache,
            )
            text = None
            if os.path.exists(local_path):
                try:
                    with open(local_path, "r", encoding="utf-8") as f:
                        text = f.read()
                    cached += 1
                except Exception:
                    text = None

            if text is None:
                r = requests.get(base_url, headers=headers, params={
                    "filter[frequency]":      "YEARLY",
                    "filter[reportDate]":     str(year),
                    "filter[reportType]":     "SALES",
                    "filter[reportSubType]":  "SUMMARY",
                    "filter[vendorNumber]":   vendor,
                })
                if not r.ok or not r.content:
                    missing += 1
                    continue
                try:
                    text = gzip.decompress(r.content).decode("utf-8")
                except Exception:
                    missing += 1
                    continue
                try:
                    with open(local_path, "w", encoding="utf-8") as f:
                        f.write(text)
                except Exception:
                    pass
                downloaded += 1
                time.sleep(0.2)

            if text:
                texts.append(text)

        for text in texts:
            reader = csv.DictReader(text.splitlines(), delimiter="\t")
            for row in reader:
                apple_id = (row.get("Apple Identifier") or "").strip()
                if not apple_id:
                    continue
                product_type = (row.get("Product Type Identifier") or "").strip().upper()
                if allowed_types and product_type not in allowed_types:
                    continue
                try:
                    units = int(row.get("Units", "0"))
                except ValueError:
                    units = 0
                if units <= 0:
                    continue
                if apple_id not in totals:
                    totals[apple_id] = {}
                totals[apple_id][year] = totals[apple_id].get(year, 0) + units

    if downloaded or cached or missing:
        print(f"cache iOS yearly: scaricati={downloaded}, da cache={cached}, non trovati={missing}")
    return totals


def fetch_ios_data(quarters):
    print("\n📱 App Store Connect...")
    token = get_asc_token()

    apps = ASC.get("apps") or {}
    if not apps:
        print("   Scoperta automatica app...", end=" ", flush=True)
        apps = fetch_all_asc_apps(token)
        print(f"{len(apps)} app trovate")

    vendors = _resolve_vendor_numbers()
    ios_dl = {}
    if vendors:
        print("   Download iOS (Sales Reports)...", end=" ", flush=True)
        try:
            ios_dl = fetch_ios_downloads_by_quarter(token, vendors, quarters)
            total = sum(sum(v.values()) for v in ios_dl.values())
            print(f"OK — {len(ios_dl)} app con dati, {_fmt(total)} download totali")
        except Exception as e:
            print(f"errore: {e}")
    else:
        print("   ⚠️  vendor_number/vendor_numbers non configurato")

    results = {}
    q_labels = [label for _, _, _, label in quarters]
    for app_id, info in apps.items():
        name      = info["name"]
        bundle_id = info["bundle_id"]
        dl        = ios_dl.get(str(app_id), {})
        results[str(app_id)] = {
            "name":      name,
            "bundle_id": bundle_id,
            "platform":  "iOS",
            "downloads": dl,
        }
        total = sum(dl.get(l, 0) for l in q_labels)
        if total:
            print(f"   {name}: {_fmt(total)} download")

    return results


def _fetch_asc_paginated(token, path, params=None, paginated=True):
    headers = {"Authorization": f"Bearer {token}"}
    base = "https://api.appstoreconnect.apple.com"
    url = f"{base}{path}"
    out = []
    first = True
    while url:
        req_params = params if first else {}
        first = False
        r = requests.get(url, headers=headers, params=req_params)
        if not r.ok:
            return {"ok": False, "status": r.status_code, "error": r.text[:500], "data": out}
        body = r.json()
        out.extend(body.get("data", []))
        if not paginated:
            return {"ok": True, "status": r.status_code, "data": out, "included": body.get("included", [])}
        url = body.get("links", {}).get("next")
        time.sleep(0.1)
    return {"ok": True, "status": 200, "data": out}


def _fetch_ios_extra_for_app(token, app_id, app_name):
    """
    Scarica gli extra_app_endpoints iOS + analytics per una singola app.
    Returns: (ep_summary_dict, cached_hits, downloaded)
    """
    ep_summary  = {}
    cached_hits = 0
    downloaded  = 0

    for spec in ASC.get("extra_app_endpoints", []):
        if spec.get("enabled", True) is False:
            continue
        name       = spec.get("name", "endpoint")
        local_path = _ios_app_api_local_path(app_id, name, app_name)
        payload    = _load_cached_payload(local_path)
        if payload is None:
            path = (spec.get("path", "") or "").format(app_id=app_id)
            res  = _fetch_asc_paginated(
                token=token,
                path=path,
                params=spec.get("params", {}),
                paginated=bool(spec.get("paginated", True)),
            )
            _write_json(local_path, {
                "fetched_at": datetime.now().isoformat(),
                "app_id":     app_id,
                "endpoint":   spec,
                "result":     res,
            })
            downloaded += 1
        else:
            res          = payload.get("result", {})
            cached_hits += 1
        ep_summary[name] = {
            "ok":     bool(res.get("ok")),
            "count":  _result_count(res),
            "status": res.get("status"),
        }

    # Analytics (Engagement + Downloads)
    try:
        an = _fetch_ios_analytics_for_app(token, app_id, app_name)
        for rt, info in an.items():
            ep_summary[f"analytics_{rt}"] = info
    except Exception as e:
        pass  # non bloccare il flusso se analytics KO

    return ep_summary, cached_hits, downloaded


def _fetch_android_publisher_extra_for_package(token_publisher, package, app_name):
    """
    Scarica gli extra_androidpublisher_endpoints per un singolo package.
    Returns: (ep_summary_dict, cached_hits, downloaded)
    """
    ep_summary  = {}
    cached_hits = 0
    downloaded  = 0
    base_url    = "https://androidpublisher.googleapis.com"

    for spec in GPLAY.get("extra_androidpublisher_endpoints", []):
        if spec.get("enabled", True) is False:
            continue
        name       = spec.get("name", "endpoint")
        local_path = _gplay_api_local_path(package, f"androidpublisher_{name}", app_name)
        payload    = _load_cached_payload(local_path)
        if payload is None:
            path = (spec.get("path", "") or "").format(package=package)
            res  = _fetch_google_paginated(
                base_url=base_url,
                path=path,
                token=token_publisher,
                params=spec.get("params", {}),
                page_token_param=spec.get("page_token_param"),
                next_page_field=spec.get("next_page_field"),
                item_field=spec.get("item_field"),
            )
            _write_json(local_path, {
                "fetched_at": datetime.now().isoformat(),
                "package":    package,
                "endpoint":   spec,
                "result":     res,
            })
            downloaded += 1
        else:
            res          = payload.get("result", {})
            cached_hits += 1
        ep_summary[name] = {
            "ok":     bool(res.get("ok")),
            "count":  _result_count(res),
            "status": res.get("status"),
        }

    return ep_summary, cached_hits, downloaded


def _fetch_android_reporting_extra_for_package(token_reporting, package, app_name):
    """
    Scarica gli extra_play_reporting_endpoints per un singolo package.
    Returns: (ep_summary_dict, cached_hits, downloaded)
    """
    ep_summary  = {}
    cached_hits = 0
    downloaded  = 0
    base_url    = "https://playdeveloperreporting.googleapis.com"

    for spec in GPLAY.get("extra_play_reporting_endpoints", []):
        if spec.get("enabled", True) is False:
            continue
        name       = spec.get("name", "endpoint")
        local_path = _gplay_api_local_path(package, f"playreporting_{name}", app_name)
        payload    = _load_cached_payload(local_path)
        if payload is None:
            path = (spec.get("path", "") or "").format(package=package)
            res  = _fetch_google_paginated(
                base_url=base_url,
                path=path,
                token=token_reporting,
                params=spec.get("params", {}),
                page_token_param=spec.get("page_token_param"),
                next_page_field=spec.get("next_page_field"),
                item_field=spec.get("item_field"),
            )
            _write_json(local_path, {
                "fetched_at": datetime.now().isoformat(),
                "package":    package,
                "endpoint":   spec,
                "result":     res,
            })
            downloaded += 1
        else:
            res          = payload.get("result", {})
            cached_hits += 1
        ep_summary[name] = {
            "ok":     bool(res.get("ok")),
            "count":  _result_count(res),
            "status": res.get("status"),
        }

    return ep_summary, cached_hits, downloaded


def fetch_ios_extra_data(ios_data):
    """Scarica endpoint iOS extra e salva raw JSON in cache/api_raw/ios."""
    print("\n🍎 Endpoint extra iOS...")
    os.makedirs(IOS_API_RAW_CACHE_DIR, exist_ok=True)
    token = get_asc_token()
    summary = {"global": {}, "per_app": {}}
    cached_hits = 0
    downloaded = 0

    for spec in ASC.get("extra_endpoints", []):
        if spec.get("enabled", True) is False:
            continue
        name = spec.get("name", "endpoint")
        local_path = _ios_api_local_path(name)
        payload = _load_cached_payload(local_path)
        if payload is None:
            res = _fetch_asc_paginated(
                token=token,
                path=spec.get("path", ""),
                params=spec.get("params", {}),
                paginated=bool(spec.get("paginated", True)),
            )
            payload = {
                "fetched_at": datetime.now().isoformat(),
                "endpoint": spec,
                "result": res,
            }
            _write_json(local_path, payload)
            downloaded += 1
        else:
            res = payload.get("result", {})
            cached_hits += 1
        summary["global"][name] = {
            "ok": bool(res.get("ok")),
            "count": _result_count(res),
            "status": res.get("status"),
        }
        status = "OK" if res.get("ok") else "KO"
        print(f"   {name}: {status} ({summary['global'][name]['count']} record)")

    app_ids = sorted(ios_data.keys())
    for app_id in app_ids:
        app_name = ios_data[app_id].get("name", str(app_id))
        ep_summary, hits, dl = _fetch_ios_extra_for_app(token, app_id, app_name)
        summary["per_app"][app_id] = ep_summary
        cached_hits += hits
        downloaded  += dl
        time.sleep(0.05)

    print(f"   cache extra iOS: da cache={cached_hits}, scaricati={downloaded}")
    return summary


def _get_or_create_analytics_request(token, app_id, app_name):
    """Crea o recupera da cache una analytics report request ONGOING per l'app."""
    cache_path = _ios_app_api_local_path(app_id, "analyticsReportRequest", app_name)
    payload = _load_cached_payload(cache_path, ttl_hours=999999)
    if payload:
        request_id = payload.get("request_id")
        if request_id:
            return request_id
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    body = {
        "data": {
            "type": "analyticsReportRequests",
            "attributes": {"accessType": "ONGOING"},
            "relationships": {
                "app": {"data": {"type": "apps", "id": str(app_id)}}
            },
        }
    }
    r = requests.post(
        "https://api.appstoreconnect.apple.com/v1/analyticsReportRequests",
        headers=headers,
        json=body,
    )
    if r.status_code == 409:
        # Request ONGOING già esistente: recupera via relazione app → analyticsReportRequests
        r2 = requests.get(
            f"https://api.appstoreconnect.apple.com/v1/apps/{app_id}/analyticsReportRequests",
            headers={"Authorization": f"Bearer {token}"},
            params={"limit": 10},
        )
        if r2.ok:
            for item in r2.json().get("data", []):
                if item.get("attributes", {}).get("accessType") == "ONGOING":
                    request_id = item.get("id")
                    if request_id:
                        _write_json(cache_path, {
                            "fetched_at": datetime.now().isoformat(),
                            "request_id": request_id,
                            "app_id": app_id,
                        })
                        return request_id
        raise Exception(f"Analytics 409 e nessuna request ONGOING trovata per {app_id}")
    if not r.ok:
        raise Exception(f"Analytics request KO: {r.status_code} {r.text[:200]}")
    data = r.json().get("data", {})
    request_id = data.get("id")
    if not request_id:
        raise Exception("Nessun request ID nella risposta analytics")
    _write_json(cache_path, {
        "fetched_at": datetime.now().isoformat(),
        "request_id": request_id,
        "app_id": app_id,
    })
    return request_id


def _fetch_ios_analytics_for_app(token, app_id, app_name, n_months=24):
    """
    Scarica dati Analytics App Store per un'app.
    Report scaricati (category → name):
      APP_STORE_ENGAGEMENT → "App Store Discovery and Engagement Standard"
      COMMERCE             → "App Downloads Standard"
    Flusso: create/get request ONGOING → list reports → list instances (MONTHLY) → download segments.
    Salva in cache/{app_name}/ios/analyticsReport_{KEY}.json
    """
    # (cache_key, category, report_name)
    REPORT_TARGETS = [
        ("APP_STORE_ENGAGEMENT", "APP_STORE_ENGAGEMENT",
         "App Store Discovery and Engagement Standard"),
        ("APP_DOWNLOADS",        "COMMERCE",
         "App Downloads Standard"),
    ]
    results = {}
    headers = {"Authorization": f"Bearer {token}"}
    base = "https://api.appstoreconnect.apple.com"

    try:
        request_id = _get_or_create_analytics_request(token, app_id, app_name)
    except Exception as e:
        print(f"      analytics request KO: {e}")
        return results

    # Scarica lista completa dei report (paginata)
    reports = []
    url = f"{base}/v1/analyticsReportRequests/{request_id}/reports"
    while url:
        r = requests.get(url, headers=headers, params={"limit": 200} if "?" not in url else {})
        if not r.ok:
            print(f"      analytics reports list KO: {r.status_code}")
            break
        body = r.json()
        reports.extend(body.get("data", []))
        url = body.get("links", {}).get("next")
        time.sleep(0.05)

    for cache_key, category, report_name in REPORT_TARGETS:
        cache_path = _ios_app_api_local_path(
            app_id, f"analyticsReport_{cache_key}", app_name
        )
        if _load_cached_payload(cache_path) is not None:
            results[cache_key] = {"cached": True}
            continue

        report = next(
            (rp for rp in reports
             if rp.get("attributes", {}).get("category") == category
             and rp.get("attributes", {}).get("name") == report_name),
            None,
        )
        if not report:
            continue
        report_id = report.get("id")

        # Lista istanze MONTHLY
        r2 = requests.get(
            f"{base}/v1/analyticsReports/{report_id}/instances",
            headers=headers,
            params={"filter[granularity]": "MONTHLY", "limit": 200},
        )
        if not r2.ok:
            continue
        instances = sorted(
            r2.json().get("data", []),
            key=lambda x: x.get("attributes", {}).get("processingDate", ""),
            reverse=True,
        )[:n_months]

        all_rows = []
        columns = None
        for inst in instances:
            inst_id = inst.get("id")
            r3 = requests.get(
                f"{base}/v1/analyticsReportInstances/{inst_id}/segments",
                headers=headers,
                params={"limit": 200},
            )
            if not r3.ok:
                continue
            for seg in r3.json().get("data", []):
                seg_url = seg.get("attributes", {}).get("url")
                if not seg_url:
                    continue
                try:
                    r4 = requests.get(seg_url, timeout=30)
                    if not r4.ok:
                        continue
                    content = gzip.decompress(r4.content).decode("utf-8")
                    reader = csv.DictReader(io.StringIO(content), delimiter="\t")
                    rows = list(reader)
                    if rows and columns is None:
                        columns = list(rows[0].keys())
                    all_rows.extend(rows)
                except Exception:
                    pass
            time.sleep(0.05)

        if all_rows:
            _write_json(cache_path, {
                "fetched_at": datetime.now().isoformat(),
                "app_id": app_id,
                "report_key": cache_key,
                "report_name": report_name,
                "granularity": "MONTHLY",
                "columns": columns or [],
                "rows": all_rows,
            })
            results[cache_key] = {"rows": len(all_rows), "columns": len(columns or [])}

    return results


def discover_ios_apps_only():
    """Scopre app iOS senza scaricare i Sales Reports mensili."""
    token = get_asc_token()
    apps = ASC.get("apps") or {}
    if not apps:
        apps = fetch_all_asc_apps(token)
    results = {}
    for app_id, info in apps.items():
        results[str(app_id)] = {
            "name": info.get("name", str(app_id)),
            "bundle_id": info.get("bundle_id", ""),
            "platform": "iOS",
            "downloads": {},
        }
    return results


# ═══════════════════════════════════════════════════════════
# FETCH GOOGLE PLAY
# ═══════════════════════════════════════════════════════════

def fetch_all_android_packages(creds):
    """Auto-scoperta package Android via Play Developer Reporting API (apps:search)."""
    try:
        from googleapiclient.discovery import build
        service  = build("playdeveloperreporting", "v1beta1", credentials=creds)
        packages = {}
        request  = service.apps().search()
        while request is not None:
            resp = request.execute()
            for app in resp.get("apps", []):
                # name ha formato "apps/it.webmapp.foo" → estrae il package
                pkg  = app.get("name", "").replace("apps/", "")
                name = app.get("displayName") or pkg
                if pkg and not pkg.startswith("DELETED"):
                    packages[pkg] = name
            request = service.apps().search_next(request, resp)
        return packages if packages else None
    except Exception as e:
        print(f"\n   ⚠️  Reporting API non disponibile: {e}")
        return None


def fetch_android_downloads_by_quarter(packages, quarters):
    """
    Scarica i CSV di installazione dal bucket GCS di Play Console.
    I file vengono salvati in cache/csv_cache/ e riusati nelle esecuzioni successive.
    Blob: stats/installs/installs_<package>_YYYYMM_overview.csv
    Restituisce: {package: {quarter_label: count, ...}}
    """
    bucket_name = GPLAY.get("gcs_bucket", "").strip()
    if not bucket_name:
        return {}
    try:
        from google.cloud import storage as gcs
        from google.oauth2 import service_account
    except ImportError:
        print("   ⚠️  pip install google-cloud-storage per i download Android")
        return {}

    sa_creds = service_account.Credentials.from_service_account_file(
        GPLAY["credentials_file"],
        scopes=["https://www.googleapis.com/auth/devstorage.read_only"],
    )
    client = gcs.Client(credentials=sa_creds, project=sa_creds.project_id)
    bucket = client.bucket(bucket_name)

    # Mappa (year, month) -> quarter_label
    month_to_q = {}
    for y, q_num, months, label in quarters:
        for m in months:
            month_to_q[(y, m)] = label

    now = datetime.now()
    metric_col = (GPLAY.get("installs_metric") or "Daily User Installs").strip()
    fallback_cols = [
        c.strip() for c in (GPLAY.get("installs_metric_fallbacks") or [])
        if isinstance(c, str) and c.strip()
    ]
    mode_overrides = {
        str(k).strip().lower(): str(v).strip().lower()
        for k, v in (GPLAY.get("installs_mode_overrides") or {}).items()
        if str(k).strip()
    }
    downloaded, cached, missing = 0, 0, 0
    totals = {}

    for pkg in packages:
        pkg_data = {}
        app_name = packages[pkg] if isinstance(packages, dict) else None
        for (year, month), label in sorted(month_to_q.items()):
            local_path = _csv_local_path(pkg, year, month, app_name)

            # Mese corrente: non cachare (dati parziali che cambiano ogni giorno)
            is_current_month = (year == now.year and month == now.month)

            if not is_current_month and os.path.exists(local_path):
                # Leggi dal disco
                with open(local_path, "rb") as f:
                    raw = f.read()
                cached += 1
            else:
                # Scarica da GCS
                blob_path = f"stats/installs/installs_{pkg}_{year}{month:02d}_overview.csv"
                blob = bucket.blob(blob_path)
                try:
                    raw = blob.download_as_bytes()
                    if not is_current_month:
                        os.makedirs(os.path.dirname(local_path), exist_ok=True)
                        with open(local_path, "wb") as f:
                            f.write(raw)
                    downloaded += 1
                except Exception:
                    missing += 1
                    continue

            try:
                text = raw.decode("utf-16")
            except UnicodeDecodeError:
                text = raw.decode("utf-8", errors="replace")
            rows = list(csv.DictReader(text.splitlines()))

            def _to_int(value):
                try:
                    return int(str(value or "0").replace(",", "").strip())
                except (ValueError, AttributeError):
                    return 0

            mode = mode_overrides.get(pkg.strip().lower(), "sum_metric")
            month_value = 0

            if mode == "active_growth":
                # Somma solo gli incrementi giornalieri della base attiva.
                prev_active = None
                for row in rows:
                    curr_active = _to_int(row.get("Active Device Installs"))
                    if prev_active is not None and curr_active > prev_active:
                        month_value += (curr_active - prev_active)
                    prev_active = curr_active
            else:
                for row in rows:
                    raw_installs = row.get(metric_col)
                    if raw_installs in (None, ""):
                        for c in fallback_cols:
                            raw_installs = row.get(c)
                            if raw_installs not in (None, ""):
                                break
                    month_value += _to_int(raw_installs)

            if month_value > 0:
                pkg_data[label] = pkg_data.get(label, 0) + month_value
        if pkg_data:
            totals[pkg] = pkg_data

    print(f"scaricati={downloaded}, da cache={cached}, non trovati={missing}")
    return totals


def fetch_android_data(quarters):
    print("\n🤖 Google Play...")
    try:
        from google.oauth2 import service_account
    except ImportError:
        print("   ❌ Installa: pip install google-api-python-client google-auth")
        return {}

    creds = service_account.Credentials.from_service_account_file(
        GPLAY["credentials_file"],
        scopes=["https://www.googleapis.com/auth/playdeveloperreporting"]
    )

    print("   Scoperta automatica app...", end=" ", flush=True)
    packages = fetch_all_android_packages(creds)
    if packages:
        print(f"{len(packages)} app trovate")
    else:
        packages = GPLAY.get("packages") or {}
        print(f"fallback lista manuale ({len(packages)} app)")

    bucket_name = GPLAY.get("gcs_bucket", "").strip()
    android_dl  = {}
    if bucket_name:
        print("   Download Android (GCS)...", end=" ", flush=True)
        try:
            android_dl = fetch_android_downloads_by_quarter(packages, quarters)
            total = sum(sum(v.values()) for v in android_dl.values())
            print(f"OK — {len(android_dl)} app con dati, {_fmt(total)} installazioni totali")
        except Exception as e:
            print(f"errore: {e}")
    else:
        print("   ⚠️  gcs_bucket non configurato")

    results = {}
    q_labels = [label for _, _, _, label in quarters]
    for pkg, name in packages.items():
        dl = android_dl.get(pkg, {})
        results[pkg] = {
            "name":      name,
            "package":   pkg,
            "platform":  "Android",
            "downloads": dl,   # può essere {} se GCS non ha dati
        }
        total = sum(dl.get(l, 0) for l in q_labels)
        status = _fmt(total) if total else "nessun dato GCS"
        print(f"   {name}: {status}")

    return results


def _get_google_access_token(scopes):
    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request as GoogleAuthRequest
    except ImportError as e:
        raise RuntimeError(f"Dipendenze Google mancanti: {e}")

    creds = service_account.Credentials.from_service_account_file(
        GPLAY["credentials_file"],
        scopes=scopes,
    )
    creds.refresh(GoogleAuthRequest())
    return creds.token


def _fetch_google_paginated(base_url, path, token, params=None,
                            page_token_param=None, next_page_field=None,
                            item_field=None):
    headers = {"Authorization": f"Bearer {token}"}
    out_items = []
    req_params = dict(params or {})
    page_token = None
    page_num = 0

    while True:
        if page_token and page_token_param:
            req_params[page_token_param] = page_token
        r = requests.get(f"{base_url}{path}", headers=headers, params=req_params)
        if not r.ok:
            return {
                "ok": False,
                "status": r.status_code,
                "error": r.text[:500],
                "items": out_items,
            }
        body = r.json()
        if item_field:
            items = _read_nested(body, item_field)
        else:
            items = body.get("reviews")
            if items is None:
                items = body.get("anomalies")
            if items is None:
                items = body.get("data")
            if items is None:
                # fallback: prova a individuare il primo campo lista
                for _, value in body.items():
                    if isinstance(value, list):
                        items = value
                        break
        if items is None:
            items = []
        if isinstance(items, list):
            out_items.extend(items)

        if not page_token_param or not next_page_field:
            return {"ok": True, "status": r.status_code, "items": out_items, "raw": body}

        page_token = _read_nested(body, next_page_field)
        page_num += 1
        if not page_token or page_num > 20:
            return {"ok": True, "status": r.status_code, "items": out_items, "raw": body}
        time.sleep(0.1)


def fetch_google_extra_data(android_data):
    """Scarica endpoint Google extra e salva raw JSON in cache/api_raw/google."""
    print("\n🤖 Endpoint extra Google...")
    packages = sorted(android_data.keys())
    summary = {"androidpublisher": {}, "play_reporting": {}}
    cached_hits = 0
    downloaded = 0

    try:
        token_publisher = _get_google_access_token(
            ["https://www.googleapis.com/auth/androidpublisher"]
        )
    except Exception as e:
        print(f"   androidpublisher token KO: {e}")
        token_publisher = None

    try:
        token_reporting = _get_google_access_token(
            ["https://www.googleapis.com/auth/playdeveloperreporting"]
        )
    except Exception as e:
        print(f"   playdeveloperreporting token KO: {e}")
        token_reporting = None

    if token_publisher:
        for pkg in packages:
            app_name = android_data[pkg].get("name", pkg)
            ep_summary, hits, dl = _fetch_android_publisher_extra_for_package(
                token_publisher, pkg, app_name
            )
            summary["androidpublisher"][pkg] = ep_summary
            cached_hits += hits
            downloaded  += dl
            time.sleep(0.05)

    if token_reporting:
        for pkg in packages:
            app_name = android_data[pkg].get("name", pkg)
            ep_summary, hits, dl = _fetch_android_reporting_extra_for_package(
                token_reporting, pkg, app_name
            )
            summary["play_reporting"][pkg] = ep_summary
            cached_hits += hits
            downloaded  += dl
            time.sleep(0.05)

    ap_ok = sum(
        1 for per_pkg in summary["androidpublisher"].values()
        for info in per_pkg.values() if info.get("ok")
    )
    pr_ok = sum(
        1 for per_pkg in summary["play_reporting"].values()
        for info in per_pkg.values() if info.get("ok")
    )
    print(f"   androidpublisher endpoint OK: {ap_ok}")
    print(f"   playdeveloperreporting endpoint OK: {pr_ok}")
    print(f"   cache extra Google: da cache={cached_hits}, scaricati={downloaded}")
    return summary


def discover_android_apps_only():
    """Scopre package Android senza scaricare i CSV mensili."""
    packages = None
    try:
        from google.oauth2 import service_account
        creds = service_account.Credentials.from_service_account_file(
            GPLAY["credentials_file"],
            scopes=["https://www.googleapis.com/auth/playdeveloperreporting"]
        )
        packages = fetch_all_android_packages(creds)
    except Exception:
        packages = None
    if not packages:
        packages = GPLAY.get("packages") or {}

    results = {}
    for pkg, name in packages.items():
        results[pkg] = {
            "name": name,
            "package": pkg,
            "platform": "Android",
            "downloads": {},
        }
    return results


# ═══════════════════════════════════════════════════════════
# ANALISI (OpenAI)
# ═══════════════════════════════════════════════════════════

def fetch_analysis(api_key, summary_text, model="gpt-4o-mini", max_tokens=2048):
    """
    Chiama l'API OpenAI per un'analisi sui dati dell'app.
    Restituisce (testo_analisi, None) in caso di successo, (None, messaggio_errore) in caso di fallimento.
    """
    if not (api_key or "").strip():
        return None, "OPENAI_API_KEY assente o vuota"
    prompt = f"""Sei un analista di dati di app mobile e un grande esperto di escursionismo. Analizza tutti i dati a disposizione su un'app mobile (iOS e Android): download/installazioni, profilo app, versioni, recensioni, analytics, anomalie.
Sintetizza in 6-8 paragrafi di lunghezza media: trend dei download, punti di forza (rating, engagement, sorgenti traffico), rischi (recensioni negative, anomalie) e una conclusione operativa analizza tutti i dati che ti vengono forniti l'ultimo paragrafo della tua analisi è una tua conclusione libera fedele ai dati e alle tue mansioni. Sii analitico e dettagliato.
Rispondi solo in italiano, in tono professionale ma diretto.
Non inventare numeri: usa solo i dati forniti sotto.
- Se nei dati c'è "ATTENZIONE: il mese di ... è in corso (dati parziali)", ignora quel mese per i trend e non descriverlo come calo o picco conclusivo.
- Usa obbligatoriamente la sezione "ALTRI DATI A DISPOSIZIONE" quando presente: recensioni, versioni, anomalie Play, profilo app, ecc. per arricchire punti di forza e rischi.

Dati:
{summary_text}
"""
    try:
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key.strip()}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
                "temperature": 0.4,
            },
            timeout=60,
        )
        if not r.ok:
            try:
                err_body = r.json()
                err_msg = err_body.get("error", {}).get("message", r.text[:200])
            except Exception:
                err_msg = r.text[:200] if r.text else f"HTTP {r.status_code}"
            return None, f"OpenAI API {r.status_code}: {err_msg}"
        data = r.json()
        choice = (data.get("choices") or [None])[0]
        if not choice:
            return None, "OpenAI: risposta senza choices"
        content = (choice.get("message") or {}).get("content", "").strip()
        if not content:
            return None, "OpenAI: contenuto vuoto"
        return content, None
    except requests.exceptions.Timeout:
        return None, "OpenAI: timeout"
    except requests.exceptions.RequestException as e:
        return None, f"OpenAI: {type(e).__name__} — {str(e)[:150]}"
    except Exception as e:
        return None, f"OpenAI: {type(e).__name__} — {str(e)[:150]}"
