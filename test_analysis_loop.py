#!/usr/bin/env python3
"""
Test a loop: chiama l'API OpenAI per l'analisi finché non riceve una risposta valida.
Uso: dalla root del progetto (dove c'è credentials/):
  .venv-claude-reports/bin/python3 test_analysis_loop.py
"""
import os
import sys
import time

# Assicurati di essere nella directory del progetto (dove sta store_api e credentials)
os.chdir(os.path.dirname(os.path.abspath(__file__)))

from store_api import get_openai_api_key, OPENAI_API_KEY_FILE

def _key_source():
    """Restituisce (chiave, 'file'|'env'|'') per capire da dove arriva la chiave."""
    path = OPENAI_API_KEY_FILE
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                key = (f.readline() or "").strip()
            if key:
                return key, "file"
        except Exception:
            pass
    key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    return (key, "env") if key else ("", "")

def main():
    from store_api import fetch_analysis

    api_key, source = _key_source()
    if not api_key:
        print("ERRORE: Chiave OpenAI non trovata.")
        print("  File atteso: credentials/openai_api_key.txt (prima riga = API key)")
        print("  Oppure: export OPENAI_API_KEY=sk-...")
        sys.exit(1)
    print(f"Chiave usata: da {source.upper()} — {len(api_key)} caratteri (inizia con {api_key[:12]}...)")

    summary = """=== DOWNLOAD / INSTALLAZIONI ===
App: Test App
Periodo: Apr 2025 – Mar 2026 (12 mesi).
Totale nel periodo: 15.000 (iOS: 5.000, 33%; Android: 10.000, 67%).

Dettaglio mensile:
  Apr 2025: iOS 400, Android 800, totale 1.200
  Mag 2025: iOS 450, Android 900, totale 1.350
  ...
Riepilogo per quarter:
  Q1 2026: totale 3.000 (iOS 1.000, Android 2.000).
  Q4 2025: totale 4.500 (iOS 1.500, Android 3.000).
"""

    max_attempts = 10
    attempt = 0
    last_err = None
    while attempt < max_attempts:
        attempt += 1
        print(f"\n--- Tentativo {attempt}/{max_attempts} ---")
        content, err = fetch_analysis(api_key, summary)
        if content:
            print("OK: Analisi ricevuta.")
            print("Anteprima (primi 300 caratteri):")
            print("-" * 40)
            print(content[:300] + "..." if len(content) > 300 else content)
            print("-" * 40)
            return
        last_err = err or "risposta vuota"
        print("Fallito:", last_err)
        if attempt < max_attempts:
            print("Riprovo tra 3 secondi...")
            time.sleep(3)
    print(f"\nDopo {max_attempts} tentativi nessuna risposta valida. Ultimo errore: {last_err}")
    sys.exit(1)

if __name__ == "__main__":
    main()
