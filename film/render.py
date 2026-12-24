#!/usr/bin/env python3
"""render.py — Bilder und Filme aus den Szenen (siehe szene.py).

  python film/render.py anlagen.geojson standbild                 # 1 Bild, halb enthüllt
  python film/render.py anlagen.geojson vorschau                  # klein und schnell
  python film/render.py anlagen.geojson film --format beide       # MP4 quer + hochkant
  python film/render.py anlagen.geojson film --modus raster       # Rückfahrt auf viele Anlagen
"""
from __future__ import annotations

import argparse
import math
import subprocess
import time
from pathlib import Path

import numpy as np
from numba import njit, prange, set_num_threads
from PIL import Image, ImageDraw, ImageFont

from daten import lade_anlagen, rlp_dl
from szene import SZENEN

AUSGABE = Path(__file__).resolve().parent / "ausgabe"
QUELLE = "© GeoBasis-DE / LVermGeo RLP 2026, dl-de/by-2-0 (Daten bearbeitet)"
FORMATE = {"quer": (1920, 1080), "hochkant": (1080, 1920)}
GRUND = np.array([0.010, 0.011, 0.013], "f4")

FRONT_AZ = 68.0      # Laufrichtung der Front, Grad gegen die Blickrichtung (90 = von links nach rechts)
FRONT_WEICH = 0.20   # Breite des Übergangs, Anteil der halben Kante
FOV = 28.0


# --- Hilfen ------------------------------------------------------------------
def sanft(t):
    t = np.clip(t, 0, 1)
    return t * t * t * (t * (6 * t - 15) + 10)


@njit(fastmath=True, inline="always")
def _welle(u, v):
    """glattes, billiges Rauschen, etwa -1..1 – macht die Front unregelmäßig"""
    return (0.5 * math.sin(4.1 * u + 1.7 * math.sin(2.3 * v)) + 0.3 * math.sin(7.3 * v + 2.1 * math.sin(3.7 * u) + 1.0)
            + 0.2 * math.sin(13.0 * u - 9.0 * v + 2.0))


@njit(fastmath=True, inline="always")
def _rest(x, y, h, front, fx, fy, weich):
    """Anteil Wald an Ort x,y: 1 vor der Front, 0 dahinter. front läuft -1.6..1.6"""
    u, v = x / h, y / h
    s = u * fx + v * fy + 0.13 * _welle(u, v)
    t = (s - front) / weich + 0.5
    t = min(1.0, max(0.0, t))
    return t * t * (3 - 2 * t)


@njit(fastmath=True, inline="always")
def _rand(x, y, h):
    """weicher Rand der Scholle (Superellipse)"""
    u, v = abs(x / h), abs(y / h)
    r = (u ** 5 + v ** 5) ** 0.2
    t = min(1.0, max(0.0, (0.985 - r) / 0.10))
    return t * t * (3 - 2 * t)


