import base64
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from html.entities import html5
from itertools import count
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from .common import ConvertError, clean_toc, load_fitz, place, progress, progress_end, target, warn, write_links

PAGE_W, PAGE_H = 148 / 25.4 * 72, 210 / 25.4 * 72
MARGIN_X, MARGIN_TOP, MARGIN_BOTTOM = 42.0, 42.0, 48.0
XHTML = "http://www.w3.org/1999/xhtml"
EPUB = "http://www.idpf.org/2007/ops"
XLINK = "http://www.w3.org/1999/xlink"
FONT_ALGOS = {"http://www.idpf.org/2008/embedding": 1040, "http://ns.adobe.com/pdf/enc#RC": 1024}
BROWSERS = ("Google Chrome", "Chromium", "Brave Browser", "Microsoft Edge", "Google Chrome Beta", "Google Chrome Canary", "Vivaldi", "Yandex")
HOST = "https://convert.invalid/"

BASE_CSS = """
html { font-family: "PT Serif", Georgia, "Times New Roman", serif; font-size: 10.5pt; line-height: 1.42; }
p, li, dd, blockquote { hyphens: auto; }
pre, code, kbd, samp, tt { font-family: "PT Mono", Menlo, monospace; font-size: 0.86em; hyphens: none; }
"""
FIX_CSS = """
@page { size: %(w).3fpt %(h).3fpt; margin: %(t).3fpt %(x).3fpt %(b).3fpt %(x).3fpt; }
html, body { margin: 0 !important; padding: 0 !important; width: auto !important; max-width: none !important; height: auto !important;
  min-height: 0 !important; columns: auto !important; overflow: visible !important; }
html { overflow-wrap: break-word; }
html, body { background-color: transparent; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
p, li, dd, blockquote { orphans: 2; widows: 2; }
h1, h2, h3, h4, h5, h6 { break-after: avoid; break-inside: avoid; hyphens: manual; }
img, svg, video, object { max-width: 100%% !important; max-height: %(ih).3fpt !important; object-fit: contain; }
img, svg, figure, tr { break-inside: avoid; }
figcaption { break-before: avoid; }
pre { white-space: pre-wrap !important; overflow-wrap: anywhere; overflow: visible !important; max-height: none !important; }
code, a { overflow-wrap: anywhere; }
table { max-width: 100%%; }
.cvt-start { height: 0 !important; margin: 0 !important; padding: 0 !important; border: 0 !important; overflow: hidden; }
.cvt-start.cvt-next { break-before: page; }
.cvt-refs { display: none !important; }
"""


def browser_path():
    for base in (Path("/Applications"), Path.home() / "Applications"):
        for name in BROWSERS:
            p = base / f"{name}.app/Contents/MacOS/{name}"
            if p.exists():
                return str(p)
    for name in ("google-chrome", "chromium", "chrome"):
        p = shutil.which(name)
        if p:
            return p
    return None


class Book:
    pass


def local(el):
    return el.tag.rsplit("}", 1)[-1].lower() if isinstance(el.tag, str) else ""


def parse_xml(data):
    from lxml import etree
    text = data
    if isinstance(data, bytes):
        m = re.match(rb"\s*<\?xml[^>]*encoding=[\"']([\w.-]+)", data)
        enc = m.group(1).decode() if m else "utf-8"
        if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
            enc = "utf-16"
        try:
            text = data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            text = data.decode("utf-8", "replace")
    text = text.lstrip("\ufeff \r\n\t")
    text = re.sub(r"^<\?xml[^>]*\?>", "", text)
    text = re.sub(r"<!DOCTYPE[^>\[]*(\[.*?\])?\s*>", "", text, count=1, flags=re.S | re.I)
    text = re.sub(r"&([A-Za-z][A-Za-z0-9]*);", lambda m: m.group() if m.group(1) in ("amp", "lt", "gt", "quot", "apos")
                  else html5.get(m.group(1) + ";", "&amp;" + m.group(1) + ";").replace("<", "&lt;"), text)
    try:
        return etree.fromstring(text.encode("utf-8"), etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True))
    except etree.XMLSyntaxError:
        return etree.fromstring(text.encode("utf-8"), etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=True))


def parse_page(data):
    from lxml import etree, html as lhtml
    root = None
    try:
        root = parse_xml(data)
    except etree.XMLSyntaxError:
        pass
    body = None if root is None else next((e for e in root if local(e) == "body"), None)
    if root is None or local(root) != "html" or body is None:
        root = lhtml.document_fromstring(data if data.strip() else b"<html><body></body></html>")
        lhtml.html_to_xhtml(root)
    return root


