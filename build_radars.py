#!/usr/bin/env python3
"""
Genera radars.json con los radares fijos de Cataluña:
  1) Servei Català de Trànsit (datos abiertos, dataset re3y-fftf)
  2) Radares etiquetados en OpenStreetMap (highway=speed_camera / enforcement=maxspeed)
Los de OpenStreetMap se añaden solo si no hay ya uno del SCT a menos de 150 m.

Uso: build_radars.py extracto.osm.pbf [directorio_salida]
"""
import csv
import io
import json
import math
import os
import re
import sys
import urllib.request

import osmium

from build_roads import parse_maxspeed

SCT_URLS = [
    "https://analisi.transparenciacatalunya.cat/resource/re3y-fftf.csv?$limit=5000",
    "https://analisi.transparenciacatalunya.cat/api/views/re3y-fftf/rows.csv?accessType=DOWNLOAD",
]
SCT_LOCAL_TXT = "sct_radars.txt"   # listado oficial del SCT (Via, PK, Velocitat, X, Y en ETRS89 UTM 31N)
SCT_LOCAL = "sct_radars.csv"   # copia descargada a mano; si existe, se usa en lugar de internet
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/csv,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "ca,es;q=0.9,en;q=0.5",
}
DEDUP_M = 150.0


def num(value):
    """'431234,5' o '2.15' -> float (None si no es número)."""
    if value is None:
        return None
    s = str(value).strip().replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def in_catalonia(lat, lon):
    return lat is not None and lon is not None and 40.4 <= lat <= 43.0 and 0.0 <= lon <= 3.5


FLOAT_RE = re.compile(r"-?\d+(?:[.,]\d+)?")


def floats_in(text):
    out = []
    for m in FLOAT_RE.finditer(text or ""):
        try:
            out.append(float(m.group(0).replace(",", ".")))
        except ValueError:
            pass
    return out


def find_latlon_anywhere(r):
    """Último recurso: busca en cualquier columna una pareja que parezca latitud/longitud."""
    for v in r.values():
        nums = floats_in(v)
        for i in range(len(nums) - 1):
            a, b = nums[i], nums[i + 1]
            if in_catalonia(a, b):
                return a, b          # lat, lon
            if in_catalonia(b, a):
                return b, a          # lon, lat
    return None, None


def find_utm_anywhere(r):
    """Último recurso: dos columnas con valores de UTM 31N (x 250 000-550 000, y 4 400 000-4 800 000)."""
    x = y = None
    for v in r.values():
        for n in floats_in(v):
            if x is None and 250_000 <= n <= 550_000:
                x = n
            elif y is None and 4_400_000 <= n <= 4_800_000:
                y = n
    return x, y