@njit(parallel=True, fastmath=True, cache=True)
def gelaende(img, zbuf, z, zmax, kahl, wald, h, ox, oy, sk, cam, R, f, front, fx, fy, weich, box):
    """Höhenfeld per Strahlverfolgung. Szene liegt mit Maßstab sk bei ox,oy."""
    H, W = zbuf.shape
    n = z.shape[0]
    res = 2 * h / n
    B = 16
    cx, cy, cz = (cam[0] - ox) / sk, (cam[1] - oy) / sk, cam[2] / sk
    ztop, zbot = zmax.max() + 0.01, z.min()
    for py in prange(box[1], box[3]):
        for px in range(box[0], box[2]):
            a, b = (px + 0.5 - W / 2) / f, (H / 2 - py - 0.5) / f
            dx = R[0, 0] * a + R[1, 0] * b + R[2, 0]
            dy = R[0, 1] * a + R[1, 1] * b + R[2, 1]
            dz = R[0, 2] * a + R[1, 2] * b + R[2, 2]
            if dz > -1e-4:
                continue
            t0, t1 = max(0.0, (ztop - cz) / dz), (zbot - 0.5 - cz) / dz
            for c, d in ((cx, dx), (cy, dy)):
                if abs(d) < 1e-9:
                    if abs(c) > h - res:
                        t1 = -1.0
                    continue
                q0, q1 = (-h + res - c) / d, (h - res - c) / d
                t0, t1 = max(t0, min(q0, q1)), min(t1, max(q0, q1))
            if t0 >= t1:
                continue
            hor = math.sqrt(dx * dx + dy * dy) + 1e-9
            dt = 0.8 * res / hor
            t, ta, treffer = t0, t0, False
            while t < t1:
                gx, gy = (cx + dx * t + h) / res - 0.5, (cy + dy * t + h) / res - 0.5
                zr = cz + dz * t
                bi, bj = int(gy) // B, int(gx) // B
                if zr + dz * B * dt * 1.5 > zmax[bi, bj]:
                    # Block sicher überflogen -> bis zu seinem Rand springen
                    ex = ((bj + (dx > 0)) * B - gx) * res / dx if abs(dx) > 1e-9 else 1e9
                    ey = ((bi + (dy > 0)) * B - gy) * res / dy if abs(dy) > 1e-9 else 1e9
                    s = max(0.0, min(ex, ey))
                    if zr + dz * s > zmax[bi, bj]:
                        ta = t
                        t += s + 1e-3 * dt
                        continue
                i, j = min(n - 2, max(0, int(gy))), min(n - 2, max(0, int(gx)))
                u, v = gx - j, gy - i
                zz = ((z[i, j] * (1 - u) + z[i, j + 1] * u) * (1 - v)
                      + (z[i + 1, j] * (1 - u) + z[i + 1, j + 1] * u) * v)
                if zr <= zz:
                    treffer = True
                    break
                ta = t
                t += dt
            if not treffer:
                continue
            tb = t
            ta = max(ta, tb - dt)
            i = j = 0
            u = v = 0.0
            for _ in range(5):
                tm = 0.5 * (ta + tb)
                gx, gy = (cx + dx * tm + h) / res - 0.5, (cy + dy * tm + h) / res - 0.5
                i, j = min(n - 2, max(0, int(gy))), min(n - 2, max(0, int(gx)))
                u, v = gx - j, gy - i
                zz = ((z[i, j] * (1 - u) + z[i, j + 1] * u) * (1 - v)
                      + (z[i + 1, j] * (1 - u) + z[i + 1, j + 1] * u) * v)
                if cz + dz * tm <= zz:
                    tb = tm
                else:
                    ta = tm
            tief = tb * sk
            if tief >= zbuf[py, px]:
                continue
            x, y = cx + dx * tb, cy + dy * tb
            al = _rand(x, y, h)
            if al <= 0.003:
                continue
            w = _rest(x, y, h, front, fx, fy, weich)
            zbuf[py, px] = tief
            for c in range(3):
                k = ((kahl[i, j, c] * (1 - u) + kahl[i, j + 1, c] * u) * (1 - v)
                     + (kahl[i + 1, j, c] * (1 - u) + kahl[i + 1, j + 1, c] * u) * v)
                q = ((wald[i, j, c] * (1 - u) + wald[i, j + 1, c] * u) * (1 - v)
                     + (wald[i + 1, j, c] * (1 - u) + wald[i + 1, j + 1, c] * u) * v)
                img[py, px, c] = img[py, px, c] * (1 - al) + (k * (1 - w) + q * w) * al


