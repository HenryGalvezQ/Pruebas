import os
import re
import json
import time
import random
import traceback
import csv
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import openpyxl
from patchright.sync_api import sync_playwright

URL = "https://cmtd.senasa.gob.pe/consulta-lp/mtd"
FECHA_ISO = os.getenv("FECHA_CONSULTA") or datetime.now(ZoneInfo("America/Lima")).strftime("%Y-%m-%d")
PROXY_URL = os.getenv("PROXY_URL") or None
EXCEL_PATH = os.getenv("EXCEL_PATH", "data/clp_arequipa.xlsx")
OUT_DIR = Path("out")
RAW_DIR = OUT_DIR / "raw"

# SENASA bloquea ~5s el botón entre consultas
MIN_CLICK_GAP = float(os.getenv("MIN_CLICK_GAP", "5.2"))

captured_current = {}
console_logs = []
current_clp = None
api_request_started = False


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_clps_from_excel(path):
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"No existe el Excel: {p}")
    wb = openpyxl.load_workbook(p, data_only=True, read_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()

    header_row = None
    code_col = None
    region_col = None

    for i, row in enumerate(rows[:20]):
        for j, cell in enumerate(row):
            if not isinstance(cell, str):
                continue
            c = cell.strip()
            if ("Código" in c or "Codigo" in c) and ("Lugar" in c or "Producción" in c or "Register" in c):
                header_row = i
                code_col = j
            if "Región" in c or "Region" in c:
                region_col = j
        if header_row is not None:
            break

    if header_row is None or code_col is None:
        raise RuntimeError("No se encontró la columna de Código de Lugar de Producción en el Excel")

    clps = []
    seen = set()
    meta = {}

    for row in rows[header_row + 1:]:
        if code_col >= len(row):
            continue
        val = row[code_col]
        if val is None:
            continue
        s = str(val).strip()
        m = re.search(r"\b\d{3}-[0-9A-Za-z]{5}-\d{2}\b", s)
        if not m:
            continue
        code = m.group(0).upper()
        if code in seen:
            continue
        seen.add(code)
        clps.append(code)
        region = ""
        if region_col is not None and region_col < len(row) and row[region_col] is not None:
            region = str(row[region_col]).strip()
        meta[code] = {"region_excel": region}

    return clps, meta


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


def is_button_enabled(page):
    try:
        return page.evaluate("""() => {
            const b = Array.from(document.querySelectorAll('button'))
                .find(x => /consultar/i.test(x.textContent || ''));
            return !!(b && !b.disabled);
        }""")
    except Exception:
        return False


def try_click_turnstile(page):
    try:
        iframe = page.locator('iframe[src*="challenges.cloudflare.com"]').first
        if iframe.count() > 0 and iframe.is_visible():
            box = iframe.bounding_box()
            if box:
                x = box["x"] + box["width"] * random.uniform(0.2, 0.45)
                y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
                page.mouse.click(x, y)
                return True
    except Exception:
        pass
    try:
        cf_box = page.locator('.cf-turnstile').first
        if cf_box.count() > 0 and cf_box.is_visible():
            box = cf_box.bounding_box()
            if box:
                x = box["x"] + box["width"] * random.uniform(0.2, 0.4)
                y = box["y"] + box["height"] * random.uniform(0.4, 0.6)
                page.mouse.click(x, y)
                return True
    except Exception:
        pass
    return False


def reset_turnstile(page):
    try:
        page.evaluate("""() => {
            try {
                if (window.turnstile && window.turnstile.reset) {
                    const w = document.querySelector('.cf-turnstile');
                    if (w) window.turnstile.reset(w);
                    else window.turnstile.reset();
                }
            } catch(e) {}
        }""")
    except Exception:
        pass


def load_page(page):
    try:
        page.goto(URL, wait_until="domcontentloaded", timeout=90000)
    except Exception as e:
        print(f"[WARN] goto falló: {e}")

    deadline = time.time() + 60
    while time.time() < deadline:
        if has_form(page):
            return True
        page.wait_for_timeout(500)
    return False


def fill_form(page, clp, fecha_iso):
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
    """ % (json.dumps(clp), json.dumps(fecha_iso))
    return page.evaluate(fill_js)


def click_consultar_fast(page):
    try:
        btn = page.get_by_role("button", name=re.compile("Consultar", re.I)).first
        if btn.count() == 0:
            btn = page.locator('button:has-text("Consultar")').first
        btn.click(timeout=5000)
        return True
    except Exception as e:
        print(f"[WARN] click directo falló: {e}")
    try:
        btn = page.locator('button:has-text("Consultar")').first
        btn.click(force=True, timeout=5000)
        return True
    except Exception as e:
        print(f"[WARN] click force falló: {e}")
    return False


def wait_responses(page, timeout=35):
    needed = {"lugarproduccion", "mtd", "certificado", "trampa", "controllegal"}
    start = time.time()
    reset_done = False

    while time.time() - start < timeout:
        if api_request_started and not reset_done:
            reset_turnstile(page)
            reset_done = True

        if needed.issubset(captured_current.keys()):
            page.wait_for_timeout(150)
            return True

        page.wait_for_timeout(250)

    if not reset_done:
        reset_turnstile(page)
    return False


def process_one(page, clp, last_token, last_click_ts):
    global current_clp, api_request_started
    current_clp = clp
    captured_current.clear()
    api_request_started = False

    if not has_form(page):
        print(f"[{clp}] Formulario ausente; recargando página...")
        if not load_page(page):
            raise RuntimeError("No se pudo cargar el formulario")

    deadline = time.time() + 60
    last_ts_click = 0.0
    token = ""

    while time.time() < deadline:
        token = get_turnstile_token(page)
        fresh = bool(token and len(token) > 10 and token != last_token)
        enabled = is_button_enabled(page)
        gap_ok = (time.time() - last_click_ts) >= MIN_CLICK_GAP

        if fresh and enabled and gap_ok:
            break

        if not fresh and (time.time() - last_ts_click > 8):
            try_click_turnstile(page)
            last_ts_click = time.time()

        page.wait_for_timeout(250)
    else:
        raise RuntimeError("Timeout esperando token fresco / botón habilitado / gap 5s")

    print(f"[{clp}] Token OK (len={len(token)}), gap={time.time()-last_click_ts:.1f}s")

    res = fill_form(page, clp, FECHA_ISO)
    print(f"[{clp}] Fill: {res}")
    if "NO_INPUTS" in str(res):
        raise RuntimeError("NO_INPUTS al rellenar")

    if not click_consultar_fast(page):
        raise RuntimeError("No se pudo pulsar Consultar")

    click_ts = time.time()
    ok = wait_responses(page, timeout=35)

    ficha = captured_current.get("lugarproduccion", {}).get("json", {}).get("resultado")
    mtd = captured_current.get("mtd", {}).get("json", {}).get("resultado", [])
    trampas = captured_current.get("trampa", {}).get("json", {}).get("resultado")
    certs = captured_current.get("certificado", {}).get("json", {}).get("resultado")
    legal = captured_current.get("controllegal", {}).get("json", {}).get("resultado")

    if isinstance(ficha, dict) and ficha.get("direccion"):
        ficha["direccion"] = re.sub(r"\s+", " ", str(ficha["direccion"])).strip()

    raw = {
        "clp": clp,
        "fecha_consulta": FECHA_ISO,
        "timestamp": datetime.now(ZoneInfo("America/Lima")).isoformat(),
        "success": bool(ok and isinstance(ficha, dict) and ficha.get("direccion")),
        "endpoints": list(captured_current.keys()),
        "ficha": ficha,
        "mtd_semanas": mtd if isinstance(mtd, list) else [],
        "trampas": trampas if isinstance(trampas, list) else [],
        "certificados": certs if isinstance(certs, list) else [],
        "controllegal": legal if isinstance(legal, dict) else None,
        "raw_captured": captured_current,
    }
    save_json(RAW_DIR / f"{clp}.json", raw)
    return raw, token, click_ts


def consolidate(meta):
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(RAW_DIR.glob("*.json"))
    parcelas, mtd_rows, trampa_rows, legal_rows, errores = [], [], [], [], []

    for f in files:
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            errores.append({"clp": f.stem, "error": f"JSON inválido: {e}", "timestamp": ""})
            continue

        clp = raw.get("clp", f.stem)
        ficha = raw.get("ficha") or {}

        parcelas.append({
            "clp": clp,
            "region_excel": meta.get(clp, {}).get("region_excel", ""),
            "nombreProductor": ficha.get("nombreProductor", ""),
            "nombreLugar": ficha.get("nombreLugar", ""),
            "direccion": ficha.get("direccion", ""),
            "ubigeo": ficha.get("ubigeo", ""),
            "departamento": ficha.get("departamento", ""),
            "provincia": ficha.get("provincia", ""),
            "distrito": ficha.get("distrito", ""),
            "zona": ficha.get("zona", ""),
            "sector": ficha.get("sector", ""),
            "subsector": ficha.get("subsector", ""),
            "estadoCertificado": ficha.get("estadoCertificado", ""),
            "certificados_count": len(raw.get("certificados") or []),
            "success": raw.get("success", False),
            "timestamp": raw.get("timestamp", ""),
        })

        for w in raw.get("mtd_semanas") or []:
            mtd_rows.append({
                "clp": clp,
                "anio": w.get("anio", ""),
                "semana": w.get("semana", ""),
                "ceratitis": w.get("ceratitis", ""),
                "anasthepa": w.get("anasthepa", ""),
                "mtdTotal": w.get("mtdTotal", ""),
                "limit_mtdc": w.get("limit_mtdc", ""),
                "limit_mtda": w.get("limit_mtda", ""),
            })

        for t in raw.get("trampas") or []:
            trampa_rows.append({
                "clp": clp,
                "trampa": t.get("trampa", ""),
                "tipotrampa": t.get("tipotrampa", ""),
                "anio": t.get("anio", ""),
                "semana": t.get("semana", ""),
                "estado": t.get("estado", ""),
                "fecharegistro": t.get("fecharegistro", ""),
            })

        l = raw.get("controllegal")
        if isinstance(l, dict):
            legal_rows.append({
                "clp": clp,
                "tieneControlLegal": l.get("tieneControlLegal", ""),
                "tieneActa": l.get("tieneActa", ""),
                "cantidadActas": l.get("cantidadActas", ""),
                "tipoActaActual": l.get("tipoActaActual", ""),
                "tipoConclusionActual": l.get("tipoConclusionActual", ""),
                "nroActaActual": l.get("nroActaActual", ""),
                "fechaActaActual": l.get("fechaActaActual", ""),
                "mostrarAlerta": l.get("mostrarAlerta", ""),
                "mensaje": l.get("mensaje", ""),
            })

        if not raw.get("success", False):
            errores.append({"clp": clp, "error": "success=false", "timestamp": raw.get("timestamp", "")})

    def write_csv(path, rows, fieldnames):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            for r in rows:
                w.writerow(r)

    write_csv(OUT_DIR / "parcelas.csv", parcelas, [
        "clp", "region_excel", "nombreProductor", "nombreLugar", "direccion",
        "ubigeo", "departamento", "provincia", "distrito", "zona", "sector",
        "subsector", "estadoCertificado", "certificados_count", "success", "timestamp"
    ])
    write_csv(OUT_DIR / "mtd_historico.csv", mtd_rows, [
        "clp", "anio", "semana", "ceratitis", "anasthepa", "mtdTotal", "limit_mtdc", "limit_mtda"
    ])
    write_csv(OUT_DIR / "trampas.csv", trampa_rows, [
        "clp", "trampa", "tipotrampa", "anio", "semana", "estado", "fecharegistro"
    ])
    write_csv(OUT_DIR / "controllegal.csv", legal_rows, [
        "clp", "tieneControlLegal", "tieneActa", "cantidadActas", "tipoActaActual",
        "tipoConclusionActual", "nroActaActual", "fechaActaActual", "mostrarAlerta", "mensaje"
    ])
    write_csv(OUT_DIR / "errors.csv", errores, ["clp", "error", "timestamp"])

    print(f"[INFO] Consolidado: {len(parcelas)} parcelas, {len(mtd_rows)} filas MTD, {len(trampa_rows)} trampas, {len(legal_rows)} legal, {len(errores)} errores")


def main():
    print(f"[INFO] Batch CMTD optimizado | Excel={EXCEL_PATH} | Fecha={FECHA_ISO} | Proxy={PROXY_URL} | MIN_CLICK_GAP={MIN_CLICK_GAP}")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    clps, meta = load_clps_from_excel(EXCEL_PATH)
    print(f"[INFO] CLP únicos cargados desde Excel: {len(clps)}")
    (OUT_DIR / "clp_list.txt").write_text("\n".join(clps), encoding="utf-8")

    with sync_playwright() as p:
        launch_args = ["--no-sandbox", "--disable-dev-shm-usage"]
        browser = p.chromium.launch(headless=False, args=launch_args)
        context_kwargs = dict(no_viewport=True)
        if PROXY_URL:
            context_kwargs["proxy"] = {"server": PROXY_URL}
        context = browser.new_context(**context_kwargs)
        page = context.new_page()

        page.on("console", lambda msg: console_logs.append(f"{msg.type}: {msg.text}"))

        def on_request(request):
            global api_request_started
            if "/api/proxy/" in request.url:
                api_request_started = True

        def on_response(response):
            url = response.url
            if "/api/proxy/" in url:
                m = re.search(r"/api/proxy/([a-z]+)", url)
                ep = m.group(1) if m else "unknown"
                try:
                    body = response.json()
                except Exception as e:
                    body = {"_parse_error": str(e)}
                captured_current[ep] = {"url": url, "status": response.status, "json": body}
                print(f"[NET] {ep}: {response.status} {url}")

        page.on("request", on_request)
        page.on("response", on_response)

        if not load_page(page):
            save_json(OUT_DIR / "fatal.json", {"error": "No se pudo cargar la página inicial"})
            browser.close()
            raise RuntimeError("No se pudo cargar la página inicial")

        last_token = ""
        last_click_ts = 0.0
        errores = []
        total = len(clps)

        for idx, clp in enumerate(clps, 1):
            raw_path = RAW_DIR / f"{clp}.json"
            if raw_path.exists():
                try:
                    prev = json.loads(raw_path.read_text(encoding="utf-8"))
                    if prev.get("success"):
                        print(f"[{idx}/{total}] {clp} ya procesado, skip")
                        continue
                except Exception:
                    pass

            print(f"\n[{idx}/{total}] Procesando {clp}...")
            try:
                raw, token, click_ts = process_one(page, clp, last_token, last_click_ts)
                last_token = token
                last_click_ts = click_ts

                if raw.get("success"):
                    ficha = raw.get("ficha") or {}
                    print(f"[{clp}] OK | {ficha.get('direccion')}")
                else:
                    print(f"[{clp}] Parcial | endpoints={raw.get('endpoints')}")
                    errores.append({"clp": clp, "error": "parcial", "timestamp": raw.get("timestamp", "")})
            except Exception as e:
                print(f"[{clp}] ERROR: {e}")
                traceback.print_exc()
                errores.append({"clp": clp, "error": str(e), "timestamp": datetime.now(ZoneInfo("America/Lima")).isoformat()})
                try:
                    reset_turnstile(page)
                    if not has_form(page):
                        load_page(page)
                except Exception:
                    pass

        save_json(OUT_DIR / "console_logs.json", console_logs)
        browser.close()

    consolidate(meta)
    if errores:
        print(f"[WARN] Hubo {len(errores)} errores/parciales. Revisa out/errors.csv")


if __name__ == "__main__":
    main()
