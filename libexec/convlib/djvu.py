import os
import re
import subprocess
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from multiprocessing import get_context
from pathlib import Path

from .common import (CP1251, ConvertError, clean_toc, human_size, last_line, load_fitz, mojibake, need_tool, open_pdf, place,
                     progress, progress_end, target, warn, write_links)

FORMULA = "djvulibre"
WORKERS = max(1, min(8, (os.cpu_count() or 4) - 1))
VECTOR_DPI = 400
CTRL = re.compile(r"[\x00-\x1f\x7f\ufffd\ufffe\uffff\ue000-\uf8ff]")


def libs():
    try:
        import cv2
        import numpy
    except ImportError:
        raise ConvertError("Python dependencies are incomplete. Run: convert --setup")
    cv2.setNumThreads(1)
    return cv2, numpy


def pool():
    return ProcessPoolExecutor(WORKERS, mp_context=get_context("spawn"))


def tool(name):
    return need_tool(name, FORMULA)


def raw_run(cmd, timeout=600):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ConvertError(f"{Path(cmd[0]).name} did not finish in {timeout} s")
    if r.returncode != 0:
        raise ConvertError(f"{Path(cmd[0]).name}: " + last_line(r.stderr.decode("utf-8", "replace"), f"exit code {r.returncode}"))
    return r.stdout


SEXPR = re.compile(r'\s*(?:([()])|"((?:[^"\\]|\\.)*)"|([^\s()"]+))', re.S)
ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


def unescape(s):
    if "\\" not in s:
        return s
    out, i = bytearray(), 0
    while i < len(s):
        c = s[i]
        if c != "\\" or i + 1 >= len(s):
            out += c.encode("utf-8", "replace")
            i += 1
            continue
        m = re.compile(r"[0-7]{1,3}").match(s, i + 1)
        if m:
            out.append(int(m.group(), 8) & 255)
            i = m.end()
        else:
            out += ESCAPES.get(s[i + 1], s[i + 1]).encode("utf-8", "replace")
            i += 2
    return out.decode("utf-8", "replace")


class Atom(str):
    pass


def parse_sexprs(text):
    root = []
    stack = [root]
    pos = 0
    while True:
        m = SEXPR.match(text, pos)
        if not m:
            break
        pos = m.end()
        if m.group(1) == "(":
            node = []
            stack[-1].append(node)
            stack.append(node)
        elif m.group(1) == ")":
            if len(stack) > 1:
                stack.pop()
        elif m.group(2) is not None:
            stack[-1].append(unescape(m.group(2)))
        else:
            stack[-1].append(Atom(m.group(3)))
    return root