@njit(parallel=True, fastmath=True, cache=True)
def projiziere(px, py, pz, m, h, ox, oy, sk, cam, R, f, W, H, front, fx, fy, weich, radius, sx, sy, sz, sr, sg):
    for k in prange(m):
        sr[k] = 0.0
        x, y, z = px[k], py[k], pz[k]
        q = ((k * 2654435761) & 0xFFFFFFFF) / 4294967296.0      # fester Zufall je Punkt
        al = _rand(x, y, h)
        if al < q * 0.98 + 0.01:
            continue
        # jeder Punkt kippt zu eigenem Zeitpunkt innerhalb des weichen Saums
        w = _rest(x, y, h, front, fx, fy, weich)
        a = min(1.0, max(0.0, (w * 1.45 - q * 0.95) / 0.5))
        if a <= 0.02:
            continue
        g = (1 - a) * (1 - a)
        z += g * (2.0 + 7.0 * q)
        x += g * fx * 3.0
        y += g * fy * 3.0
        X, Y, Z = x * sk + ox - cam[0], y * sk + oy - cam[1], z * sk - cam[2]
        t = R[2, 0] * X + R[2, 1] * Y + R[2, 2] * Z
        if t < 1e-3:
            continue
        sx[k] = W / 2 + f * (R[0, 0] * X + R[0, 1] * Y + R[0, 2] * Z) / t
        sy[k] = H / 2 - f * (R[1, 0] * X + R[1, 1] * Y + R[1, 2] * Z) / t
        sz[k] = t
        sg[k] = 1 - a
        sr[k] = max(0.5, f * radius * sk * (0.7 + 0.6 * q) / t) * math.sqrt(a)


@njit(parallel=True, fastmath=True, cache=True)
def tupfe(img, zbuf, sx, sy, sz, sr, sg, pc, m, lut, baender):
    H, W = zbuf.shape
    for b in prange(baender):
        y0, y1 = H * b // baender, H * (b + 1) // baender
        for k in range(m):
            r = sr[k]
            if r <= 0:
                continue
            cy = sy[k]
            if cy + r < y0 or cy - r >= y1:
                continue
            cx, t = sx[k], sz[k]
            if cx + r < 0 or cx - r >= W:
                continue
            r2 = max(r * r, 0.3)
            # im Saum löst sich auch der Schatten im Kroneninneren auf, sonst bleiben schwarze Krümel
            g = sg[k]
            c0 = max(lut[pc[k, 0]], 0.17 * g)
            c1 = max(lut[pc[k, 1]], 0.19 * g)
            c2 = max(lut[pc[k, 2]], 0.11 * g)
            for i in range(max(y0, int(cy - r)), min(y1, int(cy + r) + 1)):
                for j in range(max(0, int(cx - r)), min(W, int(cx + r) + 1)):
                    d = (i + 0.5 - cy) ** 2 + (j + 0.5 - cx) ** 2
                    if d <= r2 and t < zbuf[i, j]:
                        zbuf[i, j] = t
                        s = 1.0 - 0.28 * d / r2
                        img[i, j, 0] = c0 * s
                        img[i, j, 1] = c1 * s
                        img[i, j, 2] = c2 * s


@njit(parallel=True, fastmath=True, cache=True)
def entwickle(img, ss, seed):
    """verkleinern, Tonkurve (ACES-Näherung), Vignette, Körnung gegen Streifen"""
    H, W = img.shape[0] // ss, img.shape[1] // ss
    out = np.empty((H, W, 3), np.uint8)
    for i in prange(H):
        for j in range(W):
            r2 = ((i / H - 0.5) ** 2 + (j / W - 0.5) ** 2) * 2
            vig = 1 - 0.30 * r2
            q = ((i * 73856093 ^ j * 19349663 ^ seed * 83492791) * 2654435761 & 0xFFFFFFFF) / 4294967296.0 - 0.5
            for c in range(3):
                s = 0.0
                for a in range(ss):
                    for b in range(ss):
                        x = img[i * ss + a, j * ss + b, c]
                        x = x * 0.80
                        s += min(1.0, (x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14))
                s = (s / (ss * ss) * vig) ** (1 / 2.2)
                out[i, j, c] = int(min(255.0, max(0.0, s * 255 + 0.5 + q * 1.6)))
    return out


