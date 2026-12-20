import os
import re
import json
import time
import random
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo
from patchright.sync_api import sync_playwright

CLP = os.getenv("CLP", "024-40800-01")
FECHA_ISO = os.getenv("FECHA_CONSULTA") or datetime.now(ZoneInfo("America/Lima")).strftime("%Y-%m-%d")
PROXY_URL = os.getenv("PROXY_URL") or None
URL = "https://cmtd.senasa.gob.pe/consulta-lp/mtd"

captured = {}
console_logs = []
nav_log = []


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def safe_debug(page, reason):
    print(f"[DEBUG] Guardando evidencia: {reason}")
    meta = {"reason": reason, "url": None, "title": None, "ready_state": None, "text_preview": None}
    try:
        meta["url"] = page.url
    except Exception as e:
        meta["url_error"] = str(e)
    try:
        meta["title"] = page.title()
    except Exception as e:
        meta["title_error"] = str(e)
    try:
        meta["ready_state"] = page.evaluate("() => document.readyState")
    except Exception as e:
        meta["ready_state_error"] = str(e)
    try:
        meta["text_preview"] = page.locator("body").inner_text(timeout=3000)[:1500]
    except Exception as e:
        meta["text_error"] = str(e)
    save_json("debug_meta.json", meta)
    try:
        page.screenshot(path="debug_error.png", full_page=True, timeout=8000)
    except Exception as e:
        print(f"[DEBUG] Screenshot falló: {e}")
    try:
        with open("debug_page.html", "w", encoding="utf-8") as f:
            f.write(page.content())
    except Exception as e:
        print(f"[DEBUG] content() falló: {e}")


def has_form(page):
    try:
        return page.locator('input[type="date"]').count() > 0
    except Exception:
        return False


def get_turnstile_token(page):
    try:
        return page.evaluate("""() => {
            const el = document.querySelector('input[name="cf-turnstile-response"]');
            return el ? el.value : '';
        }""")
    except Exception:
        return ""


def human_move(page):
    try:
        vp = page.viewport_size or {"width": 1366, "height": 768}
        for _ in range(random.randint(1, 3)):
            page.mouse.move(
                vp["width"] * (0.2 + 0.6 * random.random()),
                vp["height"] * (0.2 + 0.6 * random.random()),
                steps=random.randint(5, 15),
            )
            page.wait_for_timeout(random.randint(120, 350))
    except Exception:
        pass


def try_click_turnstile(page):
    """Intenta pulsar el widget/checkbox de Turnstile de forma humanizada."""
    # 1) Iframe de Cloudflare challenges
    try:
        iframe = page.locator('iframe[src*="challenges.cloudflare.com"]').first
        if iframe.count() > 0 and iframe.is_visible():
            box = iframe.bounding_box()
            if box:
                human_move(page)
                x = box["x"] + box["width"] * random.uniform(0.15, 0.45)
                y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
                page.mouse.move(x, y, steps=random.randint(8, 20))
                page.wait_for_timeout(random.randint(150, 400))
                page.mouse.click(x, y)
                print("[TS] Clic humanizado en iframe Turnstile")
                return True
    except Exception as e:
        print(f"[TS] Error con iframe: {e}")

    # 2) Contenedor .cf-turnstile
    try:
        cf_box = page.locator('.cf-turnstile').first
        if cf_box.count() > 0 and cf_box.is_visible():
            box = cf_box.bounding_box()
            if box:
                x = box["x"] + box["width"] * random.uniform(0.2, 0.4)
                y = box["y"] + box["height"] * random.uniform(0.4, 0.6)
                page.mouse.move(x, y, steps=15)
                page.wait_for_timeout(250)
                page.mouse.click(x, y)
                print("[TS] Clic humanizado en .cf-turnstile")
                return True
    except Exception as e:
        print(f"[TS] Error con .cf-turnstile: {e}")

    # 3) Checkbox dentro del frame de Turnstile
    try:
        fl = page.frame_locator('iframe[src*="challenges.cloudflare.com"]')
        cb = fl.locator('input[type="checkbox"]').first
        if cb.count() > 0:
            cb.click(timeout=3000, force=True)
            print("[TS] Clic directo en checkbox del frame")
            return True
    except Exception:
        pass

    return False


