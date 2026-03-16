"""
genera_report_app.py — Webmapp Per-App Detailed Download Report

Uso:
    .venv-claude-reports/bin/python3 genera_report_app.py --app "Nome App"
    .venv-claude-reports/bin/python3 genera_report_app.py --app "Nome App" --months 48
    .venv-claude-reports/bin/python3 genera_report_app.py --app "FIE Maps" --output fie_report.pdf

Genera un report PDF dettagliato per una singola app:
  - Download mensili lifetime (default: 36 mesi, configurabile con --months)
  - Download per quarter: quarter corrente + 3 precedenti
  - Split iOS / Android con grafici
  - Metriche di crescita: MoM%, QoQ%, YoY%
  - Curva cumulativa e mese migliore/peggiore
  - Tabella dettaglio mensile completa
  - Analisi (OpenAI, opzionale): chiave in OPENAI_API_KEY o in credentials/openai_api_key.txt
  - Profilo app: info da App Store Connect + Google Play cache

File necessari nella sottocartella ./credentials:
    -     credentials/AuthKey_Y28CRPWQBW.p8
    - credentials/ethereal-aria-490012-g1-6ed974f9a433.json
    - (opzionale) credentials/openai_api_key.txt — prima riga = API key OpenAI per Analisi
"""

import argparse
import csv
import difflib
import gzip
import io
import json
import os
import time
from datetime import datetime

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import requests

from store_api import (
    ASC, GPLAY,
    CACHE_ROOT, IOS_SALES_CACHE_DIR, IOS_API_RAW_CACHE_DIR,
    C_PRIMARY, C_ACCENT, C_SUCCESS, C_WARNING, C_NEUTRAL, C_LIGHT,
    get_quarters,
    get_asc_token,
    get_openai_api_key,
    fetch_ios_downloads_by_year,
    fetch_analysis,
    _app_folder_name,
    _csv_local_path,
    _ios_sales_local_path,
    _load_cached_payload,
    _get_google_access_token,
    _fetch_ios_extra_for_app,
    _fetch_android_publisher_extra_for_package,
    _fetch_android_reporting_extra_for_package,
    _resolve_vendor_numbers,
    _fmt, _safe_name,
)

# ═══════════════════════════════════════════════════════════
# CONFIGURAZIONE
# ═══════════════════════════════════════════════════════════

N_QUARTERS     = 4   # quarter da mostrare nella sezione quarterly
DEFAULT_MONTHS = 36  # mesi lifetime di default
IOS_MONTHLY_REPORT_MAX_MONTHS = 12  # ASC Sales MONTHLY disponibili solo su finestra recente
# Mesi Android da scaricare per il grafico annuale (storico multi-anno, es. dal 2022)
ANDROID_YEARLY_MONTHS = 60  # ~5 anni
# Anni da richiedere per i report iOS YEARLY (retroattività)
IOS_YEARLY_YEARS_BACK = 10


# ═══════════════════════════════════════════════════════════
# FETCH AUTONOMO DATI EXTRA
# ═══════════════════════════════════════════════════════════

def fetch_app_extra_data(apple_id, display_name, package, android_name=None):
    """
    Scarica e aggiorna la cache dei dati extra per questa app (iOS + Android + Analytics).
    Chiamato da main() prima della generazione PDF — rende genera_report_app.py autonomo.
    Delega alle funzioni atomiche di store_api.py (DRY).
    android_name: nome Android se diverso da display_name (es. "Cammini d'Italia" vs "Cammini di Italia")
    """
    and_name = android_name or display_name
    if apple_id:
        try:
            token = get_asc_token()
            _fetch_ios_extra_for_app(token, apple_id, display_name)
        except Exception as e:
            print(f"   extra iOS KO: {e}")

    if package:
        try:
            token_pub = _get_google_access_token(
                ["https://www.googleapis.com/auth/androidpublisher"]
            )
            _fetch_android_publisher_extra_for_package(token_pub, package, and_name)
        except Exception as e:
            print(f"   extra Android publisher KO: {e}")

        try:
            token_rep = _get_google_access_token(
                ["https://www.googleapis.com/auth/playdeveloperreporting"]
            )
            _fetch_android_reporting_extra_for_package(token_rep, package, and_name)
        except Exception as e:
            print(f"   extra Play Reporting KO: {e}")


# ═══════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════

MONTH_NAMES_IT = ["Gen", "Feb", "Mar", "Apr", "Mag", "Giu",
                  "Lug", "Ago", "Set", "Ott", "Nov", "Dic"]


def get_months_range(n_months):
    """Lista (year, month) degli ultimi n_months mesi, dal più vecchio al più recente."""
    now = datetime.now()
    months = []
    y, m = now.year, now.month
    for _ in range(n_months):
        months.append((y, m))
        m -= 1
        if m == 0:
            m, y = 12, y - 1
    return list(reversed(months))


def month_label(year, month, short=False):
    s = MONTH_NAMES_IT[month - 1]
    return s if short else f"{s} {year}"


def pct_change(new, old):
    if not old:
        return None
    return (new - old) / old * 100


def fmt_pct(pct):
    """Formatta percentuale per PDF (solo ASCII)."""
    if pct is None:
        return "–"
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.1f}%"


def _fig_to_buf(fig):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    return buf


# ═══════════════════════════════════════════════════════════
# APP DISCOVERY
# ═══════════════════════════════════════════════════════════

def find_app(query):
    """
    Cerca l'app nel data_cache.json per nome (case-insensitive, fuzzy match).
    Usa cross-matching bundle_id/package per trovare la controparte mancante.
    Returns: (apple_id | None, package | None, ios_entry, android_entry, display_name)
    """
    cache_path = os.path.join(CACHE_ROOT, "data_cache.json")
    if not os.path.exists(cache_path):
        print(f"Cache non trovata: {cache_path}\nEsegui prima genera_report.py")
        return None, None, None, None, None

    with open(cache_path) as f:
        data = json.load(f)

    ios_data     = data.get("ios", {})
    android_data = data.get("android", {})
    q = query.strip().lower()

    ios_idx = {v["name"].strip().lower(): (k, v) for k, v in ios_data.items()}
    and_idx = {v["name"].strip().lower(): (k, v) for k, v in android_data.items()}
    all_names = sorted(set(list(ios_idx) + list(and_idx)))

    def _resolve(name_key):
        ios_id, ios_e = ios_idx.get(name_key, (None, None))
        and_pkg, and_e = and_idx.get(name_key, (None, None))
        # Se solo iOS trovato, prova bundle_id = package per Android
        if ios_e and not and_e:
            bundle = ios_e.get("bundle_id", "")
            if bundle and bundle in android_data:
                and_e = android_data[bundle]
                and_pkg = bundle
        # Se solo Android trovato, prova package = bundle_id per iOS
        if and_e and not ios_e:
            pkg = and_pkg or ""
            for aid, ie in ios_data.items():
                if ie.get("bundle_id", "") == pkg:
                    ios_e = ie
                    ios_id = aid
                    break
        display = (ios_e or and_e)["name"]
        return ios_id, and_pkg, ios_e, and_e, display

    if q in ios_idx or q in and_idx:
        nk = q if q in ios_idx else q
        return _resolve(nk)

    matches = difflib.get_close_matches(q, all_names, n=5, cutoff=0.35)
    if not matches:
        print(f"\nApp '{query}' non trovata nella cache.")
        print("App disponibili:")
        for n in all_names:
            print(f"  - {n}")
        return None, None, None, None, None

    best = matches[0]
    print(f"   Fuzzy match: '{best}'")
    return _resolve(best)


# ═══════════════════════════════════════════════════════════
# FETCH DATI MENSILI iOS
# ═══════════════════════════════════════════════════════════

def fetch_monthly_ios(apple_id, token, vendor_numbers, months_range):
    """
    Legge i Sales Report mensili (da cache o API) e filtra per apple_id.
    Returns: {(year, month): count}
    """
    os.makedirs(IOS_SALES_CACHE_DIR, exist_ok=True)
    allowed = {
        str(x).strip().upper()
        for x in ASC.get("allowed_product_types", {"1", "1F", "1T"}) if str(x).strip()
    }
    now     = datetime.now()
    headers = {"Authorization": f"Bearer {token}"}
    base    = "https://api.appstoreconnect.apple.com/v1/salesReports"
    totals  = {}
    downloaded = cached = missing = 0
    vendors = _resolve_vendor_numbers(vendor_numbers)
    if not vendors:
        return {}
    include_vendor_in_cache = len(vendors) > 1

    for year, month in months_range:
        is_cur = (year == now.year and month == now.month)
        count = 0

        for vendor in vendors:
            local = _ios_sales_local_path(
                year, month,
                vendor_number=vendor,
                include_vendor=include_vendor_in_cache,
            )
            text = None

            if not is_cur and os.path.exists(local):
                try:
                    with open(local, "r", encoding="utf-8") as f:
                        text = f.read()
                    cached += 1
                except Exception:
                    text = None

            if text is None:
                r = requests.get(base, headers=headers, params={
                    "filter[frequency]":     "MONTHLY",
                    "filter[reportDate]":    f"{year}-{month:02d}",
                    "filter[reportType]":    "SALES",
                    "filter[reportSubType]": "SUMMARY",
                    "filter[vendorNumber]":  vendor,
                })
                if not r.ok or not r.content:
                    missing += 1
                    continue
                try:
                    text = gzip.decompress(r.content).decode("utf-8")
                except Exception:
                    missing += 1
                    continue
                if not is_cur:
                    with open(local, "w", encoding="utf-8") as f:
                        f.write(text)
                downloaded += 1
                time.sleep(0.2)

            for row in csv.DictReader(text.splitlines(), delimiter="\t"):
                if (row.get("Apple Identifier") or "").strip() != str(apple_id):
                    continue
                pt = (row.get("Product Type Identifier") or "").strip().upper()
                if allowed and pt not in allowed:
                    continue
                try:
                    count += int(row.get("Units", "0"))
                except ValueError:
                    pass
        if count > 0:
            totals[(year, month)] = count

    print(f"iOS: {downloaded} scaricati, {cached} da cache, {missing} non trovati, vendor={len(vendors)}")
    return totals


# ═══════════════════════════════════════════════════════════
# FETCH DATI MENSILI Android
# ═══════════════════════════════════════════════════════════

def fetch_monthly_android(package, app_name, months_range):
    """
    Legge i CSV GCS (da cache o bucket) per un package Android.
    Returns: {(year, month): count}
    """
    bucket_name = GPLAY.get("gcs_bucket", "").strip()
    if not bucket_name:
        return {}
    try:
        from google.cloud import storage as gcs
        from google.oauth2 import service_account
    except ImportError:
        print("Installa google-cloud-storage")
        return {}

    sa_creds = service_account.Credentials.from_service_account_file(
        GPLAY["credentials_file"],
        scopes=["https://www.googleapis.com/auth/devstorage.read_only"],
    )
    client = gcs.Client(credentials=sa_creds, project=sa_creds.project_id)
    bucket = client.bucket(bucket_name)

    metric_col    = (GPLAY.get("installs_metric") or "Daily User Installs").strip()
    fallback_cols = [c.strip() for c in (GPLAY.get("installs_metric_fallbacks") or [])
                     if isinstance(c, str) and c.strip()]
    now    = datetime.now()
    totals = {}
    downloaded = cached = missing = 0

    def _to_int(val):
        try:
            return int(str(val or "0").replace(",", "").strip())
        except (ValueError, AttributeError):
            return 0

    for year, month in months_range:
        local  = _csv_local_path(package, year, month, app_name)
        is_cur = (year == now.year and month == now.month)

        if not is_cur and os.path.exists(local):
            with open(local, "rb") as f:
                raw = f.read()
            cached += 1
        else:
            blob_path = f"stats/installs/installs_{package}_{year}{month:02d}_overview.csv"
            try:
                raw = bucket.blob(blob_path).download_as_bytes()
                if not is_cur:
                    os.makedirs(os.path.dirname(local), exist_ok=True)
                    with open(local, "wb") as f:
                        f.write(raw)
                downloaded += 1
            except Exception:
                missing += 1
                continue

        try:
            text = raw.decode("utf-16")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")

        month_value = 0
        for row in csv.DictReader(text.splitlines()):
            rv = row.get(metric_col)
            if rv in (None, ""):
                for c in fallback_cols:
                    rv = row.get(c)
                    if rv not in (None, ""):
                        break
            month_value += _to_int(rv)

        if month_value > 0:
            totals[(year, month)] = month_value

    print(f"Android: {downloaded} scaricati, {cached} da cache, {missing} non trovati")
    return totals


# ═══════════════════════════════════════════════════════════
# AGGREGAZIONE QUARTERLY
# ═══════════════════════════════════════════════════════════

