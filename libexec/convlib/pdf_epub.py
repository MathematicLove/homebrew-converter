import hashlib
import html
import os
import re
import tempfile
import uuid
import zipfile
import zlib
from bisect import bisect_right
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from multiprocessing import get_context
from pathlib import Path
from statistics import median

from .common import (CP1251, ConvertError, clean_toc, info, load_fitz, mojibake, open_pdf, place, progress, progress_end, target, warn)

WORKERS = max(1, min(8, (os.cpu_count() or 4) - 1))
TERMINAL = tuple('.!?:;")\u00bb\u201d\u2026')
BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
PAGE_WORDS = re.compile(r"(страница|стр\.?|page|p\.|из|of|/|-|\u2013|\u2014|#|\s)")
MONO = re.compile(r"mono|courier|consol|menlo|cmtt|sftt|lettergothic|typewriter|iosevka|inconsolata|sourcecode|firacode|jetbrains|ocrb", re.I)
MARKER = re.compile(r"^\s*([\u2776-\u277f\U00100000-\U0010ffff\u2022\u25cf\u25aa\u25e6\u25a0\u25a1\u25cb\u2023\u2043\u27a2\u2713\u2714\uf000-\uf0ff\ufffd\u00b7*]|[\u2013\u2014\-](?=\s)|\d{1,3}[.)](?=\s)|[a-zа-я][.)](?=\s))\s*")
BULLET = re.compile("\\s*[\u2022\u25cf\u25aa\u25e6\u25a0\u25a1\u25cb\u2023\u27a2\uf0a7\uf0b7\ufffd\U00100000-\U0010ffff]")
LETTERED = re.compile(r"[a-zа-я][.)]|[\u2776-\u277f]")
CHAPTER = re.compile(r"(?i)^(глава|часть|приложение|chapter|part|appendix|лекция|раздел)\s+[\dIVXLCA-ZА-Я]+\b|^(введение|предисловие|заключение|introduction|preface|conclusion)$")
NOTE = re.compile(r"^\s*(\d{1,3}|\*{1,3}|\u2020)\s*")
KEEP_LAST = {"то", "либо", "нибудь", "ка"}
KEEP_PAIR = re.compile(r"^(из-(за|под)|кое-.*|во?-\w+(ых|их)|по-\w+(ски|цки|ому|ему|ьи))$")
CAPTION = re.compile(r"^\s*(рис(унок|\.)|табл(ица|\.)|листинг|пример|figure|fig\.|table|listing|example)\s*[\dIVX]+", re.I)
ACCENTS = {"\u00af": "\u0304", "\u02c6": "\u0302", "\u02dc": "\u0303", "\u02d9": "\u0307", "\u00a8": "\u0308", "\u02c7": "\u030c", "\u02d8": "\u0306", "\u20d7": "\u20d7"}
OPERATORS = set("=<>\u2264\u2265\u2a7d\u2a7e\u2260\u2261\u2248\u2208\u2209\u2282\u2286\u2283\u2287\u222a\u2229\u2192\u21d2\u21d4\u2212+\u00b1\u00d7")
CALLOUT = 0xF700
TALL = "\uf8ff"
GLYPH = 0x100000
GLYPHS = re.compile("[\U00100000-\U0010ffff]")
MATH_FONT = re.compile(r"cmex|cmsy|msam|msbm|mathext|mt-?extra|mathematicalpi|euex|esint|stmary|largesymbols|math", re.I)
SIMPLE_EQ = re.compile(r"^[\w\s+\-\u2212=<>\u2264\u2265\u2260()\[\].,;:/|*\u00b7\u00d7'\u2032\u2026\u2208~\u2248\u00b1]+$")
STATE = {}


def esc(t):
    return html.escape(BAD_XML.sub("", t), quote=True)


def norm_key(t):
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", t.strip().lower()))


def squash(t):
    return re.sub(r"[\W_]+", "", t).lower()


def is_page_number(key):
    if not PAGE_WORDS.sub("", key):
        return "#" in key
    return bool(re.fullmatch(r"[ivxlc]{1,6}", key))


def half(s):
    return round(s * 2) / 2


def start_worker(src, ocr):
    try:
        import onnxruntime as ort

        class Single(ort.InferenceSession):
            def __init__(self, path, sess_options=None, **kw):
                so = sess_options or ort.SessionOptions()
                so.intra_op_num_threads = 1
                so.inter_op_num_threads = 1
                super().__init__(path, sess_options=so, **kw)

        ort.InferenceSession = Single
    except ImportError:
        pass
    fz = load_fitz()
    doc = fz.open(src)
    if doc.needs_pass:
        doc.authenticate("")
    STATE.update(doc=doc, ocr=ocr)


def area(b):
    return max(0, b[2] - b[0]) * max(0, b[3] - b[1])


def overlap(a, b):
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))


def reading_order(boxes):
    if len(boxes) < 2:
        return boxes

    def cuts(lo, hi):
        spans = sorted((b[lo], b[hi]) for b in boxes)
        end, res = spans[0][1], []
        for a, z in spans[1:]:
            if a > end - 1:
                res.append(((a + end) / 2, a - end))
            end = max(end, z)
        return res

    for x, gap in sorted(cuts(0, 2), key=lambda c: -c[1]):
        left = [b for b in boxes if b[2] <= x + 1]
        right = [b for b in boxes if b[0] >= x - 1]
        if gap < 6 or not left or not right:
            continue
        size = lambda bs: (max(b[2] for b in bs) - min(b[0] for b in bs), max(b[3] for b in bs) - min(b[1] for b in bs), sum(area(b) for b in bs))
        (lw, lh, la), (rw, rh, ra) = size(left), size(right)
        if min(lw, rw) > 0.45 * max(lw, rw) and min(lh, rh) > 0.3 * max(lh, rh) and min(la, ra) > 0.15 * max(la, ra):
            return reading_order(left) + reading_order(right)
        break
    rows = cuts(1, 3)
    if rows:
        y = max(rows, key=lambda c: c[1])[0]
        top = [b for b in boxes if (b[1] + b[3]) / 2 < y]
        rest = [b for b in boxes if (b[1] + b[3]) / 2 >= y]
        if top and rest:
            return reading_order(top) + reading_order(rest)
    return sorted(boxes, key=lambda b: (round(b[1] / 4), b[0]))


def style_of(span):
    f, name = span["flags"], span["font"].lower()
    if "glyphless" in name or "hiddenhorz" in name or name == "blank":
        return False, False, False
    bold = bool(f & 16) or any(w in name for w in ("bold", "black", "heavy", "semibold", "demi", "cmbx", "sfbx"))
    ital = bool(f & 2) or "italic" in name or "oblique" in name or "cmmi" in name
    return bold, ital, bool(f & 8) or bool(MONO.search(name))


def glyph_shapes(page, fz):
    out, seen = {}, STATE.setdefault("glyphs", {})
    STATE.setdefault("pictures", {})
    for span in page.get_texttrace():
        for code, gid, origin, box in span["chars"]:
            if code != 0xFFFD:
                continue
            key = (span["font"], gid)
            if key not in seen:
                seen[key] = guess_glyph(page, fz, span["font"], gid, box, origin, span["size"])
            if seen[key]:
                for dx in (0, 1):
                    for dy in (0, 1):
                        out.setdefault((int(origin[0]) + dx, int(origin[1]) + dy), seen[key])
    return out


def paper_pictures(page, boxes, lines, fz):
    try:
        import cv2
        import numpy as np
    except ImportError:
        return boxes
    z = 1.5
    pix = page.get_pixmap(matrix=fz.Matrix(z, z), alpha=False, colorspace=fz.csGRAY)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.stride)[:, :pix.w]
    ground = cv2.medianBlur(cv2.dilate(a, np.ones((9, 9), np.uint8)), 21)
    ink = ((ground.astype(np.int16) - a) > 60).astype(np.uint8)
    edge = int(0.02 * pix.w)
    ink[:edge], ink[-edge:], ink[:, :edge], ink[:, -edge:] = 0, 0, 0, 0
    seeds = [b for b in boxes if b[4] in ("picture", "table", "formula")]
    solid = [c for _, cs in lines for c in cs if not c[4].isspace()]
    for c in solid:
        x, y = (c[0] + c[2]) / 2, (c[1] + c[3]) / 2
        if not any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in seeds):
            ink[max(0, int((c[1] - 1) * z)):int((c[3] + 1) * z) + 1, max(0, int((c[0] - 1.5) * z)):int((c[2] + 1.5) * z) + 1] = 0
    n, lab, st, _ = cv2.connectedComponentsWithStats(cv2.dilate(ink, np.ones((15, 21), np.uint8)), connectivity=8)
    parts = [[*b[:4]] for b in seeds if b[4] == "picture"]
    for i in range(1, n):
        own = (lab == i) & (ink > 0)
        if own.sum() < 60:
            continue
        ys, xs = np.flatnonzero(own.any(axis=1)), np.flatnonzero(own.any(axis=0))
        b = [xs[0] / z, ys[0] / z, (xs[-1] + 1) / z, (ys[-1] + 1) / z]
        if b[2] - b[0] > 24 and b[3] - b[1] > 16:
            parts.append(b)
    size = lambda b: sum(1 for c in solid if b[0] <= (c[0] + c[2]) / 2 <= b[2] and b[1] <= (c[1] + c[3]) / 2 <= b[3])
    keep = [b for b in parts if size(b) * 45 < area(b) or size(b) < 25]
    texts = [b for b in boxes if b[4] not in ("picture", "table", "formula")]
    changed = True
    while changed:
        changed = False
        for i in range(len(keep)):
            for j in range(i + 1, len(keep)):
                p, q = keep[i], keep[j]
                if p[0] - 12 <= q[2] and q[0] - 12 <= p[2] and p[1] - 8 <= q[3] and q[1] - 8 <= p[3]:
                    both = [min(p[0], q[0]), min(p[1], q[1]), max(p[2], q[2]), max(p[3], q[3])]
                    if any(overlap(t, both) > 0.5 * area(t) and overlap(t, p) + overlap(t, q) < 0.3 * area(t) and size(t) > 60 for t in texts):
                        continue
                    keep[i] = both
                    del keep[j]
                    changed = True
                    break
            if changed:
                break
    keep = [b for b in keep if b[2] - b[0] > 24 and b[3] - b[1] > 16]
    rest = [b for b in boxes if b[4] != "picture" and not any(overlap(b, k) > 0.55 * area(b) for k in keep)]
    return rest + [(*k, "picture") for k in keep]