# --- Szene ---------------------------------------------------------------------
class Anlage:
    def __init__(self, slug: str, max_punkte: int | None = None, stufe: int = 0):
        d = np.load(SZENEN / f"{slug}.npz")
        self.name, self.kante, self.h = str(d["name"]), float(d["kante"]), float(d["kante"]) / 2
        m = len(d["px"]) if max_punkte is None else min(max_punkte, len(d["px"]))
        self.voll = len(d["px"])
        self.px, self.py, self.pz, self.pc = (d[k][:m].copy() for k in ("px", "py", "pz", "pc"))
        z, k, w = d["z"], d["kahl"], d["wald"]
        self.mips = []
        while z.shape[0] >= 64:
            n = z.shape[0] // 16 * 16
            if len(self.mips) >= stufe:
                e = np.pad(z, ((0, 17), (0, 17)), mode="edge")          # Blockmaximum samt Nachbarreihe
                nb = (z.shape[0] + 15) // 16
                bm = np.array([[e[i * 16:i * 16 + 18, j * 16:j * 16 + 18].max() for j in range(nb)]
                               for i in range(nb)], "f4")
                self.mips.append((np.ascontiguousarray(z), bm, np.ascontiguousarray(k), np.ascontiguousarray(w)))
            else:
                self.mips.append(None)
            n = z.shape[0] // 2 * 2
            if n != z.shape[0]:
                break
            z, k, w = (0.25 * (q[:n:2, :n:2] + q[1:n:2, :n:2] + q[:n:2, 1:n:2] + q[1:n:2, 1:n:2]) for q in (z, k, w))
        self.stufe = min(stufe, len(self.mips) - 1)
        self.zm = float(np.median(d["z"]))
        self.z0 = d["z"]

    def hoehe(self, x, y):
        n = len(self.z0)
        i, j = (min(n - 1, max(0, int((v + self.h) / self.kante * n))) for v in (y, x))
        return float(self.z0[i, j])


LUT = ((np.arange(256) / 255.0) ** 2 * 4).astype("f4")


class Kamera:
    def __init__(self, ziel, gier, nick, dist, W, H, fov=FOV):
        g, n = math.radians(gier), math.radians(nick)
        v = np.array([math.sin(g) * math.cos(n), math.cos(g) * math.cos(n), -math.sin(n)])   # Blick
        r = np.array([math.cos(g), -math.sin(g), 0.0])
        self.R = np.stack([r, np.cross(r, v), v]).astype("f8")
        self.pos = np.asarray(ziel, "f8") - v * dist
        self.f = max(W, H) / 2 / math.tan(math.radians(fov) / 2)
        self.W, self.H = W, H

    def proj(self, p):
        q = (np.asarray(p, "f8") - self.pos) @ self.R.T
        return np.stack([self.W / 2 + self.f * q[:, 0] / q[:, 2], self.H / 2 - self.f * q[:, 1] / q[:, 2], q[:, 2]], 1)


