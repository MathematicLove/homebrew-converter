import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

TTY = sys.stdout.isatty()


def color(text, code):
    return f"\033[{code}m{text}\033[0m" if TTY else text


class ConvertError(Exception):
    pass


class UsageError(Exception):
    pass


def info(msg):
    print(msg, flush=True)


def warn(msg):
    print(color("Warning: ", "33") + msg, file=sys.stderr, flush=True)


def show(p):
    p = Path(p)
    cwd, home = Path.cwd(), Path.home()
    if cwd != Path("/") and p.is_relative_to(cwd):
        return str(p.relative_to(cwd)) or "."
    if p.is_relative_to(home):
        return "~/" + str(p.relative_to(home))
    return str(p)


def target(out_dir, stem, ext, force):
    p = out_dir / f"{stem}{ext}"
    if force or not p.exists():
        return p
    n = 1
    while True:
        p = out_dir / f"{stem}_{n}{ext}"
        if not p.exists():
            return p
        n += 1


def remove_path(p):
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    elif p.exists() or p.is_symlink():
        p.unlink()


def place(tmp, dst):
    if not tmp.exists() or (tmp.is_file() and tmp.stat().st_size == 0):
        raise ConvertError("the result was not created")
    if dst.exists():
        remove_path(dst)
    shutil.move(str(tmp), str(dst))
    return dst


def run(cmd, timeout=900):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise ConvertError(f"program not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        raise ConvertError(f"{Path(cmd[0]).name} did not finish in {timeout} s")
    return r


def load_fitz():
    try:
        import pymupdf
    except ImportError:
        raise ConvertError("PyMuPDF is not installed. Run: convert --setup")
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    return pymupdf


def open_pdf(src):
    fz = load_fitz()
    try:
        doc = fz.open(str(src))
    except Exception as e:
        raise ConvertError(f"cannot open PDF: {e}")
    if not doc.is_pdf:
        raise ConvertError("not a PDF file")
    if doc.needs_pass and not doc.authenticate(""):
        raise ConvertError("the PDF is password protected")
    if doc.page_count == 0:
        raise ConvertError("the PDF has no pages")
    return doc


def sips(src, dst_file, fmt, quality=None):
    cmd = ["sips", "-s", "format", fmt]
    if quality:
        cmd += ["-s", "formatOptions", str(quality)]
    cmd += [str(src), "--out", str(dst_file)]
    r = run(cmd, timeout=300)
    if r.returncode != 0 or not dst_file.exists():
        msg = (r.stderr or r.stdout).strip().splitlines()
        raise ConvertError("sips could not convert the file" + (f": {msg[-1]}" if msg else ""))


def clean_toc(toc, page_count):
    out, prev = [], 0
    for item in toc:
        lvl, title, page = item[0], str(item[1]).strip(), item[2]
        if not title or page < 1 or page > page_count:
            continue
        lvl = max(1, min(lvl, prev + 1))
        out.append([lvl, title, page])
        prev = lvl
    return out


def progress(text):
    if TTY:
        print(f"\r  {text}\033[K", end="", flush=True)


def progress_end():
    if TTY:
        print("\r\033[K", end="", flush=True)


def need_tool(name, formula):
    p = shutil.which(name)
    if p:
        return p
    for base in ("/opt/homebrew/bin", "/usr/local/bin"):
        c = Path(base) / name
        if c.exists():
            return str(c)
    raise ConvertError(f"{name} is not installed. Run: brew install {formula}")


def last_line(text, default):
    lines = [x for x in (text or "").strip().splitlines() if x.strip()]
    return lines[-1].strip() if lines else default


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


def natural_key(p):
    return [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.findall(r"\d+|\D+", Path(p).name.lower())]


def write_links(doc, links):
    xrefs = [doc.page_xref(i) for i in range(doc.page_count)]
    heights = {}
    for pno, items in links.items():
        page = doc[pno]
        inv = ~page.transformation_matrix
        refs = []
        for rect, dest in items:
            r = rect * inv
            r.normalize()
            box = f"/Rect[{r.x0:.2f} {r.y0:.2f} {r.x1:.2f} {r.y1:.2f}]/Border[0 0 0]"
            if isinstance(dest, str):
                act = f"/A<</S/URI/URI{pdf_ascii(dest)}>>"
            else:
                tp, ty = dest
                if not 0 <= tp < len(xrefs):
                    continue
                if tp not in heights:
                    heights[tp] = doc[tp].rect.height
                act = f"/Dest[{xrefs[tp]} 0 R/XYZ null {heights[tp] - ty:.2f} null]"
            x = doc.get_new_xref()
            doc.update_object(x, f"<</Type/Annot/Subtype/Link{box}{act}>>")
            refs.append(f"{x} 0 R")
        if refs:
            doc.xref_set_key(xrefs[pno], "Annots", "[" + " ".join(refs) + "]")


def pdf_ascii(s):
    from urllib.parse import quote
    s = quote(s, safe="%/:=&?~#+!$,;'@()*[]-._")
    return "(" + s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"


def mojibake(text):
    high = sum("\u00c0" <= c <= "\u00ff" for c in text)
    letters = sum(c.isalpha() for c in text)
    if high < 20 or high < letters * 0.5:
        return False
    return sum(c in "\u00ee\u00e5\u00e0\u00e8\u00ed\u00f2\u00f1\u00f0" for c in text) > high * 0.35


CP1251 = {}
for _b in range(128, 256):
    try:
        CP1251[bytes([_b]).decode("cp1252")] = bytes([_b]).decode("cp1251")
    except UnicodeDecodeError:
        pass
    CP1251.setdefault(chr(_b), bytes([_b]).decode("cp1251", "ignore") or chr(_b))
CP1251 = {ord(k): v for k, v in CP1251.items() if v.isalpha() or k in "\u00b9"}
