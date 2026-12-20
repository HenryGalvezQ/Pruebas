import os
import re
import json
import time
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo
from camoufox.sync_api import Camoufox

CLP = os.getenv("CLP", "024-40800-01")
FECHA_ISO = os.getenv("FECHA_CONSULTA") or datetime.now(ZoneInfo("America/Lima")).strftime("%Y-%m-%d")
PROXY_URL = os.getenv("PROXY_URL") or None
URL = "https://cmtd.senasa.gob.pe/consulta-lp/mtd"

captured = {}
console_logs = []


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def safe_debug(page, reason):
    print(f"[DEBUG] Guardando evidencia: {reason}")
    meta = {"reason": reason, "url": None, "title": None, "text_preview": None}
    try:
        meta["url"] = page.url
    except Exception as e:
        meta["url_error"] = str(e)
    try:
        meta["title"] = page.title()
    except Exception as e:
        meta["title_error"] = str(e)
    try:
        meta["text_preview"] = page.locator("body").inner_text(timeout=3000)[:1500]
    except Exception as e:
        meta["text_error"] = str(e)
    save_json("debug_meta.json", meta)
    try:
        page.screenshot(path="debug_error.png", full_page=True, timeout=5000)
    except Exception as e:
        print(f"[DEBUG] Screenshot falló: {e}")
    try:
        with open("debug_page.html", "w", encoding="utf-8") as f:
            f.write(page.content())
    except Exception as e:
        print(f"[DEBUG] content() falló: {e}")