def loose_pictures(page, boxes, infos, lines, count):
    pw, ph = page.rect.width, page.rect.height
    solid = [c for _, cs in lines for c in cs if not c[4].isspace()]
    parts = []
    for i in infos:
        b = i["bbox"]
        b = (max(0, b[0]), max(0, b[1]), min(pw, b[2]), min(ph, b[3]))
        if b[2] - b[0] > 3 and b[3] - b[1] > 3 and area(b) < 0.75 * pw * ph:
            parts.append(list(b))
    known = [b for b in boxes if b[4] in ("picture", "table", "formula")]
    paths = [e[1] for e in page.get_bboxlog() if e[0] in ("fill-path", "stroke-path", "fill-shade")]
    paths = [r for r in paths if not any(b[0] - 3 <= r[0] and r[2] <= b[2] + 3 and b[1] - 3 <= r[1] and r[3] <= b[3] + 3 for b in known)]
    if 12 <= len(paths) <= 3000:
        try:
            for r in page.cluster_drawings():
                b = tuple(r & page.rect)
                if b[2] - b[0] > 60 and b[3] - b[1] > 40 and area(b) < 0.75 * pw * ph and sum(1 for d in paths if b[0] <= d[0] <= b[2] and b[1] <= d[1] <= b[3]) >= 12:
                    parts.append(list(b))
        except Exception:
            pass
    merged = True
    while merged:
        merged = False
        for i in range(len(parts)):
            for j in range(i + 1, len(parts)):
                a, b = parts[i], parts[j]
                if a[0] - 2 <= b[2] and b[0] - 2 <= a[2] and a[1] - 2 <= b[3] and b[1] - 2 <= a[3]:
                    parts[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    del parts[j]
                    merged = True
                    break
            if merged:
                break
    out = []
    for b in parts:
        if min(b[2] - b[0], b[3] - b[1]) < 20 or area(b) > 0.75 * pw * ph:
            continue
        if any(overlap(o, b) > 0.4 * min(area(b), area(o)) for o in boxes if o[4] in ("picture", "table", "formula")):
            continue
        inside = sum((c[2] - c[0]) * (c[3] - c[1]) for c in solid if b[0] <= (c[0] + c[2]) / 2 <= b[2] and b[1] <= (c[1] + c[3]) / 2 <= b[3])
        if inside > 0.22 * area(b):
            continue
        out.append((*b, "picture"))
    return out


def guess_glyph(page, fz, font, gid, box, origin, size):
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    wide = max(box[2] - box[0], 0.2 * size)
    if size < 2:
        size = max(2, 0.8 * (box[3] - box[1]))
        wide = max(box[2] - box[0], 0.2 * size)
    clip = fz.Rect(origin[0] + 0.03 * wide, origin[1] - size, origin[0] + 0.97 * wide, origin[1] + 0.3 * size)
    zoom = 48 / size
    pix = page.get_pixmap(matrix=fz.Matrix(zoom, zoom), clip=clip, alpha=False, colorspace=fz.csGRAY)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.stride)[:, :pix.w].astype(int)
    if a.size == 0:
        return None
    ink = np.abs(a - int(np.median(a))) > 70
    core = ink[:, ink.shape[1] // 3:max(ink.shape[1] // 3 + 1, ink.shape[1] * 2 // 3)].any(axis=1)
    if core.any():
        near = np.flatnonzero(core)
        ink[:max(0, near[0] - 2)] = False
        ink[near[-1] + 3:] = False
    if not ink.any():
        return " "
    ys, xs = np.flatnonzero(ink.any(axis=1)), np.flatnonzero(ink.any(axis=0))
    h, w = (ys[-1] - ys[0] + 1) / 48, (xs[-1] - xs[0] + 1) / 48
    mid = 1 - (ys[0] + ys[-1]) / 96
    full = ink[ys[0]:ys[-1] + 1, xs[0]:xs[-1] + 1].mean()
    if h < 0.16 and w > 1.5 * h and full > 0.8 and 0.12 < mid < 0.5:
        return "-" if w < 0.48 else "\u2013" if w < 0.8 else "\u2014"
    if 0.45 < h < 1.1 and 0.85 < w / h < 1.18 and 0.5 < full < 0.79 and 0 < gid < 64 and re.search(r"wingding|dingbat|callout", font, re.I):
        return chr(CALLOUT + gid)
    if h > 1.05 or MATH_FONT.search(font):
        return TALL
    ok, png = cv2.imencode(".png", a[ys[0]:ys[-1] + 1, xs[0]:xs[-1] + 1].astype(np.uint8))
    if not ok:
        return None
    png = png.tobytes()
    char = chr(GLYPH + zlib.crc32(png) % 0xFFF0)
    STATE["pictures"][char] = (png, round(h, 3), round((ys[-1] + 1) / 48 - 1, 3))
    return char


def merge_accents(chars):
    out = list(chars)
    for i, c in enumerate(chars):
        if c[4] not in ACCENTS:
            continue
        mid = (c[0] + c[2]) / 2
        for j in (i + 1, i + 2, i - 1, i - 2):
            if 0 <= j < len(chars) and out[j] and chars[j][4].isalpha() and chars[j][0] - 0.1 * c[6] <= mid <= chars[j][2] + 0.15 * c[6]:
                t = out[j]
                out[j] = (*t[:4], t[4] + ACCENTS[c[4]], *t[5:])
                out[i] = None
                k = (i + j) // 2
                if abs(i - j) == 2 and chars[k][4].isspace():
                    out[k] = None
                break
    return [c for c in out if c]


def page_chars(page, fz):
    raw = page.get_text("rawdict", flags=fz.TEXT_PRESERVE_WHITESPACE | fz.TEXT_MEDIABOX_CLIP)
    lines, shapes = [], None
    for bi, b in enumerate(raw["blocks"]):
        for l in b.get("lines", ()):
            if abs(l["dir"][1]) > 0.2:
                continue
            chars = []
            for s in l["spans"]:
                st = style_of(s)
                size = s["size"] if s["size"] >= 2 else max(2, 0.8 * (s["bbox"][3] - s["bbox"][1]))
                for c in s["chars"]:
                    if c["c"] == "\u200b":
                        continue
                    x0, y0, x1, y1 = c["bbox"]
                    t = c["c"]
                    if t == "\ufffd":
                        if shapes is None:
                            shapes = glyph_shapes(page, fz)
                        t = shapes.get((round(c["origin"][0]), round(c["origin"][1])), t)
                    chars.append((x0, y0, x1, y1, t.replace("\u00a0", " "), c["origin"][1], size, st))
            ends = max((i for i, c in enumerate(chars) if not c[4].isspace()), default=-1)
            chars = [c if c[4] != "\u00ad" else (*c[:4], "-", *c[5:]) for i, c in enumerate(chars) if c[4] != "\u00ad" or i == ends]
            if any(c[4] in ACCENTS for c in chars):
                chars = merge_accents(chars)
            if any(not c[4].isspace() for c in chars):
                lines.append((bi, chars))
    return lines


def make_rows(pieces):
    items = []
    for chars in pieces:
        solid = [c for c in chars if not c[4].isspace()]
        if not solid:
            continue
        size = Counter(half(c[6]) for c in solid).most_common(1)[0][0]
        base = median(c[5] for c in solid if half(c[6]) == size)
        items.append([base, min(c[0] for c in solid), size, chars, len(solid)])
    items.sort(key=lambda i: (-i[2] * min(i[4], 6), i[0]))
    rows = []
    for it in items:
        near = [r for r in rows if abs(it[0] - r["base"]) < (0.45 if it[2] > r["size"] * 0.9 else 0.75) * r["size"]]
        home = min(near, key=lambda r: abs(it[0] - r["base"])) if near else None
        if home:
            home["items"].append(it)
        else:
            rows.append({"base": it[0], "size": it[2], "items": [it]})
    for r in list(rows):
        ink = [c for it in r["items"] for c in it[3] if not c[4].isspace()]
        if len(ink) > 2 or any(c[4].isalnum() for c in ink):
            continue
        y0, y1, x = min(c[1] for c in ink), max(c[3] for c in ink), ink[0][0]
        for o in rows:
            if o is not r and y0 - 1 <= o["base"] - 0.3 * o["size"] <= y1 + 1 and min(i[1] for i in o["items"]) < x < max(i[3][-1][2] for i in o["items"]):
                o["items"] += r["items"]
                rows.remove(r)
                break
    rows.sort(key=lambda r: r["base"])
    out = []
    for r in rows:
        chars = []
        for it in sorted(r["items"], key=lambda i: i[1]):
            solid = [c for c in it[3] if not c[4].isspace()]
            if chars and not chars[-1][4].isspace() and not it[3][0][4].isspace() and solid[0][0] - chars[-1][2] > 0.09 * r["size"]:
                p = chars[-1]
                chars.append((p[2], p[1], solid[0][0], p[3], " ", p[5], p[6], p[7]))
            chars += it[3]
        if not any(c[7][2] for c in chars) and any(c[4] in OPERATORS for c in chars):
            spaced = chars[:1]
            for p, c in zip(chars, chars[1:]):
                if (p[4] in OPERATORS or c[4] in OPERATORS) and not p[4].isspace() and not c[4].isspace() and c[0] - p[2] > 0.13 * r["size"]:
                    spaced.append((p[2], p[1], c[0], p[3], " ", p[5], p[6], p[7]))
                spaced.append(c)
            chars = spaced
        solid = [c for c in chars if not c[4].isspace()]
        weight = Counter()
        for c in solid:
            weight[half(c[6])] += 1
        size = max(weight, key=lambda s: (weight[s] * (1.5 if s >= r["size"] else 1), s))
        base = median(c[5] for c in solid if half(c[6]) == size)
        out.append({"chars": chars, "size": size, "base": base, "x0": min(c[0] for c in solid), "x1": max(c[2] for c in solid),
                    "y0": min(c[1] for c in solid), "y1": max(c[3] for c in solid)})
    return out


def runs_of(row, links):
    out = []
    size, base = row["size"], row["base"]
    for c in row["chars"]:
        pos = ""
        if c[6] < 0.87 * size and not c[4].isspace():
            if c[5] < base - 0.12 * size:
                pos = "sup"
            elif c[5] > base + 0.06 * size:
                pos = "sub"
        href = None
        for r, h in links:
            if r[0] <= (c[0] + c[2]) / 2 <= r[2] and r[1] <= (c[1] + c[3]) / 2 <= r[3]:
                href = h
                break
        st = (*c[7], pos, href)
        if c[4].isspace() and out:
            out[-1][0] += c[4]
        elif out and out[-1][1] == st:
            out[-1][0] += c[4]
        else:
            out.append([c[4], st])
    if out:
        out[0][0] = out[0][0].lstrip()
        out[-1][0] = out[-1][0].rstrip()
    return [(re.sub(r"\s+", " ", t), st) for t, st in out if t]


def plain_scan(runs):
    out = []
    for t, st in runs:
        if st[3] and not re.fullmatch(r"\s*(?:\d{1,3}|\*{1,3}|[a-zA-Z])\)?\s*", t):
            st = (*st[:3], "", *st[4:])
        if out and out[-1][1] == st:
            out[-1][0] += t
        else:
            out.append([t, st])
    return [(re.sub(r"(?<=\w) +([,.;:!?\u00bb)](?:\s|$))", r"\1", t), st) for t, st in out]


def text_of(runs):
    return "".join(t for t, _ in runs)


def code_row(row, left, cw):
    out, col = [], 0
    for c in row["chars"]:
        if c[4].isspace():
            continue
        at = round((c[0] - left) / cw)
        if at > col:
            out.append(" " * (at - col))
            col = at
        out.append(c[4])
        col += 1
    return "".join(out)


def shoot(page, rect, fz, width=1500):
    clip = fz.Rect(rect) & page.rect
    if clip.is_empty or clip.width < 4 or clip.height < 4:
        return None
    zoom = min(4, max(1.5, min(width / clip.width, 2000 / clip.height)))
    pix = page.get_pixmap(matrix=fz.Matrix(zoom, zoom), clip=clip, alpha=False)
    if pix.is_unicolor:
        return None
    if pix.colorspace.n == 3 and not coloured(pix):
        pix = fz.Pixmap(fz.csGRAY, pix)
    data, ext = pix.tobytes("png"), "png"
    if len(data) > 120_000:
        jpg = pix.tobytes("jpg", jpg_quality=86)
        if len(jpg) < 0.6 * len(data):
            data, ext = jpg, "jpg"
    return data, ext


def coloured(pix):
    try:
        import numpy as np
    except ImportError:
        return True
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.stride)[:, :pix.w * 3].reshape(-1, 3).astype(np.int16)
    return bool(((a.max(axis=1) - a.min(axis=1)) > 24).mean() > 0.0005)