class Maler:
    def __init__(self, W, H, ss, gier=0.0):
        self.front_az = gier + FRONT_AZ
        self.W, self.H, self.ss = W, H, ss
        self.img = np.empty((H * ss, W * ss, 3), "f4")
        self.z = np.empty((H * ss, W * ss), "f4")
        self.puffer = [np.empty(0, "f4")] * 5

    def bild(self, teile, kam: Kamera, seed=0):
        """teile: [(Anlage, ox, oy, massstab, front)]"""
        W, H = self.W * self.ss, self.H * self.ss
        self.img[:] = GRUND
        self.z[:] = np.inf
        fa = math.radians(self.front_az)
        fx, fy = math.sin(fa), math.cos(fa)
        for an, ox, oy, sk, front in teile:
            h = an.h
            ecken = np.array([[ox + a * h * sk, oy + b * h * sk, c * sk] for a in (-1, 1) for b in (-1, 1)
                              for c in (an.pz.min() if len(an.pz) else 0, an.mips[an.stufe][0].max() + 40)])
            e = kam.proj(ecken)
            if (e[:, 2] <= 0).any():
                box = np.array([0, 0, W, H])
            else:
                box = np.array([max(0, e[:, 0].min()), max(0, e[:, 1].min()),
                                min(W, e[:, 0].max() + 1), min(H, e[:, 1].max() + 1)]).astype("i8")
            if box[0] >= box[2] or box[1] >= box[3]:
                continue
            dist = float(np.linalg.norm(kam.pos - [ox, oy, 0]))
            pix = dist / kam.f / sk                             # Meter je Subpixel
            st = an.stufe
            while st + 1 < len(an.mips) and an.mips[st + 1][0].shape[0] * pix > 2 * h * 1.0:
                st += 1
            z, bm, kahl, wald = an.mips[st]
            gelaende(self.img, self.z, z, bm, kahl, wald, h, ox, oy, sk, kam.pos, kam.R, kam.f, front, fx, fy,
                     FRONT_WEICH, box)
            # so viele Punkte wie Pixel hergeben, dafür größere Tupfen
            m = len(an.px)
            flaeche = (2 * h / pix) ** 2
            m = int(min(m, max(20_000, flaeche * 1.6)))
            if m == 0 or front > 1.5:
                continue
            if len(self.puffer[0]) < m:
                self.puffer = [np.empty(m, "f4") for _ in range(5)]
            dichte = m / (2 * h) ** 2
            rad = min(1.6, max(0.16, 0.75 / math.sqrt(dichte)))
            s = self.puffer
            projiziere(an.px, an.py, an.pz, m, h, ox, oy, sk, kam.pos, kam.R, kam.f, W, H, front, fx, fy,
                       FRONT_WEICH, rad, *s)
            tupfe(self.img, self.z, *s, an.pc, m, LUT, 16)
        return entwickle(self.img, self.ss, seed)


# --- Regie -----------------------------------------------------------------------
# front: -1.55 = alles Wald, +1.55 = alles kahl
def front_schleife(t, auf=(0.01, 0.52), zu=(0.70, 0.995)):
    """t 0..1 -> Frontlage. Enthüllen, stehen lassen, von derselben Seite her zuwachsen."""
    def lauf(a, b):                                            # fast gleichmäßig, nur an den Enden weich
        x = min(1.0, max(0.0, (t - a) / (b - a)))
        return 0.6 * x + 0.4 * x * x * (3 - 2 * x)
    return 1.55 * (2 * lauf(*auf) - 1) if t < zu[0] else 1.55 * (1 - 2 * lauf(*zu))


def abstand(kante, W, H, fuell, nick):
    """Entfernung, bei der eine Fläche der Breite kante das Bild füllt"""
    f = 1 / math.tan(math.radians(FOV) / 2) / 2 * max(W, H)
    b = kante * 1.22                                          # Diagonale im Blick
    return max(b * f / (W * fuell), b * math.sin(math.radians(nick)) * f / (H * fuell))


def einstellung_einzeln(an, W, H, gier, naehe=1.2, ziel=None, zoom=2.6, drehung=60.0, sekunden=20.0):
    """Enthüllen, ab Sekunde 8 weiterdrehen und an das Ziel heranfahren, zurück, zuwachsen."""
    hoch = H > W
    nick = 50.0 if hoch else 36.0
    d0 = abstand(an.kante, W, H, (1.75 if hoch else 1.0) * naehe, nick)
    start = np.array([0, 0, an.zm - 0.02 * an.kante])
    ende = start if ziel is None else np.array([*ziel, an.hoehe(*ziel)])
    if ziel is None:
        zoom, drehung = 1.0, 0.0
    a = min(0.5, 8.0 / sekunden)

    def zeit(t):
        p = 2 * math.pi * t
        # beide Rampen überlappen nicht, dazwischen ruht der Blick kurz auf dem Ziel
        s = float(sanft((t - a) / 0.23) - sanft((t - a - 0.29) / 0.23))
        dist = d0 * (1 + 0.05 * math.cos(p)) * zoom ** -s
        anteil = (1 - zoom ** -s) / (1 - 1 / zoom) if zoom > 1 else s       # Ziel wandert gleichmäßig ins Bild
        kam = lambda w, h: Kamera(start + (ende - start) * anteil, gier + 11 * math.sin(p) + drehung * s,
                                  nick + 3 * math.cos(p) + (6 if hoch else 13) * s, dist, w, h)
        return [(an, 0.0, 0.0, 1.0, front_schleife(t, (0.005, 0.36), (0.77, 0.998)))], kam
    return zeit


