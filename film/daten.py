#!/usr/bin/env python3
"""daten.py — GeoJSON mit Anlagen lesen und die nötigen Kacheln (LAZ, DGM1, DOP20) laden.

  python film/daten.py anlagen.geojson            # laden
  python film/daten.py anlagen.geojson --liste    # nur zeigen, was gebraucht wird

Downloads werden nach Abbruch an der alten Stelle fortgesetzt.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pyproj import Transformer
from shapely.geometry import shape
from shapely import transform

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rlp_dl  # noqa: E402

DATEN = Path(__file__).resolve().parent / "daten"
PRODUKTE = ("las", "dgm1", "dop20rgb")


def lade_anlagen(pfad: str, rand: float = 0.45, minimum: float = 260.0) -> list[dict]:
    """Je Feature: Name, Polygon (EPSG:25832), Mittelpunkt und Kantenlänge des Ausschnitts."""
    with open(pfad, encoding="utf-8") as f:
        gj = json.load(f)
    feats = gj["features"] if gj.get("type") == "FeatureCollection" else [gj]
    crs = str(gj.get("crs", {}).get("properties", {}).get("name", ""))
    out, namen = [], set()
    for i, ft in enumerate(feats):
        g = shape(ft.get("geometry") or ft)
        if g.geom_type not in ("Polygon", "MultiPolygon"):
            print(f"# Feature {i}: {g.geom_type} übersprungen, nur Polygone", file=sys.stderr)
            continue
        x, y = g.representative_point().coords[0][:2]
        if abs(x) <= 180 and abs(y) <= 90:
            t = Transformer.from_crs(4326, 25832, always_xy=True)
        else:
            m = re.search(r"EPSG:+(\d+)", crs)
            t = Transformer.from_crs(int(m[1]) if m else 25832, 25832, always_xy=True)
        g = transform(g, t.transform, interleaved=False)
        if not g.is_valid:
            g = g.buffer(0)
        p = ft.get("properties") or {}
        name = str(next((p[k] for k in ("name", "Name", "NAME", "title", "titel", "bezeichnung") if p.get(k)),
                        f"anlage_{i + 1:02d}"))
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower().translate(
            str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}))).strip("_") or f"anlage_{i + 1}"
        while slug in namen:
            slug += "_x"
        namen.add(slug)
        a, b, c, d = g.bounds
        kante = max(minimum, max(c - a, d - b) * (1 + 2 * rand))
        out.append(dict(name=name, slug=slug, poly=g, x=(a + c) / 2, y=(b + d) / 2,
                        kante=float(round(kante))))
    if not out:
        raise SystemExit("keine Polygone in der GeoJSON")
    return out


def kacheln(anlage: dict, produkt: str) -> list[tuple[str, int]]:
    """[(url, groesse)] — groesse 0, wenn sie erst der Server verrät."""
    h = anlage["kante"] / 2 + 5
    b = (anlage["x"] - h, anlage["y"] - h, anlage["x"] + h, anlage["y"] + h)
    p = rlp_dl.PRODUCTS[produkt]
    out = []
    for t in rlp_dl.tiles_in_bbox(*b, p["km"]):
        if p["direct"]:
            out.append((f"{rlp_dl.ROOT}/{p['dir']}/current/{p['subdir']}/" + p["direct"].format(e=t[0], n=t[1]), 0))
        else:
            hit = _index(produkt).get(t)
            if hit:
                out.append((hit[2], hit[1]))
            else:
                print(f"# keine {produkt}-Kachel {t}", file=sys.stderr)
    return out


_IDX: dict = {}


def _index(produkt: str) -> dict:
    if produkt not in _IDX:
        for v in range(40):
            try:
                _IDX[produkt] = rlp_dl.index_by_tile(produkt)
                break
            except SystemExit:
                time.sleep(min(45, 3 + 3 * v))
        else:
            raise SystemExit(f"Landesindex {produkt} nicht ladbar")
    return _IDX[produkt]


def pfad(url: str) -> Path:
    return DATEN / url.rsplit("/", 1)[-1]


def lade(url: str, versuche: int = 60) -> Path | None:
    ziel = pfad(url)
    if ziel.exists():
        return ziel
    teil = ziel.with_name(ziel.name + ".part")
    ohne_fortschritt = 0
    while ohne_fortschritt < versuche:
        ab = teil.stat().st_size if teil.exists() else 0
        try:
            r = urllib.request.Request(url, headers={**rlp_dl.UA, "Range": f"bytes={ab}-"})
            with urllib.request.urlopen(r, timeout=30) as resp:
                if resp.status == 206:
                    gesamt = int(resp.headers["Content-Range"].rsplit("/", 1)[1])
                else:
                    gesamt, ab = int(resp.headers.get("Content-Length") or 0), 0
                with open(teil, "ab" if ab else "wb") as f:
                    while chunk := resp.read(1 << 18):
                        f.write(chunk)
            if teil.stat().st_size >= gesamt:
                os.replace(teil, ziel)
                print(f"  ok {ziel.name} {gesamt / 1e6:.0f} MB", flush=True)
                return ziel
        except urllib.error.HTTPError as e:
            if e.code == 404:
                print(f"  fehlt auf dem Server: {ziel.name}", flush=True)
                return None
            if e.code == 416 and ab:
                teil.unlink()
        except OSError:
            pass
        neu = teil.stat().st_size if teil.exists() else 0
        ohne_fortschritt = 0 if neu > ab else ohne_fortschritt + 1
        time.sleep(min(45, 1 + 2 * ohne_fortschritt))
    raise SystemExit(f"Download aufgegeben: {url}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("geojson")
    ap.add_argument("--liste", action="store_true", help="nur anzeigen")
    ap.add_argument("-j", type=int, default=2, help="parallele Downloads")
    a = ap.parse_args()
    DATEN.mkdir(exist_ok=True)
    urls: dict[str, int] = {}
    for an in lade_anlagen(a.geojson):
        print(f"{an['name']}: {an['kante']:.0f} m Kante um {an['x']:.0f}/{an['y']:.0f}")
        for p in PRODUKTE:
            urls.update(kacheln(an, p))
    offen = [u for u in urls if not pfad(u).exists()]
    print(f"{len(urls)} Kacheln, {len(offen)} fehlen noch")
    if a.liste:
        print("\n".join(offen))
        return
    with ThreadPoolExecutor(a.j) as ex:
        list(ex.map(lade, offen))


if __name__ == "__main__":
    main()