def picture(page, box, infos, has_vector, has_text, fz):
    r = fz.Rect(box[:4])
    if not has_vector and not has_text:
        inside = [i for i in infos if overlap(i["bbox"], box) > 0.5 * area(i["bbox"])]
        if len(inside) == 1 and inside[0].get("xref") and overlap(inside[0]["bbox"], box) > 0.85 * area(box):
            i = inside[0]
            t = i["transform"]
            plain = t[0] > 0 and t[3] > 0 and abs(t[1]) < 1e-3 and abs(t[2]) < 1e-3
            try:
                img = page.parent.extract_image(i["xref"])
            except Exception:
                img = None
            if img and plain and not img.get("smask") and img["ext"] in ("jpeg", "jpg", "png") and img.get("colorspace") in (1, 3) and max(img["width"], img["height"]) <= 2400:
                return img["image"], "jpg" if img["ext"] != "png" else "png"
    return shoot(page, (r.x0 - 1, r.y0 - 1, r.x1 + 1, r.y1 + 1), fz)


def table_html(page, box, lines, links, fz):
    try:
        found = page.find_tables(clip=fz.Rect(box[:4]) + (-3, -3, 3, 3)).tables
    except Exception:
        return None
    if len(found) != 1:
        return None
    tab = found[0]
    if tab.row_count < 2 or tab.col_count < 2 or overlap(tab.bbox, box) < 0.6 * area(box):
        return None
    total = sum(1 for chars in lines for c in chars if not c[4].isspace())
    used, rows = 0, []
    for row in tab.rows:
        cells = []
        for cell in row.cells:
            if cell is None:
                if cells:
                    cells[-1][1] += 1
                else:
                    cells.append([[], 1])
                continue
            pieces = [[c for c in chars if cell[0] - 0.5 <= (c[0] + c[2]) / 2 < cell[2] + 0.5 and cell[1] - 0.5 <= (c[1] + c[3]) / 2 < cell[3] + 0.5] for chars in lines]
            rs = make_rows([p for p in pieces if p])
            used += sum(1 for r in rs for c in r["chars"] if not c[4].isspace())
            cells.append([[runs_of(r, links) for r in rs], 1])
        rows.append(cells)
    if not total or used < 0.9 * total or used > 1.1 * total:
        return None
    filled = sum(1 for r in rows for c in r if c[0])
    if filled < 0.4 * sum(len(r) for r in rows):
        return None
    return rows


def ocr_page(page, fz, lang, tessdata):
    pix = page.get_pixmap(dpi=300, alpha=False, colorspace=fz.csRGB)
    pix.set_dpi(300, 300)
    data = pix.pdfocr_tobytes(language=lang, tessdata=tessdata)
    return fz.open("pdf", data)


def page_shot(page, fz):
    if not page.get_bboxlog():
        return None
    zoom = min(3, 1400 / max(1, page.rect.width))
    pix = page.get_pixmap(matrix=fz.Matrix(zoom, zoom), alpha=False)
    if pix.is_unicolor:
        return None
    if not coloured(pix):
        pix = fz.Pixmap(fz.csGRAY, pix)
    png, jpg = pix.tobytes("png"), pix.tobytes("jpg", jpg_quality=80)
    return {"kind": "page", "data": min(((png, "png"), (jpg, "jpg")), key=lambda d: len(d[0])), "y": 0, "text": ""}


def picture_page(index):
    fz = load_fitz()
    page = STATE["doc"][index]
    shot = page_shot(page, fz)
    return {"page": index, "blocks": [shot] if shot else [], "sizes": Counter(), "scan": False, "width": page.rect.width}


def analyse(index):
    try:
        STATE["pictures"] = STATE.get("pictures", {})
        res = analyse_page(index)
        used = {c for b in res["blocks"] for c in b.get("text") or "" if ord(c) >= GLYPH}
        for b in res["blocks"]:
            if b["kind"] == "table":
                used |= {c for row in b["rows"] for cell in row for r in cell[0] for t, _ in r for c in t if ord(c) >= GLYPH}
        res["glyphs"] = {c: STATE["pictures"][c] for c in used if c in STATE["pictures"]}
        return res
    except Exception as e:
        res = picture_page(index)
        res["error"] = f"{type(e).__name__}: {e}"
        return res