def einstellung_raster(anl, W, H, gier, naehe=1.2):
    """Beginnt bei der ersten Anlage, fährt zurück auf alle, kehrt zurück."""
    n = len(anl)
    hoch = H > W
    n0, n1 = (50.0 if hoch else 36.0), 58.0
    TEIL, LUECKE = 100.0, 114.0
    f = max(W, H) / 2 / math.tan(math.radians(FOV) / 2)

    def weite(sp):                                             # Abstand, bei dem sp Spalten ganz im Bild sind
        ze = math.ceil(n / sp)
        return max(sp * LUECKE * f / (W * 0.92), ze * LUECKE * math.sin(math.radians(n1)) * f / (H * 0.88)) \
            + ze * LUECKE * 0.27
    sp = min(range(1, n + 1), key=weite)
    ze, d1 = math.ceil(n / sp), weite(sp)
    mitte = ((ze - 1) // 2) * sp + (sp - 1) // 2
    mitte = min(mitte, n - 1)
    plaetze = [k for k in range(n)]
    plaetze.remove(mitte)
    plaetze = [mitte] + plaetze                                # erste Anlage in die Mitte
    lage = []
    for k in plaetze:
        r, s = divmod(k, sp)
        in_zeile = min(sp, n - r * sp)
        lage.append(((s - (in_zeile - 1) / 2) * LUECKE, ((ze - 1) / 2 - r) * LUECKE))
    d_abst = [math.hypot(x - lage[0][0], y - lage[0][1]) for x, y in lage]
    dm = max(d_abst) or 1
    d0 = abstand(TEIL, W, H, (1.75 if hoch else 1.0) * naehe, n0)

    def zeit(t):
        s = float(sanft((t - 0.24) / 0.30) - sanft((t - 0.80) / 0.20))
        dist = math.exp(math.log(d0) * (1 - s) + math.log(d1) * s)
        gew = (dist - d0) / (d1 - d0) if d1 > d0 else 0
        zx, zy = lage[0][0] * (1 - gew), lage[0][1] * (1 - gew)
        kam = lambda w, h: Kamera((zx, zy, 0), gier * (1 - s) + 6 * math.sin(2 * math.pi * t) * (1 - 0.7 * s),
                                  n0 + (n1 - n0) * s, dist, w, h)
        teile = []
        for a, (x, y), q in zip(anl, lage, d_abst):
            v = 0.0 if q == 0 else 0.20 + 0.20 * q / dm        # Welle von innen nach außen
            auf = (0.05 + v, 0.05 + v + 0.20)
            teile.append((a, x, y, TEIL / a.kante, front_schleife(t, auf, (0.78, 0.97))))
        return teile, kam
    return zeit


def beschrifte(rgb):
    im = Image.fromarray(rgb)
    g = max(11, round(min(im.size) / 72))
    try:
        fo = ImageFont.truetype("DejaVuSans.ttf", g)
    except OSError:
        fo = ImageFont.load_default(g)
    d = ImageDraw.Draw(im)
    b = d.textlength(QUELLE, font=fo)
    d.text((im.width - b - g * 1.5, im.height - g * 2.6), QUELLE, font=fo, fill=(205, 201, 192),
           stroke_width=max(1, g // 8), stroke_fill=(16, 17, 19))
    return np.asarray(im)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("geojson")
    ap.add_argument("was", choices=["standbild", "vorschau", "film"])
    ap.add_argument("--modus", choices=["einzeln", "raster"], default="einzeln")
    ap.add_argument("--anlage", type=int, default=1, help="Nummer der Anlage in der GeoJSON (ab 1)")
    ap.add_argument("--format", choices=["quer", "hochkant", "beide"], default="quer")
    ap.add_argument("--sekunden", type=float, help="Länge des Loops (Standard 20)")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--zeit", type=float, default=0.28, help="Standbild: Stelle im Loop 0..1")
    ap.add_argument("--gier", type=float, default=0.0, help="Blickrichtung in Grad (0 = nach Norden)")
    ap.add_argument("--naehe", type=float, default=1.2, help="größer = näher dran")
    ap.add_argument("--ziel", type=float, nargs=2, metavar=("X", "Y"),
                    help="Punkt, an den die Kamera ab Sekunde 8 heranfährt (Länge Breite oder EPSG:25832)")
    ap.add_argument("--zoom", type=float, default=2.6, help="Vergrößerung am Ziel")
    ap.add_argument("--drehung", type=float, default=60.0, help="Grad, die sich die Kamera beim Heranfahren weiterdreht")
    ap.add_argument("--ss", type=int, help="Überabtastung (Standard 2, Vorschau 1)")
    a = ap.parse_args()
    AUSGABE.mkdir(exist_ok=True)
    liste = lade_anlagen(a.geojson)
    if a.modus == "einzeln":
        liste = [liste[a.anlage - 1]]
        anl = [Anlage(liste[0]["slug"])]
        stamm = liste[0]["slug"]
    else:
        liste.insert(0, liste.pop(a.anlage - 1))
        klein = 1 if len(liste) > 4 else 0
        anl = [Anlage(x["slug"], None if i == 0 else 2_500_000, 0 if i == 0 else klein) for i, x in enumerate(liste)]
        stamm = "raster"
    sek = a.sekunden or 20.0
    ziel = None
    if a.ziel and a.modus == "einzeln":
        x, y = a.ziel if a.ziel[0] > 180 else rlp_dl.lonlat_to_utm32(*a.ziel)
        ziel = (x - liste[0]["x"], y - liste[0]["y"])
        if max(map(abs, ziel)) > anl[0].h:
            raise SystemExit("--ziel liegt außerhalb des Ausschnitts")
    for fmt in (FORMATE if a.format == "beide" else [a.format]):
        W, H = FORMATE[fmt]
        ss, fps = a.ss or 2, a.fps
        if a.was == "vorschau":
            W, H, ss, fps = W // 3 // 2 * 2, H // 3 // 2 * 2, a.ss or 2, 15
        reg = (einstellung_einzeln(anl[0], W, H, a.gier, a.naehe, ziel, a.zoom, a.drehung, sek) if a.modus == "einzeln"
               else einstellung_raster(anl, W, H, a.gier, a.naehe))
        m = Maler(W, H, ss, a.gier)

        def bild(t, i=0):
            teile, kam = reg(t)
            return beschrifte(m.bild(teile, kam(W * ss, H * ss), i))

        t0 = time.time()
        if a.was == "standbild":
            z = AUSGABE / f"{stamm}_{fmt}_{round(a.zeit * 100):02d}.png"
            Image.fromarray(bild(a.zeit)).save(z)
            print(f"{z}  ({time.time() - t0:.1f} s)")
            continue
        z = AUSGABE / f"{stamm}_{fmt}{'_vorschau' if a.was == 'vorschau' else ''}.mp4"
        N = round(sek * fps)
        ff = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
                               "-r", str(fps), "-i", "-", "-vf", "scale=out_color_matrix=bt709:out_range=tv", "-c:v", "libx264", "-preset", "slow", "-crf", "17",
                               "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                               "-movflags", "+faststart", str(z)], stdin=subprocess.PIPE)
        for i in range(N):                                      # Bild N wäre wieder Bild 0
            ff.stdin.write(bild(i / N, i).tobytes())
            if i % 30 == 29:
                print(f"  {i + 1}/{N}  {(time.time() - t0) / (i + 1):.2f} s/Bild", flush=True)
        ff.stdin.close()
        if ff.wait():
            raise SystemExit("ffmpeg fehlgeschlagen")
        print(f"{z}  ({time.time() - t0:.0f} s)")


if __name__ == "__main__":
    main()