def resolve(base, href):
    href = href.strip()
    parts = urlsplit(href)
    if parts.scheme or parts.netloc:
        return None, None
    path = unquote(parts.path)
    full = posixpath.normpath(posixpath.join(posixpath.dirname(base), path)) if path else base
    return full, unquote(parts.fragment)


def read_book(src, root_dir):
    b = Book()
    try:
        z = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError):
        raise ConvertError("not an EPUB file or the archive is damaged")
    with z:
        if sum(i.file_size for i in z.infolist()) > 4 * 1024 ** 3:
            raise ConvertError("the EPUB is too large")
        try:
            z.extractall(root_dir)
        except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as e:
            raise ConvertError(f"cannot unpack the EPUB: {e}")

    def read(name):
        p = (root_dir / name).resolve()
        if not p.is_relative_to(root_dir) or not p.is_file():
            return None
        return p.read_bytes()

    b.read = read
    box = read("META-INF/container.xml")
    opf_path = None
    if box:
        for el in parse_xml(box).iter():
            if local(el) == "rootfile" and el.get("full-path"):
                opf_path = unquote(el.get("full-path"))
                break
    if not opf_path or read(opf_path) is None:
        found = sorted(root_dir.rglob("*.opf"))
        if not found:
            raise ConvertError("the EPUB has no package file")
        opf_path = str(found[0].relative_to(root_dir))
    opf = parse_xml(read(opf_path))
    b.meta = {"title": "", "author": "", "subject": ""}
    ids, items, refs = {}, {}, []
    b.lang, b.fixed, b.rtl, toc_id, cover_id = "", False, False, None, None
    uid_ref = opf.get("unique-identifier")
    uid = ""
    authors = []
    for el in opf.iter():
        tag, text = local(el), (el.text or "").strip()
        if tag == "title" and not b.meta["title"]:
            b.meta["title"] = text
        elif tag == "creator" and text and text not in authors:
            authors.append(text)
        elif tag == "language" and not b.lang:
            b.lang = text
        elif tag == "identifier" and (el.get("id") == uid_ref or not uid):
            uid = text
        elif tag == "meta":
            if el.get("name") == "cover":
                cover_id = el.get("content")
            if el.get("property") == "rendition:layout" and text == "pre-paginated":
                b.fixed = True
            if el.get("name") == "fixed-layout" and (el.get("content") or "").lower() == "true":
                b.fixed = True
        elif tag == "item" and el.get("id") and el.get("href"):
            path, _ = resolve(opf_path, el.get("href"))
            it = {"path": path, "type": (el.get("media-type") or "").lower(), "props": (el.get("properties") or "").split()}
            ids[el.get("id")] = it
            items[path] = it
        elif tag == "spine":
            toc_id = el.get("toc")
            b.rtl = el.get("page-progression-direction") == "rtl"
        elif tag == "itemref" and el.get("idref"):
            refs.append((el.get("idref"), el.get("linear") != "no"))
    b.meta["author"] = ", ".join(authors[:8])
    protect(b, uid, root_dir)
    spine, late = [], []
    for ref, linear in refs:
        it = ids.get(ref)
        if it and read(it["path"]) is not None and it["path"] not in spine and it["path"] not in late:
            if it["type"] in ("application/xhtml+xml", "text/html", "text/x-oeb1-document", "image/svg+xml") or it["path"].lower().endswith((".xhtml", ".html", ".htm")):
                (spine if linear else late).append(it["path"])
    b.spine = spine + late
    if not b.spine:
        raise ConvertError("the EPUB has no readable chapters")
    b.items = items
    cover = next((i for i in ids.values() if "cover-image" in i["props"]), None) or ids.get(cover_id or "")
    b.cover = cover["path"] if cover and cover["type"].startswith("image/") and read(cover["path"]) else None
    b.nav = next((i["path"] for i in ids.values() if "nav" in i["props"]), None)
    ncx = ids.get(toc_id or "") or next((i for i in ids.values() if i["type"] == "application/x-dtbncx+xml"), None)
    b.toc = read_toc(b, ncx["path"] if ncx else None)
    return b


