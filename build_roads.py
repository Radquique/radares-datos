#!/usr/bin/env python3
"""
Genera roads.bin y meta.json a partir de un extracto .osm.pbf de OpenStreetMap.

Formato de roads.bin (todo big-endian):
  4 bytes   magic "RDR1"
  int32     versión del formato (1)
  int32     número de teselas
  por cada tesela (16 bytes): int32 latIdx, int32 lonIdx, int32 offset, int32 longitud
  datos     bloques comprimidos con zlib, uno por tesela

  latIdx = floor(lat * 10), lonIdx = floor(lon * 10)  (teselas de 0,1 grados)

Bloque de una tesela (ya descomprimido):
  int32 número de carreteras
  por cada carretera:
    int64  id de OSM
    int16  límite de velocidad en km/h (-1 si el mapa no lo indica)
    uint8  clase de carretera (ver HIGHWAY_CODES)
    uint16 longitud del nombre + bytes UTF-8 (referencia, por ejemplo "C-58", o nombre)
    int32  número de puntos
    int32 lat0 (microgrados), int32 lon0
    resto de puntos: int32 dLat, int32 dLon (incremento respecto al punto anterior)

Una carretera que cruza varias teselas se guarda completa en cada una de ellas.
"""
import json
import math
import re
import struct
import sys
import zlib
from datetime import datetime, timezone

import osmium

HIGHWAY_CODES = {
    "motorway": 1, "motorway_link": 2,
    "trunk": 3, "trunk_link": 4,
    "primary": 5, "primary_link": 6,
    "secondary": 7, "secondary_link": 8,
    "tertiary": 9, "tertiary_link": 10,
    "unclassified": 11, "residential": 12, "living_street": 13,
}
TILE_DEG = 0.1


def parse_maxspeed(raw):
    """Solo valores numéricos explícitos: '50' o '50 mph'. Lo demás, desconocido (-1)."""
    if not raw:
        return -1
    s = raw.strip().lower()
    if re.fullmatch(r"\d{1,3}", s):
        return int(s)
    m = re.fullmatch(r"(\d{1,3})\s*mph", s)
    if m:
        return round(int(m.group(1)) * 1.609)
    return -1


def short_utf8(text, max_bytes=60):
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return data
    return data[:max_bytes].decode("utf-8", errors="ignore").encode("utf-8")


class RoadHandler(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.tiles = {}      # (latIdx, lonIdx) -> [bytes, ...]
        self.counts = {}     # (latIdx, lonIdx) -> nº de carreteras
        self.ways = 0
        self.with_limit = 0

    def way(self, w):
        hw = w.tags.get("highway")
        code = HIGHWAY_CODES.get(hw)
        if code is None:
            return

        pts = []
        for n in w.nodes:
            try:
                pts.append((n.lat, n.lon))
            except Exception:
                continue  # nodo sin posición (corte del extracto)
        if len(pts) < 2:
            return

        limit = parse_maxspeed(w.tags.get("maxspeed"))
        ref = w.tags.get("ref", "")
        name = ref if ref else w.tags.get("name", "")
        # En una "ref" con varias (C-58;B-30) nos quedamos con la primera
        if ";" in name:
            name = name.split(";")[0].strip()
        nb = short_utf8(name)

        lat_i = [int(round(lat * 1e6)) for lat, _ in pts]
        lon_i = [int(round(lon * 1e6)) for _, lon in pts]

        buf = bytearray()
        buf += struct.pack(">q", w.id)
        buf += struct.pack(">h", limit)
        buf += struct.pack(">B", code)
        buf += struct.pack(">H", len(nb)) + nb
        buf += struct.pack(">i", len(pts))
        buf += struct.pack(">ii", lat_i[0], lon_i[0])
        for i in range(1, len(pts)):
            buf += struct.pack(">ii", lat_i[i] - lat_i[i - 1], lon_i[i] - lon_i[i - 1])
        data = bytes(buf)

        # Teselas que toca la carretera: puntos y también el trayecto entre ellos
        keys = set()
        for i, (lat, lon) in enumerate(pts):
            keys.add((math.floor(lat * 10), math.floor(lon * 10)))
            if i + 1 < len(pts):
                lat2, lon2 = pts[i + 1]
                steps = max(1, math.ceil(max(abs(lat2 - lat), abs(lon2 - lon)) / 0.04))
                for k in range(1, steps):
                    t = k / steps
                    keys.add((
                        math.floor((lat + (lat2 - lat) * t) * 10),
                        math.floor((lon + (lon2 - lon) * t) * 10),
                    ))
        for key in keys:
            self.tiles.setdefault(key, []).append(data)
            self.counts[key] = self.counts.get(key, 0) + 1

        self.ways += 1
        if limit > 0:
            self.with_limit += 1


def write_roads(handler, out_path):
    blocks = []
    for key in sorted(handler.tiles):
        raw = struct.pack(">i", handler.counts[key]) + b"".join(handler.tiles[key])
        blocks.append((key, zlib.compress(raw, 6)))

    header_size = 4 + 4 + 4 + 16 * len(blocks)
    offset = header_size
    index = bytearray()
    for (lat_idx, lon_idx), comp in blocks:
        index += struct.pack(">iiii", lat_idx, lon_idx, offset, len(comp))
        offset += len(comp)

    with open(out_path, "wb") as f:
        f.write(b"RDR1")
        f.write(struct.pack(">ii", 1, len(blocks)))
        f.write(index)
        for _, comp in blocks:
            f.write(comp)
    return offset


def main():
    if len(sys.argv) < 2:
        print("Uso: build_roads.py extracto.osm.pbf [salida_dir]")
        sys.exit(1)
    src = sys.argv[1]
    out_dir = sys.argv[2] if len(sys.argv) > 2 else "."

    h = RoadHandler()
    h.apply_file(src, locations=True, idx="flex_mem")

    roads_path = f"{out_dir}/roads.bin"
    size = write_roads(h, roads_path)

    meta = {
        "version": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "size": size,
        "tiles": len(h.tiles),
        "ways": h.ways,
        "ways_with_limit": h.with_limit,
        "source": "OpenStreetMap contributors, ODbL",
    }
    with open(f"{out_dir}/meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    print(json.dumps(meta, ensure_ascii=False))


if __name__ == "__main__":
    main()