def analyse_page(index):
    fz = load_fitz()
    doc = STATE["doc"]
    page = doc[index]
    page.remove_rotation()
    pw, ph = page.rect.width, page.rect.height
    res = {"page": index, "blocks": [], "sizes": Counter(), "scan": False, "width": pw}
    lines = page_chars(page, fz)
    count = sum(1 for _, cs in lines for c in cs if not c[4].isspace())
    holder = None
    if count < 20 and STATE["ocr"] and page.get_bboxlog():
        try:
            holder = ocr_page(page, fz, *STATE["ocr"])
            page = holder[0]
            pw, ph = page.rect.width, page.rect.height
            lines = page_chars(page, fz)
            count = sum(1 for _, cs in lines for c in cs if not c[4].isspace())
            res["ocr"] = True
        except Exception as e:
            res["ocr_error"] = str(e)
    text = [c[4] for _, cs in lines for c in cs if not c[4].isspace()]
    junk = sum(1 for c in text if c == "\ufffd" or "\ue000" <= c <= "\uefff" or ord(c[0]) < 32 or ord(c[0]) >= GLYPH)
    if count < 20 or junk > 0.25 * count:
        res["scan"] = count < 20
        res["junk"] = count >= 20
        shot = page_shot(page, fz)
        if shot:
            res["blocks"].append(shot)
        else:
            res["scan"] = False
        return res
    if mojibake("".join(text)):
        lines = [(b, [(*c[:4], c[4].translate(CP1251), *c[5:]) for c in cs]) for b, cs in lines]
        res["mojibake"] = True
    links = []
    for ln in page.get_links():
        if ln.get("uri"):
            links.append((tuple(ln["from"]), ln["uri"]))
        elif isinstance(ln.get("page"), int) and ln["page"] >= 0:
            links.append((tuple(ln["from"]), f"#page{ln['page']}"))
    infos = page.get_image_info(xrefs=True)
    boxes = []
    if hasattr(page, "get_layout"):
        try:
            page.get_layout()
            boxes = [tuple(b[:5]) for b in (page.layout_information or [])]
        except Exception:
            boxes = []
    smart = bool(boxes)
    boxes = [b for b in boxes if not (b[4] in ("picture", "table") and area(b) > 0.75 * pw * ph and count > 200)]
    paper = any(area(i["bbox"]) > 0.6 * pw * ph for i in infos)
    if paper:
        boxes = paper_pictures(page, boxes, lines, fz)
    extra = [] if paper else loose_pictures(page, boxes, infos, lines, count)
    if extra:
        boxes = [b for b in boxes if b[4] in ("picture", "table", "formula") or not any(overlap(b, e) > 0.8 * area(b) for e in extra)] + extra
    owned = [[] for _ in boxes]
    spare = {}
    for bi, chars in lines:
        parts = {}
        for c in chars:
            cx, cy = (c[0] + c[2]) / 2, (c[1] + c[3]) / 2
            best, size = None, None
            for k, b in enumerate(boxes):
                if b[0] - 2 <= cx <= b[2] + 2 and b[1] - 2 <= cy <= b[3] + 2:
                    a = area(b)
                    if size is None or a < size:
                        best, size = k, a
            parts.setdefault(best, []).append(c)
        if None in parts and len(parts) > 1 and all(c[4].isspace() for c in parts[None]):
            del parts[None]
        for k, cs in parts.items():
            if k is None:
                spare.setdefault(bi, []).append(cs)
            else:
                owned[k].append(cs)
    for bi, pieces in spare.items():
        solid = [c for cs in pieces for c in cs if not c[4].isspace()]
        if solid:
            boxes.append((min(c[0] for c in solid), min(c[1] for c in solid), max(c[2] for c in solid), max(c[3] for c in solid), "text" if smart else "guess"))
            owned.append(pieces)
    text_boxes = [b for b in boxes if b[4] in ("text", "list-item", "guess")]
    col = max((b[2] - b[0] for b in text_boxes), default=pw * 0.8)
    paths = None
    top = min(c[1] for _, cs in lines for c in cs if not c[4].isspace())
    for b in reading_order([(*b, k) for k, b in enumerate(boxes)]):
        k, cls = b[5], b[4]
        pieces = owned[k]
        has_text = any(not c[4].isspace() for cs in pieces for c in cs)
        block = {"kind": cls, "y": b[1], "y1": b[3], "x": b[0], "ph": ph, "text": ""}
        if cls in ("text", "list-item", "guess", "caption", "footnote") and any(c[4] == TALL for cs in pieces for c in cs):
            cls = "formula"
        if cls in ("picture", "formula", "table"):
            rows = make_rows(pieces) if has_text else []
            mono = [c for r in rows for c in r["chars"] if not c[4].isspace()]
            if cls != "formula" and mono and sum(c[7][2] for c in mono) > 0.8 * len(mono) and (cls == "table" or not any(overlap(i["bbox"], b) for i in infos)) and len(rows) > 1:
                cls = "text"
            elif cls == "formula" and len(rows) == 1 and SIMPLE_EQ.match(text_of(runs_of(rows[0], []))):
                block.update(kind="eq", runs=runs_of(rows[0], links), text=text_of(runs_of(rows[0], [])))
                res["blocks"].append(block)
                continue
            elif cls == "table" and has_text:
                cells = table_html(page, b, pieces, links, fz)
                if cells:
                    block.update(kind="table", rows=cells)
                    res["blocks"].append(block)
                    continue
        if cls in ("picture", "formula", "table"):
            if paths is None:
                paths = [fz.Rect(e[1]) for e in page.get_bboxlog() if e[0] in ("fill-path", "stroke-path", "fill-shade")]
            vector = any(overlap(p, b) > 0 and area(p) < 0.9 * pw * ph for p in paths)
            grow = 2 if cls == "formula" else 0
            if has_text and cls != "formula":
                head = make_rows(pieces)[0]
                line = text_of(runs_of(head, []))
                ruled = any(p.height < 2 and p.width > 0.6 * (b[2] - b[0]) and -1 < p.y0 - head["y1"] < head["size"] for p in paths)
                if max(b[2] - b[0], b[3] - b[1]) < 30 and is_page_number(norm_key(line)) and (b[1] < 0.2 * ph or b[3] > 0.8 * ph):
                    continue
                if head["y0"] <= top + 1 and head["y1"] < 0.25 * ph and b[3] - head["y1"] > 30 and head["x1"] - head["x0"] > 0.5 * (b[2] - b[0]) \
                        and (ruled or re.search(r"^\d{1,4}\s+\S|\S\s+\d{1,4}$", line)):
                    b = (b[0], head["y1"] + 0.6 * head["size"], *b[2:])
                    block["y"] = b[1]
                    pieces = [cs for cs in pieces if (cs[0][1] + cs[0][3]) / 2 > b[1]]
                    has_text = any(not c[4].isspace() for cs in pieces for c in cs)
            ink = [c for cs in pieces for c in cs if not c[4].isspace()]
            rect = [b[0] - grow, b[1] - grow, b[2] + grow, b[3] + grow]
            if ink:
                rect = [min(rect[0], *(c[0] for c in ink)), min(rect[1], *(c[1] for c in ink)), max(rect[2], *(c[2] for c in ink)), max(rect[3], *(c[3] for c in ink))]
            data = picture(page, (*rect, cls), infos, vector, has_text, fz)
            if data and (cls == "formula" or b[2] - b[0] > 14 and b[3] - b[1] > 14):
                alt = " ".join(text_of(runs_of(r, [])) for r in make_rows(pieces)) if has_text else ""
                block.update(kind="formula" if cls == "formula" else "img", data=data, w=rect[2] - rect[0], share=min(1, (rect[2] - rect[0]) / max(col, 1)), alt=re.sub("[\uf8ff\ufffd\U00100000-\U0010ffff]\\s*", "", alt)[:300],
                             big=area(b) > 0.6 * pw * ph)
                res["blocks"].append(block)
            continue
        if not has_text:
            continue
        rows = make_rows(pieces)
        solid = [c for r in rows for c in r["chars"] if not c[4].isspace()]
        for c in solid:
            res["sizes"][half(c[6])] += 1
        block["size"] = Counter(half(c[6]) for c in solid).most_common(1)[0][0]
        block["bold"] = all(c[7][0] for c in solid)
        if sum(c[7][2] for c in solid) > 0.8 * len(solid):
            adv = [q[0] - p[0] for r in rows for p, q in zip(r["chars"], r["chars"][1:]) if not p[4].isspace() and not q[4].isspace() and q[0] > p[0]]
            block.update(kind="code", cw=median(adv) if adv else block["size"] * 0.6, rows=[(r["chars"], r["x0"], r["y0"], r["y1"], r["size"]) for r in rows])
            block["text"] = " ".join(text_of(runs_of(r, [])) for r in rows)
            res["blocks"].append(block)
            continue
        block["rows"] = [{"runs": runs_of(r, links), "x0": r["x0"], "x1": r["x1"], "y0": r["y0"], "y1": r["y1"], "base": r["base"]} for r in rows]
        if paper:
            for r in block["rows"]:
                r["runs"] = plain_scan(r["runs"])
        block["text"] = " ".join(text_of(r["runs"]) for r in block["rows"])
        res["blocks"].append(block)
    return res