def quote_sexpr(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def words_of(node, out):
    if len(node) < 5 or not isinstance(node[0], Atom):
        return
    try:
        box = tuple(int(x) for x in node[1:5])
    except (TypeError, ValueError):
        return
    kids = node[5:]
    if kids and all(isinstance(k, list) and k and k[0] == "char" for k in kids):
        text = "".join(k[5] for k in kids if len(k) > 5 and isinstance(k[5], str))
        out.append((box, text))
        return
    for k in kids:
        if isinstance(k, list):
            words_of(k, out)
        elif not isinstance(k, Atom) and k.strip():
            lines = [x for x in k.splitlines() if x.strip()]
            x0, y0, x1, y1 = box
            step = (y1 - y0) / len(lines)
            for i, t in enumerate(lines):
                out.append(((x0, y1 - step * (i + 1), x1, y1 - step * i), t.strip()))


class DjvuPage:
    pass


def read_structure(src):
    ed = tool("djvused")
    try:
        n = raw_run([ed, "-u", str(src), "-e", "n"]).decode("utf-8", "replace").strip()
    except ConvertError:
        raise ConvertError("not a DjVu file or the file is damaged")
    if not n.isdigit() or not int(n):
        raise ConvertError("the DjVu file has no pages")
    n = int(n)
    listing = raw_run([ed, "-u", str(src), "-e", "ls"]).decode("utf-8", "replace")
    names, labels = {}, {}
    for line in listing.splitlines():
        m = re.match(r"\s*(\d+)\s+P\s+\d+\s+(.+?)(?:\s+T=(.*))?$", line)
        if m:
            names[m.group(2).strip()] = int(m.group(1)) - 1
            if m.group(3):
                labels[int(m.group(1)) - 1] = m.group(3).strip()

    def load(part):
        script = "\n".join(f"select {i + 1}\ndump\nsize\nprint-merged-ant\nprint-txt" for i in part)
        with tempfile.NamedTemporaryFile("w", suffix=".dsed", delete=False) as f:
            f.write(script + "\n")
        try:
            text = raw_run([ed, "-u", "-f", f.name, str(src)]).decode("utf-8", "replace")
        finally:
            os.unlink(f.name)
        chunks = re.split(r"(?m)^  FORM:DJVU \[\d+\].*\n", text)[1:]
        if len(chunks) != len(part):
            raise ConvertError("cannot read the page structure of the DjVu file")
        res = []
        for idx, c in zip(part, chunks):
            p = DjvuPage()
            p.index = idx
            head, _, rest = c.partition("\nwidth=")
            size, _, body = rest.partition("\n")
            p.w, p.h, p.rot = 0, 0, 0
            m = re.match(r"(\d+) height=(\d+)(?: rotation=(\d+))?", size)
            if m:
                p.w, p.h, p.rot = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0) % 4
            m = re.search(r", (\d+) dpi", head)
            p.dpi = int(m.group(1)) if m else 300
            if not 25 <= p.dpi <= 6000:
                p.dpi = 300
            kinds = set(re.findall(r"(?m)^\s+(\w{4}) \[", head))
            p.mask = bool(kinds & {"Sjbz", "Smmr"})
            p.fg = bool(kinds & {"FG44", "FGbz", "FGjp", "FG2k"})
            p.bg = bool(kinds & {"BG44", "BGjp", "BG2k", "PM44", "BM44"})
            m = re.search(r"(?:BG44|BGjp|BG2k)[^\n]*?(\d+)x(\d+)", head)
            p.reduce = max(1, min(12, round(p.w / int(m.group(1))))) if m and p.w and int(m.group(1)) else 0
            p.words, p.ants = [], []
            for node in parse_sexprs(body):
                if isinstance(node, list) and node:
                    if node[0] == "page":
                        words_of(node, p.words)
                    else:
                        p.ants.append(node)
            res.append(p)
        return res

    step = max(1, min(64, -(-n // WORKERS)))
    parts = [range(a, min(n, a + step)) for a in range(0, n, step)]
    with ThreadPoolExecutor(WORKERS) as ex:
        pages = [p for block in ex.map(load, parts) for p in block]
    for p in pages:
        if not p.w or not p.h:
            raise ConvertError(f"page {p.index + 1} is damaged")
    outline = parse_sexprs(raw_run([ed, "-u", str(src), "-e", "print-outline"]).decode("utf-8", "replace"))
    return pages, names, labels, outline


def read_pnm(data):
    cv2, np = libs()
    m = re.match(rb"P([456])\s+(?:#[^\n]*\n\s*)*(\d+)\s+(\d+)\s", data)
    if not m:
        raise ConvertError("unexpected image data from ddjvu")
    kind, w, h, pos = m.group(1), int(m.group(2)), int(m.group(3)), m.end()
    if kind == b"4":
        rows = np.frombuffer(data, np.uint8, ((w + 7) // 8) * h, pos).reshape(h, -1)
        return np.unpackbits(rows, axis=1)[:, :w].astype(bool)
    pos = re.compile(rb"\d+\s").match(data, pos).end()
    if kind == b"5":
        return np.frombuffer(data, np.uint8, w * h, pos).reshape(h, w)
    return np.frombuffer(data, np.uint8, w * h * 3, pos).reshape(h, w, 3)


def pbm_bytes(mask):
    cv2, np = libs()
    return b"P4\n%d %d\n" % (mask.shape[1], mask.shape[0]) + np.packbits(mask, axis=1).tobytes()


def jpeg_layer(img, quality):
    cv2, np = libs()
    if img.ndim == 3:
        spread = img.max(axis=2).astype(int) - img.min(axis=2)
        if (spread > 10).mean() < 0.0005:
            img = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
    data = cv2.imencode(".jpg", img if img.ndim == 2 else img[:, :, ::-1], [cv2.IMWRITE_JPEG_QUALITY, quality])[1].tobytes()
    return {"kind": "jpg", "w": img.shape[1], "h": img.shape[0], "gray": img.ndim == 2, "data": data}


def decode_layers(src, index, w, h, rot, mask, fg, bg, reduce, td):
    cv2, np = libs()
    exe = tool("ddjvu")

    def render(mode, fmt, *extra):
        return read_pnm(raw_run([exe, f"-format={fmt}", f"-mode={mode}", f"-page={index + 1}", *extra, src]))

    layers = []

    def bitonal(m, colour):
        name = Path(td) / f"p{index:05d}_{len(layers)}.pbm"
        name.write_bytes(pbm_bytes(m))
        return {"kind": "bits", "file": str(name), "w": m.shape[1], "h": m.shape[0], "color": colour}

    if not mask and not bg:
        return layers
    if not mask:
        return [jpeg_layer(render("color", "ppm", "-subsample=1"), 85)]
    if not bg and not fg:
        layers.append(bitonal(render("black", "pbm", "-subsample=1"), (0, 0, 0)))
        return layers
    m = render("mask", "pbm", "-subsample=1")
    if bg:
        back = render("background", "ppm", f"-subsample={reduce or 3}")
        if back.min() < 248:
            layers.append(jpeg_layer(back, 82))
    if not m.any():
        return layers
    if not fg:
        layers.append(bitonal(m, (0, 0, 0)))
        return layers
    front = render("foreground", "ppm", "-subsample=1")
    px = front[m]
    codes = (px[:, 0].astype(np.uint32) << 16) | (px[:, 1].astype(np.uint32) << 8) | px[:, 2]
    colors, counts = np.unique(codes, return_counts=True)
    if len(colors) <= 8:
        plane = (front[:, :, 0].astype(np.uint32) << 16) | (front[:, :, 1].astype(np.uint32) << 8) | front[:, :, 2]
        for c in colors[np.argsort(-counts)]:
            layers.append(bitonal(m & (plane == c), (int(c) >> 16, (int(c) >> 8) & 255, int(c) & 255)))
        return layers
    if px.max() < 40:
        layers.append(bitonal(m, tuple(int(v) for v in px.mean(axis=0))))
        return layers
    k = 6
    size = (-(-m.shape[1] // k), -(-m.shape[0] // k))
    weight = cv2.resize(m.astype(np.float32), size, interpolation=cv2.INTER_AREA)
    color = cv2.resize(np.where(m[:, :, None], front, 0).astype(np.float32), size, interpolation=cv2.INTER_AREA)
    total_w, total_c = weight.copy(), color.copy()
    for r in (3, 9, 27, 81, 243):
        hole = total_w < 1e-3
        if not hole.any():
            break
        bw, bc = cv2.blur(weight, (r, r)), cv2.blur(color, (r, r))
        total_w[hole], total_c[hole] = bw[hole], bc[hole]
    small = np.clip(total_c / np.maximum(total_w, 1e-6)[:, :, None], 0, 255)
    small[total_w < 1e-6] = px.mean(axis=0)
    base = jpeg_layer(small.astype(np.uint8), 88)
    base["mask"] = bitonal(m, None)
    layers.append(base)
    return layers


def decode_job(args):
    try:
        return args[1], decode_layers(*args), None
    except (ConvertError, ValueError, OSError) as e:
        return args[1], [], str(e)


def g4(mask):
    cv2, np = libs()
    fz = load_fitz()
    rows = np.packbits(~mask, axis=1)
    raw = rows.tobytes()
    lib = fz.mupdf
    return lib.fz_compress_ccitt_fax_g4(lib.python_buffer_data(raw), mask.shape[1], mask.shape[0], rows.shape[1]).fz_buffer_extract_copy()


def decode_bits(fz, np, stream, sym, w, h):
    d = fz.open()
    d.new_page()
    x, s = d.get_new_xref(), None
    d.update_object(x, f"<</Type/XObject/Subtype/Image/Width {w}/Height {h}/BitsPerComponent 1/ColorSpace/DeviceGray>>")
    d.update_stream(x, stream, compress=False)
    d.xref_set_key(x, "Filter", "/JBIG2Decode")
    if sym:
        s = d.get_new_xref()
        d.update_object(s, "<<>>")
        d.update_stream(s, sym, compress=False)
        d.xref_set_key(x, "DecodeParms", f"<</JBIG2Globals {s} 0 R>>")
    p = fz.Pixmap(d, x)
    return np.frombuffer(p.samples, np.uint8).reshape(p.h, p.stride)[:, :p.w] < 128


def pack_bits(args):
    files, exe, td, tag = args
    cv2, np = libs()
    fz = load_fitz()
    masks = [read_pnm(Path(f).read_bytes()) for f in files]
    if not exe:
        return [("ccitt", g4(m), None) for m in masks], None
    out, sym = [None] * len(files), None
    base = str(Path(td) / f"sym{tag}")
    r = subprocess.run([exe, "-s", "-p", "-t", "0.97", "-b", base, *files], capture_output=True)
    if r.returncode == 0 and Path(base + ".sym").exists():
        sym = Path(base + ".sym").read_bytes()
        kernel = np.ones((2, 2), np.uint8)
        for i, m in enumerate(masks):
            p = Path(f"{base}.{i:04d}")
            if not p.exists():
                continue
            data = p.read_bytes()
            try:
                diff = decode_bits(fz, np, data, sym, m.shape[1], m.shape[0]) != m
            except Exception:
                continue
            if diff.mean() < 0.0005 and not cv2.erode(diff.astype(np.uint8), kernel).any():
                out[i] = ("jbig2", data, True)
    for i, m in enumerate(masks):
        if out[i] is None:
            r = subprocess.run([exe, "-p", files[i]], capture_output=True)
            good = False
            if r.returncode == 0 and r.stdout:
                try:
                    good = bool((decode_bits(fz, np, r.stdout, None, m.shape[1], m.shape[0]) == m).all())
                except Exception:
                    good = False
            out[i] = ("jbig2", r.stdout, None) if good else ("ccitt", g4(m), None)
    if not any(o[2] for o in out):
        sym = None
    return out, sym


def blank_font(td):
    from fontTools.fontBuilder import FontBuilder
    from fontTools.ttLib.tables._g_l_y_f import Glyph
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder([".notdef"])
    fb.setupCharacterMap({})
    fb.setupGlyf({".notdef": Glyph()})
    fb.setupHorizontalMetrics({".notdef": (500, 0)})
    fb.setupHorizontalHeader(ascent=1000, descent=0)
    fb.setupNameTable({"familyName": "Blank", "styleName": "Regular"})
    fb.setupOS2(sTypoAscender=1000, sTypoDescender=0, usWinAscent=1000, usWinDescent=0)
    fb.setupPost()
    p = Path(td) / "blank.ttf"
    fb.save(str(p))
    return p.read_bytes()


def add_blank_font(doc, td):
    def stream(body, data):
        x = doc.get_new_xref()
        doc.update_object(x, body)
        doc.update_stream(x, data)
        return x

    ttf = blank_font(td)
    file = stream(f"<</Length1 {len(ttf)}>>", ttf)
    gids = stream("<<>>", bytes(131072))
    cmap = ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
            "/CIDSystemInfo <</Registry (Adobe) /Ordering (UCS) /Supplement 0>> def\n"
            "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
            "100 beginbfrange\n" + "".join(f"<{a:02X}00> <{a:02X}FF> <{a:02X}00>\n" for a in range(100)) + "endbfrange\n"
            "100 beginbfrange\n" + "".join(f"<{a:02X}00> <{a:02X}FF> <{a:02X}00>\n" for a in range(100, 200)) + "endbfrange\n"
            "56 beginbfrange\n" + "".join(f"<{a:02X}00> <{a:02X}FF> <{a:02X}00>\n" for a in range(200, 256)) + "endbfrange\n"
            "endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n")
    uni = stream("<<>>", cmap.encode())
    desc = doc.get_new_xref()
    doc.update_object(desc, f"<</Type/FontDescriptor/FontName/Blank/Flags 5/FontBBox[0 0 500 1000]/ItalicAngle 0/Ascent 1000/Descent 0/CapHeight 1000/StemV 80/FontFile2 {file} 0 R>>")
    cid = doc.get_new_xref()
    doc.update_object(cid, f"<</Type/Font/Subtype/CIDFontType2/BaseFont/Blank/CIDSystemInfo<</Registry(Adobe)/Ordering(Identity)/Supplement 0>>/FontDescriptor {desc} 0 R/DW 500/CIDToGIDMap {gids} 0 R>>")
    font = doc.get_new_xref()
    doc.update_object(font, f"<</Type/Font/Subtype/Type0/BaseFont/Blank/Encoding/Identity-H/DescendantFonts[{cid} 0 R]/ToUnicode {uni} 0 R>>")
    return font


def text_ops(words, scale):
    out = ["BT 3 Tr"]
    for (x0, y0, x1, y1), t in words:
        t = CTRL.sub("", t).strip()
        w, h = (x1 - x0) * scale, (y1 - y0) * scale
        if not t or w <= 0 or h <= 0:
            continue
        code = t.encode("utf-16-be", "surrogatepass")
        size = max(1.0, h)
        tz = 100 * w / (0.5 * size * (len(code) // 2))
        out.append(f"/F0 {size:.2f} Tf {tz:.2f} Tz 1 0 0 1 {x0 * scale:.2f} {y0 * scale:.2f} Tm <{code.hex()}0020> Tj")
    out.append("ET")
    return "\n".join(out) if len(out) > 2 else ""


def page_ref(url, names, labels, here, count):
    if not url.startswith("#"):
        return None
    key = url[1:]
    if key in names:
        return names[key]
    if re.fullmatch(r"[+-]\d+", key):
        p = here + int(key)
    else:
        for i, t in labels.items():
            if t == key:
                return i
        if not key.isdigit():
            return None
        p = int(key) - 1
    return p if 0 <= p < count else None


def label_rules(labels, count):
    rules, prev = [], None
    for i in range(count):
        t = labels.get(i)
        if t and t.isdigit():
            cur = ("D", "", int(t) - i)
            rule = {"startpage": i, "prefix": "", "style": "D", "firstpagenum": max(1, int(t))}
        elif t:
            cur = ("", t, i)
            rule = {"startpage": i, "prefix": t, "style": "", "firstpagenum": 1}
        else:
            cur = ("D", "", 0)
            rule = {"startpage": i, "prefix": "", "style": "D", "firstpagenum": i + 1}
        if cur != prev:
            rules.append(rule)
        prev = cur
    return rules


def djvu_to_pdf(src, out_dir, stem, force):
    fz = load_fitz()
    libs()
    tool("ddjvu")
    pages, names, labels, outline = read_structure(src)
    n = len(pages)
    try:
        jbig2 = need_tool("jbig2", "jbig2enc")
    except ConvertError:
        jbig2 = None
    doc = fz.open()
    with tempfile.TemporaryDirectory() as td, pool() as ex:
        jobs = [ex.submit(decode_job, (str(src), p.index, p.w, p.h, p.rot, p.mask, p.fg, p.bg, p.reduce, td)) for p in pages]
        layers, bad = {}, []
        for k, f in enumerate(as_completed(jobs), 1):
            i, res, err = f.result()
            layers[i] = res
            if err:
                bad.append(i + 1)
            progress(f"reading page {k}/{n}")
        if len(bad) == n:
            raise ConvertError("ddjvu could not decode any page")
        if bad:
            warn(f"damaged pages left blank: {', '.join(map(str, sorted(bad)[:20]))}")
        bits = []
        for i in range(n):
            for layer in layers[i]:
                bits += [x for x in (layer, layer.get("mask")) if x and x["kind"] == "bits"]
        groups = [bits[a:a + 40] for a in range(0, len(bits), 40)]
        packs = [ex.submit(pack_bits, ([b["file"] for b in g], jbig2, td, t)) for t, g in enumerate(groups)]
        for t, (g, f) in enumerate(zip(groups, packs), 1):
            out, sym = f.result()
            progress(f"compressing {t}/{len(groups)}")
            sx = None
            if sym:
                sx = doc.get_new_xref()
                doc.update_object(sx, "<<>>")
                doc.update_stream(sx, sym, compress=False)
            for b, (kind, data, shared) in zip(g, out):
                b["coded"] = (kind, data, sx if shared else None)
                os.unlink(b["file"])
        font = add_blank_font(doc, td)

        def add_bits(b, extra):
            kind, data, sx = b["coded"]
            x = doc.get_new_xref()
            doc.update_object(x, f"<</Type/XObject/Subtype/Image/Width {b['w']}/Height {b['h']}/BitsPerComponent 1{extra}>>")
            doc.update_stream(x, data, compress=False)
            if kind == "jbig2":
                doc.xref_set_key(x, "Filter", "/JBIG2Decode")
                if sx:
                    doc.xref_set_key(x, "DecodeParms", f"<</JBIG2Globals {sx} 0 R>>")
            else:
                doc.xref_set_key(x, "Filter", "/CCITTFaxDecode")
                doc.xref_set_key(x, "DecodeParms", f"<</K -1/Columns {b['w']}/Rows {b['h']}>>")
            return x

        links = {}
        texts = 0
        for p in pages:
            scale = 72 / p.dpi
            dw, dh = (p.h, p.w) if p.rot % 2 else (p.w, p.h)
            pw, ph = dw * scale, dh * scale
            doc.new_page(width=pw, height=ph)
            objs, ops = [], []
            for layer in layers[p.index]:
                if layer["kind"] == "bits":
                    r, g_, b_ = layer["color"]
                    x = add_bits(layer, "/ImageMask true")
                    ops.append(f"{r / 255:.4g} {g_ / 255:.4g} {b_ / 255:.4g} rg")
                else:
                    x = doc.get_new_xref()
                    mask = f"/Mask {add_bits(layer['mask'], '/ImageMask true')} 0 R" if layer.get("mask") else ""
                    space = "/DeviceGray" if layer["gray"] else "/DeviceRGB"
                    doc.update_object(x, f"<</Type/XObject/Subtype/Image/Width {layer['w']}/Height {layer['h']}/BitsPerComponent 8/ColorSpace{space}{mask}>>")
                    doc.update_stream(x, layer["data"], compress=False)
                    doc.xref_set_key(x, "Filter", "/DCTDecode")
                objs.append(f"/I{len(objs)} {x} 0 R")
                ops.append(f"q {pw:.3f} 0 0 {ph:.3f} 0 0 cm /I{len(objs) - 1} Do Q")
            words = text_ops(p.words, scale)
            if words:
                texts += 1
                turn = {0: "", 1: f"0 1 -1 0 {pw:.3f} 0 cm", 2: f"-1 0 0 -1 {pw:.3f} {ph:.3f} cm", 3: f"0 -1 1 0 0 {ph:.3f} cm"}[p.rot]
                ops.append(f"q {turn}\n{words}\nQ")
            c = doc.get_new_xref()
            doc.update_object(c, "<<>>")
            doc.update_stream(c, "\n".join(ops).encode())
            xref = doc.page_xref(p.index)
            doc.xref_set_key(xref, "Contents", f"{c} 0 R")
            doc.xref_set_key(xref, "Resources", f"<</XObject<<{''.join(objs)}>>/Font<</F0 {font} 0 R>>>>")
            for a in p.ants:
                if p.rot or a[0] != "maparea" or len(a) < 4 or not isinstance(a[3], list) or len(a[3]) < 5:
                    continue
                url = a[1][1] if isinstance(a[1], list) and len(a[1]) > 1 else a[1]
                shape = a[3]
                if not isinstance(url, str) or not url:
                    continue
                try:
                    v = [int(x) for x in shape[1:]]
                except (TypeError, ValueError):
                    continue
                if shape[0] in ("rect", "oval", "text"):
                    x0, y0, x1, y1 = v[0], v[1], v[0] + v[2], v[1] + v[3]
                else:
                    x0, y0, x1, y1 = min(v[::2]), min(v[1::2]), max(v[::2]), max(v[1::2])
                rect = fz.Rect(x0 * scale, ph - y1 * scale, x1 * scale, ph - y0 * scale)
                to = page_ref(url, names, labels, p.index, n)
                if to is not None:
                    links.setdefault(p.index, []).append((rect, (to, 0)))
                elif re.match(r"(?i)(https?|mailto|ftp):", url):
                    links.setdefault(p.index, []).append((rect, url))
        write_links(doc, links)
        toc = []

        def walk(nodes, lvl):
            for nd in nodes:
                if isinstance(nd, list) and len(nd) >= 2 and isinstance(nd[0], str) and isinstance(nd[1], str):
                    to = page_ref(nd[1], names, labels, 0, n)
                    if to is not None:
                        toc.append([lvl, re.sub(r"\s+", " ", nd[0]), to + 1])
                    walk(nd[2:], lvl + 1)

        for nd in outline:
            if isinstance(nd, list) and nd and nd[0] == "bookmarks":
                walk(nd[1:], 1)
        toc = clean_toc(toc, n)
        if toc:
            doc.set_toc(toc)
        if any(labels.get(i) not in (None, str(i + 1)) for i in range(n)):
            doc.set_page_labels(label_rules(labels, n))
        meta = {"title": stem, "creator": "convert", "producer": "DjVuLibre, MuPDF"}
        for p in pages[:3]:
            for a in p.ants:
                if a[0] == "metadata":
                    for kv in a[1:]:
                        if isinstance(kv, list) and len(kv) > 1 and str(kv[0]).lower() in ("title", "author", "subject", "keywords") and kv[1].strip():
                            meta[str(kv[0]).lower()] = kv[1].strip()
        doc.set_metadata(meta)
        progress_end()
        dst = target(out_dir, stem, ".pdf", force)
        tmp = Path(td) / "out.pdf"
        doc.save(str(tmp), garbage=1, deflate=True, use_objstms=1)
        size = tmp.stat().st_size
        place(tmp, dst)
    notes = [f"{n} pages"]
    if texts:
        notes.append("text layer")
    if toc:
        notes.append(f"bookmarks: {len(toc)}")
    notes.append(f"{human_size(src.stat().st_size)} -> {human_size(size)}")
    if not jbig2 and size > 2 * src.stat().st_size:
        notes.append("brew install jbig2enc makes it about 3 times smaller")
    return dst, ", ".join(notes)


STATE = {}


def open_worker(src):
    if STATE.get("src") != src:
        fz = load_fitz()
        STATE.update(src=src, doc=fz.open(src), clean=None)
        if STATE["doc"].needs_pass:
            STATE["doc"].authenticate("")
    return STATE["doc"]


def render_rgb(page, dpi, smooth):
    cv2, np = libs()
    fz = load_fitz()
    fz.TOOLS.set_aa_level(8 if smooth else 0)
    pix = page.get_pixmap(matrix=fz.Matrix(dpi / 72, dpi / 72), alpha=False, colorspace=fz.csRGB, annots=True)
    return np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.stride)[:, :pix.w * 3].reshape(pix.h, pix.w, 3)


def without_text(src, index):
    fz = load_fitz()
    d = fz.open()
    d.insert_pdf(open_worker(src), from_page=index, to_page=index, links=False, annots=False)
    page = d[0]
    page.remove_rotation()
    page.add_redact_annot(page.rect + (-50, -50, 50, 50), fill=False, cross_out=False)
    page.apply_redactions(images=fz.PDF_REDACT_IMAGE_NONE, graphics=fz.PDF_REDACT_LINE_ART_NONE, text=fz.PDF_REDACT_TEXT_REMOVE)
    return d, page


def two_tone(img):
    cv2, np = libs()
    hi, lo = img.max(axis=2), img.min(axis=2)
    mid = ~((hi <= 48) | (lo >= 208))
    return mid.mean() < 0.0004


def thin_marks(lum, dpi):
    cv2, np = libs()
    k = max(5, int(dpi / 22) | 1)
    el = np.ones((k, k), np.uint8)
    closed = cv2.morphologyEx(lum, cv2.MORPH_CLOSE, el)
    opened = cv2.morphologyEx(lum, cv2.MORPH_OPEN, el)
    return cv2.subtract(closed, lum) > 40, cv2.subtract(lum, opened) > 40


def scan_mask(img, dpi):
    cv2, np = libs()
    lum = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
    f = max(1, round(dpi / 75))
    small = cv2.resize(lum, (max(1, lum.shape[1] // f), max(1, lum.shape[0] // f)), interpolation=cv2.INTER_AREA)
    bright = cv2.morphologyEx(cv2.dilate(small, np.ones((3, 3), np.uint8)), cv2.MORPH_CLOSE, np.ones((11, 11), np.uint8))
    ground = cv2.resize(cv2.GaussianBlur(bright, (0, 0), 4), (lum.shape[1], lum.shape[0]), interpolation=cv2.INTER_LINEAR).astype(np.int16)
    ink = ground - lum
    strong = (ink > np.maximum(42, (ground * 0.33).astype(np.int16))) & (ground > 90)
    mask = (ink > np.maximum(26, (ground * 0.19).astype(np.int16))) & (ground > 90)
    n, lab, st, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    seeded = np.bincount(lab[strong], minlength=n) > 0
    big = (st[:, 2] > dpi * 1.6) & (st[:, 3] > dpi * 1.2) & (st[:, 4] > 0.12 * st[:, 2] * st[:, 3])
    keep = seeded & (st[:, 4] >= max(3, (dpi / 150) ** 2)) & ~big
    keep[0] = False
    mask = keep[lab]
    tile = max(8, dpi // 3)
    dens = cv2.resize(mask.astype(np.float32), (max(1, mask.shape[1] // tile), max(1, mask.shape[0] // tile)), interpolation=cv2.INTER_AREA)
    if (dens > 0.55).any():
        busy = cv2.resize((dens > 0.55).astype(np.uint8), (mask.shape[1], mask.shape[0]), interpolation=cv2.INTER_NEAREST) > 0
        mask &= ~busy
    return mask


def component_colors(img, mask):
    cv2, np = libs()
    n, lab = cv2.connectedComponents(mask.astype(np.uint8), connectivity=8)
    idx = lab[mask]
    px = img[mask].astype(np.float64)
    weight = (256 - px.mean(axis=1)) ** 3
    total = np.maximum(np.bincount(idx, weight, minlength=n), 1e-6)
    mean = np.stack([np.bincount(idx, px[:, c] * weight, minlength=n) / total for c in range(3)], axis=1)
    mean[(mean.max(axis=1) - mean.min(axis=1)) < 28] = mean[(mean.max(axis=1) - mean.min(axis=1)) < 28].mean(axis=1, keepdims=True)
    q = np.clip(np.round(mean / 24) * 24, 0, 255).astype(np.uint8)
    return q[idx]


def palette_rle(mask, colors):
    cv2, np = libs()
    h, w = mask.shape
    if len(colors):
        for step in (1, 8, 16, 32, 64):
            q = colors if step == 1 else (np.minimum(colors // step * step + step // 2, 255)).astype(np.uint8)
            codes = (q[:, 0].astype(np.uint32) << 16) | (q[:, 1].astype(np.uint32) << 8) | q[:, 2]
            uniq, inv = np.unique(codes, return_inverse=True)
            if len(uniq) <= 255:
                break
    else:
        uniq, inv = np.zeros(1, np.uint32), np.zeros(0, np.int64)
    plane = np.full((h, w), 0xFFF, np.uint32)
    plane[mask] = inv.reshape(-1).astype(np.uint32)
    edge = np.ones((h, w), bool)
    edge[:, 1:] = plane[:, 1:] != plane[:, :-1]
    start = np.flatnonzero(edge.reshape(-1))
    length = np.diff(np.append(start, h * w)).astype(np.uint32)
    runs = ((plane.reshape(-1)[start] << 20) | length).astype(">u4").tobytes()
    pal = np.stack([(uniq >> 16) & 255, (uniq >> 8) & 255, uniq & 255], axis=1).astype(np.uint8).tobytes()
    return b"R6 %d %d %d\n" % (w, h, len(uniq)) + pal + runs


def shrink(img, k, mask=None):
    cv2, np = libs()
    h, w = img.shape[:2]
    size = (-(-w // k), -(-h // k))
    pad = cv2.copyMakeBorder(img, 0, size[1] * k - h, 0, size[0] * k - w, cv2.BORDER_REPLICATE)
    if mask is None:
        return cv2.resize(pad, size, interpolation=cv2.INTER_AREA)
    keep = (~cv2.copyMakeBorder(cv2.dilate(mask.astype(np.uint8), np.ones((3, 3), np.uint8)), 0, size[1] * k - h, 0, size[0] * k - w, cv2.BORDER_REPLICATE).astype(bool)).astype(np.float32)
    weight = cv2.resize(keep, size, interpolation=cv2.INTER_AREA)
    color = cv2.resize(pad.astype(np.float32) * keep[:, :, None], size, interpolation=cv2.INTER_AREA)
    w2, c2 = weight.copy(), color.copy()
    for r in (3, 7, 15, 41, 121):
        hole = w2 < 0.02
        if not hole.any():
            break
        bw, bc = cv2.blur(weight, (r, r)), cv2.blur(color, (r, r))
        w2[hole], c2[hole] = bw[hole], bc[hole]
    out = c2 / np.maximum(w2, 1e-6)[:, :, None]
    out[w2 < 1e-6] = 255
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)


def ppm_bytes(img):
    return b"P6\n%d %d\n255\n" % (img.shape[1], img.shape[0]) + img.tobytes()


def encode_photo(img, dpi, td, out):
    p = Path(td) / (Path(out).stem + ".ppm")
    p.write_bytes(ppm_bytes(img))
    raw_run([tool("c44"), "-dpi", str(max(25, min(6000, dpi))), str(p), out])
    p.unlink()


def encode_page(src, index, td, out):
    cv2, np = libs()
    doc = open_worker(src)
    page = doc[index]
    page.remove_rotation()
    area = max(1.0, abs(page.rect.width * page.rect.height))
    cover, native, pictures = 0.0, 0, []
    for im in page.get_image_info():
        r = load_fitz().Rect(im["bbox"]) & page.rect
        if r.is_empty or r.width < 1 or r.height < 1:
            continue
        box = load_fitz().Rect(im["bbox"])
        share = r.width * r.height / area
        cover = max(cover, share)
        if im.get("bpc", 8) != 1:
            pictures.append((r, share))
        if share > 0.25:
            native = max(native, im["width"] / box.width * 72, im["height"] / box.height * 72)
    longest = max(page.rect.width, page.rect.height) / 72
    cap = max(72, int(10000 / max(longest, 0.1)))
    scan = cover > 0.6
    dpi = int(round(min(600, max(150, native)))) if scan else VECTOR_DPI
    dpi = min(dpi, cap)
    img = render_rgb(page, dpi, scan)
    if two_tone(img):
        mask = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY) < 128
        p = Path(td) / f"b{index}.pbm"
        p.write_bytes(pbm_bytes(mask))
        raw_run([tool("cjb2"), "-dpi", str(dpi), str(p), out])
        p.unlink()
        return dpi, "text"
    if scan:
        if dpi > 400:
            dpi = min(400, cap)
            img = render_rgb(page, dpi, True)
        zoom = 2 if dpi < 250 and dpi * 2 <= cap else 1
        fine = cv2.resize(img, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_CUBIC) if zoom > 1 else img
        mask = scan_mask(fine, dpi * zoom)
        if mask.mean() < 0.0005:
            if dpi > 200:
                img = shrink(img, 2) if dpi >= 300 else img
                dpi = dpi // 2 if dpi >= 300 else dpi
            encode_photo(img, dpi, td, out)
            return dpi, "photo"
        img, dpi = fine, dpi * zoom
        colors = component_colors(img, mask)
        back = shrink(img, 3, mask)
    else:
        dpi = min(300, cap)
        img = render_rgb(page, dpi, False)
        d, bare = without_text(src, index)
        base = render_rgb(bare, dpi, False)
        d.close()
        if base.shape != img.shape:
            base = img
        text = np.abs(img.astype(np.int16) - base).max(axis=2) > 20
        lum = cv2.cvtColor(base, cv2.COLOR_RGB2GRAY)
        dark, light = thin_marks(lum, dpi)
        thin = dark | light
        z = dpi / 72
        for r, _ in pictures:
            thin[max(0, int(r.y0 * z)):int(r.y1 * z) + 1, max(0, int(r.x0 * z)):int(r.x1 * z) + 1] = False
        mask = text | thin
        if mask.mean() < 0.00002:
            encode_photo(img, dpi, td, out)
            return dpi, "photo"
        colors = img[mask]
        back = shrink(base, 2 if sum(s for _, s in pictures) > 0.05 else 3, mask)
    data = palette_rle(mask, colors)
    if back.min() < 250:
        data += ppm_bytes(back)
    p = Path(td) / f"s{index}.sep"
    p.write_bytes(data)
    raw_run([tool("csepdjvu"), "-d", str(dpi), str(p), out])
    p.unlink()
    return dpi, "layers"


def page_script(src, index, dpi, size):
    fz = load_fitz()
    page = open_worker(src)[index]
    page.remove_rotation()
    z = dpi / 72
    w, h = size

    def box(r):
        x0, x1 = sorted((min(w, max(0, round(r[0] * z))), min(w, max(0, round(r[2] * z)))))
        y0, y1 = sorted((min(h, max(0, round(h - r[3] * z))), min(h, max(0, round(h - r[1] * z)))))
        return (x0, y0, max(x1, x0 + 1), max(y1, y0 + 1))

    def union(items):
        return (min(b[0] for b in items), min(b[1] for b in items), max(b[2] for b in items), max(b[3] for b in items))

    blocks = {}
    chars = 0
    words = page.get_text("words", flags=fz.TEXT_PRESERVE_WHITESPACE | fz.TEXT_MEDIABOX_CLIP)
    broken = mojibake("".join(w[4] for w in words))
    for x0, y0, x1, y1, t, b, l, _ in words:
        t = CTRL.sub("", t.translate(CP1251) if broken else t).strip()
        if t:
            chars += len(t)
            blocks.setdefault(b, {}).setdefault(l, []).append((box((x0, y0, x1, y1)), t))
    out = [f"select {index + 1}"]
    if blocks:
        nodes = []
        for lines in blocks.values():
            ls = []
            for ws in lines.values():
                inner = "\n   ".join(f"(word {b[0]} {b[1]} {b[2]} {b[3]} {quote_sexpr(t)})" for b, t in ws)
                u = union([b for b, _ in ws])
                ls.append((u, f"(line {u[0]} {u[1]} {u[2]} {u[3]}\n   {inner})"))
            u = union([b for b, _ in ls])
            nodes.append(f" (para {u[0]} {u[1]} {u[2]} {u[3]}\n  " + "\n  ".join(s for _, s in ls) + ")")
        out += ["set-txt", f"(page 0 0 {w} {h}\n" + "\n".join(nodes) + ")", "."]
    areas = []
    for ln in page.get_links():
        dest = None
        if ln.get("uri"):
            dest = ln["uri"]
        elif ln.get("page", -1) is not None and isinstance(ln.get("page"), int) and ln["page"] >= 0:
            dest = f"#{ln['page'] + 1}"
        if dest:
            b = box(ln["from"])
            areas.append(f'(maparea {quote_sexpr(CTRL.sub("", dest))} "" (rect {b[0]} {b[1]} {b[2] - b[0]} {b[3] - b[1]}) (none))')
    if areas:
        out += ["set-ant", "\n".join(areas), "."]
    return "\n".join(out), chars


def encode_job(args):
    src, index, td = args
    cv2, np = libs()
    out = str(Path(td) / f"p{index + 1:05d}.djvu")
    err = None
    try:
        dpi, kind = encode_page(src, index, td, out)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        page = open_worker(src)[index]
        page.remove_rotation()
        dpi, kind = min(200, max(50, int(8000 / max(page.rect.width, page.rect.height) * 72))), "photo"
        encode_photo(render_rgb(page, dpi, True), dpi, td, out)
    m = re.search(rb"INFO(.{4})(.{2})(.{2})", Path(out).read_bytes()[:64], re.S)
    size = (int.from_bytes(m.group(2), "big"), int.from_bytes(m.group(3), "big"))
    script, chars = page_script(src, index, dpi, size)
    return index, kind, script, chars, err


def bookmarks(toc):
    root = []
    stack = [(0, root)]
    for lvl, title, page in toc:
        node = (title, page, [])
        while stack[-1][0] >= lvl:
            stack.pop()
        stack[-1][1].append(node)
        stack.append((lvl, node[2]))

    def dump(nodes, ind):
        return "\n".join(f"{' ' * ind}({quote_sexpr(CTRL.sub(' ', t))} \"#{p}\"" + ("\n" + dump(c, ind + 1) if c else "") + ")" for t, p, c in nodes)

    return "(bookmarks\n" + dump(root, 1) + ")"


def pdf_to_djvu(src, out_dir, stem, force):
    for t in ("cjb2", "c44", "csepdjvu", "djvm", "djvused"):
        tool(t)
    libs()
    doc = open_pdf(src)
    n = doc.page_count
    toc = clean_toc(doc.get_toc(), n)
    meta = {k: v for k, v in (doc.metadata or {}).items() if v and k in ("title", "author", "subject", "keywords")}
    try:
        labels = [doc[i].get_label() for i in range(n)] if doc.get_page_labels() else []
    except Exception:
        labels = []
    doc.close()
    scripts, kinds, chars = {}, Counter(), 0
    with tempfile.TemporaryDirectory() as td:
        with pool() as ex:
            jobs = [ex.submit(encode_job, (str(src), i, td)) for i in range(n)]
            try:
                for k, f in enumerate(as_completed(jobs), 1):
                    i, kind, script, c, err = f.result()
                    scripts[i] = script
                    kinds[kind] += 1
                    chars += c
                    if err:
                        warn(f"page {i + 1} saved as a plain picture ({err})")
                    progress(f"encoding page {k}/{n}")
            except BaseException:
                ex.shutdown(wait=False, cancel_futures=True)
                raise
        progress("assembling")
        tmp = Path(td) / "out.djvu"
        r = subprocess.run([tool("djvm"), "-c", tmp.name, *[f"p{i + 1:05d}.djvu" for i in range(n)]], cwd=td, capture_output=True, text=True)
        if r.returncode != 0 or not tmp.exists():
            progress_end()
            raise ConvertError("djvm: " + last_line(r.stderr, "cannot assemble the file"))
        parts = [scripts[i] for i in range(n)]
        for i, lab in enumerate(labels):
            if lab and lab != str(i + 1):
                parts.append(f"select {i + 1}\nset-page-title {quote_sexpr(lab)}")
        if toc:
            parts += ["select", "set-outline", bookmarks(toc), "."]
        if meta:
            parts += ["select 1", "set-meta", *[f"{k} {quote_sexpr(CTRL.sub(' ', v))}" for k, v in meta.items()], "."]
        script = Path(td) / "script.dsed"
        script.write_text("\n".join(parts) + "\nsave\n", encoding="utf-8")
        raw_run([tool("djvused"), "-f", str(script), str(tmp)], timeout=1800)
        progress_end()
        dst = target(out_dir, stem, ".djvu", force)
        size = tmp.stat().st_size
        place(tmp, dst)
    if chars < 20 * n:
        warn("the PDF has almost no text layer, so the DjVu will not be searchable")
    notes = [f"{n} pages"]
    if chars:
        notes.append("text layer")
    if toc:
        notes.append(f"bookmarks: {len(toc)}")
    notes.append(f"{human_size(src.stat().st_size)} -> {human_size(size)}")
    return dst, ", ".join(notes)
