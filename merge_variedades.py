import csv
import re
import os
from pathlib import Path
from datetime import datetime, date
from zoneinfo import ZoneInfo

import openpyxl

OUT_DIR = Path("out")
PARCELAS_CSV = OUT_DIR / "parcelas.csv"
EXCEL_PATH = Path(os.getenv("EXCEL_PATH", "data/clp_arequipa.xlsx"))
VARIEDADES_OUT = OUT_DIR / "parcelas_variedades.csv"
ENRIQUECIDAS_OUT = OUT_DIR / "parcelas_enriquecidas.csv"
HOY = datetime.now(ZoneInfo("America/Lima")).date()


def norm(s):
    if s is None:
        return ""
    s = str(s).strip().lower().replace("\n", " ").replace("\r", " ")
    s = re.sub(r"\s+", " ", s)
    for k, v in {"á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ñ": "n"}.items():
        s = s.replace(k, v)
    return s


def parse_date(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def load_parcelas():
    if not PARCELAS_CSV.exists():
        raise FileNotFoundError(f"No existe {PARCELAS_CSV}")
    with open(PARCELAS_CSV, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return rows, {r["clp"].strip().upper(): r for r in rows if r.get("clp")}


def load_variedades_from_excel(clps_interes):
    if not EXCEL_PATH.exists():
        raise FileNotFoundError(f"No existe el Excel: {EXCEL_PATH}")
    wb = openpyxl.load_workbook(EXCEL_PATH, data_only=True, read_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()

    header_row, cols = None, {}
    for i, row in enumerate(rows[:30]):
        found = {}
        for j, cell in enumerate(row):
            c = norm(cell)
            if not c:
                continue
            if "codigo" in c and ("lugar" in c or "produccion" in c or "register" in c):
                found["clp"] = j
            if "region" in c:
                found["region"] = j
            if "productor" in c or "farmer" in c:
                found["productor"] = j
            if "nombre del lugar" in c or "orchard name" in c:
                found["lugar"] = j
            if "variedades" in c or "grape varieties" in c:
                found["variedad"] = j
            if ("fecha de certificacion" in c or "certification date" in c) and "final" not in c:
                found["fecha_cert"] = j
            if "fecha final" in c or "certification final" in c:
                found["fecha_fin"] = j
        if "clp" in found and "variedad" in found:
            header_row, cols = i, found
            break

    if header_row is None:
        raise RuntimeError("No se encontró cabecera con Código/Variedades en el Excel")

    out = []
    for row in rows[header_row + 1:]:
        if "clp" not in cols or cols["clp"] >= len(row):
            continue
        raw_clp = row[cols["clp"]]
        if raw_clp is None:
            continue
        m = re.search(r"\b\d{3}-[0-9A-Za-z]{5}-\d{2}\b", str(raw_clp))
        if not m:
            continue
        clp = m.group(0).upper()
        if clp not in clps_interes:
            continue
        region = row[cols["region"]] if "region" in cols and cols["region"] < len(row) else ""
        productor = row[cols["productor"]] if "productor" in cols and cols["productor"] < len(row) else ""
        lugar = row[cols["lugar"]] if "lugar" in cols and cols["lugar"] < len(row) else ""
        variedad = row[cols["variedad"]] if cols["variedad"] < len(row) else ""
        fecha_cert = row[cols["fecha_cert"]] if "fecha_cert" in cols and cols["fecha_cert"] < len(row) else None
        fecha_fin = row[cols["fecha_fin"]] if "fecha_fin" in cols and cols["fecha_fin"] < len(row) else None

        variedad = str(variedad).strip() if variedad is not None else ""
        if not variedad:
            continue
        fc = parse_date(fecha_cert)
        ff = parse_date(fecha_fin)
        if ff:
            dias = (ff - HOY).days
            estado = "Vencido" if dias < 0 else ("Por vencer (≤30 días)" if dias <= 30 else "Vigente")
        else:
            dias, estado = "", "Sin fecha"

        out.append({
            "clp": clp,
            "region_excel": str(region).strip() if region else "",
            "productor_excel": str(productor).strip() if productor else "",
            "lugar_excel": str(lugar).strip() if lugar else "",
            "variedad": variedad,
            "fecha_certificacion": fc.isoformat() if fc else "",
            "fecha_fin_certificacion": ff.isoformat() if ff else "",
            "dias_restantes": dias,
            "estado_variedad": estado,
        })
    return out


def dedupe_variedades(rows):
    by_key = {}
    for r in rows:
        key = (r["clp"], r["variedad"].upper())
        prev = by_key.get(key)
        if not prev:
            by_key[key] = r
        else:
            if r["fecha_fin_certificacion"] and (not prev["fecha_fin_certificacion"] or r["fecha_fin_certificacion"] > prev["fecha_fin_certificacion"]):
                by_key[key] = r
    return list(by_key.values())


def main():
    parcelas_rows, parcelas_by_clp = load_parcelas()
    if not parcelas_rows:
        print("[WARN] out/parcelas.csv no tiene filas; no se generan variedades.")
        return
    clps = set(parcelas_by_clp.keys())

    var_rows = dedupe_variedades(load_variedades_from_excel(clps))

    VARIEDADES_OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(VARIEDADES_OUT, "w", newline="", encoding="utf-8") as f:
        fields = ["clp", "region_excel", "productor_excel", "lugar_excel", "variedad",
                  "fecha_certificacion", "fecha_fin_certificacion", "dias_restantes", "estado_variedad"]
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(var_rows)

    por_clp = {}
    for r in var_rows:
        por_clp.setdefault(r["clp"], []).append(r)

    enriquecidas = []
    for p in parcelas_rows:
        clp = p["clp"].strip().upper()
        vars_clp = por_clp.get(clp, [])
        variedades_unicas = sorted({v["variedad"].strip() for v in vars_clp if v["variedad"].strip()})
        fechas_fin = [v["fecha_fin_certificacion"] for v in vars_clp if v["fecha_fin_certificacion"]]
        dias_list = [v["dias_restantes"] for v in vars_clp if isinstance(v["dias_restantes"], int)]
        estados = [v["estado_variedad"] for v in vars_clp]
        tiene_vencidas = any(e == "Vencido" for e in estados)
        tiene_por_vencer = any(e == "Por vencer (≤30 días)" for e in estados)
        tiene_vigentes = any(e == "Vigente" for e in estados)
        if not vars_clp:
            estado_global = "Sin variedades en Excel"
        elif tiene_vencidas and (tiene_vigentes or tiene_por_vencer):
            estado_global = "Mixto"
        elif tiene_vencidas:
            estado_global = "Vencido"
        elif tiene_por_vencer:
            estado_global = "Por vencer (≤30 días)"
        else:
            estado_global = "Vigente"

        row = dict(p)
        row.update({
            "num_variedades": len(variedades_unicas),
            "variedades_resumen": "; ".join(variedades_unicas),
            "fecha_fin_min": min(fechas_fin) if fechas_fin else "",
            "fecha_fin_max": max(fechas_fin) if fechas_fin else "",
            "dias_restantes_min": min(dias_list) if dias_list else "",
            "tiene_vencidas": tiene_vencidas,
            "tiene_por_vencer": tiene_por_vencer,
            "tiene_vigentes": tiene_vigentes,
            "estado_vigencia_global": estado_global,
        })
        enriquecidas.append(row)

    base_fields = list(parcelas_rows[0].keys())
    extra_fields = ["num_variedades", "variedades_resumen", "fecha_fin_min", "fecha_fin_max",
                    "dias_restantes_min", "tiene_vencidas", "tiene_por_vencer",
                    "tiene_vigentes", "estado_vigencia_global"]
    with open(ENRIQUECIDAS_OUT, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=base_fields + extra_fields)
        w.writeheader()
        for r in enriquecidas:
            w.writerow(r)

    print(f"[OK] Relación CLP-variedad: {len(var_rows)} filas -> {VARIEDADES_OUT}")
    print(f"[OK] Parcelas enriquecidas: {len(enriquecidas)} filas -> {ENRIQUECIDAS_OUT}")
    print(f"[INFO] CLP con 2+ variedades: {sum(1 for r in enriquecidas if r['num_variedades'] >= 2)}")
    print(f"[INFO] CLP sin variedades en Excel: {sum(1 for r in enriquecidas if r['num_variedades'] == 0)}")


if __name__ == "__main__":
    main()