def wrap(t, st):
    e = esc(t)
    if not t.strip():
        return e
    bold, ital, mono, pos, _ = st
    if mono:
        e = f"<code>{e}</code>"
    if ital:
        e = f"<i>{e}</i>"
    if bold:
        e = f"<b>{e}</b>"
    if pos:
        e = f"<{pos}>{e}</{pos}>"
    return e


class Writer:
    def __init__(self, words):
        self.words = words

    def join(self, rows):
        out = []
        for runs in rows:
            runs = [list(r) for r in runs if r[0]]
            if not runs:
                continue
            if out:
                last, first = out[-1][0], runs[0][0]
                m = re.search(r"([^\W\d_]+)-$", last.rstrip())
                n = re.match(r"([^\W\d_]+)", first)
                if m and n and first[:1].islower():
                    a, b = m.group(1).lower(), n.group(1).lower()
                    solid, dashed = self.words.get(a + b, 0), self.words.get(f"{a}-{b}", 0)
                    keep = dashed > solid or not solid and (b in KEEP_LAST or bool(KEEP_PAIR.match(f"{a}-{b}")))
                    out[-1][0] = last.rstrip() if keep else last.rstrip()[:-1]
                elif not last.endswith((" ", "-", "/")) or last.endswith((" -", "/")) and not last.endswith("/"):
                    out[-1][0] = last + " "
                elif last.endswith("-") and not (n and m):
                    pass
            for r in runs:
                if out and tuple(out[-1][1]) == tuple(r[1]):
                    out[-1][0] += r[0]
                else:
                    out.append(r)
        return out

    def html(self, runs, link):
        out = []
        i = 0
        while i < len(runs):
            href = runs[i][1][4]
            j = i
            part = []
            while j < len(runs) and runs[j][1][4] == href:
                part.append(wrap(*runs[j]))
                j += 1
            body = "".join(part)
            goal = link(href) if href else None
            out.append(f'<a href="{esc(goal)}">{body}</a>' if goal and body.strip() else body)
            i = j
        return re.sub(r"</(b|i|code)>(\s*)<\1>", r"\2", "".join(out))


def split_paragraphs(rows, size, items):
    left = min(r["x0"] for r in rows)
    right = max(r["x1"] for r in rows)
    width = max(right - left, 1)
    out, cur, prev = [], [], None
    for r in rows:
        t = text_of(r["runs"])
        if prev is not None:
            pt = text_of(prev["runs"]).rstrip()
            flow = not pt.endswith(TERMINAL) and t.lstrip()[:1].islower()
            brk = r["base"] - prev["base"] > 1.9 * max(size, prev["y1"] - prev["y0"]) or bool(items and MARKER.match(t))
            if not brk and not flow and r["x0"] - left > size * 0.7 and prev["x0"] - left < size * 0.4 and not items:
                brk = True
            if not brk and pt.endswith(TERMINAL) and prev["x1"] < right - width * 0.18 and not items:
                brk = True
            if not brk and not items and re.match(r"^\s*([\u2022\u25cf\u25aa]|\d{1,2}[.)]\s)", t) and pt.endswith(TERMINAL):
                brk = True
            if brk:
                out.append(cur)
                cur = []
        cur.append(r)
        prev = r
    if cur:
        out.append(cur)
    return out


def ocr_setup():
    fz = load_fitz()
    dirs = [Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "macos-converter/tessdata"]
    if os.environ.get("TESSDATA_PREFIX"):
        dirs.append(Path(os.environ["TESSDATA_PREFIX"]))
    dirs += [Path("/opt/homebrew/share/tessdata"), Path("/usr/local/share/tessdata")]
    best = None
    for d in dirs:
        langs = [x for x in ("rus", "eng") if (d / f"{x}.traineddata").exists()]
        if langs and (best is None or len(langs) > len(best[0])):
            best = (langs, d)
    if not best:
        raise ConvertError("OCR needs language data. Run: brew install tesseract tesseract-lang")
    if "rus" not in best[0]:
        warn("no Russian OCR data found, only English text will be recognised. Run: brew install tesseract-lang")
    return "+".join(best[0]), str(best[1])