def monthly_to_quarterly(monthly, quarters):
    """
    Aggrega {(year,month): count} per quarter label.
    Returns: {label: count}
    """
    month_to_q = {}
    for y, _, months, label in quarters:
        for m in months:
            month_to_q[(y, m)] = label
    result = {}
    for ym, v in monthly.items():
        lbl = month_to_q.get(ym)
        if lbl:
            result[lbl] = result.get(lbl, 0) + v
    return result


# ═══════════════════════════════════════════════════════════
# LOAD EXTRA CACHE DATA
# ═══════════════════════════════════════════════════════════

def load_extra_cache(app_name, apple_id=None, android_name=None):
    """
    Carica dati extra da cache per questa app.
    android_name: nome Android se diverso da app_name (per app con nomi diversi sui due store).
    Returns: dict con sezioni ios_appInfos, ios_appStoreVersions, ios_customerReviews,
             android_reviews, android_anomalies, ios_global_record
    """
    folder  = _app_folder_name(app_name)
    ios_dir = os.path.join(CACHE_ROOT, folder, "ios")
    and_dir = os.path.join(CACHE_ROOT, folder, "android")
    # Fallback: se la cartella android non esiste con il nome principale,
    # prova con il nome Android (utile quando iOS e Android hanno nomi diversi)
    if not os.path.exists(and_dir) and android_name and android_name != app_name:
        alt_and_dir = os.path.join(CACHE_ROOT, _app_folder_name(android_name), "android")
        if os.path.exists(alt_and_dir):
            and_dir = alt_and_dir
    extra   = {}

    def _load(path):
        p = _load_cached_payload(path, ttl_hours=999999)
        if p and isinstance(p, dict):
            return p.get("result", p)
        return None

    # Per-app iOS endpoints
    for name in ("appInfos", "appStoreVersions", "customerReviews",
                 "betaGroups", "betaAppLocalizations", "preReleaseVersions"):
        r = _load(os.path.join(ios_dir, f"{name}.json"))
        if r:
            extra[f"ios_{name}"] = r

    # Analytics Reports
    for key in ("APP_STORE_ENGAGEMENT", "APP_DOWNLOADS"):
        r = _load(os.path.join(ios_dir, f"analyticsReport_{key}.json"))
        if r:
            extra[f"ios_analytics_{key}"] = r

    # Per-app Android endpoints
    if os.path.exists(and_dir):
        for fn in sorted(os.listdir(and_dir)):
            if not fn.endswith(".json"):
                continue
            r = _load(os.path.join(and_dir, fn))
            if r:
                extra[f"android_{fn[:-5]}"] = r

    # Global iOS apps → cerca il record di questa app
    global_apps = _load(os.path.join(IOS_API_RAW_CACHE_DIR, "apps.json"))
    if global_apps and apple_id:
        for item in global_apps.get("data", []):
            if item.get("id") == str(apple_id):
                extra["ios_global_record"] = item
                break

    return extra


# ═══════════════════════════════════════════════════════════
# ANALISI (OpenAI)
# ═══════════════════════════════════════════════════════════

def _serialize_extra_cache_for_analysis(extra_cache, max_chars=28000):
    """Serializza tutto extra_cache in testo per il prompt di analisi; priorità a recensioni, anomalie, profilo."""
    if not extra_cache:
        return ""
    try:
        # Ordine: prima recensioni e anomalie (più utili per l'analisi), poi profilo/versioni, resto
        def _priority(k):
            klo = k.lower()
            if "review" in klo or "recension" in klo:
                return 0
            if "anomal" in klo:
                return 1
            if "appinfo" in klo or "global_record" in klo:
                return 2
            if "version" in klo or "analytics" in klo:
                return 3
            return 4
        ordered = dict(sorted(extra_cache.items(), key=lambda x: (_priority(x[0]), x[0])))

        def _sanitize(obj, depth=0):
            if depth > 10:
                return "<nested>"
            if isinstance(obj, dict):
                return {k: _sanitize(v, depth + 1) for k, v in obj.items()
                        if k not in ("fetched_at", "result")}
            if isinstance(obj, list):
                return [_sanitize(x, depth + 1) for x in obj[:80]]  # più elementi per liste (recensioni, ecc.)
            return obj

        out = json.dumps(_sanitize(ordered), indent=2, ensure_ascii=False, default=str)
        if len(out) > max_chars:
            out = out[:max_chars] + "\n... (dati troncati per lunghezza)"
        return out
    except Exception:
        return str(extra_cache)[:max_chars]


def _build_data_summary_for_analysis(app_name, ios_m, and_m, months_range, quarters,
                                    ios_yearly_app, and_by_year, extra_cache=None):
    """Costruisce un riepilogo con tutti i dati a disposizione per il prompt di analisi (download + extra)."""
    total_ios = sum(ios_m.values()) if ios_m else 0
    total_and = sum(and_m.values()) if and_m else 0
    total = total_ios + total_and
    ios_pct = (total_ios / total * 100) if total else 0
    and_pct = (total_and / total * 100) if total else 0

    now = datetime.now()
    ref_date_str = f"{now.day} {month_label(now.year, now.month)}"
    last_ym = months_range[-1] if months_range else (now.year, now.month)
    mese_corrente_parziale = (last_ym[0], last_ym[1]) == (now.year, now.month)

    lines = [
        "=== CONTESTO ===",
        f"Data di riferimento: {ref_date_str}.",
        "=== DOWNLOAD / INSTALLAZIONI ===",
        f"App: {app_name}",
        f"Periodo: {month_label(*months_range[0])} – {month_label(*months_range[-1])} ({len(months_range)} mesi).",
    ]
    if mese_corrente_parziale:
        lines.append(f"ATTENZIONE: il mese di {month_label(*last_ym)} è in corso (dati parziali). Non interpretarlo come trend né come 'calo' conclusivo.")
    lines.extend([
        f"Totale nel periodo: {_fmt(total)} (iOS: {_fmt(total_ios)}, {ios_pct:.0f}%; Android: {_fmt(total_and)}, {and_pct:.0f}%).",
        "",
        "Dettaglio mensile:",
    ])
    for ym in months_range:
        i = ios_m.get(ym, 0)
        a = and_m.get(ym, 0)
        t = i + a
        lines.append(f"  {month_label(*ym)}: iOS {_fmt(i)}, Android {_fmt(a)}, totale {_fmt(t)}")

    q_labels = [l for _, _, _, l in quarters]
    q_ios = monthly_to_quarterly(ios_m, quarters)
    q_and = monthly_to_quarterly(and_m, quarters)
    lines.append("")
    lines.append("Riepilogo per quarter:")
    for lbl in q_labels:
        iq = q_ios.get(lbl, 0)
        aq = q_and.get(lbl, 0)
        tq = iq + aq
        lines.append(f"  {lbl}: totale {_fmt(tq)} (iOS {_fmt(iq)}, Android {_fmt(aq)}).")

    if ios_yearly_app or and_by_year:
        years = sorted(set((ios_yearly_app or {}).keys()) | set((and_by_year or {}).keys()))
        lines.append("")
        lines.append("Riepilogo per anno:")
        for yr in years:
            iy = (ios_yearly_app or {}).get(yr, 0)
            ay = (and_by_year or {}).get(yr, 0)
            lines.append(f"  Anno {yr}: iOS {_fmt(iy)}, Android {_fmt(ay)}, totale {_fmt(iy + ay)}.")

    if extra_cache:
        lines.append("")
        lines.append("=== ALTRI DATI A DISPOSIZIONE (profilo app, versioni, recensioni, analytics, anomalie) ===")
        lines.append(_serialize_extra_cache_for_analysis(extra_cache))

    return "\n".join(lines)


def _escape_for_reportlab(text):
    """Escape caratteri per uso sicuro in ReportLab Paragraph (accetta HTML limitato)."""
    if not text:
        return ""
    s = str(text)
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return s.replace("\n\n", "<br/><br/>").replace("\n", "<br/>")


# ═══════════════════════════════════════════════════════════
# CHARTS
# ═══════════════════════════════════════════════════════════

