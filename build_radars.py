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
import re
import sys
import urllib.request

import osmium

from build_roads import parse_maxspeed

SCT_URL = "https://analisi.transparenciacatalunya.cat/resource/re3y-fftf.csv?$limit=5000"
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


def parse_sct_rows(rows):
    """Detecta las columnas por su nombre. Devuelve lista de radares."""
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
                kk = k.replace("_", "")
                if x is None and (kk in ("x", "utmx", "coordx", "coordenadax") or kk.endswith("x") and "utm" in kk):
                    x = num(v)
                if y is None and (kk in ("y", "utmy", "coordy", "coordenaday") or kk.endswith("y") and "utm" in kk):
                    y = num(v)
            if x is not None and y is not None:
                if transformer is None:
                    from pyproj import Transformer
                    transformer = Transformer.from_crs(25831, 4326, always_xy=True)
                lon, lat = transformer.transform(x, y)

        if not in_catalonia(lat, lon):
            continue

        limit = -1
        for k, v in r.items():
            if "velocitat" in k or k in ("limit", "vel", "velocidad"):
                n = num(v)
                if n and 10 <= n <= 140:
                    limit = int(n)
                    break

        via = next((v for k, v in r.items() if k in ("via", "carretera", "vial") and v), "")
        pk = next((v for k, v in r.items() if k.startswith("pk") and v), "")
        name = (via + (" PK " + pk if pk else "")).strip()
        out.append({"lat": round(lat, 6), "lon": round(lon, 6), "limit": limit, "name": name, "src": "sct"})
    return out


def fetch_sct():
    req = urllib.request.Request(SCT_URL, headers={"User-Agent": "radares-datos"})
    with urllib.request.urlopen(req, timeout=90) as resp:
        text = resp.read().decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    print("SCT: filas =", len(rows), "| columnas =", list(rows[0].keys()) if rows else "(vacío)")
    if rows:
        print("SCT: primera fila =", rows[0])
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
