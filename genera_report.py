"""
genera_report.py — Webmapp Mobile App Download Report
Scarica dati di download/installazione da App Store Connect e Google Play.
Genera PDF con serie storica per quarter (ultimi 4 quarter).

Uso:
    python genera_report.py

File necessari nella sottocartella ./credentials:
    - credentials/AuthKey_Y28CRPWQBW.p8
    - credentials/ethereal-aria-490012-g1-6ed974f9a433.json

Installa dipendenze:
    pip install PyJWT cryptography requests google-api-python-client google-auth reportlab matplotlib google-cloud-storage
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

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker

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
    "apps": {}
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


# ═══════════════════════════════════════════════════════════
# FETCH APP STORE CONNECT
# ═══════════════════════════════════════════════════════════

def get_asc_token():
    with open(ASC["key_file"], "r") as f:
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
    if not vendor_number:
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

    for (year, month), label in sorted(month_to_q.items()):
        local_path = _ios_sales_local_path(year, month)
        is_current_month = (year == now.year and month == now.month)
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
                "filter[vendorNumber]":   vendor_number,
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
        time.sleep(0.2)

    print(f"cache iOS: scaricati={downloaded}, da cache={cached}, non trovati={missing}")
    return totals


def fetch_ios_data(quarters):
    print("\n📱 App Store Connect...")
    token = get_asc_token()

    apps = ASC.get("apps") or {}
    if not apps:
        print("   Scoperta automatica app...", end=" ", flush=True)
        apps = fetch_all_asc_apps(token)
        print(f"{len(apps)} app trovate")

    vendor = ASC.get("vendor_number", "").strip()
    ios_dl = {}
    if vendor:
        print("   Download iOS (Sales Reports)...", end=" ", flush=True)
        try:
            ios_dl = fetch_ios_downloads_by_quarter(token, vendor, quarters)
            total = sum(sum(v.values()) for v in ios_dl.values())
            print(f"OK — {len(ios_dl)} app con dati, {_fmt(total)} download totali")
        except Exception as e:
            print(f"errore: {e}")
    else:
        print("   ⚠️  vendor_number non configurato")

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


CSV_CACHE_DIR = os.path.join("cache", "csv_cache")
IOS_SALES_CACHE_DIR = os.path.join("cache", "ios_sales_cache")


def _csv_local_path(pkg, year, month):
    return os.path.join(CSV_CACHE_DIR, f"installs_{pkg}_{year}{month:02d}_overview.csv")


def _ios_sales_local_path(year, month):
    return os.path.join(IOS_SALES_CACHE_DIR, f"sales_{year}{month:02d}_summary.tsv")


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

    os.makedirs(CSV_CACHE_DIR, exist_ok=True)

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
        for (year, month), label in sorted(month_to_q.items()):
            local_path = _csv_local_path(pkg, year, month)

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


# ═══════════════════════════════════════════════════════════
# BUILD TABELLA UNIFICATA
# ═══════════════════════════════════════════════════════════

def build_rows(ios_data, android_data, quarters):
    """
    Combina iOS e Android con doppio matching:
    1. Per nome (case-insensitive, normalizzato)
    2. Per bundle ID iOS vs package name Android (fallback per nomi diversi)
    Restituisce lista di dict con download per quarter + totali.
    """
    q_labels = [label for _, _, _, label in quarters]

    # Indici per nome
    ios_by_name = {v["name"].strip().lower(): v for v in ios_data.values()}
    and_by_name = {v["name"].strip().lower(): v for v in android_data.values()}

    # Indice Android per package name (chiave del dict android_data)
    and_by_pkg = {pkg.strip().lower(): v for pkg, v in android_data.items()}

    # --- Primo matching: per nome ---
    all_name_keys = sorted(set(list(ios_by_name.keys()) + list(and_by_name.keys())))

    # Traccia quali entry sono già abbinate
    paired_ios_bundles = set()   # bundle_id iOS già usati
    paired_and_pkgs    = set()   # package Android già usati

    pairs = []  # (ios_e | None, and_e | None, display_name)

    for name_key in all_name_keys:
        ios_e = ios_by_name.get(name_key)
        and_e = and_by_name.get(name_key)

        # Trova il package del record Android per tracciamento
        and_pkg = None
        if and_e:
            for pkg, v in android_data.items():
                if v is and_e:
                    and_pkg = pkg.strip().lower()
                    break

        # Registra come abbinati solo se entrambi presenti (match nome)
        if ios_e and and_e:
            paired_ios_bundles.add(ios_e.get("bundle_id", "").strip().lower())
            if and_pkg:
                paired_and_pkgs.add(and_pkg)
        # Se solo uno, li aggiungiamo ma NON segniamo come abbinati
        # (potrebbero fare match bundle nel secondo giro)

        display = (ios_e or and_e)["name"]
        pairs.append((ios_e, and_e, display, and_pkg))

    # --- Secondo matching: bundle_id iOS vs package Android ---
    # Rimuove i pair "Solo iOS" o "Solo Android" che possono essere abbinati per bundle
    final_pairs = []
    solo_ios_pending = {}   # bundle_id -> (ios_e, display)
    solo_and_pending = {}   # pkg -> (and_e, display)

    for ios_e, and_e, display, and_pkg in pairs:
        if ios_e and and_e:
            # Già abbinati per nome → vai diretto
            final_pairs.append((ios_e, and_e, display))
        elif ios_e and not and_e:
            bundle = ios_e.get("bundle_id", "").strip().lower()
            if bundle:
                solo_ios_pending[bundle] = (ios_e, display)
            else:
                final_pairs.append((ios_e, None, display))
        elif and_e and not ios_e:
            if and_pkg:
                solo_and_pending[and_pkg] = (and_e, display)
            else:
                final_pairs.append((None, and_e, display))

    # Abbina bundle iOS → package Android
    for bundle, (ios_e, ios_display) in solo_ios_pending.items():
        and_e = and_by_pkg.get(bundle)
        if and_e:
            pkg = bundle
            if pkg in solo_and_pending:
                del solo_and_pending[pkg]
            paired_and_pkgs.add(pkg)
            print(f"   🔗 Match bundle: «{ios_e['name']}» ↔ «{and_e['name']}» ({bundle})")
            final_pairs.append((ios_e, and_e, ios_display))
        else:
            final_pairs.append((ios_e, None, ios_display))

    # Android rimasti senza iOS
    for pkg, (and_e, display) in solo_and_pending.items():
        final_pairs.append((None, and_e, display))

    # Ordina per nome display
    final_pairs.sort(key=lambda t: t[2].lower())
    rows = []

    for ios_e, and_e, display in final_pairs:

        ios_dl = ios_e["downloads"] if ios_e else {}
        and_dl = and_e["downloads"] if and_e else {}

        row = {
            "name":     display,
            "presence": ("Entrambe" if ios_e and and_e
                         else "Solo iOS" if ios_e else "Solo Android"),
        }
        total_all = 0
        for label in q_labels:
            ios_q = ios_dl.get(label, 0)
            and_q = and_dl.get(label, 0)
            tot_q = ios_q + and_q
            row[f"ios_{label}"]     = ios_q
            row[f"and_{label}"]     = and_q
            row[f"tot_{label}"]     = tot_q
            total_all += tot_q

        row["total"] = total_all
        rows.append(row)

    # Ordina per totale discendente
    rows.sort(key=lambda r: r["total"], reverse=True)
    return rows


# ═══════════════════════════════════════════════════════════
# GRAFICI
# ═══════════════════════════════════════════════════════════

def _fig_to_buf(fig):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    return buf


def chart_downloads_by_quarter(rows, quarters):
    """Bar chart: download totali per quarter (stacked iOS + Android)."""
    q_labels = [label for _, _, _, label in quarters]

    # Somma per quarter su tutte le app
    ios_sums = [sum(r.get(f"ios_{l}", 0) for r in rows) for l in q_labels]
    and_sums = [sum(r.get(f"and_{l}", 0) for r in rows) for l in q_labels]

    x = range(len(q_labels))
    fig, ax = plt.subplots(figsize=(10, 4))
    ax.set_facecolor("#FAFAFA")
    fig.patch.set_facecolor("#FAFAFA")

    b1 = ax.bar(x, ios_sums, label="iOS",     color="#1565C0")
    b2 = ax.bar(x, and_sums, label="Android", color="#2E7D32",
                bottom=ios_sums)

    # Etichette totale sopra ogni barra
    for i, (iv, av) in enumerate(zip(ios_sums, and_sums)):
        tot = iv + av
        if tot > 0:
            ax.text(i, tot + max(ios_sums + and_sums) * 0.01,
                    _fmt(tot), ha="center", va="bottom", fontsize=8, fontweight="bold")

    ax.set_xticks(list(x))
    ax.set_xticklabels(q_labels, fontsize=9)
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: _fmt(int(v))))
    ax.set_ylabel("Download / Installazioni", fontsize=9)
    ax.legend(fontsize=8)
    ax.set_title("Download totali per Quarter — iOS + Android", fontsize=11,
                 fontweight="bold", color=C_PRIMARY)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_top_apps(rows, quarters, n=10):
    """Bar chart orizzontale: top N app per download totali."""
    top = rows[:n]
    names    = [r["name"] for r in reversed(top)]
    ios_vals = [sum(r.get(f"ios_{l}", 0) for _, _, _, l in quarters) for r in reversed(top)]
    and_vals = [sum(r.get(f"and_{l}", 0) for _, _, _, l in quarters) for r in reversed(top)]

    fig, ax = plt.subplots(figsize=(10, max(3, n * 0.4 + 1)))
    ax.set_facecolor("#FAFAFA")
    fig.patch.set_facecolor("#FAFAFA")

    y = range(len(names))
    ax.barh(y, ios_vals, label="iOS",     color="#1565C0", height=0.5)
    ax.barh(y, and_vals, label="Android", color="#2E7D32", height=0.5, left=ios_vals)

    for i, (iv, av) in enumerate(zip(ios_vals, and_vals)):
        tot = iv + av
        if tot > 0:
            ax.text(tot + max(iv + av for iv, av in zip(ios_vals, and_vals)) * 0.01,
                    i, _fmt(tot), va="center", fontsize=7)

    ax.set_yticks(list(y))
    ax.set_yticklabels(names, fontsize=8)
    ax.xaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: _fmt(int(v))))
    ax.set_xlabel("Download / Installazioni (totale 4 quarter)", fontsize=8)
    ax.set_title(f"Top {n} App per Download", fontsize=11,
                 fontweight="bold", color=C_PRIMARY)
    ax.legend(fontsize=8, loc="lower right")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


def chart_trend_lines(rows, quarters, n=5):
    """Line chart: trend quarter su quarter per le top N app."""
    q_labels = [label for _, _, _, label in quarters]
    top = [r for r in rows if r["total"] > 0][:n]

    fig, ax = plt.subplots(figsize=(10, 4))
    ax.set_facecolor("#FAFAFA")
    fig.patch.set_facecolor("#FAFAFA")

    colors_list = ["#1565C0", "#2E7D32", "#E65100", "#6A1B9A", "#AD1457"]
    for i, row in enumerate(top):
        vals = [row.get(f"tot_{l}", 0) for l in q_labels]
        ax.plot(q_labels, vals, marker="o", linewidth=2,
                color=colors_list[i % len(colors_list)],
                label=row["name"])
        for j, v in enumerate(vals):
            if v > 0:
                ax.annotate(_fmt(v), (q_labels[j], v),
                            textcoords="offset points", xytext=(0, 6),
                            fontsize=7, ha="center")

    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: _fmt(int(v))))
    ax.set_ylabel("Download / Installazioni", fontsize=9)
    ax.set_title(f"Trend Quarter su Quarter — Top {n} App", fontsize=11,
                 fontweight="bold", color=C_PRIMARY)
    ax.legend(fontsize=7, loc="upper left", bbox_to_anchor=(1, 1))
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    plt.tight_layout()
    return _fig_to_buf(fig)


# ═══════════════════════════════════════════════════════════
# GENERA PDF
# ═══════════════════════════════════════════════════════════

def genera_pdf(ios_data, android_data, quarters, output_path):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                     Table, TableStyle, PageBreak,
                                     HRFlowable, KeepTogether)
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.platypus import Image as RLImage

    W, H = A4
    now  = datetime.now()
    q_labels = [label for _, _, _, label in quarters]
    current_q_label = q_labels[0]

    rows = build_rows(ios_data, android_data, quarters)

    # ── Header/footer ─────────────────────────────────────
    def _header_footer(canvas, doc):
        canvas.saveState()
        page_num = doc.page
        if page_num > 1:
            canvas.setFillColor(colors.HexColor(C_PRIMARY))
            canvas.rect(0, H - 1.1 * cm, W, 1.1 * cm, fill=1, stroke=0)
            canvas.setFillColor(colors.white)
            canvas.setFont("Helvetica-Bold", 8)
            canvas.drawString(1.5 * cm, H - 0.75 * cm,
                              "WEBMAPP — Mobile App Download Report")
            canvas.setFont("Helvetica", 7)
            canvas.drawRightString(W - 1.5 * cm, H - 0.75 * cm,
                                   f"{current_q_label} | Documento Riservato")
            canvas.setFillColor(colors.HexColor(C_LIGHT))
            canvas.rect(0, 0, W, 0.9 * cm, fill=1, stroke=0)
            canvas.setFillColor(colors.HexColor(C_NEUTRAL))
            canvas.setFont("Helvetica", 7)
            canvas.drawString(1.5 * cm, 0.32 * cm,
                              f"Generato il {now.strftime('%d/%m/%Y %H:%M')}")
            canvas.drawRightString(W - 1.5 * cm, 0.32 * cm, f"Pagina {page_num}")
        canvas.restoreState()

    doc = SimpleDocTemplate(
        output_path, pagesize=A4,
        leftMargin=1.5 * cm, rightMargin=1.5 * cm,
        topMargin=2.5 * cm, bottomMargin=1.8 * cm,
        onFirstPage=lambda c, d: None,
        onLaterPages=_header_footer,
    )

    # ── Stili ─────────────────────────────────────────────
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "CoverTitle", fontSize=26, leading=32, textColor=colors.white,
        alignment=TA_CENTER, fontName="Helvetica-Bold"
    )
    cover_sub_style = ParagraphStyle(
        "CoverSub", fontSize=12, leading=16,
        textColor=colors.HexColor("#B0C4DE"), alignment=TA_CENTER
    )
    h1_style = ParagraphStyle(
        "H1", fontSize=16, leading=20, textColor=colors.HexColor(C_PRIMARY),
        spaceBefore=14, spaceAfter=6, fontName="Helvetica-Bold"
    )
    h2_style = ParagraphStyle(
        "H2", fontSize=11, leading=14, textColor=colors.HexColor(C_PRIMARY),
        spaceBefore=8, spaceAfter=4, fontName="Helvetica-Bold"
    )
    body_style = ParagraphStyle(
        "Body", fontSize=9, leading=13, textColor=colors.HexColor("#333333")
    )
    note_style = ParagraphStyle(
        "Note", fontSize=8, leading=11, textColor=colors.HexColor("#666666"),
        fontName="Helvetica-Oblique"
    )
    card_num_style = ParagraphStyle(
        "CardNum", fontSize=20, leading=24, textColor=colors.white,
        alignment=TA_CENTER, fontName="Helvetica-Bold"
    )
    card_lbl_style = ParagraphStyle(
        "CardLbl", fontSize=8, leading=10,
        textColor=colors.HexColor("#B0C4DE"), alignment=TA_CENTER
    )
    small_style = ParagraphStyle(
        "Small", fontSize=8, leading=11, textColor=colors.HexColor("#333333")
    )
    th_style = ParagraphStyle(
        "TH", fontSize=7, textColor=colors.white,
        fontName="Helvetica-Bold", alignment=TA_CENTER
    )
    td_style = ParagraphStyle(
        "TD", fontSize=7, alignment=TA_CENTER
    )
    td_name_style = ParagraphStyle(
        "TDName", fontSize=7, textColor=colors.HexColor("#222222")
    )

    story = []

    # ══════════════════════════════════════════════════════
    # PAG 1: COPERTINA
    # ══════════════════════════════════════════════════════
    story.append(Spacer(1, 3 * cm))

    total_dl  = sum(r["total"] for r in rows)
    ios_total = sum(
        sum(r.get(f"ios_{l}", 0) for l in q_labels) for r in rows
    )
    and_total = sum(
        sum(r.get(f"and_{l}", 0) for l in q_labels) for r in rows
    )
    current_q_total = sum(r.get(f"tot_{q_labels[0]}", 0) for r in rows)
    n_apps = len(rows)

    cover_data = [[Paragraph("Webmapp", title_style)],
                  [Paragraph("Mobile App Download Report", title_style)],
                  [Paragraph(f"{current_q_label}", cover_sub_style)],
                  [Paragraph(f"Generato il {now.strftime('%d/%m/%Y %H:%M')}", cover_sub_style)]]
    cover_table = Table(cover_data, colWidths=[17 * cm])
    cover_table.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), colors.HexColor(C_PRIMARY)),
        ("TOPPADDING",    (0, 0), (-1, -1), 12),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 12),
        ("LEFTPADDING",   (0, 0), (-1, -1), 20),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 20),
    ]))
    story.append(cover_table)
    story.append(Spacer(1, 0.6 * cm))
    story.append(HRFlowable(width="60%", thickness=2,
                             color=colors.HexColor(C_ACCENT), hAlign="CENTER"))
    story.append(Spacer(1, 0.6 * cm))

    # KPI cards
    kpi_data = [[
        Paragraph(_fmt(total_dl),         card_num_style),
        Paragraph(_fmt(current_q_total),  card_num_style),
        Paragraph(_fmt(ios_total),        card_num_style),
        Paragraph(_fmt(and_total),        card_num_style),
    ], [
        Paragraph(f"Download Totali ({q_labels[-1]}–{q_labels[0]})", card_lbl_style),
        Paragraph(f"Download {q_labels[0]}", card_lbl_style),
        Paragraph("Tot. iOS", card_lbl_style),
        Paragraph("Tot. Android", card_lbl_style),
    ]]
    kpi_table = Table(kpi_data, colWidths=[4.1 * cm] * 4)
    kpi_table.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), colors.HexColor("#243B55")),
        ("TOPPADDING",    (0, 0), (-1, -1), 10),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
        ("LEFTPADDING",   (0, 0), (-1, -1), 4),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 4),
        ("ALIGN",         (0, 0), (-1, -1), "CENTER"),
        ("LINEAFTER",     (0, 0), (2, -1), 0.5, colors.HexColor("#3A5070")),
    ]))
    story.append(kpi_table)
    story.append(Spacer(1, 0.5 * cm))

    summary_data = [[
        Paragraph(f"<b>App monitorate:</b> {n_apps}", body_style),
        Paragraph(f"<b>Quarter coperti:</b> {q_labels[-1]} → {q_labels[0]}", body_style),
    ], [
        Paragraph(f"<b>App iOS:</b> {len(ios_data)}", body_style),
        Paragraph(f"<b>App Android:</b> {len(android_data)}", body_style),
    ]]
    summary_table = Table(summary_data, colWidths=[8.5 * cm, 8.5 * cm])
    summary_table.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), colors.HexColor("#EEF2F7")),
        ("TOPPADDING",    (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING",   (0, 0), (-1, -1), 10),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 10),
        ("GRID",          (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
    ]))
    story.append(summary_table)
    story.append(PageBreak())

    # ══════════════════════════════════════════════════════
    # PAG 2: GRAFICI
    # ══════════════════════════════════════════════════════
    story.append(Paragraph("Dashboard Download", h1_style))
    story.append(HRFlowable(width="100%", thickness=1.5,
                             color=colors.HexColor(C_ACCENT)))
    story.append(Spacer(1, 0.3 * cm))

    if rows:
        buf_q = chart_downloads_by_quarter(rows, quarters)
        story.append(RLImage(buf_q, width=16 * cm, height=5 * cm))
        story.append(Spacer(1, 0.5 * cm))

        buf_top = chart_top_apps(rows, quarters, n=min(10, len(rows)))
        story.append(RLImage(buf_top, width=16 * cm,
                             height=max(3, min(10, len(rows)) * 0.4 + 1) * cm))
        story.append(Spacer(1, 0.5 * cm))

        if len(rows) >= 2:
            buf_trend = chart_trend_lines(rows, quarters, n=min(5, len(rows)))
            story.append(RLImage(buf_trend, width=14 * cm, height=5 * cm))
    else:
        story.append(Paragraph("Nessun dato di download disponibile.", note_style))

    story.append(PageBreak())

    # ══════════════════════════════════════════════════════
    # PAG 3+: TABELLA DETTAGLIO
    # ══════════════════════════════════════════════════════
    story.append(Paragraph("Dettaglio Download per App e Quarter", h1_style))
    story.append(HRFlowable(width="100%", thickness=1.5,
                             color=colors.HexColor(C_ACCENT)))
    story.append(Spacer(1, 0.3 * cm))
    story.append(Paragraph(
        f"La tabella riporta, per ciascuna applicazione, i download (iOS) e le installazioni (Android) "
        f"per quarter. I quarter coperti sono: {', '.join(reversed(q_labels))}. "
        f"Il quarter corrente ({q_labels[0]}) include solo i mesi già trascorsi. "
        f"La colonna totale somma solo questi quarter (non il lifecycle completo).",
        body_style
    ))
    story.append(Spacer(1, 0.3 * cm))

    # Intestazione tabella
    # Colonne: App | Piatt. | [per ogni quarter: iOS | And | Tot] | Totale
    def _th(t):
        return Paragraph(f"<b>{t}</b>", th_style)

    header = [_th("App"), _th("Piatt.")]
    for label in q_labels:
        header += [_th(f"iOS\n{label}"), _th(f"And\n{label}"), _th(f"Tot\n{label}")]
    header.append(_th("Totale\n4Q"))

    table_data = [header]

    for r in rows:
        row_cells = [
            Paragraph(r["name"], td_name_style),
            Paragraph(r["presence"].replace("Solo ", "").replace("Entrambe", "iOS+And"), td_style),
        ]
        for label in q_labels:
            row_cells += [
                Paragraph(_fmt(r.get(f"ios_{label}", 0)), td_style),
                Paragraph(_fmt(r.get(f"and_{label}", 0)), td_style),
                Paragraph(_fmt(r.get(f"tot_{label}", 0)),
                          ParagraphStyle("TDB", fontSize=7, alignment=TA_CENTER,
                                         fontName="Helvetica-Bold")),
            ]
        row_cells.append(
            Paragraph(_fmt(r["total"]),
                      ParagraphStyle("TDTot", fontSize=7, alignment=TA_CENTER,
                                     fontName="Helvetica-Bold",
                                     textColor=colors.HexColor(C_ACCENT)))
        )
        table_data.append(row_cells)

    # Riga totali
    tot_row = [
        Paragraph("<b>TOTALE</b>", ParagraphStyle("TDTotRow", fontSize=7,
                                                   fontName="Helvetica-Bold")),
        Paragraph("", td_style),
    ]
    grand_total = 0
    for label in q_labels:
        ios_q = sum(r.get(f"ios_{label}", 0) for r in rows)
        and_q = sum(r.get(f"and_{label}", 0) for r in rows)
        tot_q = ios_q + and_q
        grand_total += tot_q
        tot_row += [
            Paragraph(_fmt(ios_q), ParagraphStyle("TDB2", fontSize=7, alignment=TA_CENTER,
                                                   fontName="Helvetica-Bold")),
            Paragraph(_fmt(and_q), ParagraphStyle("TDB2", fontSize=7, alignment=TA_CENTER,
                                                   fontName="Helvetica-Bold")),
            Paragraph(_fmt(tot_q), ParagraphStyle("TDB2", fontSize=7, alignment=TA_CENTER,
                                                   fontName="Helvetica-Bold")),
        ]
    tot_row.append(Paragraph(_fmt(grand_total),
                              ParagraphStyle("TDGrand", fontSize=7, alignment=TA_CENTER,
                                             fontName="Helvetica-Bold",
                                             textColor=colors.HexColor(C_ACCENT))))
    table_data.append(tot_row)

    # Larghezze colonne: App(3.2) + Piatt.(1.2) + N_Q*(iOS+And+Tot) + Totale(1.5)
    n_q = len(q_labels)
    col_w = [3.2 * cm, 1.1 * cm] + [1.1 * cm, 1.1 * cm, 1.3 * cm] * n_q + [1.5 * cm]

    detail_table = Table(table_data, colWidths=col_w, repeatRows=1)

    style_cmds = [
        ("BACKGROUND",    (0, 0), (-1, 0),   colors.HexColor(C_PRIMARY)),
        ("TOPPADDING",    (0, 0), (-1, -1),  4),
        ("BOTTOMPADDING", (0, 0), (-1, -1),  4),
        ("LEFTPADDING",   (0, 0), (-1, -1),  2),
        ("RIGHTPADDING",  (0, 0), (-1, -1),  2),
        ("GRID",          (0, 0), (-1, -1),  0.3, colors.HexColor("#CCCCCC")),
        ("BACKGROUND",    (0, -1), (-1, -1), colors.HexColor("#DDE5F0")),
        ("VALIGN",        (0, 0), (-1, -1),  "MIDDLE"),
    ]
    # Zebra stripes + evidenza colonna "Tot" per ogni quarter
    for i, _ in enumerate(rows):
        row_i = i + 1
        bg = colors.HexColor("#F5F7FA") if i % 2 == 0 else colors.white
        style_cmds.append(("BACKGROUND", (0, row_i), (-1, row_i), bg))

    # Sfumatura colonne "Tot quarter" e colonna totale periodo
    for q_idx in range(n_q):
        col_tot = 2 + q_idx * 3 + 2
        style_cmds.append(("BACKGROUND", (col_tot, 1), (col_tot, len(rows)),
                            colors.HexColor("#EDF1F8")))
    style_cmds.append(("BACKGROUND", (-1, 1), (-1, len(rows)),
                        colors.HexColor("#E3EAF8")))

    detail_table.setStyle(TableStyle(style_cmds))
    story.append(detail_table)
    story.append(Spacer(1, 0.2 * cm))
    story.append(Paragraph(
        "Fonte: Apple App Store Connect Sales Reports (MONTHLY/SALES/SUMMARY) · "
        "Google Play Console Cloud Storage (stats/installs/*.csv). "
        "I download iOS contano solo i Product Type Identifier 1, 1F, 1T (download + redownload). "
        "Le installazioni Android usano la metrica configurata nei CSV overview "
        "(default: 'Daily User Installs', con fallback configurabili).",
        note_style
    ))

    doc.build(story, onFirstPage=lambda c, d: None, onLaterPages=_header_footer)
    print(f"\n✅ Report salvato: {output_path}")


# ═══════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════

if __name__ == "__main__":
    print("🚀 Webmapp Mobile App Download Report Generator")
    print("=" * 50)

    quarters = get_quarters(N_QUARTERS)
    print(f"\nQuarter coperti: {', '.join(l for _, _, _, l in quarters)}")

    ios_data     = fetch_ios_data(quarters)
    android_data = fetch_android_data(quarters)

    # Salva cache JSON
    cache = {
        "generated_at": datetime.now().isoformat(),
        "quarters":     [l for _, _, _, l in quarters],
        "ios":          ios_data,
        "android":      android_data,
    }
    os.makedirs("cache", exist_ok=True)
    cache_path = os.path.join("cache", "data_cache.json")
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, ensure_ascii=False)
    print(f"\n💾 Cache salvata in {cache_path}")

    output = f"webmapp_report_{datetime.now().strftime('%Y-%m')}.pdf"
    print("\n📄 Generazione PDF...")
    genera_pdf(ios_data, android_data, quarters, output)
    print("\nFatto! Apri il file:", output)