def chart_monthly_bar(ios_m, and_m, months_range):
    """Bar chart mensile stacked iOS + Android."""
    labels = [month_label(y, m) for y, m in months_range]
    ios_v  = [ios_m.get(ym, 0) for ym in months_range]
    and_v  = [and_m.get(ym, 0) for ym in months_range]
    totals = [i + a for i, a in zip(ios_v, and_v)]
    max_t  = max(totals) if max(totals) > 0 else 1

    x = range(len(labels))
    fig, ax = plt.subplots(figsize=(14, 4))
    ax.set_facecolor("#FAFAFA"); fig.patch.set_facecolor("#FAFAFA")
    ax.bar(x, ios_v, label="iOS",     color="#1565C0", width=0.65)
    ax.bar(x, and_v, label="Android", color="#2E7D32", width=0.65, bottom=ios_v)

    # Etichetta totale sulle barre significative
    for i, t in enumerate(totals):
        if t > max_t * 0.12 and t > 0:
            ax.text(i, t + max_t * 0.01, _fmt(t),
                    ha="center", va="bottom", fontsize=6, fontweight="bold", color="#333333")

    step = max(1, len(labels) // 20)
    ax.set_xticks(list(x))
    ax.set_xticklabels([labels[i] if i % step == 0 else "" for i in range(len(labels))],
                       fontsize=7, rotation=45, ha="right")
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: _fmt(int(v))))
    ax.set_ylabel("Download / Installazioni", fontsize=8)
    ax.legend(fontsize=8, loc="upper left")
    ax.set_title("Download Mensili — iOS + Android", fontsize=11,
                 fontweight="bold", color=C_PRIMARY)
    ax.spines["top"].set_visible(False); ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_quarterly_grouped(q_ios, q_and, quarters):
    """Grouped bar chart per quarter: iOS e Android affiancati con totale annotato."""
    q_labels = [l for _, _, _, l in quarters]
    ios_v = [q_ios.get(l, 0) for l in q_labels]
    and_v = [q_and.get(l, 0) for l in q_labels]
    tot_v = [i + a for i, a in zip(ios_v, and_v)]
    max_v = max(tot_v) if max(tot_v) > 0 else 1

    x = range(len(q_labels))
    w = 0.35
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.set_facecolor("#FAFAFA"); fig.patch.set_facecolor("#FAFAFA")

    b1 = ax.bar([xi - w / 2 for xi in x], ios_v, width=w, label="iOS",     color="#1565C0")
    b2 = ax.bar([xi + w / 2 for xi in x], and_v, width=w, label="Android", color="#2E7D32")

    for bar in list(b1) + list(b2):
        h = bar.get_height()
        if h > 0:
            ax.text(bar.get_x() + bar.get_width() / 2, h + max_v * 0.015,
                    _fmt(int(h)), ha="center", va="bottom", fontsize=7, fontweight="bold")

    ax.set_xticks(list(x))
    ax.set_xticklabels(q_labels, fontsize=9)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: _fmt(int(v))))
    ax.set_ylabel("Download / Installazioni", fontsize=8)
    ax.legend(fontsize=8)
    ax.set_title("Download per Quarter — iOS vs Android", fontsize=11,
                 fontweight="bold", color=C_PRIMARY)
    ax.spines["top"].set_visible(False); ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_yearly_grouped(y_ios, y_and, years):
    """Grouped bar chart per anno: iOS e Android affiancati (anni comuni)."""
    ios_v = [y_ios.get(yr, 0) for yr in years]
    and_v = [y_and.get(yr, 0) for yr in years]
    tot_v = [i + a for i, a in zip(ios_v, and_v)]
    max_v = max(tot_v) if tot_v and max(tot_v) > 0 else 1

    x = range(len(years))
    w = 0.35
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.set_facecolor("#FAFAFA")
    fig.patch.set_facecolor("#FAFAFA")

    b1 = ax.bar([xi - w / 2 for xi in x], ios_v, width=w, label="iOS", color="#1565C0")
    b2 = ax.bar([xi + w / 2 for xi in x], and_v, width=w, label="Android", color="#2E7D32")

    for bar in list(b1) + list(b2):
        h = bar.get_height()
        if h > 0:
            ax.text(bar.get_x() + bar.get_width() / 2, h + max_v * 0.015,
                    _fmt(int(h)), ha="center", va="bottom", fontsize=7, fontweight="bold")

    ax.set_xticks(list(x))
    ax.set_xticklabels([str(yr) for yr in years], fontsize=9)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: _fmt(int(v))))
    ax.set_ylabel("Download / Installazioni", fontsize=8)
    ax.legend(fontsize=8)
    ax.set_title("Download aggregati per anno — iOS vs Android", fontsize=11,
                 fontweight="bold", color=C_PRIMARY)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_platform_donut(total_ios, total_and):
    """Donut chart split iOS / Android."""
    vals, clrs, lbls = [], [], []
    if total_ios > 0:
        vals.append(total_ios); clrs.append("#1565C0"); lbls.append("iOS")
    if total_and > 0:
        vals.append(total_and); clrs.append("#2E7D32"); lbls.append("Android")
    if not vals:
        vals, clrs, lbls = [1], [C_NEUTRAL], ["Nessun dato"]

    fig, ax = plt.subplots(figsize=(5, 4.5))
    fig.patch.set_facecolor("#FAFAFA")
    wedges, _, autotexts = ax.pie(
        vals, colors=clrs, autopct=lambda p: f"{p:.1f}%" if p > 3 else "",
        startangle=90, pctdistance=0.72,
        wedgeprops={"width": 0.52, "edgecolor": "white", "linewidth": 2},
    )
    for at in autotexts:
        at.set_fontsize(8); at.set_color("white"); at.set_fontweight("bold")
    ax.legend(wedges, [f"{l}: {_fmt(v)}" for l, v in zip(lbls, vals)],
              loc="lower center", fontsize=8, bbox_to_anchor=(0.5, -0.05), ncol=2)
    ax.set_title("Split iOS / Android (lifetime)", fontsize=10,
                 fontweight="bold", color=C_PRIMARY)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_mom_growth(ios_m, and_m, months_range):
    """Line chart variazione MoM% del totale mensile."""
    totals = [ios_m.get(ym, 0) + and_m.get(ym, 0) for ym in months_range]
    labels = []
    for y, m in months_range:
        if m == 1:
            labels.append(f"{MONTH_NAMES_IT[m-1]}\n{y}")
        else:
            labels.append(MONTH_NAMES_IT[m - 1])

    pcts = [None]
    for i in range(1, len(totals)):
        pcts.append(pct_change(totals[i], totals[i - 1]) if totals[i - 1] > 0 else None)

    fig, ax = plt.subplots(figsize=(14, 3.5))
    ax.set_facecolor("#FAFAFA"); fig.patch.set_facecolor("#FAFAFA")
    ax.axhline(0, color="#AAAAAA", linewidth=0.8, linestyle="--")

    x = list(range(len(months_range)))
    valid_x = [xi for xi, p in enumerate(pcts) if p is not None]
    valid_p = [p for p in pcts if p is not None]

    if valid_x:
        seg_colors = ["#2E7D32" if p >= 0 else "#C62828" for p in valid_p]
        for i in range(len(valid_x) - 1):
            ax.plot(valid_x[i:i + 2], valid_p[i:i + 2],
                    color=seg_colors[i], linewidth=1.8)
        ax.scatter(valid_x, valid_p, color=seg_colors, s=22, zorder=5)

    step = max(1, len(labels) // 20)
    ax.set_xticks(x)
    ax.set_xticklabels([labels[i] if i % step == 0 else "" for i in range(len(labels))],
                       fontsize=6, rotation=45, ha="right")
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:+.0f}%"))
    ax.set_ylabel("Variazione MoM%", fontsize=8)
    ax.set_title("Variazione Mensile (MoM%) — Download Totali",
                 fontsize=11, fontweight="bold", color=C_PRIMARY)
    ax.spines["top"].set_visible(False); ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_cumulative(ios_m, and_m, months_range):
    """Area chart cumulativa: iOS + Android stacked."""
    ios_v = [ios_m.get(ym, 0) for ym in months_range]
    and_v = [and_m.get(ym, 0) for ym in months_range]
    labels = [month_label(y, m) for y, m in months_range]

    cum_i = cum_a = 0
    ci_list = []
    ca_list = []
    for iv, av in zip(ios_v, and_v):
        cum_i += iv; cum_a += av
        ci_list.append(cum_i); ca_list.append(cum_a)
    cum_tot = [i + a for i, a in zip(ci_list, ca_list)]

    x = range(len(labels))
    fig, ax = plt.subplots(figsize=(14, 3.5))
    ax.set_facecolor("#FAFAFA"); fig.patch.set_facecolor("#FAFAFA")
    ax.fill_between(x, 0,        ci_list,  alpha=0.30, color="#1565C0", label="iOS")
    ax.fill_between(x, ci_list,  cum_tot,  alpha=0.30, color="#2E7D32", label="Android")
    ax.plot(x, cum_tot, color=C_PRIMARY, linewidth=2.0, label="Totale")

    step = max(1, len(labels) // 20)
    ax.set_xticks(list(x))
    ax.set_xticklabels([labels[i] if i % step == 0 else "" for i in range(len(labels))],
                       fontsize=7, rotation=45, ha="right")
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: _fmt(int(v))))
    ax.set_ylabel("Download Cumulativi", fontsize=8)
    ax.legend(fontsize=8, loc="upper left")
    ax.set_title("Crescita Cumulativa Download", fontsize=11,
                 fontweight="bold", color=C_PRIMARY)
    ax.spines["top"].set_visible(False); ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_yoy_bars(ios_m, and_m):
    """Grouped bar chart anno su anno."""
    year_ios = {}
    year_and = {}
    for (y, m), v in ios_m.items():
        year_ios[y] = year_ios.get(y, 0) + v
    for (y, m), v in and_m.items():
        year_and[y] = year_and.get(y, 0) + v
    years = sorted(set(list(year_ios) + list(year_and)))
    if len(years) < 2:
        return None

    ios_v = [year_ios.get(yr, 0) for yr in years]
    and_v = [year_and.get(yr, 0) for yr in years]
    max_v = max(i + a for i, a in zip(ios_v, and_v)) or 1

    x = range(len(years))
    w = 0.35
    fig, ax = plt.subplots(figsize=(8, 3.5))
    ax.set_facecolor("#FAFAFA"); fig.patch.set_facecolor("#FAFAFA")
    b1 = ax.bar([xi - w / 2 for xi in x], ios_v, width=w, label="iOS",     color="#1565C0")
    b2 = ax.bar([xi + w / 2 for xi in x], and_v, width=w, label="Android", color="#2E7D32")
    for bar in list(b1) + list(b2):
        h = bar.get_height()
        if h > max_v * 0.05:
            ax.text(bar.get_x() + bar.get_width() / 2, h + max_v * 0.01,
                    _fmt(int(h)), ha="center", va="bottom", fontsize=7, fontweight="bold")
    ax.set_xticks(list(x))
    ax.set_xticklabels([str(y) for y in years], fontsize=9)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: _fmt(int(v))))
    ax.legend(fontsize=8)
    ax.set_title("Download per Anno (YoY)", fontsize=11, fontweight="bold", color=C_PRIMARY)
    ax.spines["top"].set_visible(False); ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_ratings(ios_rev_data, and_rev_data):
    """Bar chart distribuzione rating 1-5 stelle, iOS e Android affiancati."""
    ios_counts = {i: 0 for i in range(1, 6)}
    and_counts = {i: 0 for i in range(1, 6)}

    for rev in (ios_rev_data or []):
        r = (rev.get("attributes") or {}).get("rating", 0)
        if 1 <= r <= 5:
            ios_counts[r] += 1

    for rev in (and_rev_data or []):
        comments = rev.get("comments") or []
        if comments:
            r = (comments[0].get("userComment") or {}).get("starRating", 0)
            if 1 <= r <= 5:
                and_counts[r] += 1

    has_ios = sum(ios_counts.values()) > 0
    has_and = sum(and_counts.values()) > 0
    if not has_ios and not has_and:
        return None

    stars = [1, 2, 3, 4, 5]
    x     = list(range(5))
    w     = 0.35
    fig, ax = plt.subplots(figsize=(7, 3))
    ax.set_facecolor("#FAFAFA"); fig.patch.set_facecolor("#FAFAFA")

    if has_ios and has_and:
        ax.bar([xi - w / 2 for xi in x], [ios_counts[s] for s in stars],
               width=w, label="iOS",     color="#1565C0")
        ax.bar([xi + w / 2 for xi in x], [and_counts[s] for s in stars],
               width=w, label="Android", color="#2E7D32")
        ax.legend(fontsize=8)
    elif has_ios:
        ax.bar(x, [ios_counts[s] for s in stars], width=0.6, color="#1565C0")
    else:
        ax.bar(x, [and_counts[s] for s in stars], width=0.6, color="#2E7D32")

    ax.set_xticks(x)
    ax.set_xticklabels([f"{s} stelle" for s in stars], fontsize=8)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: str(int(v))))
    ax.set_ylabel("Numero recensioni", fontsize=8)
    ax.set_title("Distribuzione Rating Recensioni", fontsize=11,
                 fontweight="bold", color=C_PRIMARY)
    ax.spines["top"].set_visible(False); ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


def _parse_analytics_num(val):
    """Converte stringa numerica analytics in float (gestisce virgola decimale e vuoti)."""
    try:
        return float(str(val).replace(",", ".").strip())
    except (ValueError, TypeError):
        return 0.0


def chart_analytics_funnel(engagement_data):
    """
    Line chart mensile: Impressioni, Visite Pagina Prodotto, Download (iOS).
    Asse secondario per Conversion Rate %.
    """
    rows = (engagement_data or {}).get("rows", [])
    if not rows:
        return None

    # Individua le colonne (i nomi esatti variano per locale)
    col_map = {}
    for col in (engagement_data or {}).get("columns", []):
        cl = col.lower()
        if "impression" in cl and "unique" not in cl:
            col_map.setdefault("impressions", col)
        elif "product page view" in cl and "unique" not in cl:
            col_map.setdefault("page_views", col)
        elif "app unit" in cl or "units" == cl:
            col_map.setdefault("units", col)
        elif "conversion" in cl:
            col_map.setdefault("conversion", col)
        elif col.lower() in ("date", "data"):
            col_map.setdefault("date", col)

    if not col_map.get("impressions") and not col_map.get("units"):
        return None

    # Aggrega per mese (le righe possono essere giornaliere o già mensili)
    from collections import defaultdict
    by_month = defaultdict(lambda: {"impressions": 0.0, "page_views": 0.0,
                                    "units": 0.0, "conversion_sum": 0.0, "n": 0})
    date_col = col_map.get("date", "Date")
    for row in rows:
        raw_date = str(row.get(date_col, ""))
        month_key = raw_date[:7]  # "YYYY-MM"
        if not month_key or len(month_key) < 7:
            continue
        bm = by_month[month_key]
        bm["impressions"]    += _parse_analytics_num(row.get(col_map.get("impressions", ""), 0))
        bm["page_views"]     += _parse_analytics_num(row.get(col_map.get("page_views", ""), 0))
        bm["units"]          += _parse_analytics_num(row.get(col_map.get("units", ""), 0))
        if col_map.get("conversion"):
            bm["conversion_sum"] += _parse_analytics_num(row.get(col_map["conversion"], 0))
            bm["n"] += 1

    if not by_month:
        return None

    months = sorted(by_month.keys())[-24:]
    labels      = [f"{m[5:]}/{m[2:4]}" for m in months]
    impressions = [by_month[m]["impressions"] for m in months]
    page_views  = [by_month[m]["page_views"] for m in months]
    units       = [by_month[m]["units"] for m in months]
    conv_rate   = [
        (by_month[m]["conversion_sum"] / by_month[m]["n"] * 100) if by_month[m]["n"] > 0
        else (units[i] / impressions[i] * 100 if impressions[i] > 0 else 0)
        for i, m in enumerate(months)
    ]

    fig, ax1 = plt.subplots(figsize=(13, 4))
    ax1.set_facecolor("#FAFAFA"); fig.patch.set_facecolor("#FAFAFA")

    x = range(len(months))
    ax1.plot(x, impressions, color="#90CAF9", marker="o", markersize=3,
             linewidth=1.5, label="Impressioni")
    ax1.plot(x, page_views,  color="#1565C0", marker="o", markersize=3,
             linewidth=1.5, label="Visite pagina prodotto")
    ax1.bar(x, units, color="#E3F2FD", width=0.6, label="Download (iOS)", zorder=2)
    ax1.set_xticks(list(x))
    ax1.set_xticklabels(labels, rotation=45, ha="right", fontsize=7)
    ax1.yaxis.set_major_formatter(mticker.FuncFormatter(
        lambda v, _: f"{int(v):,}".replace(",", ".")))
    ax1.set_ylabel("Volume", fontsize=8)
    ax1.spines["top"].set_visible(False)

    has_conv = any(v > 0 for v in conv_rate)
    if has_conv:
        ax2 = ax1.twinx()
        ax2.plot(x, conv_rate, color="#E65100", linestyle="--", linewidth=1.5,
                 marker="s", markersize=3, label="Conversion rate %")
        ax2.set_ylabel("Conversion rate %", fontsize=8, color="#E65100")
        ax2.tick_params(axis="y", labelcolor="#E65100", labelsize=7)
        ax2.spines["top"].set_visible(False)
        lines2, labels2 = ax2.get_legend_handles_labels()
    else:
        lines2, labels2 = [], []

    lines1, labels1 = ax1.get_legend_handles_labels()
    ax1.legend(lines1 + lines2, labels1 + labels2, fontsize=7,
               loc="upper left", framealpha=0.7)
    ax1.set_title("App Store Analytics — Impressioni, Visite Pagina, Download", fontsize=11,
                  fontweight="bold", color=C_PRIMARY)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_traffic_sources(discovery_data):
    """Bar chart orizzontale delle sorgenti di traffico (APP_STORE_DISCOVERY)."""
    rows = (discovery_data or {}).get("rows", [])
    if not rows:
        return None

    columns = (discovery_data or {}).get("columns", [])
    src_col  = next((c for c in columns if "source" in c.lower()), None)
    unit_col = next((c for c in columns
                     if "app unit" in c.lower() or c.lower() == "units"), None)
    imp_col  = next((c for c in columns
                     if "impression" in c.lower() and "unique" not in c.lower()), None)
    if not src_col:
        return None
    val_col = unit_col or imp_col
    if not val_col:
        return None

    from collections import defaultdict
    by_src = defaultdict(float)
    for row in rows:
        src = str(row.get(src_col, "")).strip()
        if not src:
            continue
        by_src[src] += _parse_analytics_num(row.get(val_col, 0))

    if not by_src:
        return None

    # Top 8 sorgenti
    sorted_src = sorted(by_src.items(), key=lambda x: x[1], reverse=True)[:8]
    labels = [s[0] for s in sorted_src]
    values = [s[1] for s in sorted_src]
    total  = sum(values) or 1

    fig, ax = plt.subplots(figsize=(9, max(3, len(labels) * 0.5 + 1)))
    ax.set_facecolor("#FAFAFA"); fig.patch.set_facecolor("#FAFAFA")

    colors_list = ["#1565C0", "#1976D2", "#1E88E5", "#2196F3",
                   "#42A5F5", "#64B5F6", "#90CAF9", "#BBDEFB"]
    bars = ax.barh(range(len(labels)), values,
                   color=colors_list[:len(labels)], height=0.6)
    ax.set_yticks(range(len(labels)))
    ax.set_yticklabels(labels, fontsize=8)
    ax.invert_yaxis()
    ax.xaxis.set_major_formatter(mticker.FuncFormatter(
        lambda v, _: f"{int(v):,}".replace(",", ".")))
    ax.set_xlabel("Download (iOS)" if unit_col else "Impressioni", fontsize=8)

    for i, (bar, val) in enumerate(zip(bars, values)):
        pct = val / total * 100
        ax.text(bar.get_width() * 1.01, bar.get_y() + bar.get_height() / 2,
                f"{pct:.1f}%", va="center", fontsize=7, color="#333")

    ax.spines["top"].set_visible(False); ax.spines["right"].set_visible(False)
    ax.set_title("Sorgenti di Traffico App Store (iOS)", fontsize=11,
                 fontweight="bold", color=C_PRIMARY)
    plt.tight_layout()
    return _fig_to_buf(fig)


