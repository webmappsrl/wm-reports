"""Test: Google Play Developer Reporting API + GCS — scoperta app e download"""
from google.oauth2 import service_account
from googleapiclient.discovery import build
from google.auth.transport.requests import Request
import requests

CREDENTIALS_FILE = "credentials/ethereal-aria-490012-g1-6ed974f9a433.json"
GCS_BUCKET       = "pubsite_prod_rev_06226380571864391430"
TEST_PACKAGE     = "it.webmapp.sicai"

# ── Credenziali base ────────────────────────────────────────
creds_reporting = service_account.Credentials.from_service_account_file(
    CREDENTIALS_FILE,
    scopes=["https://www.googleapis.com/auth/playdeveloperreporting"]
)
creds_reporting.refresh(Request())
token = creds_reporting.token
headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

# ══════════════════════════════════════════════════════════════
print("=" * 60)
print("TEST A: apps:search — scoperta app disponibili")
print("=" * 60)
try:
    service = build("playdeveloperreporting", "v1beta1", credentials=creds_reporting)
    result  = service.apps().search().execute()
    apps    = result.get("apps", [])
    print(f"App trovate: {len(apps)}")
    for a in apps:
        pkg = a.get("name", "").replace("apps/", "")
        print(f"  • {a.get('displayName', '?'):<40} {pkg}")
except Exception as e:
    print(f"Errore: {e}")

# ══════════════════════════════════════════════════════════════
print("\n" + "=" * 60)
print("TEST B: storePerformanceClusterMetricSet (store funnel)")
print("=" * 60)
try:
    url = (f"https://playdeveloperreporting.googleapis.com/v1beta1/"
           f"apps/{TEST_PACKAGE}/storePerformanceClusterMetricSet:query")
    payload = {
        "timelineSpec": {
            "aggregationPeriod": "MONTHLY",
            "startTime": {"year": 2025, "month": 10, "day": 1},
            "endTime":   {"year": 2026, "month": 3,  "day": 13},
        },
        "metrics": ["storeListingConversions", "storeListingVisitors"],
    }
    r = requests.post(url, headers=headers, json=payload)
    print(f"Status: {r.status_code}")
    print(r.text[:800])
except Exception as e:
    print(f"Errore: {e}")

# ══════════════════════════════════════════════════════════════
print("\n" + "=" * 60)
print("TEST C: GCS bucket — lista blob disponibili")
print("=" * 60)
try:
    from google.cloud import storage as gcs
    creds_gcs = service_account.Credentials.from_service_account_file(
        CREDENTIALS_FILE,
        scopes=["https://www.googleapis.com/auth/devstorage.read_only"],
    )
    client = gcs.Client(credentials=creds_gcs, project=creds_gcs.project_id)
    bucket = client.bucket(GCS_BUCKET)

    print(f"Bucket: {GCS_BUCKET}")
    print("Blob in stats/installs/ (max 20):")
    blobs = list(client.list_blobs(GCS_BUCKET, prefix="stats/installs/", max_results=20))
    if blobs:
        for b in blobs:
            print(f"  {b.name}  ({b.size:,} bytes)")
    else:
        print("  → nessun blob trovato")

    print("\nBlob root del bucket (max 10):")
    root_blobs = list(client.list_blobs(GCS_BUCKET, max_results=10))
    for b in root_blobs:
        print(f"  {b.name}")
    if not root_blobs:
        print("  → vuoto o accesso negato")

    # Prova download blob specifico
    # Prova tutte le varianti di path per un mese recente
    print(f"\nTest path per {TEST_PACKAGE} — gennaio 2026:")
    suffixes = ["_overview", "_app_version", "_country", "_device", ""]
    for sfx in suffixes:
        path = f"stats/installs/installs_{TEST_PACKAGE}_202601{sfx}.csv"
        blob = bucket.blob(path)
        try:
            raw  = blob.download_as_bytes()
            text = raw.decode("utf-16") if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else raw.decode("utf-8", errors="replace")
            lines = text.splitlines()
            print(f"  ✅ {path}  ({len(raw):,} bytes, {len(lines)} righe)")
            print(f"     Colonne: {lines[0][:300] if lines else '(vuoto)'}")
            if len(lines) > 1:
                print(f"     Prima riga dati: {lines[1][:200]}")
        except Exception:
            print(f"  ✗  {path}")

    # Cerca file recenti (2025-2026) per qualsiasi package
    print("\nBlob più recenti nel bucket (ordine inverso, max 10):")
    all_blobs = list(client.list_blobs(GCS_BUCKET, prefix="stats/installs/"))
    recent = sorted(all_blobs, key=lambda b: b.name, reverse=True)[:10]
    for b in recent:
        print(f"  {b.name}")

except ImportError:
    print("  pip install google-cloud-storage")
except Exception as e:
    print(f"Errore GCS: {type(e).__name__}: {e}")

# ══════════════════════════════════════════════════════════════
print("\n" + "=" * 60)
print("TEST D: crashRateMetricSet (verifica accesso vitals)")
print("=" * 60)
try:
    url = (f"https://playdeveloperreporting.googleapis.com/v1beta1/"
           f"apps/{TEST_PACKAGE}/crashRateMetricSet:query")
    payload = {
        "timelineSpec": {
            "aggregationPeriod": "MONTHLY",
            "startTime": {"year": 2025, "month": 10, "day": 1},
            "endTime":   {"year": 2026, "month": 3,  "day": 13},
        },
        "metrics": ["distinctUsers"],
    }
    r = requests.post(url, headers=headers, json=payload)
    print(f"Status: {r.status_code}")
    print(r.text[:500])
except Exception as e:
    print(f"Errore: {e}")

print("\nFatto!")