def parse_sct_rows(rows):
    """Detecta las columnas por su nombre y, si no basta, por el aspecto de los valores."""
    out = []
    transformer = None
    for row in rows:
        r = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        lat = lon = None

        # 1) columnas de latitud / longitud
        for k, v in r.items():
            if lat is None and k.startswith("lat"):
                lat = num(v)
            if lon is None and (k.startswith("lon") or k == "lng"):
                lon = num(v)

        # 2) columna con un punto: "POINT (lon lat)" o JSON {"coordinates": [lon, lat]}
        if not in_catalonia(lat, lon):
            for k, v in r.items():
                m = re.search(r"POINT\s*\(\s*(-?[\d.]+)\s+(-?[\d.]+)\s*\)", v)
                if m:
                    lon, lat = float(m.group(1)), float(m.group(2))
                    break
                m = re.search(r'"coordinates"\s*:\s*\[\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)', v)
                if m:
                    lon, lat = float(m.group(1)), float(m.group(2))
                    break

        # 3) coordenadas UTM (ETRS89 / zona 31N) en columnas x e y
        if not in_catalonia(lat, lon):
            x = y = None
            for k, v in r.items():
                kk = k.replace("_", "").replace(" ", "")
                if x is None and ("coordx" in kk or "utmx" in kk or "xutm" in kk or kk in ("x", "coordenadax")):
                    x = num(v)
                if y is None and ("coordy" in kk or "utmy" in kk or "yutm" in kk or kk in ("y", "coordenaday")):
                    y = num(v)
            if x is None or y is None:
                x, y = find_utm_anywhere(r)
            if x is not None and y is not None:
                if transformer is None:
                    from pyproj import Transformer
                    transformer = Transformer.from_crs(25831, 4326, always_xy=True)
                lon, lat = transformer.transform(x, y)

        # 4) cualquier pareja de números que parezca latitud/longitud
        if not in_catalonia(lat, lon):
            lat, lon = find_latlon_anywhere(r)

        if not in_catalonia(lat, lon):
            continue

        limit = -1
        for k, v in r.items():
            if "velocitat" in k or "vel" in k or k in ("limit", "vmax", "velocidad"):
                n = num(v)
                if n and 10 <= n <= 140:
                    limit = int(n)
                    break

        via = next((v for k, v in r.items() if k in ("via", "carretera", "vial", "ctra") and v), "")
        pk = next((v for k, v in r.items() if k.startswith("pk") and v), "")
        name = (via + (" PK " + pk if pk else "")).strip()
        out.append({"lat": round(lat, 6), "lon": round(lon, 6), "limit": limit, "name": name, "src": "sct"})
    return out


def rows_from_csv_text(text):
    first_line = text.split("\n", 1)[0]
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    return list(csv.DictReader(io.StringIO(text), delimiter=delimiter))


def utm_part(text, int_digits):
    """Recupera una coordenada UTM aunque la coma decimal esté mal puesta o falte
    (por ejemplo '3401992,722' o '457695385'): las x tienen 6 cifras enteras y las y, 7."""
    d = re.sub(r"[^\d]", "", text)
    if len(d) <= int_digits:
        return None
    return float(d[:int_digits] + "." + d[int_digits:])


def parse_sct_txt(text):
    """Listado oficial del SCT: columnas Via, PK, Velocitat, X, Y (ETRS89 UTM 31N)."""
    from pyproj import Transformer
    transformer = Transformer.from_crs(25831, 4326, always_xy=True)
    out, repaired, dropped = [], 0, []
    started = False
    for line in text.splitlines():
        if re.match(r"\s*Via\s+PK\s+Velocitat", line):
            started = True
            continue
        if not started or not line.strip():
            continue
        t = line.split()
        if len(t) < 5:
            dropped.append(line.strip())
            continue
        via, pk = t[0], " ".join(t[1:-3])
        try:
            speed = int(t[-3])
        except ValueError:
            speed = -1
        sx, sy = t[-2], t[-1]
        x, y = utm_part(sx, 6), utm_part(sy, 7)
        if x is None or y is None or not (250_000 <= x <= 550_000 and 4_400_000 <= y <= 4_800_000):
            dropped.append(f"{via} {pk} ({sx} {sy})")
            continue
        if not (re.fullmatch(r"\d{6},\d+", sx) and re.fullmatch(r"\d{7},\d+", sy)):
            repaired += 1
        lon, lat = transformer.transform(x, y)
        if not in_catalonia(lat, lon):
            dropped.append(f"{via} {pk} (fuera de Cataluña)")
            continue
        limit = speed if 10 <= speed <= 140 else -1
        out.append({"lat": round(lat, 6), "lon": round(lon, 6), "limit": limit,
                    "name": f"{via} {pk}".strip(), "src": "sct"})
    print(f"SCT (txt): válidos={len(out)} | con coordenadas reparadas={repaired} | descartados={len(dropped)}")
    for d in dropped:
        print("SCT (txt): descartado ->", d)
    return out