def protect(b, uid, root_dir):
    data = b.read("META-INF/encryption.xml")
    if not data:
        return
    for enc in parse_xml(data).iter():
        if local(enc) != "encrypteddata":
            continue
        algo = path = None
        for el in enc.iter():
            if local(el) == "encryptionmethod" and algo is None:
                algo = el.get("Algorithm")
            elif local(el) == "cipherreference":
                path = unquote(el.get("URI") or "")
        if algo not in FONT_ALGOS:
            raise ConvertError("the EPUB is protected by DRM")
        raw = b.read(path) if path else None
        if raw is None:
            continue
        if algo.startswith("http://www.idpf"):
            key = hashlib.sha1(re.sub(r"[ \t\r\n]", "", uid).encode()).digest()
        else:
            try:
                key = bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", uid.split(":")[-1]))
            except ValueError:
                key = b""
        if key:
            n = min(FONT_ALGOS[algo], len(raw))
            (root_dir / path).write_bytes(bytes(raw[i] ^ key[i % len(key)] for i in range(n)) + raw[n:])


def read_toc(b, ncx):
    out = []

    def add(lvl, title, base, href):
        title = re.sub(r"\s+", " ", title or "").strip()
        path, frag = resolve(base, href or "")
        if title and path in b.spine:
            out.append((lvl, title, path, frag))

    if b.nav and b.read(b.nav):
        root = parse_page(b.read(b.nav))
        navs = [e for e in root.iter() if local(e) == "nav"]
        nav = next((e for e in navs if "toc" in (e.get(f"{{{EPUB}}}type") or "").split()), navs[0] if navs else None)

        def walk(ol, lvl):
            for li in ol:
                if local(li) != "li":
                    continue
                here = lvl
                for el in li:
                    if local(el) == "a":
                        add(lvl, "".join(el.itertext()), b.nav, el.get("href"))
                    elif local(el) == "ol":
                        walk(el, here + 1)

        if nav is not None:
            for ol in nav:
                if local(ol) == "ol":
                    walk(ol, 1)
    if not out and ncx and b.read(ncx):
        def points(node, lvl):
            for el in node:
                if local(el) == "navpoint":
                    label = next((c for c in el if local(c) == "navlabel"), None)
                    content = next((c for c in el if local(c) == "content"), None)
                    add(lvl, "".join(label.itertext()) if label is not None else "", ncx, content.get("src") if content is not None else "")
                    points(el, lvl + 1)

        for el in parse_xml(b.read(ncx)).iter():
            if local(el) == "navmap":
                points(el, 1)
    return out


def clean_page(root, path, book):
    from lxml import etree
    for el in list(root.iter()):
        if not isinstance(el.tag, str):
            continue
        tag = local(el)
        if tag in ("script", "iframe", "embed", "base", "audio", "video") or tag == "meta" and el.get("http-equiv"):
            parent = el.getparent()
            if parent is None:
                continue
            tail = el.tail
            prev = el.getprevious()
            if tail:
                if prev is not None:
                    prev.tail = (prev.tail or "") + tail
                else:
                    parent.text = (parent.text or "") + tail
            parent.remove(el)
            continue
        for a in list(el.attrib):
            if a.lower().startswith("on"):
                del el.attrib[a]
        if tag == "a" and el.get("name") and not el.get("id"):
            el.set("id", el.get("name"))
        for a in ("src", "poster", "data", f"{{{XLINK}}}href", "href"):
            v = el.get(a)
            if not v or tag == "a" or v.startswith(("#", "data:")):
                continue
            full, frag = resolve(path, v)
            if full is None:
                if tag in ("img", "link", "image", "object"):
                    del el.attrib[a]
                continue
            el.set(a, "/".join([".."] * path.count("/") + [quote(full)]) + (f"#{quote(frag)}" if frag else ""))


def anchor_aliases(body):
    out, made = {}, count(1)
    for el in body.iter():
        if local(el) not in ("a", "span", "div", "p") or not el.get("id") or len(el) or (el.text or "").strip() or (el.tail or "").strip():
            continue
        nxt = el.getnext()
        while nxt is not None and not isinstance(nxt.tag, str):
            nxt = nxt.getnext()
        if nxt is None or local(nxt) not in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "section", "table", "ul", "ol", "pre", "figure", "blockquote", "a", "span"):
            continue
        if not nxt.get("id"):
            nxt.set("id", f"{el.get('id')}-cvt{next(made)}")
        out[el.get("id")] = nxt.get("id")
    for k in out:
        goal, seen = out[k], {k}
        while goal in out and goal not in seen:
            seen.add(goal)
            goal = out[goal]
        out[k] = goal
    return out


def page_info(root):
    body = next(e for e in root if local(e) == "body")
    text = re.sub(r"\s+", "", "".join(t for t in body.itertext()))
    pics = [e for e in body.iter() if local(e) in ("img", "image")]
    return body, len(text), pics


