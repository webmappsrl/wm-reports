"""
test_api.py — Testa la connessione a App Store Connect API e Google Play API
Esegui con: python -m test.test_api  (o python test/test_api.py)
"""
import jwt, time, requests, json, gzip, io

# ── App Store Connect ─────────────────────────────────────────────────────────
KEY_ID    = "Y28CRPWQBW"
ISSUER_ID = "69a6de8e-f769-47e3-e053-5b8c7c11a4d1"
KEY_FILE  = "credentials/AuthKey_Y28CRPWQBW.p8"

print("=" * 50)
print("TEST 1: App Store Connect — Lista App")
print("=" * 50)

token = None
headers = {}
first_app_id = None

try:
    with open(KEY_FILE, "r") as f:
        private_key = f.read()

    token = jwt.encode(
        payload={
            "iss": ISSUER_ID,
            "iat": int(time.time()),
            "exp": int(time.time()) + 1200,
            "aud": "appstoreconnect-v1",
        },
        key=private_key,
        algorithm="ES256",
        headers={"kid": KEY_ID}
    )
    print("✅ JWT generato")

    headers = {"Authorization": f"Bearer {token}"}
    r = requests.get("https://api.appstoreconnect.apple.com/v1/apps",
                     headers=headers, params={"limit": 5, "fields[apps]": "name"})

    print(f"Status: {r.status_code}")
    if r.ok:
        apps = r.json().get("data", [])
        print(f"✅ Connessione OK! App trovate: {len(apps)}")
        for app in apps:
            a = app["attributes"]
            print(f"  • {a.get('name')} — ID: {app['id']}")
        if apps:
            first_app_id = apps[0]["id"]
    else:
        print(f"❌ Errore: {r.text[:400]}")

except FileNotFoundError:
    print(f"❌ File {KEY_FILE} non trovato.")
except Exception as e:
    print(f"❌ Errore: {e}")

# ── Test Analytics Reports (Download) ─────────────────────────────────────────
print("\n" + "=" * 50)
print("TEST 2: Analytics Reports API — Download")
print("=" * 50)

if first_app_id and headers:
    BASE = "https://api.appstoreconnect.apple.com"

    # Step 1: GET existing report requests
    print(f"\n2a. GET analyticsReportRequests per app {first_app_id}...")
    r = requests.get(f"{BASE}/v1/apps/{first_app_id}/analyticsReportRequests",
                     headers=headers,
                     params={"filter[accessType]": "ONGOING"})
    print(f"    Status: {r.status_code}")
    if r.ok:
        data = r.json().get("data", [])
        print(f"    ✅ OK — {len(data)} report request(s) trovati")
        req_id = data[0]["id"] if data else None
    else:
        print(f"    ❌ {r.json().get('errors', [{}])[0].get('detail', r.text[:200])}")
        req_id = None

    # Step 2: POST create report request (if none exists)
    if r.ok and not req_id:
        print(f"\n2b. POST creo report request ONGOING...")
        payload = {
            "data": {
                "type": "analyticsReportRequests",
                "attributes": {"accessType": "ONGOING"},
                "relationships": {
                    "app": {"data": {"type": "apps", "id": str(first_app_id)}}
                },
            }
        }
        r2 = requests.post(f"{BASE}/v1/analyticsReportRequests",
                           headers={**headers, "Content-Type": "application/json"},
                           json=payload)
        print(f"    Status: {r2.status_code}")
        if r2.ok:
            req_id = r2.json().get("data", {}).get("id")
            print(f"    ✅ Creato! ID: {req_id}")
        else:
            print(f"    ❌ {r2.json().get('errors', [{}])[0].get('detail', r2.text[:200])}")

    # Step 3: List reports
    if req_id:
        print(f"\n2c. GET reports per request {req_id[:20]}...")
        r3 = requests.get(f"{BASE}/v1/analyticsReportRequests/{req_id}/reports",
                          headers=headers,
                          params={"filter[category]": "APP_STORE_COMMERCE",
                                  "fields[analyticsReports]": "category,name",
                                  "limit": 50})
        print(f"    Status: {r3.status_code}")
        if r3.ok:
            reports = r3.json().get("data", [])
            print(f"    ✅ {len(reports)} report(s) disponibili:")
            dl_report_id = None
            for rpt in reports:
                name = rpt.get("attributes", {}).get("name", "?")
                print(f"       • {name} (id={rpt['id'][:20]}...)")
                if name == "App Downloads":
                    dl_report_id = rpt["id"]

            # Step 4: Get instances
            if dl_report_id:
                print(f"\n2d. GET istanze mensili per 'App Downloads'...")
                r4 = requests.get(f"{BASE}/v1/analyticsReports/{dl_report_id}/instances",
                                  headers=headers,
                                  params={"filter[granularity]": "MONTHLY",
                                          "limit": 5})
                print(f"    Status: {r4.status_code}")
                if r4.ok:
                    instances = r4.json().get("data", [])
                    print(f"    ✅ {len(instances)} istanza/e:")
                    for inst in instances:
                        pd = inst.get("attributes", {}).get("processingDate", "?")
                        print(f"       • {pd}")
                else:
                    print(f"    ❌ {r4.text[:200]}")
            else:
                print("\n    ⚠️  Report 'App Downloads' non trovato nella lista")
        else:
            print(f"    ❌ {r3.text[:200]}")
