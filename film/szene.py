#!/usr/bin/env python3
"""szene.py — aus LAZ, DGM1 und DOP20 je Anlage eine renderfertige Szene (.npz) bauen.

  python film/szene.py anlagen.geojson [--neu]

Alles Licht wird hier vorab gerechnet (Schlagschatten, Himmelslicht), damit das
Rendern der Einzelbilder nur noch Projektion ist.
"""
from __future__ import annotations

import argparse
import math
import time
from pathlib import Path

import laspy
import numpy as np
import rasterio
from numba import njit, prange
from rasterio.enums import Resampling
from rasterio.merge import merge
from scipy import ndimage as ndi

from daten import kacheln, lade_anlagen, pfad

SZENEN = Path(__file__).resolve().parent / "szenen"

# Look -----------------------------------------------------------------------
SONNE_AZ, SONNE_H = 300.0, 20.0             # Grad: aus Westnordwest, flach
SONNE = np.array([1.00, 0.74, 0.46], "f4") * 2.7
HIMMEL = np.array([0.34, 0.45, 0.66], "f4") * 0.62
RELIEF = np.array([0.37, 0.36, 0.345], "f4")   # neutrale DGM-Schummerung, die Wärme kommt vom Licht
UEBERHOEHUNG = 1.5                          # nur Gelände, nicht die Bäume
MAX_PUNKTE = 7_000_000
DGM_RES = 0.20                              # m, Gelände direkt aus den Bodenpunkten der LAZ
MAX_GITTER = 4000                           # ab 800 m Kante wird das Gitter gröber


@njit(fastmath=True, cache=True)
def _sweep(h, steig, abfall):
    """Sonne steht bei Spalte 0; steig = Zeilenversatz je Spalte, abfall = Höhenverlust je Spalte."""
    n, m = h.shape
    out = np.full_like(h, -1e9)
    for j in range(1, m):
        for i in range(n):
            y = i + steig
            if y < 0 or y >= n - 1:
                continue
            k = int(y)
            f = y - k
            a, b = max(h[k, j - 1], out[k, j - 1]), max(h[k + 1, j - 1], out[k + 1, j - 1])
            out[i, j] = a * (1 - f) + b * f - abfall
    return out


def schattenhoehe(h, dx, dy, tang, res):
    """Höhe, bis zu der jede Zelle im Schatten liegt (Richtung dx,dy zur Sonne).

    Ein Durchgang von der Sonnenseite her statt eines Strahls je Zelle."""
    a = h
    quer = abs(dy) > abs(dx)
    if quer:
        a, dx, dy = a.T, dy, dx
    if dx > 0:
        a = a[:, ::-1]
    s = dy / abs(dx)
    o = _sweep(np.ascontiguousarray(a), s, res * math.hypot(1, s) * tang)
    if dx > 0:
        o = o[:, ::-1]
    return o.T if quer else o


@njit(parallel=True, fastmath=True, cache=True)
def himmel(h, res, radius):
    """Sichtbarer Himmelsanteil 0..1 aus 16 Horizontwinkeln."""
    n, m = h.shape
    out = np.empty_like(h)
    for i in prange(n):
        for j in range(m):
            s = 0.0
            for k in range(16):
                a = k * math.pi / 8 + 0.1
                c, d = math.cos(a), math.sin(a)
                best, t = 0.0, 1.5
                while t * res < radius:
                    y, x = int(i + d * t + 0.5), int(j + c * t + 0.5)
                    if y < 0 or x < 0 or y >= n or x >= m:
                        break
                    v = (h[y, x] - h[i, j]) / (t * res)
                    if v > best:
                        best = v
                    t *= 1.35
                s += 1.0 - best / math.sqrt(1 + best * best)
            out[i, j] = s / 16
    return out


