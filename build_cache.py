#!/usr/bin/env python3
"""Genera dist/cache.json (la precaché de formatos soportados) SIN Bun.

El script oficial (`npm run cache:build`) necesita Bun + Puppeteer; este hace lo
mismo con Playwright y el Chrome del sistema (igual que los motores del
downloader): abre la SPA compilada, espera a que construya la lista de formatos
y guarda `printSupportedFormatCache()` en dist/cache.json.

Sin esa caché, CADA visitante paga la construcción de la lista de formatos al
abrir la página (decenas de segundos inicializando los motores WASM).

Uso:
    python build_cache.py            # levanta un servidor propio sobre dist/
    python build_cache.py --url http://localhost:8688/convert/   # usar el servicio

Ejecutar después de cada `npm run build` (el build vacía dist/ y se lleva la caché).
"""

import argparse
import json
import os
import sys
import threading

from serve import DIST_DIR, create_server

TIMEOUT_S = 300


def main(argv=None):
    parser = argparse.ArgumentParser(description="Genera dist/cache.json con Playwright")
    parser.add_argument("--url", default=None,
                        help="URL de la SPA ya servida (si no, se sirve dist/ en un puerto efímero)")
    args = parser.parse_args(argv)

    if not os.path.isfile(os.path.join(DIST_DIR, "index.html")):
        print("[error] No existe dist/. Ejecuta antes: npm install && npm run build")
        return 1

    out_path = os.path.join(DIST_DIR, "cache.json")
    if os.path.isfile(out_path):
        os.remove(out_path)     # forzar regeneración completa

    server = None
    url = args.url
    if not url:
        server = create_server(host="127.0.0.1", port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/convert/"

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[error] Falta playwright: pip install playwright (usa el Chrome del sistema)")
        return 1

    print(f"[cache] Abriendo {url} (la primera construcción tarda un rato)…")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            done = threading.Event()
            page.on("console",
                    lambda m: done.set() if "Built initial format list" in m.text else None)
            page.goto(url, timeout=60000)
            for _ in range(TIMEOUT_S // 5):
                if done.is_set():
                    break
                page.wait_for_timeout(5000)
            if not done.is_set():
                print("[error] La SPA no terminó de construir la lista de formatos.")
                return 1
            cache = page.evaluate("printSupportedFormatCache()")
            browser.close()
    finally:
        if server is not None:
            server.shutdown()

    data = json.loads(cache)    # validar antes de escribir
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    print(f"[cache] Guardado {out_path} ({len(data)} motores, "
          f"{os.path.getsize(out_path) // 1024} KiB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
