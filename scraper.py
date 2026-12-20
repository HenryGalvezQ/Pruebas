import os
import re
import json
import time
import traceback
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


def save_debug(page, reason):
    print(f"[DEBUG] Guardando evidencia por: {reason}")
    try:
        page.screenshot(path="debug_error.png", full_page=True)
    except Exception as e:
        print(f"[DEBUG] No se pudo guardar screenshot: {e}")
    try:
        with open("debug_page.html", "w", encoding="utf-8") as f:
            f.write(page.content())
    except Exception as e:
        print(f"[DEBUG] No se pudo guardar HTML: {e}")
    try:
        meta = {
            "reason": reason,
            "url": page.url,
            "title": page.title(),
            "text_preview": page.inner_text("body")[:2000],
            "console_logs": console_logs,
        }
    except Exception as e:
        meta = {"reason": reason, "error": str(e)}
    save_json("debug_meta.json", meta)


def find_code_input(page):
    candidates = [
        page.locator('input[name*="codigo" i]').first,
        page.locator('input[id*="codigo" i]').first,
        page.locator('input[placeholder*="000-00000-00"]').first,
        page.locator('input[placeholder*="024"]').first,
        page.get_by_label(re.compile("Código Lugar de Producción", re.I)).first,
        page.locator('input[type="text"]:visible').first,
        page.locator('input:not([type="hidden"]):not([type="submit"]):not([type="button"]):visible').first,
    ]
    for loc in candidates:
        try:
            if loc.count() > 0 and loc.is_visible():
                return loc
        except Exception:
            continue
    return None


def find_date_input(page, code_input):
    candidates = [
        page.locator('input[type="date"]:visible').first,
        page.locator('input[name*="fecha" i]').first,
        page.locator('input[id*="fecha" i]').first,
        page.get_by_label(re.compile("Fecha", re.I)).first,
    ]
    for loc in candidates:
        try:
            if loc.count() > 0 and loc.is_visible():
                return loc
        except Exception:
            continue
    # Fallback: otro input de texto visible distinto al de código
    text_inputs = page.locator('input[type="text"]:visible')
    for i in range(text_inputs.count()):
        el = text_inputs.nth(i)
        try:
            if el.is_visible() and el != code_input:
                return el
        except Exception:
            continue
    return None


def main():
    print(f"[INFO] Iniciando prueba CMTD | CLP={CLP} | Fecha={FECHA}")

    with Camoufox(
        headless=False,
        os="windows",
        humanize=True,
        locale="es-PE",
        geoip=True,
        # IMPORTANTE: NO usar block_images=True -> WAF detection issue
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
                    try:
                        body = {"_parse_error": str(e), "_text": response.text()[:500]}
                    except Exception:
                        body = {"_parse_error": str(e)}
                captured[url] = {"status": response.status, "json": body}
                print(f"[NET] Capturado: {response.status} {url}")

        page.on("response", on_response)

        print("[INFO] Navegando a CMTD...")
        page.goto(URL, wait_until="domcontentloaded", timeout=90000)
        try:
            page.wait_for_load_state("networkidle", timeout=30000)
        except Exception:
            print("[WARN] networkidle no alcanzado en 30s, continuando...")

        # Esperar hasta 60s a que aparezca el input o se resuelva Turnstile
        print("[INFO] Esperando formulario / Turnstile...")
        code_input = None
        deadline = time.time() + 60
        while time.time() < deadline:
            code_input = find_code_input(page)
            if code_input:
                break
            # Mostrar avance si hay iframe de Cloudflare
            try:
                cf = page.locator('iframe[src*="challenges.cloudflare.com"]').count()
                if cf > 0:
                    print("[INFO] Turnstile presente, esperando resolución...")
            except Exception:
                pass
            page.wait_for_timeout(2000)

        if not code_input:
            save_debug(page, "No se encontró input de Código tras 60s")
            raise RuntimeError("No se encontró el input de Código de Lugar de Producción")

        code_input.fill(CLP)
        print(f"[INFO] CLP escrito: {CLP}")
        page.wait_for_timeout(800)

        date_input = find_date_input(page, code_input)
        if date_input:
            input_type = date_input.get_attribute("type") or "text"
            if input_type == "date":
                dd, mm, yyyy = FECHA.split("/")
                date_input.fill(f"{yyyy}-{mm}-{dd}")
            else:
                date_input.fill(FECHA)
            print(f"[INFO] Fecha escrita: {FECHA} ({input_type})")
        else:
            print("[WARN] No se encontró input de fecha; usando valor por defecto del sitio.")

        page.wait_for_timeout(1500)

        # Esperar a que el botón Consultar exista y esté habilitado (Turnstile listo)
        print("[INFO] Esperando botón Consultar habilitado...")
        btn = page.get_by_role("button", name=re.compile("Consultar", re.I)).first
        if btn.count() == 0:
            btn = page.locator('button:has-text("Consultar")').first
        if btn.count() == 0:
            save_debug(page, "No se encontró botón Consultar")
            raise RuntimeError("No se encontró el botón Consultar")

        btn_deadline = time.time() + 45
        while time.time() < btn_deadline:
            try:
                if btn.is_visible() and btn.is_enabled():
                    break
            except Exception:
                pass
            page.wait_for_timeout(1500)

        print("[INFO] Pulsando Consultar...")
        btn.click(force=True)

        # Esperar respuestas
        start = time.time()
        while time.time() - start < 90:
            if len(captured) >= 3:
                break
            page.wait_for_timeout(1000)
        page.wait_for_timeout(4000)

        page.screenshot(path="debug.png", full_page=True)
        save_json("console_logs.json", console_logs)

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
            print("  [ERROR] No se capturó ficha con direccion.")
        print(f"[INFO] Semanas MTD capturadas: {len(resumen['mtd_semanas'])}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[FATAL] {e}")
        traceback.print_exc()
        raise