def pdf_to_epub(src, dst_dir, stem, force, ocr=False):
    fz = load_fitz()
    doc = open_pdf(src)
    n = doc.page_count
    toc = clean_toc(doc.get_toc(), n)
    setup = ocr_setup() if ocr else None
    pages = [None] * n
    with ProcessPoolExecutor(min(WORKERS, n), mp_context=get_context("spawn"), initializer=start_worker, initargs=(str(src), setup)) as ex:
        jobs = {ex.submit(analyse, i): i for i in range(n)}
        try:
            for k, f in enumerate(as_completed(jobs), 1):
                pages[jobs[f]] = f.result()
                progress(f"{'recognising' if ocr else 'analysing'} page {k}/{n}")
        except BaseException:
            ex.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            progress_end()
    sizes = Counter()
    for p in pages:
        sizes += p["sizes"]
    body = sizes.most_common(1)[0][0] if sizes else 11
    scans = [p for p in pages if p["scan"]]
    junk = sum(1 for p in pages if p.get("junk"))
    errors = [p["ocr_error"] for p in pages if p.get("ocr_error")]
    if errors:
        warn(f"OCR failed on {len(errors)} pages: {errors[0]}")
    glyphs = {}
    for p in pages:
        glyphs.update(p.get("glyphs") or {})
    if ocr:
        blank = sum(1 for p in pages if p["scan"] and p.get("ocr"))
        done = sum(1 for p in pages if p.get("ocr") and not p["scan"])
        info(f"  OCR: {done} pages recognised" + (f", {blank} pages without text stay pictures" if blank else ""))
    broken = [p for p in pages if p.get("error")]
    if broken:
        warn(f"{len(broken)} pages could not be analysed and stay pictures ({broken[0]['error']})")
    if len(scans) > max(2, n * 0.2) and not ocr:
        warn(f"{len(scans)} of {n} pages are scans without text and stay pictures. Add --ocr to recognise them")
    if junk:
        warn(f"{junk} pages have an unreadable font encoding and stay pictures")

    margin = Counter()
    for p in pages:
        keys = set()
        for b in p["blocks"]:
            if b.get("text") and (b["kind"] in ("page-header", "page-footer") or b.get("y1", 0) < b.get("ph", 0) * 0.1 or b["y"] > b.get("ph", 1e9) * 0.9):
                keys.add(norm_key(b["text"]))
        margin.update(keys)
    limit = max(3, int(n * 0.1))

    def furniture(b):
        if not b.get("text"):
            return False
        high, low = b["y1"] < b["ph"] * 0.13, b["y"] > b["ph"] * 0.87
        if b["kind"] in ("page-header", "page-footer"):
            key = norm_key(b["text"])
            if high or low or is_page_number(key) or margin[key] >= min(limit, 3):
                return True
        if b["y1"] < b["ph"] * 0.1 or b["y"] > b["ph"] * 0.9:
            key = norm_key(b["text"])
            return margin[key] >= limit or is_page_number(key)
        return False

    words = Counter()
    cyr = lat = 0
    for p in pages:
        for b in p["blocks"]:
            t = b.get("text") or ""
            cyr += len(re.findall(r"[а-яё]", t, re.I))
            lat += len(re.findall(r"[a-z]", t, re.I))
            for r in b.get("rows") or []:
                if isinstance(r, dict):
                    words.update(w.lower() for w in re.findall(r"[^\W\d_]+(?:-[^\W\d_]+)*", text_of(r["runs"]).rstrip("-")))
    lang = "ru" if cyr >= lat * 0.5 and cyr else "en"
    w = Writer(words)
    marks = sorted({ord(c) - CALLOUT for p in pages for b in p["blocks"] for c in b.get("text") or "" if CALLOUT <= ord(c) < CALLOUT + 64})
    signs = {CALLOUT + g: chr(0x2776 + g - marks[0]) if marks[-1] - marks[0] < 10 else "\u25cf" for g in marks}
    if signs:
        for p in pages:
            for b in p["blocks"]:
                if not b.get("text"):
                    continue
                b["text"] = b["text"].translate(signs)
                if b["kind"] == "code":
                    b["rows"] = [([(*c[:4], c[4].translate(signs), *c[5:]) for c in r[0]], *r[1:]) for r in b["rows"]]
                elif b.get("rows") and isinstance(b["rows"][0], dict):
                    for r in b["rows"]:
                        r["runs"] = [(t.translate(signs), st) for t, st in r["runs"]]
    elems, images = [], {}

    def add_image(data):
        key = hashlib.md5(data[0]).hexdigest()
        images.setdefault(key, data)
        return key

    heads = Counter()
    for p in pages:
        for b in p["blocks"]:
            if b["kind"] in ("title", "section-header") and not furniture(b):
                heads[b["size"], b["bold"]] += 1
    by_page = {}
    for lvl, title, page in toc:
        by_page.setdefault(page - 1, []).append((lvl, squash(title), title))
    ranks = sorted({s for (s, _), c in heads.items() if s >= body * 1.1 and c >= 2}, reverse=True) or sorted({s for s, _ in heads if s >= body * 1.1}, reverse=True)
    depth = 1

    def rank(size, text):
        if CHAPTER.search(text):
            return 1
        for i, s in enumerate(ranks[:4]):
            if size >= s - 0.25:
                return min(i + 1 + (1 if any(CHAPTER.search(x) for x in chapters) else 0), 4)
        return min(len(ranks[:4]) + 1, 4) + (1 if len(ranks) < 4 and chapters else 0)

    chapters = [b["text"] for p in pages for b in p["blocks"] if b["kind"] in ("title", "section-header") and len(b["text"]) < 160 and CHAPTER.search(b["text"])]

    def put_heading(b, runs, pno):
        nonlocal depth
        text = text_of(runs).strip()
        key = squash(text)
        if not key or (len(key) < 2 and not key.isdigit()):
            return False
        hit = next(((lvl, k) for lvl, k, _ in by_page.get(pno, []) if len(key) > 1 and (k == key or len(key) > 3 and (k.startswith(key) or k.endswith(key) or key.endswith(k) and len(k) > 5))), None)
        last = elems[-1] if elems else None
        if last and last["kind"] == "h" and last["page"] == pno and len(last["text"]) + len(text) < 260:
            both = squash(last["text"]) + key
            if any(k.startswith(both) or both.startswith(k) and k.startswith(squash(last["text"])) and len(k) > len(squash(last["text"])) for _, k, _ in by_page.get(pno, [])) \
                    or not hit and last["size"] == b["size"] and last["bold"] == b["bold"] and b["y"] - last["y1"] < 1.2 * b["size"] \
                    or re.fullmatch(r"(?i)(глава|часть|chapter|part|приложение|appendix)?\s*[\dIVXLC]+\.?", last["text"].strip()):
                last["runs"] = w.join([runs, last["runs"]] if re.fullmatch(r"\d{1,2}\.?", text) and not re.match(r"\s*\d", last["text"]) else [last["runs"], runs])
                last["text"] = text_of(last["runs"])
                last["y1"] = b["y1"]
                if hit:
                    last["level"] = min(last["level"], hit[0])
                return True
        if hit:
            depth = level = hit[0]
        elif toc:
            level = min(6, max(2, depth + 1))
        else:
            level = rank(b["size"], text)
        elems.append({"kind": "h", "level": min(level, 6), "text": text, "runs": runs, "page": pno, "size": b["size"], "bold": b["bold"], "y1": b["y1"]})
        return True

    def put_para(runs, pno, kind="p", **extra):
        text = text_of(runs)
        if not text.strip():
            return
        if kind == "p":
            for back in range(len(elems) - 1, max(-1, len(elems) - 7), -1):
                e = elems[back]
                if e["kind"] in ("img", "cap", "fn", "table", "page"):
                    continue
                far = back != len(elems) - 1
                if e["kind"] in ("p", "li") and pno - e["page"] <= 1 and (pno != e["page"] or far or re.search(r"[^\W\d_]-$", e["text"].rstrip())):
                    end = e["text"].rstrip()
                    if (end.endswith("-") or not end.endswith(TERMINAL)) and text.lstrip()[:1].islower() and len(end) > 25:
                        e["runs"] = w.join([e["runs"], runs])
                        e["text"] = text_of(e["runs"])
                        return
                break
        elems.append({"kind": kind, "runs": runs, "text": text, "page": pno, **extra})

    for p in pages:
        pno = p["page"]
        for b in p["blocks"]:
            kind = b["kind"]
            if furniture(b):
                continue
            if kind == "page":
                elems.append({"kind": "page", "key": add_image(b["data"]), "page": pno, "text": ""})
                continue
            if kind in ("img", "formula"):
                elems.append({"kind": kind, "key": add_image(b["data"]), "page": pno, "text": "", "alt": b["alt"], "share": b["share"], "em": b["w"] / body, "big": b["big"]})
                continue
            if kind == "table":
                elems.append({"kind": "table", "rows": b["rows"], "page": pno, "text": ""})
                continue
            if kind == "eq":
                elems.append({"kind": "eq", "runs": b["runs"], "page": pno, "text": b["text"]})
                continue
            if kind == "code":
                last = elems[-1] if elems else None
                if last and last["kind"] == "code" and pno - last["page"] <= 1:
                    if last["page"] == pno:
                        gap = (b["rows"][0][2] - last["bottom"]) / max(b["size"], 1)
                        last["rows"] += [None] * min(2, max(0, round(gap / 1.15))) if gap > 0.75 else []
                        last["rows"] += [(r, 0) for r in b["rows"]]
                    else:
                        delta = last["left"] - min(r[1] for r in b["rows"])
                        near = round(delta / b["cw"]) if abs(delta) < 60 else 0
                        last["rows"] += [(r, last["left"] - min(r[1] for r in b["rows"]) if near == 0 or abs(delta) > 12 else 0) for r in b["rows"]]
                        last["page"] = pno
                    last["bottom"] = b["rows"][-1][3]
                else:
                    elems.append({"kind": "code", "rows": [(r, 0) for r in b["rows"]], "cw": b["cw"], "left": min(r[1] for r in b["rows"]), "page": pno, "text": "", "bottom": b["rows"][-1][3]})
                continue
            rows = b["rows"]
            joined = w.join([r["runs"] for r in rows])
            text = text_of(joined).strip()
            tkey = squash(text)
            in_toc = len(tkey) > 3 and any(k == tkey for _, k, _ in by_page.get(pno, []))
            guess = kind == "guess" and len(text) < 200 and len(rows) <= 4 and (b["size"] >= body * 1.15 or b["bold"] and len(text) < 120 and not text.endswith((".", ",", ";", ":")))
            if (kind in ("title", "section-header") and len(text) < 300 and (b["size"] >= body * 0.95 or b["bold"]) or in_toc or guess) and put_heading(b, joined, pno):
                continue
            small = b["size"] < body * 0.88
            if kind == "caption" or kind == "text" and len(rows) <= 5 and len(text) < 400 and CAPTION.match(text) and (small or b["size"] < body or joined[0][1][0]):
                put_para(joined, pno, "cap")
            elif kind == "footnote":
                cur = []
                for r in rows + [None]:
                    fresh = r is None or bool(re.match(r"^\s*(\d{1,3}\s*[А-ЯA-Z\u00ab\"(h]|\*|\u2020)", text_of(r["runs"]))) or r["runs"] and r["runs"][0][1][3] == "sup"
                    if fresh and cur:
                        put_para(w.join([x["runs"] for x in cur]), pno, "fn")
                        cur = []
                    if r is not None:
                        cur.append(r)
            else:
                if len(rows) > 1 and sum(1 for r in rows if re.match(BULLET, text_of(r["runs"]))) > 1:
                    kind = "list-item"
                items = kind == "list-item" or bool(re.match(r"\s*[\u2776-\u277f]", text)) or bool(MARKER.match(text) and not re.match(r"^\s*[\d\u2013\u2014-]", text))
                for k, para in enumerate(split_paragraphs(rows, b["size"], items)):
                    runs = w.join([r["runs"] for r in para])
                    m = MARKER.match(text_of(runs)) if items else None
                    if m:
                        left, rest = m.end(), []
                        twin = re.match(r"([\u2022\u25cf\u25aa\ufffd]\s*)+", text_of(runs)[left:])
                        left += twin.end() if twin else 0
                        for t, st in runs:
                            cut = min(left, len(t))
                            left -= cut
                            if t[cut:]:
                                rest.append([t[cut:], st])
                        elems.append({"kind": "li", "mark": m.group(1), "runs": rest, "text": text_of(rest), "page": pno, "x": para[0]["x0"]})
                    elif items and k == 0 and elems and elems[-1]["kind"] == "li" and pno - elems[-1]["page"] <= 1 and text_of(runs)[:1].islower():
                        elems[-1]["runs"] = w.join([elems[-1]["runs"], runs])
                        elems[-1]["text"] = text_of(elems[-1]["runs"])
                    else:
                        put_para(runs, pno, "p", small=small)
    if not elems:
        raise ConvertError("nothing could be extracted from the PDF")
    dst, chapters_n, images_n = build(fz, doc, elems, images, toc, glyphs, lang, w, stem, dst_dir, force, n)
    notes = [f"chapters: {chapters_n}", f"images: {images_n}"]
    for name, kind in (("tables", "table"), ("formulas", "formula"), ("code blocks", "code"), ("footnotes", "fn")):
        c = sum(1 for e in elems if e["kind"] == kind)
        if c:
            notes.append(f"{name}: {c}")
    return dst, ", ".join(notes)