else:
    print("⚠️  Saltato (nessuna app o token non disponibile)")

# ── Test Sales Reports ────────────────────────────────────────────────────────
print("\n" + "=" * 50)
print("TEST 3: Sales Reports API (vendorNumber=87872021)")
print("=" * 50)

if headers:
    r = requests.get("https://api.appstoreconnect.apple.com/v1/salesReports",
                     headers=headers,
                     params={
                         "filter[frequency]": "MONTHLY",
                         "filter[reportDate]": "2026-02",
                         "filter[reportType]": "SALES",
                         "filter[reportSubType]": "SUMMARY",
                         "filter[vendorNumber]": "87872021",
                     })
    print(f"Status: {r.status_code}")
    if r.ok and r.content:
        try:
            text = gzip.decompress(r.content).decode("utf-8")
            lines = text.strip().split("\n")
            print(f"✅ Report scaricato! {len(lines)} righe")
            print(f"Colonne: {lines[0][:150]}")
            for line in lines[1:4]:
                print(f"  {line[:150]}")
        except Exception as e:
            print(f"Decompressione fallita: {e}")
    else:
        err = r.json().get("errors", [{}])[0] if r.text.startswith("{") else {}
        print(f"❌ {err.get('detail', r.text[:300])}")
else:
    print("⚠️  Saltato (token non disponibile)")

# ── Google Play ───────────────────────────────────────────────────────────────
print("\n" + "=" * 50)
print("TEST 4: Google Play Developer API")
print("=" * 50)

CREDENTIALS_FILE = "credentials/ethereal-aria-490012-g1-6ed974f9a433.json"
TEST_PACKAGE = "it.webmapp.sicai"

try:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(
        CREDENTIALS_FILE,
        scopes=["https://www.googleapis.com/auth/androidpublisher"]
    )
    service = build("androidpublisher", "v3", credentials=creds)
    print("✅ Credenziali Google caricate")

    resp = service.reviews().list(
        packageName=TEST_PACKAGE,
        maxResults=5
    ).execute()

    reviews = resp.get("reviews", [])
    print(f"✅ Connessione OK! Recensioni trovate per {TEST_PACKAGE}: {len(reviews)}")
    for r in reviews[:3]:
        comment = r["comments"][0]["userComment"]
        print(f"  • ⭐{comment['starRating']} — {comment.get('text','')[:80]}")

except ImportError:
    print("❌ Installa: pip install google-api-python-client google-auth")
except Exception as e:
    print(f"❌ Errore Google Play: {e}")

print("\n" + "=" * 50)
print("RIEPILOGO")
print("=" * 50)
print("Se il TEST 2 o 3 mostra ❌ 403, serve una chiave API con ruolo Amministratore.")
print("Fatto!")