def main():
    print(f"[INFO] Iniciando prueba CMTD | CLP={CLP} | Fecha={FECHA_ISO} | Proxy={PROXY_URL}")

    camoufox_kwargs = dict(
        headless=False,
        os="windows",
        humanize=True,
        locale="es-PE",
        geoip=True,
    )
    if PROXY_URL:
        camoufox_kwargs["proxy"] = {"server": PROXY_URL}

    with Camoufox(**camoufox_kwargs) as browser:
        context = browser.new_context(viewport={"width": 1366, "height": 768})
        page = context.new_page()

        page.on("console", lambda msg: console_logs.append(f"{msg.type}: {msg.text}"))

        def on_response(response):
            url = response.url
            if "/api/proxy/" in url:
                m = re.search(r"/api/proxy/([a-z]+)", url)
                ep = m.group(1) if m else "unknown"
                try:
                    body = response.json()
                except Exception as e:
                    body = {"_parse_error": str(e)}
                captured[ep] = {"url": url, "status": response.status, "json": body}
                print(f"[NET] {ep}: {response.status} {url}")

        page.on("response", on_response)

        form_ready = False
        for attempt in range(1, 4):
            print(f"[INFO] Intento de carga {attempt}/3 ...")
            try:
                page.goto(URL, wait_until="domcontentloaded", timeout=90000)
            except Exception as e:
                print(f"[WARN] goto falló en intento {attempt}: {e}")

            try:
                page.wait_for_load_state("domcontentloaded", timeout=30000)
            except Exception:
                pass

            # Detectar challenge vs formulario
            try:
                page.wait_for_selector('input[type="date"]', timeout=25000, state="attached")
                form_ready = True
                print("[INFO] Formulario detectado (input[type=date]).")
                break
            except Exception:
                try:
                    title = page.title()
                except Exception:
                    title = "<timeout>"
                print(f"[WARN] Formulario no detectado. Título actual: {title!r}")
                try:
                    html_head = page.content()[:500]
                except Exception as e:
                    html_head = f"<no content: {e}>"
                print(f"[DEBUG] HTML head: {html_head!r}")

                if attempt < 3:
                    print("[INFO] Esperando 10s y reintentando...")
                    page.wait_for_timeout(10000)

        if not form_ready:
            safe_debug(page, "No se cargó el formulario tras 3 intentos")
            raise RuntimeError("No cargó el formulario tras 3 intentos (posible bloqueo Cloudflare o WARP fallido)")

        fill_js = """
        (function(code, date){
          var setVal = function(el, v){
            var d = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value');
            d.set.call(el, v);
            el.dispatchEvent(new Event('input', {bubbles:true}));
            el.dispatchEvent(new Event('change', {bubbles:true}));
          };
          var inputs = Array.prototype.slice.call(document.querySelectorAll('input'));
          var dateEl = inputs.filter(function(i){ return i.type === 'date'; })[0];
          var codeEl = inputs.filter(function(i){ return i.type !== 'date' && i.type !== 'hidden' && i.name !== 'cf-turnstile-response'; })[0];
          if (!dateEl || !codeEl) return 'NO_INPUTS';
          setVal(codeEl, code);
          setVal(dateEl, date);
          return 'OK code=' + codeEl.value + ' date=' + dateEl.value;
        })(%s, %s);
        """ % (json.dumps(CLP), json.dumps(FECHA_ISO))

        res = page.evaluate(fill_js)
        print(f"[INFO] Fill JS: {res}")
        if "NO_INPUTS" in str(res):
            safe_debug(page, "NO_INPUTS al rellenar")
            raise RuntimeError("No se encontraron inputs de código/fecha")

        click_js = """
        (function(){
          var t = document.querySelector('input[name="cf-turnstile-response"]');
          var ok = !!(t && t.value && t.value.length > 10);
          var b = Array.prototype.slice.call(document.querySelectorAll('button'))
                    .filter(function(x){ return /consultar/i.test(x.textContent); })[0];
          if (ok && b && !b.disabled) { b.click(); return 'CLICKED'; }
          return ok ? 'WAIT_BUTTON' : 'WAIT_TOKEN';
        })();
        """

        print("[INFO] Esperando token Turnstile y botón habilitado...")
        deadline = time.time() + 75
        clicked = False
        while time.time() < deadline:
            try:
                st = page.evaluate(click_js)
            except Exception as e:
                print(f"[WARN] Error evaluando Turnstile/click: {e}")
                st = "WAIT_TOKEN"
            if st == "CLICKED":
                clicked = True
                print("[INFO] Botón Consultar pulsado.")
                break
            page.wait_for_timeout(1000)

        if not clicked:
            safe_debug(page, "Turnstile no resolvió o botón no se habilitó en 75s")
            raise RuntimeError("No se pudo pasar Turnstile / habilitar Consultar")

        start = time.time()
        needed = {"lugarproduccion", "mtd", "certificado", "trampa", "controllegal"}
        while time.time() - start < 60:
            if needed.issubset(captured.keys()):
                break
            page.wait_for_timeout(1000)

        try:
            page.screenshot(path="debug.png", full_page=True, timeout=5000)
        except Exception as e:
            print(f"[WARN] screenshot final falló: {e}")
        save_json("console_logs.json", console_logs)
        save_json("raw_captured.json", captured)

        resumen = {
            "clp": CLP,
            "fecha_consulta": FECHA_ISO,
            "endpoints": list(captured.keys()),
            "ficha": captured.get("lugarproduccion", {}).get("json", {}).get("resultado"),
            "mtd_semanas": captured.get("mtd", {}).get("json", {}).get("resultado", []),
            "trampas": captured.get("trampa", {}).get("json", {}).get("resultado"),
            "certificados": captured.get("certificado", {}).get("json", {}).get("resultado"),
            "controllegal": captured.get("controllegal", {}).get("json", {}).get("resultado"),
        }
        save_json("resultado.json", resumen)

        f = resumen["ficha"]
        if isinstance(f, dict):
            print("=== FICHA ===")
            print("Dirección  :", f.get("direccion"))
            print("Productor  :", f.get("nombreProductor"))
            print("Lugar      :", f.get("nombreLugar"))
            print("Zona/Sector:", f.get("zona"), "/", f.get("sector"), "/", f.get("subsector"))
            print("Ubigeo     :", f.get("ubigeo"))
        else:
            print("[ERROR] No se capturó 'lugarproduccion' con la ficha.")
        print(f"Semanas MTD capturadas: {len(resumen['mtd_semanas'])}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[FATAL] {e}")
        traceback.print_exc()
        raise