def dgm_gitter(anlage, res, n):
    """DGM1 aufs Szenengitter. Erst pixelgenau zusammensetzen, dann interpolieren – so bleibt
    an den Kachelgrenzen keine Naht."""
    h = anlage["kante"] / 2
    f = [str(pfad(u)) for u, _ in kacheln(anlage, "dgm1") if pfad(u).exists()]
    if not f:
        return None
    b = (math.floor(anlage["x"] - h) - 3, math.floor(anlage["y"] - h) - 3,
         math.ceil(anlage["x"] + h) + 3, math.ceil(anlage["y"] + h) + 3)
    a, t = merge(f, bounds=b, nodata=-9999)
    a = a[0].astype("f4")
    leer = ~(a > -100)
    if leer.any():
        a = a[tuple(ndi.distance_transform_edt(leer, return_distances=False, return_indices=True))]
    m = (np.arange(n) + 0.5) * res - h
    s = (anlage["x"] + m - t.c) / t.a - 0.5
    z = (anlage["y"] + m - t.f) / t.e - 0.5
    return ndi.map_coordinates(a, np.meshgrid(z, s, indexing="ij"), order=1, mode="nearest").astype("f4")


def raster(anlage, produkt, res, n, sampling):
    """Kacheln eines Produkts auf das Szenengitter, Zeile 0 = Süden."""
    h = anlage["kante"] / 2
    b = (anlage["x"] - h, anlage["y"] - h, anlage["x"] + h, anlage["y"] + h)
    f = [str(pfad(u)) for u, _ in kacheln(anlage, produkt) if pfad(u).exists()]
    if not f:
        return None
    a, _ = merge(f, bounds=b, res=max(res, 0.2), resampling=sampling, nodata=None)
    a = a.astype("f4")[:, ::-1]
    z = (1, n / a.shape[1], n / a.shape[2])
    return ndi.zoom(a, z, order=1, grid_mode=True, mode="nearest") if a.shape[1:] != (n, n) else a


def punkte(anlage):
    h = anlage["kante"] / 2
    teile = []
    for u, _ in kacheln(anlage, "las"):
        if not pfad(u).exists():
            continue
        with laspy.open(pfad(u)) as f:
            for c in f.chunk_iterator(4_000_000):
                x, y = np.asarray(c.x) - anlage["x"], np.asarray(c.y) - anlage["y"]
                m = (np.abs(x) < h) & (np.abs(y) < h)
                if m.any():
                    teile.append((x[m].astype("f4"), y[m].astype("f4"), np.asarray(c.z)[m].astype("f4"),
                                  np.asarray(c.classification)[m].astype("u1")))
    if not teile:
        raise SystemExit(f"keine LAZ für {anlage['name']} – erst daten.py laufen lassen")
    return [np.concatenate(t) for t in zip(*teile)]