# ═══════════════════════════════════════════════════════════
# PDF GENERATION
# ═══════════════════════════════════════════════════════════

def genera_pdf_app(app_name, apple_id, package,
                   ios_m, and_m, months_range, quarters,
                   ios_yearly=None, and_by_year_android=None, analysis=None,
                   extra_cache=None, output_path=None):

    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Table,
                                     TableStyle, PageBreak, HRFlowable)
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.platypus import Image as RLImage

    W, H     = A4
    now      = datetime.now()
    q_labels = [l for _, _, _, l in quarters]
    cur_lbl  = q_labels[0] if q_labels else ""

    # ── Stili ─────────────────────────────────────────────
    def S(name, **kw):
        return ParagraphStyle(name, **kw)

    title_s  = S("T",   fontSize=26, leading=32, textColor=colors.white,
                         alignment=TA_CENTER, fontName="Helvetica-Bold")
    sub_s    = S("Sub", fontSize=11, leading=14, textColor=colors.HexColor("#B0C4DE"),
                         alignment=TA_CENTER)
    h1_s     = S("H1",  fontSize=16, leading=20, textColor=colors.HexColor(C_PRIMARY),
                         spaceBefore=14, spaceAfter=6, fontName="Helvetica-Bold")
    h2_s     = S("H2",  fontSize=11, leading=14, textColor=colors.HexColor(C_PRIMARY),
                         spaceBefore=8, spaceAfter=4, fontName="Helvetica-Bold")
    body_s   = S("Bo",  fontSize=9, leading=13, textColor=colors.HexColor("#333333"))
    note_s   = S("No",  fontSize=7, leading=10, textColor=colors.HexColor("#777777"),
                         fontName="Helvetica-Oblique")
    kpi_n    = S("KN",  fontSize=19, leading=23, textColor=colors.white,
                         alignment=TA_CENTER, fontName="Helvetica-Bold")
    kpi_l    = S("KL",  fontSize=7, leading=9, textColor=colors.HexColor("#B0C4DE"),
                         alignment=TA_CENTER)
    th_s     = S("TH",  fontSize=7, textColor=colors.white,
                         fontName="Helvetica-Bold", alignment=TA_CENTER)
    td_s     = S("TD",  fontSize=7, alignment=TA_CENTER)
    td_l     = S("TDL", fontSize=7, alignment=TA_LEFT)
    td_g     = S("TDG", fontSize=7, alignment=TA_CENTER,
                         textColor=colors.HexColor("#2E7D32"), fontName="Helvetica-Bold")
    td_r     = S("TDR", fontSize=7, alignment=TA_CENTER,
                         textColor=colors.HexColor("#C62828"), fontName="Helvetica-Bold")
    lbl_ios  = S("LI",  fontSize=8, textColor=colors.white,
                         fontName="Helvetica-Bold", alignment=TA_CENTER)
    lbl_and  = S("LA",  fontSize=8, textColor=colors.white,
                         fontName="Helvetica-Bold", alignment=TA_CENTER)
    lbl_both = S("LB",  fontSize=8, textColor=colors.white,
                         fontName="Helvetica-Bold", alignment=TA_CENTER)

    # ── Header / Footer ───────────────────────────────────
    def _hf(canvas, doc):
        canvas.saveState()
        if doc.page > 1:
            canvas.setFillColor(colors.HexColor(C_PRIMARY))
            canvas.rect(0, H - 1.1 * cm, W, 1.1 * cm, fill=1, stroke=0)
            canvas.setFillColor(colors.white)
            canvas.setFont("Helvetica-Bold", 8)
            canvas.drawString(1.5 * cm, H - 0.75 * cm, f"WEBMAPP — {app_name}")
            canvas.setFont("Helvetica", 7)
            canvas.drawRightString(W - 1.5 * cm, H - 0.75 * cm,
                                   f"{cur_lbl} | Documento Riservato")
            canvas.setFillColor(colors.HexColor(C_LIGHT))
            canvas.rect(0, 0, W, 0.9 * cm, fill=1, stroke=0)
            canvas.setFillColor(colors.HexColor(C_NEUTRAL))
            canvas.setFont("Helvetica", 7)
            canvas.drawString(1.5 * cm, 0.32 * cm,
                              f"Generato il {now.strftime('%d/%m/%Y %H:%M')}")
            canvas.drawRightString(W - 1.5 * cm, 0.32 * cm, f"Pagina {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(
        output_path, pagesize=A4,
        leftMargin=1.5 * cm, rightMargin=1.5 * cm,
        topMargin=2.5 * cm, bottomMargin=1.8 * cm,
        onFirstPage=lambda c, d: None,
        onLaterPages=_hf,
    )
    story = []

    # ════════════════════════════════════════════════════════
    # PAG 1: COVER
    # ════════════════════════════════════════════════════════
    story.append(Spacer(1, 2 * cm))

    cover_data = [
        [Paragraph("Webmapp", sub_s)],
        [Paragraph(app_name, title_s)],
        [Paragraph("Per-App Download Report", sub_s)],
        [Paragraph(f"{cur_lbl}  |  Generato il {now.strftime('%d/%m/%Y %H:%M')}", sub_s)],
    ]
    cover_tbl = Table(cover_data, colWidths=[17 * cm])
    cover_tbl.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), colors.HexColor(C_PRIMARY)),
        ("TOPPADDING",    (0, 0), (-1, -1), 10),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
        ("LEFTPADDING",   (0, 0), (-1, -1), 24),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 24),
    ]))
    story.append(cover_tbl)
    story.append(Spacer(1, 0.5 * cm))
    story.append(HRFlowable(width="60%", thickness=2,
                             color=colors.HexColor(C_ACCENT), hAlign="CENTER"))
    story.append(Spacer(1, 0.4 * cm))

    # Badge piattaforme
    has_ios = apple_id is not None
    has_and = package is not None
    if has_ios and has_and:
        plat_text = "iOS + Android"
        badge_data = [[Paragraph("iOS", lbl_ios), Paragraph("Android", lbl_and)]]
        badge_cols = [3.5 * cm, 3.5 * cm]
        badge_style = [
            ("BACKGROUND",    (0, 0), (0, 0), colors.HexColor("#1565C0")),
            ("BACKGROUND",    (1, 0), (1, 0), colors.HexColor("#2E7D32")),
        ]
    elif has_ios:
        plat_text = "iOS"
        badge_data = [[Paragraph("iOS", lbl_ios)]]
        badge_cols = [4 * cm]
        badge_style = [("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#1565C0"))]
    else:
        plat_text = "Android"
        badge_data = [[Paragraph("Android", lbl_and)]]
        badge_cols = [4 * cm]
        badge_style = [("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#2E7D32"))]

    badge_style += [
        ("TOPPADDING",    (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING",   (0, 0), (-1, -1), 12),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 12),
        ("ALIGN",         (0, 0), (-1, -1), "CENTER"),
    ]
    btbl = Table(badge_data, colWidths=badge_cols, hAlign="CENTER")
    btbl.setStyle(TableStyle(badge_style))
    story.append(btbl)
    story.append(Spacer(1, 0.4 * cm))

    # IDs
    global_rec = extra_cache.get("ios_global_record", {})
    bundle_id  = global_rec.get("attributes", {}).get("bundleId") or \
                 (extra_cache.get("ios_appInfos") or {}).get("bundleId", "")
    id_rows = []
    if apple_id:
        id_rows.append([Paragraph("<b>Apple ID:</b>", body_s),
                        Paragraph(str(apple_id), body_s),
                        Paragraph("<b>Bundle ID:</b>", body_s),
                        Paragraph(bundle_id or "–", body_s)])
    if package:
        id_rows.append([Paragraph("<b>Package:</b>", body_s),
                        Paragraph(package, body_s),
                        Paragraph("", body_s), Paragraph("", body_s)])
    if id_rows:
        id_tbl = Table(id_rows, colWidths=[2.5 * cm, 5 * cm, 2.5 * cm, 7 * cm])
        id_tbl.setStyle(TableStyle([
            ("BACKGROUND",    (0, 0), (-1, -1), colors.HexColor("#EEF2F7")),
            ("TOPPADDING",    (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING",   (0, 0), (-1, -1), 8),
            ("RIGHTPADDING",  (0, 0), (-1, -1), 8),
            ("GRID",          (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
        ]))
        story.append(id_tbl)
        story.append(Spacer(1, 0.4 * cm))

    # ── KPI ────────────────────────────────────────────────
    total_ios = sum(ios_m.values())
    total_and = sum(and_m.values())
    total_all = total_ios + total_and

    last_12    = months_range[-12:] if len(months_range) >= 12 else months_range
    ly_tot     = sum(ios_m.get(ym, 0) + and_m.get(ym, 0) for ym in last_12)

    cur_q_ym   = [(y, m) for y, _, ms, _ in quarters[:1] for m in ms]
    cur_q_tot  = sum(ios_m.get(ym, 0) + and_m.get(ym, 0) for ym in cur_q_ym)

    prev_q_ym  = [(y, m) for y, _, ms, _ in quarters[1:2] for m in ms]
    prev_q_tot = sum(ios_m.get(ym, 0) + and_m.get(ym, 0) for ym in prev_q_ym)
    qoq        = pct_change(cur_q_tot, prev_q_tot)
    qoq_str    = fmt_pct(qoq)

    ios_share  = f"{total_ios / total_all * 100:.0f}% iOS" if total_all else "–"

    kpi_data = [[
        Paragraph(_fmt(total_all),  kpi_n),
        Paragraph(_fmt(ly_tot),     kpi_n),
        Paragraph(_fmt(cur_q_tot),  kpi_n),
        Paragraph(qoq_str,          kpi_n),
    ], [
        Paragraph(f"Lifetime<br/>({len(months_range)} mesi)", kpi_l),
        Paragraph("Ultimi 12 mesi", kpi_l),
        Paragraph(f"Trimestre corrente<br/>({cur_lbl})", kpi_l),
        Paragraph("QoQ% vs trimestre prec.", kpi_l),
    ]]
    kpi_tbl = Table(kpi_data, colWidths=[4.1 * cm] * 4)
    kpi_tbl.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), colors.HexColor("#243B55")),
        ("TOPPADDING",    (0, 0), (-1, -1), 10),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
        ("LEFTPADDING",   (0, 0), (-1, -1), 4),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 4),
        ("ALIGN",         (0, 0), (-1, -1), "CENTER"),
        ("LINEAFTER",     (0, 0), (2, -1),  0.5, colors.HexColor("#3A5070")),
    ]))
    story.append(kpi_tbl)
    story.append(Spacer(1, 0.4 * cm))

    # Summary strip
    sum_data = [[
        Paragraph(f"<b>Piattaforma:</b> {plat_text}", body_s),
        Paragraph(f"<b>Periodo:</b> {month_label(*months_range[0])} – "
                  f"{month_label(*months_range[-1])}", body_s),
        Paragraph(f"<b>iOS:</b> {_fmt(total_ios)} ({ios_share})", body_s),
        Paragraph(f"<b>Android:</b> {_fmt(total_and)}", body_s),
    ]]
    sum_tbl = Table(sum_data, colWidths=[4.1 * cm] * 4)
    sum_tbl.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), colors.HexColor("#EEF2F7")),
        ("TOPPADDING",    (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING",   (0, 0), (-1, -1), 8),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 8),
        ("GRID",          (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
    ]))
    story.append(sum_tbl)

    # ── Avvisi qualità dati ────────────────────────────────
    warn_s = S("WN", fontSize=8, leading=11,
                textColor=colors.HexColor("#7B3F00"),
                backColor=colors.HexColor("#FFF3E0"),
                fontName="Helvetica-Bold",
                spaceBefore=4, spaceAfter=0,
                leftIndent=6, rightIndent=6)

    n_req      = len(months_range)
    n_ios_avail = len(ios_m)
    n_and_avail = len(and_m)
    warnings   = []

    if has_ios and n_ios_avail < n_req * 0.7:
        first_ios = min(ios_m) if ios_m else None
        avail_str = (f"dal {month_label(*first_ios)}" if first_ios
                     else "nessun mese disponibile")
        warnings.append(
            f"ATTENZIONE — Dati iOS incompleti: {n_ios_avail} mesi disponibili su {n_req} "
            f"richiesti ({avail_str}). Il totale Lifetime iOS potrebbe essere sottostimato."
        )
    if has_and and n_and_avail < n_req * 0.7:
        first_and = min(and_m) if and_m else None
        avail_str = (f"dal {month_label(*first_and)}" if first_and
                     else "nessun mese disponibile")
        warnings.append(
            f"ATTENZIONE — Dati Android incompleti: {n_and_avail} mesi disponibili su {n_req} "
            f"richiesti ({avail_str}). Il totale Lifetime Android potrebbe essere sottostimato."
        )

    if warnings:
        story.append(Spacer(1, 0.2 * cm))
        for w in warnings:
            story.append(Paragraph(w, warn_s))
            story.append(Spacer(1, 0.05 * cm))

    story.append(PageBreak())

    # ════════════════════════════════════════════════════════
    # PAG 2: DOWNLOAD NEL TEMPO + QUARTERLY TABLE
    # ════════════════════════════════════════════════════════
    story.append(Paragraph("Download nel Tempo", h1_s))
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor(C_ACCENT)))
    story.append(Spacer(1, 0.3 * cm))

    story.append(RLImage(chart_monthly_bar(ios_m, and_m, months_range),
                          width=17 * cm, height=5 * cm))
    story.append(Spacer(1, 0.5 * cm))

    # Quarterly table
    story.append(Paragraph("Riepilogo per Quarter — ultimi 4", h2_s))
    q_ios = monthly_to_quarterly(ios_m, quarters)
    q_and = monthly_to_quarterly(and_m, quarters)

    def _pct_style(v):
        return td_g if (v or 0) >= 0 else td_r

    q_hdr  = [Paragraph(h, th_s) for h in
               ["Quarter", "iOS", "Android", "Totale", "iOS %", "And %", "QoQ%"]]
    q_rows = [q_hdr]
    for i, (_, _, _, lbl) in enumerate(quarters):
        ios_q = q_ios.get(lbl, 0)
        and_q = q_and.get(lbl, 0)
        tot_q = ios_q + and_q
        ios_p = f"{ios_q / tot_q * 100:.0f}%" if tot_q else "–"
        and_p = f"{and_q / tot_q * 100:.0f}%" if tot_q else "–"
        if i + 1 < len(quarters):
            prev_l   = quarters[i + 1][3]
            prev_tot = q_ios.get(prev_l, 0) + q_and.get(prev_l, 0)
            qoq_v    = pct_change(tot_q, prev_tot)
            qoq_cell = fmt_pct(qoq_v)
            qoq_sty  = _pct_style(qoq_v)
        else:
            qoq_cell, qoq_sty = "–", td_s
        q_rows.append([
            Paragraph(lbl,           td_s),
            Paragraph(_fmt(ios_q),   td_s),
            Paragraph(_fmt(and_q),   td_s),
            Paragraph(_fmt(tot_q),   td_s),
            Paragraph(ios_p,         td_s),
            Paragraph(and_p,         td_s),
            Paragraph(qoq_cell,      qoq_sty),
        ])

    q_tbl = Table(q_rows, colWidths=[3*cm, 2.5*cm, 2.5*cm, 2.5*cm, 2*cm, 2*cm, 2.5*cm])
    q_style = [
        ("BACKGROUND",    (0, 0), (-1, 0),  colors.HexColor(C_PRIMARY)),
        ("TEXTCOLOR",     (0, 0), (-1, 0),  colors.white),
        ("GRID",          (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
        ("TOPPADDING",    (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING",   (0, 0), (-1, -1), 6),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 6),
        ("ALIGN",         (0, 0), (-1, -1), "CENTER"),
        ("VALIGN",        (0, 0), (-1, -1), "MIDDLE"),
    ]
    for i in range(1, len(q_rows)):
        q_style.append(("BACKGROUND", (0, i), (-1, i),
                         colors.HexColor("#F5F7FA" if i % 2 == 1 else "#FFFFFF")))
    q_tbl.setStyle(TableStyle(q_style))
    story.append(q_tbl)
    story.append(Spacer(1, 0.5 * cm))

    # Grafico annuale (iOS da API YEARLY, Android da storico multi-anno; tutti gli anni con almeno un dato)
    story.append(Paragraph("Download aggregati per anno", h2_s))
    ios_yearly_app = (ios_yearly or {}).get(str(apple_id), {}) if apple_id else {}
    # Android: usa storico multi-anno se passato, altrimenti solo aggregazione dai 12 mesi del report
    if and_by_year_android is not None:
        and_by_year = dict(and_by_year_android)
    else:
        and_by_year = {}
        for (y, m), v in (and_m or {}).items():
            and_by_year[y] = and_by_year.get(y, 0) + v
    # Anno corrente: allinea il totale al grafico mensile (somma dei mesi in months_range) così i totali coincidono
    cur_year = now.year
    if (and_m or {}) and months_range:
        sum_cur_year_from_monthly = sum(and_m.get(ym, 0) for ym in months_range if ym[0] == cur_year)
        if sum_cur_year_from_monthly != and_by_year.get(cur_year, 0):
            and_by_year[cur_year] = sum_cur_year_from_monthly
    # Stessa logica iOS anno corrente: usa somma da ios_m se disponibile, così coincide con grafico mensile
    if (ios_m or {}) and months_range:
        sum_ios_cur_year = sum(ios_m.get(ym, 0) for ym in months_range if ym[0] == cur_year)
        if sum_ios_cur_year != ios_yearly_app.get(cur_year, 0):
            ios_yearly_app = dict(ios_yearly_app)
            ios_yearly_app[cur_year] = sum_ios_cur_year
    # Unione anni: mostra tutti gli anni per cui c'è almeno un dato (iOS o Android)
    years_all = sorted(set(ios_yearly_app.keys()) | set(and_by_year.keys()))

    if len(years_all) >= 1:
        buf_yearly = chart_yearly_grouped(ios_yearly_app, and_by_year, years_all)
        story.append(RLImage(buf_yearly, width=14 * cm, height=5 * cm))
        y_hdr = [Paragraph(h, th_s) for h in ["Anno", "iOS", "Android", "Totale"]]
        y_rows = [y_hdr]
        for yr in years_all:
            iy = ios_yearly_app.get(yr, 0)
            ay = and_by_year.get(yr, 0)
            y_rows.append([
                Paragraph(str(yr), td_s),
                Paragraph(_fmt(iy), td_s),
                Paragraph(_fmt(ay), td_s),
                Paragraph(_fmt(iy + ay), td_s),
            ])
        y_tbl = Table(y_rows, colWidths=[3*cm, 3.5*cm, 3.5*cm, 3.5*cm])
        y_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(C_PRIMARY)),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ] + [("BACKGROUND", (0, i), (-1, i), colors.HexColor("#F5F7FA" if i % 2 == 1 else "#FFFFFF")) for i in range(1, len(y_rows))]))
        story.append(Spacer(1, 0.3 * cm))
        story.append(y_tbl)
    else:
        story.append(Paragraph(
            "Nessun dato annuale disponibile (iOS da API YEARLY, Android da aggregazione mensile).",
            note_s))

    story.append(PageBreak())

    # ════════════════════════════════════════════════════════
    # PAG 3: PLATFORM ANALYSIS + YOY
    # ════════════════════════════════════════════════════════
    story.append(Paragraph("Analisi per Piattaforma", h1_s))
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor(C_ACCENT)))
    story.append(Spacer(1, 0.3 * cm))

    row = [[RLImage(chart_quarterly_grouped(q_ios, q_and, quarters), width=9.5*cm, height=5*cm),
            RLImage(chart_platform_donut(total_ios, total_and),       width=7*cm,   height=5*cm)]]
    split_tbl = Table(row, colWidths=[10 * cm, 7.5 * cm])
    split_tbl.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"),
                                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story.append(split_tbl)
    story.append(Spacer(1, 0.5 * cm))

    # YoY table (se ≥ 2 anni di dati)
    year_ios = {}
    year_and = {}
    for (y, m), v in ios_m.items():
        year_ios[y] = year_ios.get(y, 0) + v
    for (y, m), v in and_m.items():
        year_and[y] = year_and.get(y, 0) + v
    years = sorted(set(list(year_ios) + list(year_and)))

    if len(years) >= 2:
        story.append(Paragraph("Confronto Anno su Anno (YoY)", h2_s))

        buf_yoy = chart_yoy_bars(ios_m, and_m)
        if buf_yoy:
            story.append(RLImage(buf_yoy, width=10 * cm, height=3.8 * cm))
            story.append(Spacer(1, 0.3 * cm))

        yoy_hdr  = [Paragraph(h, th_s) for h in
                     ["Anno", "iOS", "Android", "Totale", "YoY%"]]
        yoy_rows = [yoy_hdr]
        for i, yr in enumerate(years):
            ios_y      = year_ios.get(yr, 0)
            and_y      = year_and.get(yr, 0)
            tot_y      = ios_y + and_y
            is_partial = (yr == now.year)
            yr_label   = f"{yr} *" if is_partial else str(yr)
            if i > 0:
                prev_t = year_ios.get(years[i-1], 0) + year_and.get(years[i-1], 0)
                yoy_v  = pct_change(tot_y, prev_t)
                if is_partial:
                    yc, ys = fmt_pct(yoy_v) + " *", td_s
                else:
                    yc, ys = fmt_pct(yoy_v), _pct_style(yoy_v)
            else:
                yc, ys = "–", td_s
            yoy_rows.append([Paragraph(yr_label,   td_s),
                              Paragraph(_fmt(ios_y), td_s),
                              Paragraph(_fmt(and_y), td_s),
                              Paragraph(_fmt(tot_y), td_s),
                              Paragraph(yc,          ys)])
        yoy_tbl = Table(yoy_rows, colWidths=[3*cm, 3*cm, 3*cm, 3*cm, 5*cm])
        yoy_style = [
            ("BACKGROUND",    (0, 0), (-1, 0),  colors.HexColor(C_PRIMARY)),
            ("TEXTCOLOR",     (0, 0), (-1, 0),  colors.white),
            ("GRID",          (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
            ("TOPPADDING",    (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING",   (0, 0), (-1, -1), 6),
            ("RIGHTPADDING",  (0, 0), (-1, -1), 6),
            ("ALIGN",         (0, 0), (-1, -1), "CENTER"),
        ]
        for i in range(1, len(yoy_rows)):
            yoy_style.append(("BACKGROUND", (0, i), (-1, i),
                               colors.HexColor("#F5F7FA" if i % 2 == 1 else "#FFFFFF")))
        yoy_tbl.setStyle(TableStyle(yoy_style))
        story.append(yoy_tbl)
        story.append(Paragraph(
            "* Anno in corso — dati parziali (solo mesi trascorsi).", note_s))
    story.append(PageBreak())

    # ════════════════════════════════════════════════════════
    # PAG 4: TREND E CRESCITA
    # ════════════════════════════════════════════════════════
    story.append(Paragraph("Trend e Crescita", h1_s))
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor(C_ACCENT)))
    story.append(Spacer(1, 0.3 * cm))

    story.append(RLImage(chart_mom_growth(ios_m, and_m, months_range),
                          width=17 * cm, height=4.5 * cm))
    story.append(Spacer(1, 0.4 * cm))
    story.append(RLImage(chart_cumulative(ios_m, and_m, months_range),
                          width=17 * cm, height=4.5 * cm))
    story.append(Spacer(1, 0.5 * cm))

    # Statistiche riassuntive
    totals_all = {ym: ios_m.get(ym, 0) + and_m.get(ym, 0) for ym in months_range}
    nonzero    = {ym: v for ym, v in totals_all.items() if v > 0}
    if nonzero:
        best_ym  = max(nonzero, key=nonzero.get)
        worst_ym = min(nonzero, key=nonzero.get)
        avg_v    = sum(nonzero.values()) / len(nonzero)

        # Calcola crescita totale (primo vs ultimo mese con dati)
        sorted_ym = sorted(nonzero.keys())
        growth_total = pct_change(nonzero[sorted_ym[-1]], nonzero[sorted_ym[0]])

        stats_data = [[
            Paragraph(f"<b>Mese migliore:</b><br/>{month_label(*best_ym)}: "
                      f"{_fmt(nonzero[best_ym])}", body_s),
            Paragraph(f"<b>Mese peggiore:</b><br/>{month_label(*worst_ym)}: "
                      f"{_fmt(nonzero[worst_ym])}", body_s),
            Paragraph(f"<b>Media mensile:</b><br/>{_fmt(int(avg_v))}", body_s),
            Paragraph(f"<b>Crescita periodo:</b><br/>{fmt_pct(growth_total)}", body_s),
        ]]
        st_tbl = Table(stats_data, colWidths=[4.1 * cm] * 4)
        st_tbl.setStyle(TableStyle([
            ("BACKGROUND",    (0, 0), (-1, -1), colors.HexColor("#EEF2F7")),
            ("TOPPADDING",    (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ("LEFTPADDING",   (0, 0), (-1, -1), 8),
            ("RIGHTPADDING",  (0, 0), (-1, -1), 8),
            ("GRID",          (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
        ]))
        story.append(st_tbl)
    story.append(PageBreak())

    # ════════════════════════════════════════════════════════
    # PAG 5: TABELLA DETTAGLIO MENSILE
    # ════════════════════════════════════════════════════════
    story.append(Paragraph("Dettaglio Mensile", h1_s))
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor(C_ACCENT)))
    story.append(Spacer(1, 0.3 * cm))

    det_hdr  = [Paragraph(h, th_s)
                for h in ["Mese", "iOS", "Android", "Totale",
                           "MoM%", "Cum. iOS", "Cum. And.", "Cum. Tot."]]
    det_rows = [det_hdr]
    cum_i = cum_a = 0
    prev_tot = None
    for ym in months_range:
        y, m = ym
        iv = ios_m.get(ym, 0)
        av = and_m.get(ym, 0)
        tv = iv + av
        cum_i += iv; cum_a += av
        cum_t = cum_i + cum_a
        mom   = pct_change(tv, prev_tot) if prev_tot else None
        ms    = fmt_pct(mom)
        msty  = _pct_style(mom)
        if tv > 0:
            prev_tot = tv
        det_rows.append([
            Paragraph(month_label(y, m), td_s),
            Paragraph(_fmt(iv) if iv else "–",   td_s),
            Paragraph(_fmt(av) if av else "–",   td_s),
            Paragraph(_fmt(tv) if tv else "–",   td_s),
            Paragraph(ms,                         msty),
            Paragraph(_fmt(cum_i),                td_s),
            Paragraph(_fmt(cum_a),                td_s),
            Paragraph(_fmt(cum_t),                td_s),
        ])

    col_w   = [2.5*cm, 1.9*cm, 2.0*cm, 1.9*cm, 2.1*cm, 2.1*cm, 2.1*cm, 2.1*cm]
    det_tbl = Table(det_rows, colWidths=col_w)
    det_cmd = [
        ("BACKGROUND",    (0, 0), (-1, 0),  colors.HexColor(C_PRIMARY)),
        ("TEXTCOLOR",     (0, 0), (-1, 0),  colors.white),
        ("GRID",          (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
        ("TOPPADDING",    (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING",   (0, 0), (-1, -1), 4),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 4),
        ("ALIGN",         (0, 0), (-1, -1), "CENTER"),
        ("VALIGN",        (0, 0), (-1, -1), "MIDDLE"),
        # Evidenzia colonna Totale e Cum.Tot.
        ("BACKGROUND",    (3, 1), (3, len(det_rows) - 1), colors.HexColor("#EDF1F8")),
        ("BACKGROUND",    (7, 1), (7, len(det_rows) - 1), colors.HexColor("#E3EAF8")),
    ]
    for i in range(1, len(det_rows)):
        det_cmd.append(("BACKGROUND", (0, i), (2, i),
                         colors.HexColor("#F5F7FA" if i % 2 == 1 else "#FFFFFF")))
    det_tbl.setStyle(TableStyle(det_cmd))
    story.append(det_tbl)
    story.append(Spacer(1, 0.2 * cm))
    story.append(Paragraph(
        "MoM%: variazione % rispetto al mese precedente con dati. "
        "Cum.: download cumulativi dall'inizio del periodo analizzato.",
        note_s
    ))

    # ════════════════════════════════════════════════════════
    # PAG: APP STORE ANALYTICS (iOS)
    # ════════════════════════════════════════════════════════
    engagement_data = extra_cache.get("ios_analytics_APP_STORE_ENGAGEMENT")
    discovery_data  = extra_cache.get("ios_analytics_APP_DOWNLOADS")

    if engagement_data or discovery_data:
        story.append(PageBreak())
        story.append(Paragraph("App Store Analytics (iOS)", h1_s))
        story.append(HRFlowable(width="100%", thickness=1.5,
                                color=colors.HexColor(C_ACCENT)))
        story.append(Spacer(1, 0.3 * cm))
        story.append(Paragraph(
            "Dati di visibilità e conversione da Apple App Store Connect Analytics. "
            "Le metriche indicano quante volte l'app è stata mostrata agli utenti (impressioni), "
            "quante visite ha ricevuto la pagina prodotto e quanti download ne sono derivati.",
            body_s
        ))
        story.append(Spacer(1, 0.3 * cm))

        # Funnel: Impressioni → Visite → Download
        funnel_buf = chart_analytics_funnel(engagement_data)
        if funnel_buf:
            story.append(RLImage(funnel_buf, width=16 * cm, height=5 * cm))
            story.append(Spacer(1, 0.2 * cm))

        # KPI sintetici da engagement
        if engagement_data:
            rows_eng = engagement_data.get("rows", [])
            cols_eng = engagement_data.get("columns", [])
            if rows_eng and cols_eng:
                imp_col  = next((c for c in cols_eng if "impression" in c.lower()
                                 and "unique" not in c.lower()), None)
                pv_col   = next((c for c in cols_eng if "product page view" in c.lower()
                                 and "unique" not in c.lower()), None)
                unit_col = next((c for c in cols_eng
                                 if "app unit" in c.lower() or c.lower() == "units"), None)
                conv_col = next((c for c in cols_eng if "conversion" in c.lower()), None)

                total_imp  = sum(_parse_analytics_num(r.get(imp_col, 0)) for r in rows_eng) if imp_col else 0
                total_pv   = sum(_parse_analytics_num(r.get(pv_col, 0)) for r in rows_eng) if pv_col else 0
                total_u    = sum(_parse_analytics_num(r.get(unit_col, 0)) for r in rows_eng) if unit_col else 0
                avg_conv   = (total_u / total_imp * 100) if total_imp > 0 else None

                kpi_rows = []
                if total_imp:
                    kpi_rows.append(("Impressioni totali (periodo)",
                                     f"{int(total_imp):,}".replace(",", ".")))
                if total_pv:
                    kpi_rows.append(("Visite pagina prodotto (periodo)",
                                     f"{int(total_pv):,}".replace(",", ".")))
                if total_u:
                    kpi_rows.append(("Download attribuiti (periodo)",
                                     f"{int(total_u):,}".replace(",", ".")))
                if avg_conv is not None:
                    kpi_rows.append(("Conversion rate medio (impressioni→download)",
                                     f"{avg_conv:.2f}%"))
                if total_pv and total_u:
                    pv_conv = total_u / total_pv * 100
                    kpi_rows.append(("Conversion rate (pagina→download)",
                                     f"{pv_conv:.1f}%"))

                if kpi_rows:
                    _kpi_table = Table(kpi_rows, colWidths=[11 * cm, 5 * cm])
                    _kpi_table.setStyle(TableStyle([
                        ("FONTNAME",    (0, 0), (-1, -1), "Helvetica"),
                        ("FONTSIZE",    (0, 0), (-1, -1), 8),
                        ("FONTNAME",    (1, 0), (1, -1), "Helvetica-Bold"),
                        ("ALIGN",       (1, 0), (1, -1), "RIGHT"),
                        ("TEXTCOLOR",   (0, 0), (0, -1), colors.HexColor(C_NEUTRAL)),
                        ("TEXTCOLOR",   (1, 0), (1, -1), colors.HexColor(C_PRIMARY)),
                        ("ROWBACKGROUNDS", (0, 0), (-1, -1),
                         [colors.HexColor("#F5F7FA"), colors.white]),
                        ("TOPPADDING",  (0, 0), (-1, -1), 4),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                        ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ]))
                    story.append(_kpi_table)
                    story.append(Spacer(1, 0.4 * cm))

        # Sorgenti di traffico
        src_buf = chart_traffic_sources(discovery_data)
        if src_buf:
            story.append(Paragraph("Sorgenti di Traffico", h2_s))
            story.append(RLImage(src_buf, width=11 * cm,
                                 height=max(3, min(7, len((discovery_data or {})
                                                         .get("rows", [])) * 0.1 + 2)) * cm))
            story.append(Spacer(1, 0.2 * cm))

        story.append(Paragraph(
            "Fonte: Apple App Store Connect Analytics API (ONGOING report, granularità MONTHLY). "
            "Il periodo coperto dipende dalla disponibilità dei dati nella dashboard Apple.",
            note_s
        ))

    # ════════════════════════════════════════════════════════
    # PAG 5b: ANALISI (OpenAI)
    # ════════════════════════════════════════════════════════
    story.append(PageBreak())
    story.append(Paragraph("Analisi", h1_s))
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor(C_ACCENT)))
    story.append(Spacer(1, 0.3 * cm))
    if analysis and (analysis := (analysis or "").strip()):
        safe_text = _escape_for_reportlab(analysis)
        story.append(Paragraph(safe_text, body_s))
        story.append(Spacer(1, 0.3 * cm))
        story.append(Paragraph("Fonte: analisi generata da OpenAI (modello chat) su dati del report.", note_s))
    else:
        story.append(Paragraph(
            "Analisi non disponibile. Per generarla imposta la chiave API OpenAI in "
            "<i>credentials/openai_api_key.txt</i> (prima riga) o nella variabile d'ambiente OPENAI_API_KEY, "
            "poi rigenera il report.",
            body_s,
        ))

    # ════════════════════════════════════════════════════════
    # PAG 6: PROFILO APP
    # ════════════════════════════════════════════════════════
    story.append(Paragraph("Profilo App", h1_s))
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor(C_ACCENT)))
    story.append(Spacer(1, 0.3 * cm))

    def _info_table(rows):
        """Helper: tabella chiave/valore a due colonne con sfondo azzurro sulla chiave."""
        t = Table([[Paragraph(f"<b>{k}</b>", body_s), Paragraph(str(v), body_s)]
                   for k, v in rows],
                  colWidths=[4.5 * cm, 12.5 * cm])
        t.setStyle(TableStyle([
            ("BACKGROUND",    (0, 0), (0, -1), colors.HexColor("#EEF2F7")),
            ("GRID",          (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
            ("TOPPADDING",    (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING",   (0, 0), (-1, -1), 8),
            ("RIGHTPADDING",  (0, 0), (-1, -1), 8),
            ("VALIGN",        (0, 0), (-1, -1), "TOP"),
        ]))
        return t

    def _std_table(hdr, rows, col_widths):
        """Helper: tabella con header scuro e zebra stripes."""
        all_rows = [hdr] + rows
        t = Table(all_rows, colWidths=col_widths)
        cmds = [
            ("BACKGROUND",    (0, 0), (-1, 0),  colors.HexColor(C_PRIMARY)),
            ("TEXTCOLOR",     (0, 0), (-1, 0),  colors.white),
            ("GRID",          (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
            ("TOPPADDING",    (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING",   (0, 0), (-1, -1), 6),
            ("RIGHTPADDING",  (0, 0), (-1, -1), 6),
            ("ALIGN",         (0, 0), (-1, -1), "CENTER"),
        ]
        for i in range(1, len(all_rows)):
            cmds.append(("BACKGROUND", (0, i), (-1, i),
                          colors.HexColor("#F5F7FA" if i % 2 == 1 else "#FFFFFF")))
        t.setStyle(TableStyle(cmds))
        return t

    ios_infos    = extra_cache.get("ios_appInfos", {})
    ios_versions = extra_cache.get("ios_appStoreVersions", {})
    ios_reviews  = extra_cache.get("ios_customerReviews", {})
    ios_beta_grp = extra_cache.get("ios_betaGroups", {})
    ios_beta_loc = extra_cache.get("ios_betaAppLocalizations", {})
    ios_prerls   = extra_cache.get("ios_preReleaseVersions", {})

    # ── Pre-calcolo rating (usato sia nell'info table che nel grafico) ──
    rev_data      = ios_reviews.get("data") or []
    _and_rev_key  = next((k for k in extra_cache if "androidpublisher_reviews" in k), None)
    _and_revs_all = (extra_cache[_and_rev_key].get("items") or []) if _and_rev_key else []

    _ios_avg = _and_avg = None
    _ios_n   = _and_n   = 0
    if rev_data:
        _rs = [r.get("attributes", {}).get("rating", 0) for r in rev_data
               if r.get("attributes", {}).get("rating")]
        if _rs:
            _ios_avg = sum(_rs) / len(_rs)
            _ios_n   = len(_rs)
    if _and_revs_all:
        _rs2 = []
        for _rv in _and_revs_all:
            _c = _rv.get("comments") or []
            if _c:
                _r = (_c[0].get("userComment") or {}).get("starRating", 0)
                if _r:
                    _rs2.append(_r)
        if _rs2:
            _and_avg = sum(_rs2) / len(_rs2)
            _and_n   = len(_rs2)

    # ── App Store Connect — scheda principale ───────────────
    asc_rows = []
    if apple_id:
        asc_rows.append(("Apple ID", str(apple_id)))
    if global_rec:
        ga = global_rec.get("attributes", {})
        for label, key in [("Bundle ID", "bundleId"), ("SKU", "sku"),
                            ("Nome (ASC)", "name"), ("Locale primario", "primaryLocale")]:
            if ga.get(key):
                asc_rows.append((label, ga[key]))
        # Rating aggregato dall'App Store (campo averageUserRating nel record globale)
        asc_store_avg   = ga.get("averageUserRating")
        asc_store_count = ga.get("userRatingCount")
        if asc_store_avg:
            rating_label = f"{asc_store_avg:.1f} / 5"
            if asc_store_count:
                rating_label += f"  ({_fmt(int(asc_store_count))} voti totali)"
            asc_rows.append(("Rating App Store", rating_label))
        elif _ios_avg is not None:
            asc_rows.append(("Rating medio (campione)", f"{_ios_avg:.1f} / 5  ({_ios_n} rec. in cache)"))

    infos_list = ios_infos.get("data") or []
    # Stato pubblicato (READY_FOR_SALE) e stato in lavorazione (PREPARE_FOR_SUBMISSION)
    for info in infos_list:
        ai = info.get("attributes", {})
        state = ai.get("appStoreState") or ai.get("state") or ""
        if state == "READY_FOR_SALE":
            asc_rows.append(("Stato pubblicato", state))
        elif state and state not in ("READY_FOR_SALE",):
            asc_rows.append(("Stato in lavorazione", state))

    # Age ratings: globale + per-paese se valorizzati
    if infos_list:
        ai = infos_list[0].get("attributes", {})
        rating_map = {
            "appStoreAgeRating": "Age Rating (App Store)",
            "australiaAgeRating": "Age Rating (Australia)",
            "brazilAgeRating": "Age Rating (Brasile)",
            "franceAgeRating": "Age Rating (Francia)",
            "koreaAgeRating": "Age Rating (Corea)",
            "kidsAgeBand": "Kids Age Band",
        }
        for key, label in rating_map.items():
            if ai.get(key):
                asc_rows.append((label, ai[key]))

    # Versione corrente (iOS)
    ver_list = ios_versions.get("data") or []
    ios_vers = [v for v in ver_list if v.get("attributes", {}).get("platform") == "IOS"]
    mac_vers = [v for v in ver_list if v.get("attributes", {}).get("platform") == "MAC_OS"]
    live_ver = next((v for v in ios_vers
                     if v.get("attributes", {}).get("appStoreState") == "READY_FOR_SALE"
                     or v.get("attributes", {}).get("appVersionState") == "READY_FOR_DISTRIBUTION"), None)
    if live_ver:
        lv = live_ver.get("attributes", {})
        asc_rows.append(("Versione live (iOS)", lv.get("versionString", "–")))
        if lv.get("copyright") and len(lv["copyright"]) > 4:
            asc_rows.append(("Copyright", lv["copyright"]))
        if lv.get("createdDate"):
            asc_rows.append(("Data versione live", lv["createdDate"][:10]))
    if mac_vers:
        mv = mac_vers[0].get("attributes", {})
        if mv.get("versionString"):
            asc_rows.append(("Versione macOS", mv.get("versionString", "–")))

    if asc_rows:
        story.append(Paragraph("App Store Connect (iOS)", h2_s))
        story.append(_info_table(asc_rows))
        story.append(Spacer(1, 0.4 * cm))

    # ── Storico versioni App Store (iOS + macOS) ───────────
    if ver_list:
        n_ios = len(ios_vers)
        n_mac = len(mac_vers)
        label_ver = f"Storico versioni App Store ({n_ios} iOS"
        if n_mac:
            label_ver += f", {n_mac} macOS"
        label_ver += ")"
        story.append(Paragraph(label_ver, h2_s))

        ver_hdr  = [Paragraph(h, th_s)
                    for h in ["Piattaforma", "Versione", "Stato", "Tipo Release", "Creata il"]]
        ver_rows = []
        for vr in ver_list[:20]:
            va  = vr.get("attributes", {})
            plat = va.get("platform", "–")
            ver_rows.append([
                Paragraph(plat,                                                        td_s),
                Paragraph(va.get("versionString", "–"),                                td_s),
                Paragraph(va.get("appVersionState") or va.get("appStoreState", "–"),   td_s),
                Paragraph(va.get("releaseType", "–"),                                  td_s),
                Paragraph((va.get("createdDate") or "–")[:10],                         td_s),
            ])
        story.append(_std_table(ver_hdr, ver_rows, [2.5*cm, 2.5*cm, 4.5*cm, 4*cm, 3.5*cm]))
        story.append(Spacer(1, 0.4 * cm))

    # ── TestFlight / Beta ──────────────────────────────────
    beta_grp_list = ios_beta_grp.get("data") or []
    beta_loc_list = ios_beta_loc.get("data") or []
    prerls_list   = ios_prerls.get("data") or []

    if beta_grp_list or prerls_list:
        story.append(Paragraph(
            f"TestFlight — {len(beta_grp_list)} gruppi beta, "
            f"{len(prerls_list)} versioni pre-release", h2_s))

        # Gruppi beta
        if beta_grp_list:
            bg_hdr  = [Paragraph(h, th_s)
                       for h in ["Nome gruppo", "Tipo", "Tutti i build", "Feedback", "Creato il"]]
            bg_rows = []
            for bg in beta_grp_list:
                ba = bg.get("attributes", {})
                tipo = "Interno" if ba.get("isInternalGroup") else "Esterno"
                all_builds = "Si" if ba.get("hasAccessToAllBuilds") else "No"
                feedback   = "Si" if ba.get("feedbackEnabled") else "No"
                created    = (ba.get("createdDate") or "–")[:10]
                bg_rows.append([
                    Paragraph(ba.get("name", "–"), td_s),
                    Paragraph(tipo,                td_s),
                    Paragraph(all_builds,          td_s),
                    Paragraph(feedback,            td_s),
                    Paragraph(created,             td_s),
                ])
            story.append(_std_table(bg_hdr, bg_rows,
                                    [4*cm, 2.5*cm, 3*cm, 2.5*cm, 5*cm]))
            story.append(Spacer(1, 0.3 * cm))

        # Localizzazioni beta (feedback email, ecc.)
        if beta_loc_list:
            bl_rows = []
            for bl in beta_loc_list:
                ba = bl.get("attributes", {})
                if ba.get("feedbackEmail"):
                    bl_rows.append(("Email feedback TestFlight", ba["feedbackEmail"]))
                if ba.get("locale"):
                    bl_rows.append(("Locale TestFlight", ba["locale"]))
                if ba.get("marketingUrl"):
                    bl_rows.append(("Marketing URL", ba["marketingUrl"]))
                if ba.get("privacyPolicyUrl"):
                    bl_rows.append(("Privacy Policy URL", ba["privacyPolicyUrl"]))
                if ba.get("description"):
                    bl_rows.append(("Descrizione TestFlight",
                                    ba["description"][:200]))
            if bl_rows:
                story.append(_info_table(bl_rows))
                story.append(Spacer(1, 0.3 * cm))

        # Versioni pre-release (TestFlight builds)
        if prerls_list:
            pr_hdr  = [Paragraph(h, th_s) for h in ["Versione", "Piattaforma"]]
            pr_rows = [[Paragraph(pr.get("attributes", {}).get("version", "–"),  td_s),
                        Paragraph(pr.get("attributes", {}).get("platform", "–"), td_s)]
                       for pr in prerls_list[:20]]
            pr_tbl  = _std_table(pr_hdr, pr_rows, [8 * cm, 9 * cm])
            story.append(Paragraph(
                f"Versioni pre-release / TestFlight builds ({len(prerls_list)} totali, "
                f"ultime 20 mostrate)", note_s))
            story.append(pr_tbl)
            story.append(Spacer(1, 0.4 * cm))

    # ── Distribuzione rating (iOS + Android) ───────────────
    if rev_data or _and_revs_all:
        _parts = []
        if _ios_avg is not None:
            _parts.append(f"iOS {_ios_avg:.1f}/5 ({len(rev_data)} rec.)")
        if _and_avg is not None:
            _parts.append(f"Android {_and_avg:.1f}/5 ({len(_and_revs_all)} rec.)")
        if _parts:
            story.append(Paragraph("Rating  —  " + "   |   ".join(_parts), h2_s))

        _rbuf = chart_ratings(rev_data, _and_revs_all)
        if _rbuf:
            story.append(RLImage(_rbuf, width=9 * cm, height=3.5 * cm))
        story.append(Spacer(1, 0.4 * cm))

    # ── Recensioni iOS ─────────────────────────────────────
    if rev_data:
        story.append(Paragraph(f"Recensioni iOS ({len(rev_data)} in cache)", h2_s))
        for rev in rev_data[:5]:
            ra    = rev.get("attributes", {})
            stars = "*" * (ra.get("rating", 0))
            nick  = ra.get("reviewerNickname") or "Anonimo"
            date  = (ra.get("date") or "")[:10]
            title = ra.get("title") or ""
            body  = ra.get("body") or ""
            story.append(Paragraph(
                f"<b>{stars} ({ra.get('rating', 0)}/5)</b> &mdash; "
                f"<i>{nick}</i>  ({date})", body_s))
            if title:
                story.append(Paragraph(f"<b>{title}</b>", body_s))
            if body:
                story.append(Paragraph(body[:400] + ("..." if len(body) > 400 else ""),
                                       note_s))
            story.append(Spacer(1, 0.15 * cm))
        story.append(Spacer(1, 0.2 * cm))

    # ── Google Play ────────────────────────────────────────
    if package:
        story.append(Paragraph("Google Play (Android)", h2_s))
        and_rows = [("Package name", package)]

        and_anomalies = extra_cache.get("android_playreporting_anomalies", {})
        anom_list     = and_anomalies.get("items") or []
        and_rows.append(("Anomalie rilevate (cache)", str(len(anom_list))))

        if _and_avg is not None:
            and_rows.append(("Rating medio (campione)", f"{_and_avg:.1f} / 5  ({_and_n} rec. in cache)"))

        and_rev_key = _and_rev_key
        if and_rev_key:
            and_rows.append(("Recensioni in cache", str(len(_and_revs_all))))

        story.append(_info_table(and_rows))

        # Anomalie dettaglio
        if anom_list:
            story.append(Spacer(1, 0.3 * cm))
            story.append(Paragraph(f"Anomalie Android ({len(anom_list)})", h2_s))
            an_hdr  = [Paragraph(h, th_s)
                       for h in ["Tipo", "Severita", "Inizio", "Fine", "Metric"]]
            an_rows = []
            for an in anom_list[:10]:
                a = an.get("attributes", {}) if "attributes" in an else an
                an_rows.append([
                    Paragraph(str(a.get("type", a.get("anomalyType", "–"))),      td_s),
                    Paragraph(str(a.get("severity", "–")),                         td_s),
                    Paragraph(str(a.get("startTime", a.get("startDate", "–")))[:10], td_s),
                    Paragraph(str(a.get("endTime",   a.get("endDate",   "–")))[:10], td_s),
                    Paragraph(str(a.get("metric", "–")),                           td_s),
                ])
            story.append(_std_table(an_hdr, an_rows,
                                    [3.5*cm, 2.5*cm, 3.5*cm, 3.5*cm, 4*cm]))

        # Recensioni Android
        if and_rev_key:
            and_revs = _and_revs_all
            if and_revs:
                story.append(Spacer(1, 0.3 * cm))
                story.append(Paragraph(
                    f"Recensioni Android ({len(and_revs)} in cache)", h2_s))
                for rev in and_revs[:5]:
                    comments = rev.get("comments") or []
                    if not comments:
                        continue
                    user_c = comments[0].get("userComment") or {}
                    rating = user_c.get("starRating", 0)
                    text   = user_c.get("text") or ""
                    story.append(Paragraph(f"<b>{'*' * rating} ({rating}/5)</b>", body_s))
                    if text:
                        story.append(Paragraph(
                            text[:400] + ("..." if len(text) > 400 else ""), note_s))
                    story.append(Spacer(1, 0.15 * cm))

    if not asc_rows and not package and not rev_data:
        story.append(Paragraph(
            "Dati profilo non disponibili. "
            "Esegui genera_report.py con FETCH_EXTRA_APIS=True per raccoglierli.",
            note_s))

    story.append(Spacer(1, 0.5 * cm))
    story.append(Paragraph(
        f"Fonte: Apple App Store Connect Sales Reports (MONTHLY/SALES/SUMMARY, "
        f"Product Type 1/1F/1T) · "
        f"Google Play Console Cloud Storage (stats/installs/*_overview.csv, "
        f"metrica: {GPLAY.get('installs_metric', 'Daily User Installs')}). "
        f"Periodo: {month_label(*months_range[0])} - {month_label(*months_range[-1])} "
        f"({len(months_range)} mesi).",
        note_s))

    doc.build(story, onFirstPage=lambda c, d: None, onLaterPages=_hf)
    print(f"\nReport salvato: {output_path}")


# ═══════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════

def find_app_by_bundle_id(bundle_id, display_name):
    """
    Risolve apple_id direttamente dall'ASC API tramite bundle_id.
    Non richiede data_cache.json — autonomo da genera_report.py.
    Returns: (apple_id | None, package, ios_entry, android_entry, display_name)
    """
    apple_id  = None
    ios_entry = None

    try:
        token   = get_asc_token()
        headers = {"Authorization": f"Bearer {token}"}
        r = requests.get(
            "https://api.appstoreconnect.apple.com/v1/apps",
            headers=headers,
            params={"filter[bundleId]": bundle_id, "fields[apps]": "name,bundleId"},
            timeout=15,
        )
        if r.ok:
            data = r.json().get("data", [])
            if data:
                app_data  = data[0]
                apple_id  = app_data["id"]
                ios_entry = {
                    "name":      app_data["attributes"].get("name", display_name),
                    "bundle_id": bundle_id,
                }
                print(f"  iOS → Apple ID: {apple_id}, bundle: {bundle_id}")
            else:
                print(f"  iOS → bundle '{bundle_id}' non trovato su ASC")
        else:
            print(f"  iOS → ASC lookup fallito ({r.status_code})")
    except Exception as e:
        print(f"  iOS lookup KO: {e}")

    # Android: il bundle_id coincide di norma con il package name
    package       = bundle_id
    android_entry = {"name": display_name, "package": package}
    print(f"  Android → package: {package}")

    return apple_id, package, ios_entry, android_entry, display_name


def parse_args():
    p = argparse.ArgumentParser(
        description="Webmapp Per-App Detailed Download Report",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Esempi:
  %(prog)s --app "Mappa Digitale Sentiero Italia"
  %(prog)s --bundle-id it.webmapp.cammini --app "Cammini di Italia"
  %(prog)s --app "Cammini" --months 48
  %(prog)s --app "FIE Maps" --output pdf/fie_report.pdf
        """
    )
    p.add_argument("--app",       required=True,
                   help="Nome display dell'app (usato nel PDF e come fallback per il fuzzy match)")
    p.add_argument("--bundle-id", dest="bundle_id", default=None,
                   help="Bundle ID / package (es. it.webmapp.cammini). Se fornito, bypassa data_cache.json")
    p.add_argument("--months", type=int, default=DEFAULT_MONTHS,
                   help=f"Mesi di storia da analizzare (default: {DEFAULT_MONTHS})")
    p.add_argument("--output", help="Percorso PDF output (default: pdf/auto)")
    return p.parse_args()


def main():
    args = parse_args()
    print("Webmapp Per-App Report Generator")
    print("=" * 50)

    # 1. Trova app
    if args.bundle_id:
        print(f"\nLookup diretto: bundle_id='{args.bundle_id}', nome='{args.app}'")
        apple_id, package, ios_entry, android_entry, display_name = find_app_by_bundle_id(
            args.bundle_id, args.app
        )
    else:
        print(f"\nRicerca: '{args.app}'...")
        apple_id, package, ios_entry, android_entry, display_name = find_app(args.app)

    if not ios_entry and not android_entry:
        return

    android_name = android_entry.get("name", display_name) if android_entry else display_name
    print(f"App: '{display_name}'")
    if apple_id:
        print(f"  iOS → Apple ID: {apple_id}, "
              f"bundle: {(ios_entry or {}).get('bundle_id', '?')}")
    if package:
        label = f"  Android → package: {package}"
        if android_name != display_name:
            label += f"  (nome Android: '{android_name}')"
        print(label)

    # 2. Definisci periodo
    requested_months = max(1, int(args.months))
    effective_months = requested_months
    if apple_id and requested_months > IOS_MONTHLY_REPORT_MAX_MONTHS:
        # Uniforma iOS/Android sulla stessa finestra temporale quando iOS non espone più storico mensile.
        effective_months = IOS_MONTHLY_REPORT_MAX_MONTHS
        print(
            f"\nNota: i report iOS MONTHLY disponibili via API coprono la finestra recente; "
            f"uniformo i dati a {effective_months} mesi anche per Android."
        )

    months_range = get_months_range(effective_months)
    quarters     = get_quarters(N_QUARTERS)
    print(f"\nPeriodo: {month_label(*months_range[0])} – "
          f"{month_label(*months_range[-1])} ({len(months_range)} mesi)")
    print(f"Quarter: {', '.join(l for _, _, _, l in quarters)}")

    # 3. Scarica dati mensili iOS e annuali iOS (per grafico anni comuni)
    ios_m = {}
    ios_yearly = {}  # {apple_id_str: {year: count}}
    if apple_id:
        print("\niOS Sales Reports...", end=" ", flush=True)
        try:
            token  = get_asc_token()
            vendors = _resolve_vendor_numbers()
            if vendors:
                ios_m = fetch_monthly_ios(apple_id, token, vendors, months_range)
                print(f"  {_fmt(sum(ios_m.values()))} download, "
                      f"{len(ios_m)} mesi con dati")
                # Dati annuali da API (copertura multi-anno per grafico aggregato, es. dal 2022)
                now = datetime.now()
                years_range = list(range(now.year - IOS_YEARLY_YEARS_BACK, now.year + 1))
                ios_yearly = fetch_ios_downloads_by_year(token, vendors, years_range)
            else:
                print("vendor_number/vendor_numbers non configurato")
        except Exception as e:
            print(f"errore: {e}")

    # 4. Scarica dati Android: storico multi-anno per grafico annuale; ultimi 12 mesi per il report
    and_m = {}
    and_by_year_android = {}
    if package:
        print("Android GCS...", end=" ", flush=True)
        try:
            months_yearly = get_months_range(ANDROID_YEARLY_MONTHS)
            and_m_yearly = fetch_monthly_android(package, display_name, months_yearly)
            for (y, m), v in (and_m_yearly or {}).items():
                and_by_year_android[y] = and_by_year_android.get(y, 0) + v
            # Per grafici mensili/quarter usiamo solo gli ultimi 12 mesi (allineati a iOS)
            and_m = {(y, m): v for (y, m), v in (and_m_yearly or {}).items()
                     if (y, m) in months_range}
            print(f"  {_fmt(sum(and_m.values()))} installazioni (12 mesi), "
                  f"storico {len(and_by_year_android)} anni per grafico annuale")
        except Exception as e:
            print(f"errore: {e}")

    if not ios_m and not and_m:
        print("\nNessun dato trovato. Verifica configurazione e credenziali.")

    # 5. Fetch dati extra (API + Analytics) se non in cache
    print("\nFetch dati extra (API + Analytics)...", end=" ", flush=True)
    try:
        fetch_app_extra_data(apple_id, display_name, package, android_name=android_name)
        print("OK")
    except Exception as e:
        print(f"parziale: {e}")

    # 6. Carica tutti i dati extra dalla cache
    print("Caricamento dati extra da cache...", end=" ", flush=True)
    extra_cache = load_extra_cache(display_name, apple_id, android_name=android_name)
    print(f"{len(extra_cache)} sezioni: {', '.join(extra_cache) or 'nessuna'}")

    # 7. Analisi (OpenAI): usa tutti i dati a disposizione (download + extra_cache)
    analysis = None
    api_key = get_openai_api_key()
    if api_key:
        ios_yearly_app = (ios_yearly or {}).get(str(apple_id), {}) if apple_id else {}
        and_by_year = dict(and_by_year_android) if and_by_year_android else {}
        if not and_by_year and and_m:
            for (y, m), v in and_m.items():
                and_by_year[y] = and_by_year.get(y, 0) + v
        summary = _build_data_summary_for_analysis(
            display_name, ios_m, and_m, months_range, quarters,
            ios_yearly_app, and_by_year, extra_cache=extra_cache,
        )
        print("Analisi (OpenAI)...", end=" ", flush=True)
        analysis, analysis_err = fetch_analysis(api_key, summary)
        if analysis:
            print("OK")
        else:
            print("non disponibile")
            if analysis_err:
                print(f"   Errore: {analysis_err}")
    else:
        print("\nAnalisi: chiave OpenAI non impostata (env OPENAI_API_KEY o file credentials/openai_api_key.txt)")

    # 8. Genera PDF
    if args.output:
        output = args.output
    else:
        safe = _safe_name(display_name)
        output_dir = "pdf"
        output = os.path.join(
            output_dir,
            f"webmapp_report_app_{safe}_{datetime.now().strftime('%Y-%m')}.pdf",
        )

    output_parent = os.path.dirname(output) or "."
    os.makedirs(output_parent, exist_ok=True)

    print(f"\nGenerazione PDF: {output}...")
    genera_pdf_app(
        app_name     = display_name,
        apple_id     = apple_id,
        package      = package,
        ios_m        = ios_m,
        and_m        = and_m,
        months_range = months_range,
        quarters     = quarters,
        ios_yearly   = ios_yearly,
        and_by_year_android = and_by_year_android,
        analysis     = analysis,
        extra_cache  = extra_cache,
        output_path  = output,
    )
    print(f"Fatto! Apri il file: {output}")


if __name__ == "__main__":
    main()