def fetch_sct():
    if os.path.exists(SCT_LOCAL_TXT):
        print(f"SCT: usando el archivo local {SCT_LOCAL_TXT}")
        with open(SCT_LOCAL_TXT, encoding="utf-8-sig", errors="replace") as f:
            return parse_sct_txt(f.read())

    text = None
    if os.path.exists(SCT_LOCAL):
        with open(SCT_LOCAL, encoding="utf-8-sig") as f:
            text = f.read()
        print(f"SCT: usando el archivo local {SCT_LOCAL}")
    else:
        errors = []
        for url in SCT_URLS:
            try:
                req = urllib.request.Request(url, headers=BROWSER_HEADERS)
                with urllib.request.urlopen(req, timeout=90) as resp:
                    print("SCT: HTTP", resp.status, "|", url)
                    text = resp.read().decode("utf-8-sig")
                break
            except Exception as e:
                errors.append(f"{url} -> {e!r}")
                print("SCT: falló", url, "->", repr(e))
        if text is None:
            raise Exception("no se pudo descargar el SCT (" + " | ".join(errors) + "). "
                            f"Sube el archivo {SCT_LOCAL} al repositorio para usarlo en su lugar.")

    rows = rows_from_csv_text(text)
    print("SCT: filas =", len(rows), "| columnas =", list(rows[0].keys()) if rows else "(vacío)")
    for row in rows[:3]:
        print("SCT: ejemplo =", row)
    if not rows:
        print("SCT: respuesta (primeros 300 caracteres) =", text[:300])
    return parse_sct_rows(rows)


class CameraHandler(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.cams = []

    def node(self, n):
        t = n.tags
        if t.get("highway") != "speed_camera" and t.get("enforcement") != "maxspeed":
            return
        try:
            lat, lon = n.location.lat, n.location.lon
        except Exception:
            return
        if not in_catalonia(lat, lon):
            return
        self.cams.append({
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "limit": parse_maxspeed(t.get("maxspeed")),
            "name": t.get("name", t.get("ref", "")),
            "src": "osm",
        })


def dist_m(a, b):
    dy = (b["lat"] - a["lat"]) * 111195.0
    dx = (b["lon"] - a["lon"]) * math.cos(math.radians(a["lat"])) * 111195.0
    return math.hypot(dx, dy)


def merge(sct, osm):
    out = list(sct)
    added = 0
    for c in osm:
        if all(dist_m(c, s) > DEDUP_M for s in out):
            out.append(c)
            added += 1
    return out, added


def load_reused_osm(path):
    """Radares de OpenStreetMap de una versión anterior (si no hay mapa nuevo que leer)."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [c for c in data if c.get("src") == "osm"]


def main():
    # Uso: build_radars.py <extracto.osm.pbf | -> [directorio_salida] [radars_anterior.json]
    pbf = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] != "-" else None
    out_dir = sys.argv[2] if len(sys.argv) > 2 else "."
    reuse = sys.argv[3] if len(sys.argv) > 3 else None

    try:
        sct = fetch_sct()
        print("SCT: radares válidos =", len(sct))
    except Exception as e:  # no se detiene el proceso si falla el SCT
        print("AVISO: no se pudo leer el SCT:", repr(e))
        sct = []

    osm = []
    if pbf:
        h = CameraHandler()
        h.apply_file(pbf)
        osm = h.cams
    elif reuse:
        osm = load_reused_osm(reuse)
        print("Sin mapa nuevo: se reutilizan los radares de OpenStreetMap anteriores:", len(osm))

    radars, added = merge(sct, osm)
    print(f"Radares: SCT={len(sct)}  OSM={len(osm)} (nuevos {added})  total={len(radars)}")

    with open(f"{out_dir}/radars.json", "w", encoding="utf-8") as f:
        json.dump(radars, f, ensure_ascii=False, separators=(",", ":"))

    try:
        with open(f"{out_dir}/meta.json", encoding="utf-8") as f:
            meta = json.load(f)
        meta["radars"] = len(radars)
        with open(f"{out_dir}/meta.json", "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
    except FileNotFoundError:
        pass


if __name__ == "__main__":
    main()
