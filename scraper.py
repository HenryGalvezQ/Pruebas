import os
import re
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from camoufox.sync_api import Camoufox

CLP = os.getenv("CLP", "024-40800-01")
FECHA = os.getenv("FECHA_CONSULTA") or datetime.now(ZoneInfo("America/Lima")).strftime("%d/%m/%Y")
URL = "https://cmtd.senasa.gob.pe/consulta-lp/mtd"

captured = {}
console_logs = []

def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def main():
    print(f"[INFO] Iniciando prueba CMTD | CLP={CLP} | Fecha={FECHA}")

    with Camoufox(
        headless=False,          # Bajo xvfb-run corre "con ventana" virtual
        os="windows",            # Spoofea huella Linux datacenter -> Windows desktop
        humanize=True,           # Movimientos y tiempos humanizados
        locale="es-PE",
        geoip=True,
        block_images=True,       # Más rápido y ligero
    ) as browser:
        context = browser.new_context(viewport={"width": 1366, "height": 768})
        page = context.new_page()

        page.on("console", lambda msg: console_logs.append(f"{msg.type}: {msg.text}"))

        def on_response(response):
            url = response.url
            if "/api/proxy/" in url and CLP in url:
                try:
                    body = response.json()
                except Exception as e:
                    body = {"_parse_error": str(e), "_text": response.text()[:500]}
                captured[url] = {
                    "status": response.status,
                    "json": body
                }
                print(f"[NET] Capturado: {response.status} {url}")

        page.on("response", on_response)

        print("[INFO] Navegando a CMTD...")
        page.goto(URL, wait_until="domcontentloaded", timeout=90000)

        # Esperar a que cargue Next.js y el widget de Turnstile
        page.wait_for_timeout(8000)

        # 1) Rellenar Código de Lugar de Producción
        # Selectores resilientes: label, placeholder o primer input de texto
        code_selectors = [
            'input[placeholder*="000-00000-00"]',
            'input[placeholder*="024"]',
            'input[type="text"]',
        ]
        code_input = None
        for sel in code_selectors:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                code_input = loc
                break
        if not code_input:
            raise RuntimeError("No se encontró el input de Código de Lugar de Producción")

        code_input.fill(CLP)
        print(f"[INFO] CLP escrito: {CLP}")

        # 2) Rellenar Fecha
        # Intentamos input type=date o input de texto cercano
        date_input = page.locator('input[type="date"]').first
        if date_input.count() > 0 and date_input.is_visible():
            # input type=date requiere YYYY-MM-DD
            yyyy, mm, dd = FECHA.split("/")[::-1] if len(FECHA.split("/")) == 3 else ("2026", "12", "20")
            # Reordenar correctamente: FECHA es DD/MM/YYYY
            dd, mm, yyyy = FECHA.split("/")
            date_input.fill(f"{yyyy}-{mm}-{dd}")
        else:
            text_inputs = page.locator('input[type="text"]')
            filled = False
            for i in range(text_inputs.count()):
                el = text_inputs.nth(i)
                if el.is_visible() and el != code_input:
                    # Heurística: el que no es el código
                    el.fill(FECHA)
                    filled = True
                    break
            if not filled:
                print("[WARN] No se encontró input de fecha explícito; usando fecha por defecto del sitio.")

        print(f"[INFO] Fecha escrita/verificada: {FECHA}")
        page.wait_for_timeout(1500)

        # 3) Esperar a Turnstile y pulsar Consultar
        # Turnstile managed suele resolverse solo en Camoufox; damos margen.
        page.wait_for_timeout(6000)

        consultar_btn = page.get_by_role("button", name=re.compile("Consultar", re.I)).first
        if consultar_btn.count() == 0:
            consultar_btn = page.locator('button:has-text("Consultar")').first

        if consultar_btn.count() == 0:
            raise RuntimeError("No se encontró el botón Consultar")

        print("[INFO] Pulsando Consultar...")
        consultar_btn.click(force=True)

        # 4) Esperar respuestas (hasta 90 segundos)
        start = time.time()
        while time.time() - start < 90:
            if len(captured) >= 3:  # ficha + mtd + trampa/control
                break
            page.wait_for_timeout(1000)

        # Margen extra para la 4ta respuesta
        page.wait_for_timeout(4000)

        # Evidencia visual
        page.screenshot(path="debug.png", full_page=True)
        save_json("console_logs.json", console_logs)

        # 5) Consolidar resumen de los campos inamovibles
        resumen = {
            "clp": CLP,
            "fecha_consulta": FECHA,
            "timestamp": datetime.now(ZoneInfo("America/Lima")).isoformat(),
            "endpoints_capturados": list(captured.keys()),
            "ficha": None,
            "mtd_semanas": [],
            "trampas": None,
            "controllegal": None,
        }

        for url, data in captured.items():
            js = data.get("json")
            if not isinstance(js, dict):
                continue
            res = js.get("resultado")
            if "/certificado/" in url or (isinstance(res, dict) and "direccion" in res):
                resumen["ficha"] = res
            elif "/mtd/" in url and isinstance(res, list):
                resumen["mtd_semanas"] = res
            elif "/trampa/" in url:
                resumen["trampas"] = res
            elif "/controllegal/" in url:
                resumen["controllegal"] = res

        save_json("resultado.json", resumen)
        save_json("raw_captured.json", captured)

        print("[INFO] Resumen de ficha:")
        if resumen["ficha"]:
            f = resumen["ficha"]
            print(f"  Dirección   : {f.get('direccion')}")
            print(f"  Productor   : {f.get('nombreProductor')}")
            print(f"  Lugar       : {f.get('nombreLugar')}")
            print(f"  Zona/Sector : {f.get('zona')} / {f.get('sector')} / {f.get('subsector')}")
            print(f"  Ubigeo      : {f.get('ubigeo')}")
        else:
            print("  [ERROR] No se capturó la ficha con direccion.")

        print(f"[INFO] Semanas MTD capturadas: {len(resumen['mtd_semanas'])}")

if __name__ == "__main__":
    main()