def baue(anlage: dict, neu: bool = False) -> Path:
    SZENEN.mkdir(exist_ok=True)
    ziel = SZENEN / f"{anlage['slug']}.npz"
    if ziel.exists() and not neu:
        return ziel
    t0 = time.time()
    kante = anlage["kante"]
    res = max(DGM_RES, kante / MAX_GITTER)
    n = int(round(kante / res))
    res = kante / n
    x, y, z, kl = punkte(anlage)
    print(f"{anlage['name']}: {len(x) / 1e6:.1f} Mio Punkte, Klassen "
          + str({int(k): int(v) for k, v in zip(*np.unique(kl, return_counts=True))}))
    ix = np.clip(((x + kante / 2) / res).astype("i4"), 0, n - 1)
    iy = np.clip(((y + kante / 2) / res).astype("i4"), 0, n - 1)

    # Gelände: Mittel der Bodenpunkte, Lücken mit DGM1 + geglätteter Abweichung
    b = kl == 2
    flach = iy[b].astype("i8") * n + ix[b]
    anz = np.bincount(flach, minlength=n * n).reshape(n, n).astype("f4")
    summe = np.bincount(flach, weights=z[b], minlength=n * n).reshape(n, n).astype("f4")
    da = anz > 0
    dgm = dgm_gitter(anlage, res, n)
    if dgm is None:
        i = ndi.distance_transform_edt(~da, return_distances=False, return_indices=True)
        dgm = ndi.gaussian_filter(np.where(da, summe / np.maximum(anz, 1), 0)[tuple(i)], 1.0 / res)
    d = np.where(da, summe / np.maximum(anz, 1) - dgm, 0)
    d[np.abs(d) > 2] = 0
    gew = ndi.gaussian_filter(anz.clip(0, 3), 0.22 / res)
    weit = ndi.gaussian_filter(d * anz.clip(0, 3), 0.22 / res) / np.maximum(gew, 1e-3)
    boden = (dgm + weit * np.clip(gew * 4, 0, 1)).astype("f4")
    null = float(np.median(boden))

    # Bewuchs (alles über Boden)
    hag = z - boden[iy, ix]
    v = (kl != 2) & (kl != 7) & (kl != 18) & (hag > 0.6) & (hag < 55)
    x, y, hag, ix, iy = x[v], y[v], hag[v], ix[v], iy[v]
    krone = np.zeros((n, n), "f4")
    np.maximum.at(krone, (iy, ix), hag)
    krone = ndi.grey_closing(krone, size=int(1.0 / res) | 1)
    # Leitungen und Masten: dünner als 2 m und hoch über der Umgebung -> weder Punkte noch Schatten
    fest = ndi.grey_opening(krone, size=int(2.2 / res) | 1)
    umfeld = ndi.percentile_filter(krone[::4, ::4], 60, size=int(12 / res / 4) | 1)
    umfeld = ndi.zoom(umfeld, n / len(umfeld), order=1, grid_mode=True, mode="nearest")
    draht = (krone - fest > 4) & (umfeld < 2)
    draht = ndi.binary_dilation(draht, iterations=int(0.75 / res))
    krone = np.where(draht, fest, krone)
    v = ~(draht[iy, ix] & (hag > fest[iy, ix] + 1.5))
    x, y, hag, ix, iy = x[v], y[v], hag[v], ix[v], iy[v]

    zb = (boden - null) * UEBERHOEHUNG
    dom = zb + krone
    az, el = math.radians(SONNE_AZ), math.radians(SONNE_H)
    sx, sy = math.sin(az), math.cos(az)
    stufen = np.linspace(-5, 5, 21)                   # Sonnenscheibe -> weiche Schattenkanten ohne Stufen
    # Streiflicht soll Wall und Graben zeigen, nicht den Hang: fürs Licht das Großrelief dämpfen
    gross = ndi.zoom(ndi.gaussian_filter(zb[::8, ::8], 22 / res / 8), n / len(zb[::8]), order=1,
                     grid_mode=True, mode="nearest")
    zl = (0.40 * gross + 1.7 * (zb - gross)).astype("f4")
    gy, gx = np.gradient(zl, res)
    norm = np.sqrt(1 + gx * gx + gy * gy)
    ndl = np.clip((-gx * sx * math.cos(el) - gy * sy * math.cos(el) + math.sin(el)) / norm, 0, 1)

    def frei(h, ebene):
        s = 0
        for q in stufen:
            sh = schattenhoehe(h, sx, sy, math.tan(math.radians(SONNE_H + q)), res)
            s = s + np.clip((ebene - sh) / (0.25 + res) + 0.5, 0, 1)
        return s / len(stufen)

    sonne_kahl = frei(zl, zl)
    sonne_wald = ndi.gaussian_filter(frei(dom, zb), 0.7 / res)
    ao = 0.5 * himmel(zb, res, 60.0) + 0.5 * himmel(zl, res, 6.0) ** 2
    mulde = ndi.gaussian_filter(zb, 1.2 / res) - zb          # >0 im Graben, <0 auf dem Wall
    ton = np.clip(1 - 0.35 * mulde, 0.72, 1.22)

    dop = raster(anlage, "dop20rgb", res, n, Resampling.average)
    if dop is None:
        print("  kein DOP – neutrales Waldgrün")
        dop = np.ones((3, n, n), "f4") * np.array([70, 84, 48], "f4")[:, None, None]
    dop = (dop[:3].transpose(1, 2, 0) / 255) ** 2.2
    offen = np.clip(1 - ndi.gaussian_filter((krone > 2).astype("f4"), 2 / res) * 2, 0, 1)[..., None]
    grau = dop.mean(-1, keepdims=True)
    feld = (0.55 * dop + 0.45 * grau * RELIEF / RELIEF.mean()) * 1.6
    alb_k = (RELIEF * (1 - 0.35 * offen) + feld * 0.35 * offen) * ton[..., None]
    alb_w = np.array([0.24, 0.22, 0.13], "f4") * (1 - offen) + dop * 1.6 * offen
    kahl = alb_k * (SONNE * (ndl * sonne_kahl)[..., None] + HIMMEL * ao[..., None])
    wald = alb_w * (SONNE * (ndl * sonne_wald * (0.35 + 0.65 * offen[..., 0]))[..., None]
                    + HIMMEL * (ao * (0.60 + 0.40 * offen[..., 0]))[..., None])

    # Punkte: gemischt (jede Teilmenge ist gleichverteilt), Licht aus Schattenhöhe und Kronentiefe
    rng = np.random.default_rng(7)
    o = rng.permutation(len(x))[:MAX_PUNKTE]
    x, y, hag, ix, iy = x[o], y[o], hag[o], ix[o], iy[o]
    glatt = ndi.gaussian_filter(dom, 0.7 / res)
    ky, kx = np.gradient(glatt, res)
    kn = np.sqrt(1 + kx * kx + ky * ky)
    kl_l = np.clip((-kx * sx * math.cos(el) - ky * sy * math.cos(el) + math.sin(el)) / kn, 0, 1)
    sh = schattenhoehe(ndi.gaussian_filter(dom, 0.3 / res), sx, sy, math.tan(el), res)
    zp = zb[iy, ix] + hag
    licht = np.clip((zp - sh[iy, ix]) / 2.0 + 0.6, 0, 1) * (0.25 + 1.0 * kl_l[iy, ix])
    top = ndi.maximum_filter(krone, size=int(3 / res) | 1)[iy, ix]
    tiefe = np.clip(hag / np.maximum(top, 1.5), 0, 1)
    licht *= np.clip(tiefe * 1.6 - 0.5, 0.05, 1)
    pdop = ndi.uniform_filter(dop, (int(1 / res) | 1, int(1 / res) | 1, 1))[iy, ix]
    ph = pdop.mean(-1, keepdims=True)
    gruen = np.array([0.085, 0.105, 0.045], "f4")
    pa = (0.5 * pdop / np.maximum(ph, 1e-3) * ph.mean() + 0.5 * pdop) * 0.75 + gruen * 0.45
    pa = pa * (0.8 + 0.4 * rng.random((len(x), 1), "f4"))
    pc = pa * (SONNE * 2.0 * licht[:, None] + HIMMEL * 2.6 * (0.14 + 0.88 * tiefe[:, None] ** 1.5))

    np.savez(ziel, name=anlage["name"], kante=np.float32(kante), z=zb.astype("f4"),
             kahl=kahl.astype("f4"), wald=wald.astype("f4"),
             px=x, py=y, pz=zp.astype("f4"),
             pc=(np.clip(pc / 4, 0, 1) ** 0.5 * 255).astype("u1"),
             poly=np.asarray((anlage["poly"] if anlage["poly"].geom_type == "Polygon" else
                              max(anlage["poly"].geoms, key=lambda g: g.area)).exterior.coords)[:, :2]
             - [anlage["x"], anlage["y"]])
    print(f"  -> {ziel.name}: DGM {n}² à {res:.2f} m ({da.mean():.0%} der Zellen mit eigenem Bodenpunkt), {len(x) / 1e6:.1f} Mio Baumpunkte, {time.time() - t0:.0f} s")
    return ziel


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("geojson")
    ap.add_argument("--neu", action="store_true", help="vorhandene Szenen neu rechnen")
    a = ap.parse_args()
    for an in lade_anlagen(a.geojson):
        baue(an, a.neu)


if __name__ == "__main__":
    main()