def viewport(root):
    for el in root.iter():
        if local(el) == "meta" and el.get("name") == "viewport":
            w = re.search(r"width\s*=\s*([\d.]+)", el.get("content") or "")
            h = re.search(r"height\s*=\s*([\d.]+)", el.get("content") or "")
            if w and h:
                return float(w.group(1)), float(h.group(1))
        if local(el) == "svg" and el.get("viewBox"):
            v = re.findall(r"[-\d.]+", el.get("viewBox"))
            if len(v) == 4 and float(v[2]) > 0 and float(v[3]) > 0:
                return float(v[2]), float(v[3])
    return None


def split_groups(pages, book, workers):
    limit = max(200_000, sum(p["size"] for p in pages) // (workers * 2))
    groups = []
    for p in pages:
        g = groups[-1] if groups else None
        if (g and p["key"] is not None and g["key"] == p["key"] and g["size"] + p["size"] < limit and not (g["ids"] & p["ids"])):
            g["pages"].append(p)
            g["size"] += p["size"]
            g["ids"] |= p["ids"]
        else:
            groups.append({"key": p["key"], "pages": [p], "size": p["size"], "ids": set(p["ids"])})
    return groups


def build_groups(book, workers):
    from lxml import etree
    pages = []
    for path in book.spine:
        data = book.read(path)
        if path.lower().endswith(".svg") or book.items.get(path, {}).get("type") == "image/svg+xml":
            data = (f'<html xmlns="{XHTML}"><head><title>.</title></head><body><img alt="" src="{quote(posixpath.basename(path))}"/></body></html>').encode()
        root = parse_page(data)
        size = viewport(root) if book.fixed else None
        clean_page(root, path, book)
        body, chars, pics = page_info(root)
        alias = anchor_aliases(body)
        head = next((e for e in root if local(e) == "head"), None)
        styles, links = [], []
        for el in list(head) if head is not None else []:
            if local(el) == "style":
                styles.append(el)
            elif local(el) == "link" and "stylesheet" in (el.get("rel") or "").lower() and el.get("href"):
                links.append(el)
        for el in body.iter():
            if local(el) == "style":
                styles.append(el)
        kind = "fixed" if size else "cover" if len(pics) == 1 and chars < 3 and not pages else "text"
        attrs = lambda e: tuple(sorted((k, v) for k, v in e.attrib.items() if k != "id"))
        key = None if kind != "text" or styles else (posixpath.dirname(path), tuple(posixpath.normpath(l.get("href")) for l in links), attrs(root), attrs(body))
        pages.append({"path": path, "root": root, "body": body, "links": links, "styles": [s for s in styles if s.getparent() is head], "kind": kind,
                      "size": len(data), "key": key, "ids": {e.get("id") for e in root.iter() if isinstance(e.tag, str) and e.get("id")}, "view": size, "pics": pics, "alias": alias})
    if not book.fixed and book.cover and pages and pages[0]["kind"] != "cover":
        first = pages[0]["pics"]
        used = {resolve(pages[0]["path"], p.get("src") or p.get(f"{{{XLINK}}}href") or "")[0] for p in first}
        if book.cover not in used or page_info(pages[0]["root"])[1] > 200:
            root = parse_page(f'<html xmlns="{XHTML}"><head><title>.</title></head><body><img alt="" src="{quote(book.cover)}"/></body></html>'.encode())
            body, _, pics = page_info(root)
            pages.insert(0, {"path": "", "root": root, "body": body, "links": [], "styles": [], "kind": "cover", "size": 1, "key": None, "ids": set(), "view": None, "pics": pics, "alias": {}})
    return split_groups(pages, book, workers)


def write_group(gi, group, book, where, wanted, root_dir):
    from lxml import etree
    first = group["pages"][0]
    root, body, kind = first["root"], first["body"], group["pages"][0]["kind"]
    E = lambda tag, **kw: etree.Element(f"{{{XHTML}}}{tag}", {k.rstrip("_"): v for k, v in kw.items()})
    head = E("head")
    head.append(E("meta", charset="utf-8"))
    base = E("style")
    base.text = BASE_CSS if kind == "text" else ""
    head.append(base)
    for el in first["links"] + first["styles"]:
        el.tail = None
        head.append(el)
    fix = E("style")
    w, h = PAGE_W, PAGE_H
    if kind == "fixed":
        w, h = first["view"][0] * 0.75, first["view"][1] * 0.75
        fix.text = (f"@page {{ size: {w:.3f}pt {h:.3f}pt; margin: 0; }} html, body {{ width: {w:.3f}pt; height: {h:.3f}pt; margin: 0; overflow: hidden; "
                    "print-color-adjust: exact; -webkit-print-color-adjust: exact; } .cvt-refs { display: none !important; } .cvt-start { position: absolute; }")
    elif kind == "cover":
        pic = first["pics"][0]
        img = E("img", src=pic.get("src") or pic.get(f"{{{XLINK}}}href") or "", alt="")
        for c in list(body):
            body.remove(c)
        body.text = None
        for a in list(body.attrib):
            del body.attrib[a]
        body.append(img)
        fix.text = (f"@page {{ size: {w:.3f}pt {h:.3f}pt; margin: 0; }} html, body {{ margin: 0 !important; padding: 0 !important; }} "
                    f"img {{ display: block; width: {w:.3f}pt; height: {h - 0.75:.3f}pt; object-fit: contain; }} .cvt-refs {{ display: none; }} .cvt-start {{ position: absolute; }}")
    else:
        fix.text = FIX_CSS % {"w": w, "h": h, "t": MARGIN_TOP, "b": MARGIN_BOTTOM, "x": MARGIN_X, "ih": h - MARGIN_TOP - MARGIN_BOTTOM - 24}
    head.append(fix)
    for el in list(root):
        if el is not body:
            root.remove(el)
    root.insert(0, head)
    lang = root.get("{http://www.w3.org/XML/1998/namespace}lang") or root.get("lang") or book.lang
    if lang:
        root.set("lang", lang)
        root.set("{http://www.w3.org/XML/1998/namespace}lang", lang)
    refs = {"cvt-root"}
    if not root.get("id"):
        root.set("id", "cvt-root")
    mark = root.get("id")
    refs = {mark}
    for n, p in enumerate(group["pages"]):
        for el in p["body"].iter():
            if local(el) != "a" or not el.get("href") and not el.get(f"{{{XLINK}}}href"):
                continue
            attr = "href" if el.get("href") else f"{{{XLINK}}}href"
            href = el.get(attr).strip()
            path, frag = resolve(p["path"], href)
            if path is None:
                if not re.match(r"(?i)(https?|mailto|tel|ftp):", href):
                    del el.attrib[attr]
                continue
            hit = where.get(path)
            if hit is None:
                del el.attrib[attr]
                continue
            goal = hit[3].get(frag, frag) if frag and frag in hit[2] else hit[1]
            if hit[0] == gi:
                el.set(attr, "#" + quote(goal))
            else:
                el.set(attr, f"{HOST}{hit[0]}/{quote(goal, safe='')}")
                wanted.setdefault(hit[0], set()).add(goal)
    for n, p in enumerate(group["pages"]):
        start = E("div", id=where[p["path"]][1], class_="cvt-start" + (" cvt-next" if n else ""))
        if n == 0:
            start.tail, body.text = body.text, None
            body.insert(0, start)
        else:
            start.tail = p["body"].text
            body.append(start)
            for c in list(p["body"]):
                body.append(c)
    return root, body, refs, mark, lang


class Chrome:
    def __init__(self, exe, profile):
        self.r_in, self.w_in = os.pipe()
        self.r_out, self.w_out = os.pipe()
        for fd in (self.r_in, self.w_out):
            os.set_inheritable(fd, True)
        args = [exe, "--headless=new", "--remote-debugging-pipe", f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                "--disable-gpu", "--disable-extensions", "--disable-sync", "--disable-background-networking", "--disable-component-update",
                "--disable-default-apps", "--mute-audio", "--use-mock-keychain", "--password-store=basic", "--allow-file-access-from-files",
                "--host-resolver-rules=MAP * ~NOTFOUND", "--hide-scrollbars", "about:blank"]
        self.log = open(Path(profile).parent / "chrome.log", "wb")
        self.p = subprocess.Popen(["/bin/sh", "-c", f'exec "$@" 3<&{self.r_in} 4>&{self.w_out}', "sh", *args], stdin=subprocess.DEVNULL,
                                  stdout=self.log, stderr=self.log, pass_fds=(self.r_in, self.w_out), start_new_session=True)
        os.close(self.r_in)
        os.close(self.w_out)
        self.ids, self.lock, self.wait, self.events, self.dead = count(1), threading.Lock(), {}, {}, False
        threading.Thread(target=self.pump, daemon=True).start()

    def pump(self):
        buf = bytearray()
        while True:
            try:
                data = os.read(self.r_out, 1 << 20)
            except OSError:
                data = b""
            if not data:
                break
            buf += data
            while True:
                i = buf.find(b"\0")
                if i < 0:
                    break
                msg = json.loads(bytes(buf[:i]))
                del buf[:i + 1]
                if "id" in msg:
                    slot = self.wait.pop(msg["id"], None)
                    if slot:
                        slot[1].append(msg)
                        slot[0].set()
                elif msg.get("method") == "Page.loadEventFired":
                    ev = self.events.get(msg.get("sessionId"))
                    if ev:
                        ev.set()
        self.dead = True
        for slot in list(self.wait.values()):
            slot[0].set()

    def call(self, method, params=None, session=None, timeout=120):
        if self.dead:
            raise ConvertError("the browser stopped unexpectedly")
        i = next(self.ids)
        slot = (threading.Event(), [])
        self.wait[i] = slot
        msg = {"id": i, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        data = json.dumps(msg).encode() + b"\0"
        with self.lock:
            view = memoryview(data)
            while view:
                view = view[os.write(self.w_in, view):]
        if not slot[0].wait(timeout):
            raise ConvertError("the browser did not respond in time")
        if not slot[1]:
            raise ConvertError("the browser stopped unexpectedly")
        if "error" in slot[1][0]:
            raise ConvertError("browser: " + slot[1][0]["error"].get("message", "unknown error"))
        return slot[1][0].get("result", {})

    def print_file(self, path, out, width, heavy):
        target_id = self.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        session = self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
        try:
            ev = self.events[session] = threading.Event()
            self.call("Page.enable", session=session)
            self.call("Emulation.setEmulatedMedia", {"media": "print"}, session)
            self.call("Emulation.setDeviceMetricsOverride", {"width": max(1, round(width / 0.75)), "height": 1000, "deviceScaleFactor": 1, "mobile": False}, session)
            self.call("Page.navigate", {"url": Path(path).as_uri()}, session)
            if not ev.wait(180):
                raise ConvertError("the browser could not load a chapter")
            self.call("Runtime.evaluate", {"expression": FIT_JS, "awaitPromise": True}, session, timeout=180)
            r = self.call("Page.printToPDF", {"printBackground": True, "preferCSSPageSize": True, "transferMode": "ReturnAsStream", "generateTaggedPDF": False,
                                             "displayHeaderFooter": False}, session, timeout=900)
            with open(out, "wb") as f:
                while True:
                    c = self.call("IO.read", {"handle": r["stream"], "size": 1 << 20}, session)
                    f.write(base64.b64decode(c["data"]) if c.get("base64Encoded") else c["data"].encode("latin-1"))
                    if c.get("eof"):
                        break
        finally:
            self.events.pop(session, None)
            try:
                self.call("Target.closeTarget", {"targetId": target_id}, timeout=20)
            except ConvertError:
                pass

    def close(self):
        try:
            self.call("Browser.close", timeout=5)
        except (ConvertError, OSError):
            pass
        try:
            self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        for fd in (self.w_in, self.r_out):
            try:
                os.close(fd)
            except OSError:
                pass
        self.log.close()


FIT_JS = """(async () => {
  await document.fonts.ready;
  await Promise.all([...document.images].map(i => i.complete ? 0 : new Promise(r => { i.onload = i.onerror = r; })));
  const wide = document.documentElement.clientWidth;
  const over = el => Math.max(el.scrollWidth, el.getBoundingClientRect().width);
  for (const el of document.body.querySelectorAll('*')) {
    if (el.getBoundingClientRect().width > wide + 1 && !el.closest('table, svg, math')) {
      el.style.setProperty('max-width', '100%', 'important');
      el.style.setProperty('min-width', '0', 'important');
    }
  }
  for (const el of document.querySelectorAll('table, math[display=block]')) {
    if (el.parentElement && el.parentElement.closest('table')) continue;
    const box = Math.min(wide, el.parentElement ? el.parentElement.clientWidth || wide : wide);
    let w = over(el);
    if (w <= box + 1) continue;
    let z = Math.max(0.6, box / w);
    el.style.zoom = z;
    if (el.getBoundingClientRect().width > box + 1) {
      for (const c of el.querySelectorAll('th, td')) c.style.overflowWrap = 'anywhere';
      for (let i = 0; i < 4 && el.getBoundingClientRect().width > box + 1; i++) {
        z *= Math.max(0.3, box / el.getBoundingClientRect().width) * 0.995;
        el.style.zoom = z;
      }
    }
  }
  return document.fonts.size;
})()"""


def epub_to_pdf(src, dst_dir, stem, force):
    exe = browser_path()
    if exe:
        try:
            return chrome_epub(src, dst_dir, stem, force, exe)
        except ConvertError as e:
            if "DRM" in str(e) or "EPUB" in str(e):
                raise
            progress_end()
            warn(f"{e}. Using the simpler MuPDF engine")
    dst, n = mupdf_epub(src, dst_dir, stem, force)
    return dst, f"{n} pages, MuPDF engine" + ("" if exe else ": install Google Chrome for better typesetting")


def chrome_epub(src, dst_dir, stem, force, exe):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from lxml import etree
    fz = load_fitz()
    workers = max(2, min(6, (os.cpu_count() or 4) - 2))
    with tempfile.TemporaryDirectory() as td:
        td = Path(td).resolve()
        root_dir = td / "book"
        root_dir.mkdir()
        progress("reading the book")
        book = read_book(src, root_dir)
        groups = build_groups(book, workers)
        where, starts = {}, count(1)
        for gi, g in enumerate(groups):
            for p in g["pages"]:
                where[p["path"]] = (gi, f"cvt-f{next(starts)}", p["ids"], p["alias"])
        wanted, built = {}, []
        for gi, g in enumerate(groups):
            built.append(write_group(gi, g, book, where, wanted, root_dir))
        toc = []
        for lvl, title, path, frag in book.toc:
            gi, start, ids, alias = where[path]
            goal = alias.get(frag, frag) if frag and frag in ids else start
            wanted.setdefault(gi, set()).add(goal)
            toc.append((lvl, title, gi, goal))
        if not toc and not book.fixed:
            auto = count(1)
            for gi, g in enumerate(groups):
                for el in built[gi][1].iter():
                    if local(el) in ("h1", "h2", "h3"):
                        t = re.sub(r"\s+", " ", "".join(el.itertext())).strip()
                        if t and len(t) < 300:
                            if not el.get("id"):
                                el.set("id", f"cvt-h{next(auto)}")
                            wanted.setdefault(gi, set()).add(el.get("id"))
                            toc.append((int(local(el)[1]), t, gi, el.get("id")))
        jobs = []
        for gi, (root, body, refs, mark, lang) in enumerate(built):
            div = etree.SubElement(body, f"{{{XHTML}}}div", {"class": "cvt-refs"})
            for goal in sorted(refs | wanted.get(gi, set())):
                a = etree.SubElement(div, f"{{{XHTML}}}a", {"href": "#" + quote(goal)})
                a.text = "."
            folder = root_dir / posixpath.dirname(groups[gi]["pages"][0]["path"])
            f = folder / f"cvt_group_{gi}.xhtml"
            f.write_bytes(b'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n' + etree.tostring(root, encoding="utf-8"))
            kind = groups[gi]["pages"][0]["kind"]
            width = groups[gi]["pages"][0]["view"][0] * 0.75 if kind == "fixed" else PAGE_W if kind == "cover" else PAGE_W - 2 * MARGIN_X
            jobs.append((gi, f, td / f"g{gi}.pdf", width, groups[gi]["size"]))
        chrome = Chrome(exe, td / "profile")
        try:
            with ThreadPoolExecutor(workers) as ex:
                futs = [ex.submit(chrome.print_file, f, out, width, size) for _, f, out, width, size in sorted(jobs, key=lambda j: -j[4])]
                try:
                    for k, fu in enumerate(as_completed(futs), 1):
                        fu.result()
                        progress(f"typesetting {k}/{len(futs)}")
                except BaseException:
                    for fu in futs:
                        fu.cancel()
                    raise
        finally:
            chrome.close()
        progress("assembling")
        pdf = fz.open()
        offsets, dests, raw_links = [], [], {}
        for gi, _, out, _, _ in jobs:
            part = fz.open(str(out))
            offsets.append(pdf.page_count)
            kind = groups[gi]["pages"][0]["kind"]
            names = part.resolve_names()
            top = MARGIN_TOP if kind == "text" else 0
            home = names.get(built[gi][3])
            shift = 0
            if home:
                shift = top - (part[home["page"]].rect.height - home["to"][1]) if home["page"] == 0 else 0
            keep = [i for i, page in enumerate(part) if page.get_bboxlog()] or [0]
            pos = [min(len(keep) - 1, sum(k < i for k in keep)) for i in range(part.page_count)] if len(keep) < part.page_count else list(range(part.page_count))
            found = {}
            for name, d in names.items():
                if d.get("page", -1) >= 0:
                    y = part[d["page"]].rect.height - d["to"][1] + shift
                    found[name] = found[unquote(name)] = (pos[d["page"]], max(0, y - 8) if keep[pos[d["page"]]] == d["page"] else 0)
            dests.append(found)
            for pno in keep:
                for ln in part[pno].get_links():
                    if isinstance(ln.get("page"), int) and 0 <= ln["page"] < len(pos):
                        ln["page"] = pos[ln["page"]]
                    raw_links.setdefault(offsets[gi] + pos[pno], []).append((gi, ln))
            if len(keep) < part.page_count:
                part.select(keep)
            pdf.insert_pdf(part, links=False, annots=False)
            part.close()
        if pdf.page_count == 0:
            raise ConvertError("the book is empty")

        def goal_at(gi, name):
            hit = dests[gi].get(name)
            return (offsets[gi] + hit[0], hit[1]) if hit else None

        links = {}
        for pno, items in raw_links.items():
            for gi, ln in items:
                uri = ln.get("uri") or ln.get("file") or ""
                if ln.get("nameddest"):
                    dest = goal_at(gi, unquote(ln["nameddest"])) or goal_at(gi, ln["nameddest"])
                elif uri.startswith(HOST):
                    g, _, name = uri[len(HOST):].partition("/")
                    dest = goal_at(int(g), unquote(name)) if g.isdigit() and int(g) < len(dests) else None
                elif re.match(r"(?i)(https?|mailto|tel|ftp):", uri):
                    dest = uri
                elif isinstance(ln.get("page"), int) and ln["page"] >= 0:
                    dest = (offsets[gi] + ln["page"], 0)
                else:
                    dest = None
                if dest:
                    links.setdefault(pno, []).append((ln["from"], dest))
        write_links(pdf, links)
        marks = []
        for lvl, title, gi, goal in toc:
            at = goal_at(gi, goal) or (offsets[gi], 0)
            marks.append((lvl, title, at[0] + 1, at[1]))
        level, out = 0, []
        for lvl, title, page, y in marks:
            level = max(1, min(lvl, level + 1))
            out.append([level, title, page, {"kind": fz.LINK_GOTO, "page": page - 1, "to": fz.Point(0, y), "zoom": 0}])
        if out:
            pdf.set_toc(out)
        if not book.fixed:
            for gi, g in enumerate(groups):
                if g["pages"][0]["kind"] != "text":
                    continue
                end = offsets[gi + 1] if gi + 1 < len(offsets) else pdf.page_count
                for pno in range(offsets[gi], end):
                    t = str(pno + 1)
                    page = pdf[pno]
                    page.insert_text((page.rect.width / 2 - fz.get_text_length(t, "helv", 8) / 2, page.rect.height - 24), t, fontname="helv", fontsize=8, color=(0.45, 0.45, 0.45))
        meta = {k: v for k, v in book.meta.items() if v}
        meta.setdefault("title", stem)
        meta.update(creator="convert", producer="Chromium, MuPDF")
        pdf.set_metadata(meta)
        if book.lang:
            pdf.set_language(book.lang)
        dst = target(dst_dir, stem, ".pdf", force)
        tmp = td / "out.pdf"
        n = pdf.page_count
        pdf.save(str(tmp), garbage=4, deflate=True, use_objstms=1)
        pdf.close()
        progress_end()
        place(tmp, dst)
    notes = [f"{n} pages"]
    if out:
        notes.append(f"bookmarks: {len(out)}")
    k = sum(len(v) for v in links.values())
    if k:
        notes.append(f"links: {k}")
    return dst, ", ".join(notes)


def mupdf_epub(src, dst_dir, stem, force):
    fz = load_fitz()
    fz.mupdf.fz_set_user_css("@page { margin: 36pt 34pt 40pt 34pt; } body { margin: 0; }")
    try:
        book = fz.open(str(src))
    except Exception as e:
        raise ConvertError(f"cannot open EPUB: {e}")
    if book.needs_pass:
        raise ConvertError("the EPUB is protected by DRM or a password")
    try:
        book.layout(width=420, height=595, fontsize=11)
        toc = book.get_toc()
        data = book.convert_to_pdf()
    except Exception as e:
        raise ConvertError(f"book layout failed: {e}")
    pdf = fz.open("pdf", data)
    if pdf.page_count == 0:
        raise ConvertError("the book is empty")
    toc = clean_toc(toc, pdf.page_count)
    if toc:
        try:
            pdf.set_toc(toc)
        except Exception:
            warn("could not transfer the table of contents")
    meta = {k: v for k, v in (book.metadata or {}).items() if v and k in ("title", "author", "subject", "keywords")}
    meta.setdefault("title", stem)
    meta["creator"] = "convert"
    meta["producer"] = "MuPDF"
    pdf.set_metadata(meta)
    dst = target(dst_dir, stem, ".pdf", force)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "out.pdf"
        pdf.save(str(tmp), garbage=3, deflate=True)
        place(tmp, dst)
    return dst, pdf.page_count