def build(fz, doc, elems, images, toc, glyphs, lang, w, stem, dst_dir, force, n):
    meta = doc.metadata or {}
    title = (meta.get("title") or "").strip()
    if len(title) < 3 or re.search(r"(?i)\.(docx?|pdf|indd|qxd|tex|djvu|pmd|p65)$|^(untitled|microsoft word)|[\ufffd]", title) or mojibake(title * 5):
        title = stem
    author = (meta.get("author") or "").strip()
    if mojibake(author * 5):
        author = author.translate(CP1251)

    first_on = {}
    for i, e in enumerate(elems):
        first_on.setdefault(e["page"], i)

    def first_idx(page, text=None):
        key = squash(text) if text else ""
        if key:
            best = None
            i = first_on.get(page)
            while i is not None and i < len(elems) and elems[i]["page"] <= page:
                t = squash(elems[i]["text"][:300])
                if t and (t == key or len(key) > 4 and t.startswith(key) or elems[i]["kind"] == "h" and len(t) > 4 and (key.startswith(t) or key.endswith(t))):
                    best = i
                    break
                i += 1
            if best is not None:
                return best
        q = page
        while q < n:
            if q in first_on:
                return first_on[q]
            q += 1
        return None

    nav, splits = [], set()
    if toc:
        for lvl, t, page in toc:
            idx = first_idx(page - 1, t)
            if idx is None:
                continue
            nav.append((lvl, t, idx))
            if lvl == 1:
                splits.add(idx)
    else:
        heads = [(i, e) for i, e in enumerate(elems) if e["kind"] == "h"]
        if len(heads) >= 2:
            levels = Counter(e["level"] for _, e in heads)
            top = min(levels)
            cut = next((l for l in sorted(levels) if levels[l] >= 2), top)
            for i, e in heads:
                if e["level"] <= cut:
                    splits.add(i)
                if e["level"] <= cut + 2:
                    nav.append((max(1, e["level"] - top + 1), e["text"], i))
        else:
            for a in range(0, n, 20):
                idx = first_idx(a)
                if idx is not None and idx not in splits:
                    splits.add(idx)
                    nav.append((1, f"{'Страницы' if lang == 'ru' else 'Pages'} {a + 1}\u2013{min(a + 20, n)}", idx))
    if not nav:
        nav = [(1, title, 0)]
    if elems[0]["page"] == 0 and (elems[0]["kind"] == "page" or elems[0].get("big")) and len(elems) > 1:
        elems[0]["kind"] = "skip"
    weight = [len(e["text"]) + (3000 if e["kind"] in ("img", "page") else 200) for e in elems]
    for extra in (2, 3):
        starts = sorted(splits | {0})
        for a, z in zip(starts, starts[1:] + [len(elems)]):
            if sum(weight[a:z]) > 220_000:
                splits |= {i for lvl, _, i in nav if lvl == extra and a < i < z}
    starts = sorted(splits | {0})
    chunks = [(a, z) for a, z in zip(starts, starts[1:] + [len(elems)]) if z > a]
    starts = [c[0] for c in chunks]
    chap_of = lambda i: max(0, bisect_right(starts, i) - 1)
    anchored = {i for _, _, i in nav}
    page_at = {}
    for i, e in enumerate(elems):
        page_at.setdefault(e["page"], i)
    names, notes, refs = {}, {}, {}
    for i, e in enumerate(elems):
        if e["kind"] == "fn":
            m = NOTE.match(e["text"])
            if m:
                notes.setdefault((e["page"], m.group(1)), i)

    def to_page(q):
        while q < n and q not in page_at:
            q += 1
        return f"ch{chap_of(page_at[q]) + 1:03d}.xhtml#p{q + 1}" if q in page_at else None

    def link(href):
        if href.startswith("#page"):
            return to_page(int(href[5:]))
        return href if re.match(r"(?i)(https?|mailto|ftp):", href) else None

    def inline(e, i):
        out, plain = [], []

        def flush():
            if plain:
                out.append(w.html(plain, link))
                plain.clear()

        for t, st in e["runs"]:
            mark = t.strip()
            j = notes.get((e["page"], mark)) or notes.get((e["page"] + 1, mark)) if st[3] == "sup" and mark else None
            if j is not None and j != i and e["kind"] != "fn" and j not in refs:
                flush()
                refs[j] = i
                out.append(f'<a epub:type="noteref" role="doc-noteref" id="r{j}" href="ch{chap_of(j) + 1:03d}.xhtml#n{j}"><sup>{esc(mark)}</sup></a>')
            else:
                plain.append([t, st])
        flush()
        return "".join(out).strip()

    def name_of(key):
        if key not in names:
            names[key] = f"img{len(names) + 1:04d}.{images[key][1]}"
        return names[key]

    def cell(c, tag):
        lines = [w.html(w.join([r]), link) for r in c[0]]
        span = f' colspan="{c[1]}"' if c[1] > 1 else ""
        return f"<{tag}{span}>{' '.join(lines)}</{tag}>"

    def code_text(e):
        rows = [r for r in e["rows"] if r]
        left = min(r[0][1] + r[1] for r in rows)
        out = []
        steps = sorted(b[0][2] - a[0][2] for a, b in zip(rows, rows[1:]) if 0 < b[0][2] - a[0][2] < 4 * a[0][4])
        pitch = steps[len(steps) // 3] if steps else 0
        prev = None
        for r in e["rows"]:
            if r is None:
                prev = None
                out.append("")
                continue
            if prev and pitch and r[0][2] - prev[0][2] > 1.6 * pitch and r[0][2] - prev[0][2] < 6 * pitch:
                out.append("")
            out.append(re.sub(r"\s*\ufffd+$", "", code_row({"chars": r[0][0]}, left - r[1], e["cw"])))
            prev = r
        return "\n".join(out)

    def render(i, e):
        a = f' id="e{i}"' if i in anchored else ""
        k = e["kind"]
        if k == "h":
            runs = [[t, (False, st[1], st[2], st[3], st[4])] for t, st in e["runs"]]
            return f"<h{e['level']}{a}>{w.html(w.join([runs]), link).strip()}</h{e['level']}>"
        if k in ("img", "page", "formula"):
            alt = esc(e.get("alt") or "")
            src = f"../images/{name_of(e['key'])}"
            if k == "page":
                return f'<div class="page"{a}><img src="{src}" alt=""/></div>'
            if k == "formula":
                return f'<div class="formula"{a}><img src="{src}" alt="{alt}" style="width:{e["em"]:.2f}em"/></div>'
            return f'<figure{a}><img src="{src}" alt="{alt}" style="width:{max(8, round(e["share"] * 100))}%"/></figure>'
        if k == "table":
            rows = e["rows"]
            head = "<tr>" + "".join(cell(c, "th") for c in rows[0]) + "</tr>"
            return f'<div class="table"{a}><table>\n<thead>{head}</thead>\n<tbody>\n' + "\n".join("<tr>" + "".join(cell(c, "td") for c in r) + "</tr>" for r in rows[1:]) + "\n</tbody></table></div>"
        if k == "code":
            return f"<pre{a}><code>{esc(code_text(e))}</code></pre>"
        if k == "cap":
            return f'<p class="caption"{a}>{inline(e, i)}</p>'
        if k == "eq":
            return f'<p class="eq"{a}>{inline(e, i)}</p>'
        cls = ' class="small"' if e.get("small") else ""
        return f"<p{a}{cls}>{inline(e, i)}</p>"

    def xhtml(t, content):
        return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
                f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{lang}" lang="{lang}">\n'
                f'<head>\n<meta charset="utf-8"/>\n<title>{esc(t)}</title>\n<link rel="stylesheet" type="text/css" href="../style.css"/>\n</head>\n'
                f"<body>\n{content}\n</body>\n</html>\n")

    chapters, seen_pages, page_list = [], set(), []
    for ci, (a, z) in enumerate(chunks):
        out, tail, i = [], [], a
        file = f"ch{ci + 1:03d}.xhtml"
        while i < z:
            e = elems[i]
            if e["page"] not in seen_pages:
                seen_pages.add(e["page"])
                label = e["page"] + 1
                out.append(f'<div class="pb" epub:type="pagebreak" role="doc-pagebreak" id="p{label}" title="{label}"></div>')
                page_list.append((label, f"text/{file}#p{label}"))
            if e["kind"] == "skip":
                out.append(f'<div id="e{i}"></div>' if i in anchored else "")
            elif e["kind"] == "fn":
                tail.append((i, e))
            elif e["kind"] == "li":
                num = re.fullmatch(r"(\d{1,3})[.)]", e["mark"])
                letter = LETTERED.fullmatch(e["mark"])
                if letter:
                    out.append(f'<p class="item"{" id=" + chr(34) + f"e{i}" + chr(34) if i in anchored else ""}>{esc(e["mark"])} {inline(e, i)}</p>')
                    i += 1
                    continue
                tag, items = "ol" if num else "ul", []
                while i < z and elems[i]["kind"] == "li" and bool(re.fullmatch(r"(\d{1,3})[.)]", elems[i]["mark"])) == bool(num) and not LETTERED.fullmatch(elems[i]["mark"]):
                    x = elems[i]
                    if x["page"] not in seen_pages:
                        break
                    value = f' value="{int(x["mark"][:-1])}"' if num else ""
                    items.append(f'<li{value}{" id=" + chr(34) + f"e{i}" + chr(34) if i in anchored else ""}>{inline(x, i)}</li>')
                    i += 1
                out.append(f"<{tag}>\n" + "\n".join(items) + f"\n</{tag}>")
                continue
            else:
                out.append(render(i, e))
            i += 1
        if tail:
            out.append('<section class="notes" epub:type="footnotes" role="doc-endnotes">')
            for j, e in tail:
                body_html = inline(e, j)
                m = NOTE.match(e["text"])
                if j in refs:
                    back = f'<a href="ch{chap_of(refs[j]) + 1:03d}.xhtml#r{j}">\u21a9</a>'
                    out.append(f'<aside epub:type="footnote" role="doc-footnote" id="n{j}"><p>{body_html} {back}</p></aside>')
                else:
                    out.append(f'<p id="n{j}">{body_html}</p>')
            out.append("</section>")
        head = next((elems[k]["text"] for k in range(a, z) if elems[k]["kind"] == "h"), title)
        chapters.append([file, head, "\n".join(x for x in out if x)])
    marks = {}

    def glyph(m):
        c = m.group()
        if c not in glyphs:
            return ""
        png, h, drop = glyphs[c]
        marks[c] = f"glyph{ord(c) - GLYPH:05d}.png"
        return f'<img class="glyph" src="../images/{marks[c]}" alt="" style="height:{h:.2f}em;vertical-align:{-drop:.2f}em"/>'

    for c in chapters:
        c[1] = GLYPHS.sub("", c[1])
        c[2] = GLYPHS.sub(glyph, c[2])
        c[2] = re.sub(r'href="(ch\d{3}\.xhtml)#', lambda m: 'href="#' if m.group(1) == c[0] else m.group(), c[2])

    tree = []
    stack, prev = [(0, tree)], 0
    for lvl, t, i in nav:
        lvl = max(1, min(lvl, prev + 1))
        prev = lvl
        node = {"t": re.sub(r"\s+", " ", GLYPHS.sub("", t)).strip() or "\u2014", "h": f"text/ch{chap_of(i) + 1:03d}.xhtml#e{i}", "c": []}
        while stack[-1][0] >= lvl:
            stack.pop()
        stack[-1][1].append(node)
        stack.append((lvl, node["c"]))

    def nav_ol(nodes):
        return "<ol>\n" + "\n".join(f'<li><a href="{esc(x["h"])}">{esc(x["t"])}</a>' + (f"\n{nav_ol(x['c'])}\n" if x["c"] else "") + "</li>" for x in nodes) + "\n</ol>"

    counter = [0]

    def ncx_points(nodes):
        out = []
        for x in nodes:
            counter[0] += 1
            out.append(f'<navPoint id="np{counter[0]}" playOrder="{counter[0]}"><navLabel><text>{esc(x["t"])}</text></navLabel><content src="{esc(x["h"])}"/>')
            out += ncx_points(x["c"])
            out.append("</navPoint>")
        return out

    contents = "Оглавление" if lang == "ru" else "Contents"
    nav_html = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
                f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{lang}" lang="{lang}">\n'
                f'<head><meta charset="utf-8"/><title>{esc(title)}</title></head>\n<body>\n<nav epub:type="toc" id="toc"><h1>{contents}</h1>\n{nav_ol(tree)}\n</nav>\n'
                '<nav epub:type="page-list" hidden="hidden"><ol>\n' + "\n".join(f'<li><a href="{h}">{l}</a></li>' for l, h in page_list) + "\n</ol></nav>\n</body>\n</html>\n")
    book_id = f"urn:uuid:{uuid.uuid4()}"
    ncx = ('<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
           f'<head><meta name="dtb:uid" content="{book_id}"/></head>\n<docTitle><text>{esc(title)}</text></docTitle>\n<navMap>\n'
           + "\n".join(ncx_points(tree)) + "\n</navMap>\n</ncx>\n")
    cover = doc[0].get_pixmap(matrix=fz.Matrix(1200 / max(1, doc[0].rect.width), 1200 / max(1, doc[0].rect.width)), alpha=False).tobytes("jpg", jpg_quality=86)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    mime = {"jpg": "image/jpeg", "png": "image/png"}
    manifest = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
                '<item id="css" href="style.css" media-type="text/css"/>',
                '<item id="cover-img" href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"/>',
                '<item id="cover" href="text/cover.xhtml" media-type="application/xhtml+xml"/>']
    spine = ['<itemref idref="cover"/>']
    for i, c in enumerate(chapters):
        manifest.append(f'<item id="c{i + 1}" href="text/{c[0]}" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="c{i + 1}"/>')
    for key, name in names.items():
        manifest.append(f'<item id="i{name.split(".")[0]}" href="images/{name}" media-type="{mime[images[key][1]]}"/>')
    for name in marks.values():
        manifest.append(f'<item id="i{name.split(".")[0]}" href="images/{name}" media-type="image/png"/>')
    creator = f"\n<dc:creator>{esc(author)}</dc:creator>" if author else ""
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="{lang}">\n'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
           f'<dc:identifier id="bookid">{book_id}</dc:identifier>\n<dc:title>{esc(title)}</dc:title>\n<dc:language>{lang}</dc:language>{creator}\n'
           f'<meta property="dcterms:modified">{now}</meta>\n<meta name="cover" content="cover-img"/>\n</metadata>\n<manifest>\n' + "\n".join(manifest)
           + '\n</manifest>\n<spine toc="ncx">\n' + "\n".join(spine) + "\n</spine>\n</package>\n")
    container = ('<?xml version="1.0" encoding="utf-8"?>\n<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
                 '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>\n</container>\n')
    dst = target(dst_dir, stem, ".epub", force)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "out.epub"
        with zipfile.ZipFile(tmp, "w") as z:
            z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
            put = lambda name, data: z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
            put("META-INF/container.xml", container)
            put("OEBPS/content.opf", opf)
            put("OEBPS/nav.xhtml", nav_html)
            put("OEBPS/toc.ncx", ncx)
            put("OEBPS/style.css", CSS)
            put("OEBPS/images/cover.jpg", cover)
            put("OEBPS/text/cover.xhtml", xhtml(title, '<div class="page"><img src="../images/cover.jpg" alt=""/></div>'))
            for file, head, content in chapters:
                put(f"OEBPS/text/{file}", xhtml(head, content))
            for key, name in names.items():
                put(f"OEBPS/images/{name}", images[key][0])
            for c, name in marks.items():
                put(f"OEBPS/images/{name}", glyphs[c][0])
        place(tmp, dst)
    return dst, len(chapters), sum(1 for e in elems if e["kind"] in ("img", "page"))