def main():
    print(f"[INFO] Iniciando prueba CMTD (Chromium/Patchright) | CLP={CLP} | Fecha={FECHA_ISO} | Proxy={PROXY_URL}")

    with sync_playwright() as p:
        launch_args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            "--window-size=1366,768",
            # WebGL por software (SwiftShader) para que Turnstile no pierda el contexto
            "--enable-webgl",
            "--ignore-gpu-blocklist",
            "--use-gl=angle",
            "--use-angle=swiftshader",
            "--enable-unsafe-swiftshader",
        ]

        browser = p.chromium.launch(headless=False, args=launch_args)

        context_kwargs = dict(
            viewport={"width": 1366, "height": 768},
            locale="es-PE",
            timezone_id="America/Lima",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        if PROXY_URL:
            context_kwargs["proxy"] = {"server": PROXY_URL}

        context = browser.new_context(**context_kwargs)

        # Init script extra anti-detección mínima
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            window.chrome = window.chrome || { runtime: {} };
            Object.defineProperty(navigator, 'languages', { get: () => ['es-PE', 'es', 'en'] });
        """)

        page = context.new_page()

        page.on("console", lambda msg: console_logs.append(f"{msg.type}: {msg.text}"))
        page.on(
            "framenavigated",
            lambda frame: nav_log.append({"ts": time.time(), "url": frame.url}),
        )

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

        # ---------- Carga inicial con polling y diagnóstico ----------
        form_ready = False
        last_click_ts = 0

        for attempt in range(1, 4):
            print(f"[INFO] Intento de carga {attempt}/3...")
            try:
                page.goto(URL, wait_until="commit", timeout=60000)
            except Exception as e:
                print(f"[WARN] goto falló en intento {attempt}: {e}")

            deadline = time.time() + 80
            last_report = 0

            while time.time() < deadline:
                if has_form(page):
                    form_ready = True
                    print("[INFO] Formulario detectado (input[type=date]).")
                    break

                if time.time() - last_report > 8:
                    last_report = time.time()
                    try:
                        ready = page.evaluate("() => document.readyState")
                        title = page.title()
                        cf_frames = page.locator('iframe[src*="challenges.cloudflare.com"]').count()
                        token = get_turnstile_token(page)
                        print(
                            f"[POLL] readyState={ready} | title={title!r} | "
                            f"cf_iframes={cf_frames} | token_len={len(token)} | url={page.url}"
                        )
                    except Exception as e:
                        print(f"[POLL] Error leyendo estado: {e}")

                token = get_turnstile_token(page)
                if token and len(token) > 10:
                    print("[INFO] Token Turnstile presente (>10).")
                elif time.time() - last_click_ts > 6:
                    if try_click_turnstile(page):
                        last_click_ts = time.time()
                else:
                    human_move(page)

                page.wait_for_timeout(1200)

            if form_ready:
                break

            if attempt < 3:
                print("[INFO] Esperando 8s y reintentando...")
                page.wait_for_timeout(8000)

        if not form_ready:
            save_json("nav_log.json", nav_log)
            save_json("console_logs.json", console_logs)
            safe_debug(page, "No se cargó el formulario tras 3 intentos")
            browser.close()
            raise RuntimeError("No cargó el formulario tras 3 intentos")

        # ---------- Rellenar inputs con setter nativo (React) ----------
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
            save_json("nav_log.json", nav_log)
            safe_debug(page, "NO_INPUTS al rellenar")
            browser.close()
            raise RuntimeError("No se encontraron inputs de código/fecha")

        # ---------- Esperar token Turnstile + botón habilitado ----------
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
        deadline = time.time() + 90
        clicked = False
        last_click_ts = 0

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

            token = get_turnstile_token(page)
            if not token and time.time() - last_click_ts > 6:
                if try_click_turnstile(page):
                    last_click_ts = time.time()
            elif st == "WAIT_BUTTON":
                human_move(page)

            page.wait_for_timeout(1200)

        if not clicked:
            save_json("nav_log.json", nav_log)
            save_json("console_logs.json", console_logs)
            safe_debug(page, "Turnstile no resolvió o botón no se habilitó en 90s")
            browser.close()
            raise RuntimeError("No se pudo pasar Turnstile / habilitar Consultar")

        # ---------- Esperar respuestas de los 5 endpoints ----------
        start = time.time()
        needed = {"lugarproduccion", "mtd", "certificado", "trampa", "controllegal"}
        while time.time() - start < 60:
            if needed.issubset(captured.keys()):
                break
            page.wait_for_timeout(1000)

        try:
            page.screenshot(path="debug.png", full_page=True, timeout=8000)
        except Exception as e:
            print(f"[WARN] screenshot final falló: {e}")

        save_json("nav_log.json", nav_log)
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

        browser.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[FATAL] {e}")
        traceback.print_exc()
        raise