CSS = """body { margin: 0 4%; line-height: 1.45; }
p { margin: 0 0 0.35em 0; text-indent: 1.2em; text-align: justify; hyphens: auto; -webkit-hyphens: auto; }
p.small { font-size: 0.88em; text-indent: 0; }
p.caption { font-size: 0.88em; text-indent: 0; text-align: center; margin: 0.2em 0 1em 0; hyphens: manual; }
p.eq { text-indent: 0; text-align: center; margin: 0.6em 0; hyphens: manual; }
p.item { text-indent: -1.4em; margin-left: 1.8em; }
h1, h2, h3, h4, h5, h6 { text-align: left; line-height: 1.25; margin: 1.2em 0 0.5em 0; page-break-after: avoid; break-after: avoid; hyphens: manual; }
h1 { font-size: 1.6em; }
h2 { font-size: 1.35em; }
h3 { font-size: 1.18em; }
h4, h5, h6 { font-size: 1.05em; }
ul, ol { margin: 0.4em 0 0.6em 0; padding-left: 1.6em; }
li { margin: 0 0 0.25em 0; }
figure { margin: 0.9em 0 0.4em 0; text-align: center; page-break-inside: avoid; break-inside: avoid; }
figure img { max-width: 100%; height: auto; }
div.formula { margin: 0.6em 0; text-align: center; }
div.formula img { max-width: 100%; height: auto; }
div.page { text-align: center; margin: 0; page-break-after: always; break-after: page; }
div.page img { max-width: 100%; max-height: 100%; }
pre { font-size: 0.8em; line-height: 1.3; white-space: pre-wrap; overflow-wrap: break-word; margin: 0.7em 0; padding: 0.5em 0.6em; background: rgba(128, 128, 128, 0.12); text-align: left; }
code { font-family: monospace; }
p code, li code { font-size: 0.9em; }
div.table { margin: 0.8em 0; overflow-x: auto; }
table { border-collapse: collapse; margin: 0 auto; font-size: 0.88em; }
th, td { border: 1px solid rgba(128, 128, 128, 0.6); padding: 0.25em 0.5em; text-align: left; vertical-align: top; }
section.notes { margin-top: 1.5em; border-top: 1px solid rgba(128, 128, 128, 0.6); font-size: 0.85em; }
section.notes p { text-indent: 0; }
div.pb { height: 0; }
a { text-decoration: none; }
img.glyph { width: auto; }
"""
