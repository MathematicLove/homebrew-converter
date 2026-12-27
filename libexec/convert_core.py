import difflib
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from convlib import djvu, epub_pdf, pdf_epub, video
from convlib.common import (TTY, ConvertError, UsageError, color, info, load_fitz, open_pdf, place, run, show, sips, target, warn)

warnings.filterwarnings("ignore")

VERSION = "1.2.0"

IMG_IN = (".png", ".jpg", ".jpeg", ".heic", ".heif", ".webp", ".tif", ".tiff", ".gif", ".bmp")
WORD_IN = (".doc", ".docx", ".docm", ".rtf", ".odt")
PPT_IN = (".pptx", ".ppt", ".pptm")

MODES = {
    "heic-png": ("Images", "HEIC photo to PNG", (".heic", ".heif")),
    "heif-png": ("Images", "HEIF photo to PNG", (".heif", ".heic")),
    "heic-jpg": ("Images", "HEIC photo to JPG", (".heic", ".heif")),
    "png-heic": ("Images", "PNG to HEIC (smaller files)", (".png",)),
    "png-heif": ("Images", "PNG to HEIF (smaller files)", (".png",)),
    "jpg-heic": ("Images", "JPG to HEIC (smaller files)", (".jpg", ".jpeg")),
    "png-jpg": ("Images", "PNG to JPG (transparency becomes white)", (".png",)),
    "jpg-png": ("Images", "JPG to PNG", (".jpg", ".jpeg")),
    "webp-png": ("Images", "WebP to PNG", (".webp",)),
    "webp-jpg": ("Images", "WebP to JPG", (".webp",)),
    "img-pdf": ("Images", "several images into one PDF, one image per page", IMG_IN),
    "pdf-png": ("PDF", "PDF pages to a folder of PNG files [N pages]", (".pdf",)),
    "pdf-jpg": ("PDF", "PDF pages to a folder of JPG files [N pages]", (".pdf",)),
    "pdf-txt": ("PDF", "PDF to plain text", (".pdf",)),
    "pdf-word": ("PDF", "PDF to editable Word DOCX", (".pdf",)),
    "pdf-epub": ("PDF", "PDF to reflowable EPUB: chapters, code, tables, formulas, footnotes", (".pdf",)),
    "pdf-djvu": ("PDF", "PDF to compact DjVu with text layer and bookmarks", (".pdf",)),
    "epub-pdf": ("Books", "EPUB book to PDF with bookmarks and working links", (".epub",)),
    "djvu-pdf": ("Books", "DjVu to PDF with text layer and bookmarks", (".djvu", ".djv")),
    "word-pdf": ("Documents", "Word document to PDF", WORD_IN),
    "word-pages": ("Documents", "Word document to Pages", WORD_IN),
    "pages-pdf": ("Documents", "Pages document to PDF", (".pages",)),
    "pages-word": ("Documents", "Pages document to Word DOCX", (".pages",)),
    "numbers-xlsx": ("Spreadsheets", "Numbers to Excel XLSX", (".numbers",)),
    "numbers-pdf": ("Spreadsheets", "Numbers to PDF", (".numbers",)),
    "xlsx-numbers": ("Spreadsheets", "Excel or CSV to Numbers", (".xlsx", ".xls", ".csv")),
    "key-pdf": ("Presentations", "Keynote to PDF", (".key",)),
    "key-pptx": ("Presentations", "Keynote to PowerPoint", (".key",)),
    "pptx-key": ("Presentations", "PowerPoint to Keynote", PPT_IN),
    "pptx-pdf": ("Presentations", "PowerPoint to PDF", PPT_IN),
    "video-frame": ("Video", "any video to a folder of frames 00000000.png, 00000001.png ...", video.VIDEO_IN),
    "frame-video": ("Video", "folder of frames (or a list of images) to MP4", video.FRAME_IN),
    "video-mp4": ("Video", "any video to MP4", video.VIDEO_IN),
    "video-gif": ("Video", "any video to animated GIF", video.VIDEO_IN),
    "mp4-full_video": ("Video", "join several MP4 files (or a folder of them) into one video", (".mp4", ".m4v")),
    "video-full_video": ("Video", "the same for videos of any formats, also mixed", video.VIDEO_IN),
}

VIDEO_FORMATS = {
    "mov": ("MOV", (".mov", ".qt", ".m4v", ".mp4")),
    "m4v": ("M4V", (".m4v", ".mp4")),
    "mkv": ("MKV", (".mkv",)),
    "webm": ("WebM", (".webm",)),
    "avi": ("AVI", (".avi", ".divx")),
    "wmv": ("WMV", (".wmv", ".asf")),
    "flv": ("FLV", (".flv", ".f4v")),
    "mpg": ("MPEG", (".mpg", ".mpeg", ".m2v")),
    "ts": ("MPEG-TS", (".ts", ".m2ts", ".mts")),
    "mts": ("AVCHD camera MTS", (".mts", ".m2ts", ".ts")),
    "3gp": ("3GP", (".3gp", ".3g2")),
    "vob": ("DVD VOB", (".vob",)),
    "ogv": ("OGV", (".ogv", ".ogm")),
    "gif": ("animated GIF", (".gif",)),
}
for _k, (_n, _e) in VIDEO_FORMATS.items():
    MODES[f"{_k}-mp4"] = ("Video", f"{_n} to MP4", _e)
for _k, (_n, _e) in VIDEO_FORMATS.items():
    if _k in video.VIDEO_OUT:
        MODES[f"mp4-{_k}"] = ("Video", f"MP4 to {_n}", (".mp4", ".m4v"))
FRAME_FORMATS = {"mp4": ("MP4", (".mp4", ".m4v")), **VIDEO_FORMATS}
for _k, (_n, _e) in FRAME_FORMATS.items():
    MODES[f"{_k}-frames"] = ("Video to frames", f"{_n} to a folder of frames", _e)
for _k, (_n, _e) in FRAME_FORMATS.items():
    if _k in video.VIDEO_OUT:
        MODES[f"frames-{_k}"] = ("Frames to video", f"folder of frames (or a list of images) to {_n}", video.FRAME_IN)

PACKAGE_EXTS = (".key", ".pages", ".numbers")
PAGE_MODES = ("pdf-png", "pdf-jpg")
TO_FRAMES = ("video-frame", *(m for m in MODES if m.endswith("-frames")))
FROM_FRAMES = ("frame-video", *(m for m in MODES if m.startswith("frames-")))
JOIN_MODES = ("mp4-full_video", "video-full_video")
FPS_MODES = (*TO_FRAMES, *FROM_FRAMES, "video-gif", "mp4-gif")
ALIASES = {"video-frames": "video-frame", "frames-video": "frame-video"}
RENDER_DPI = 200
HELP = """convert {version} - file converter for macOS

Usage:
  convert <mode> <file> [file ...] [options]
  convert pdf-png <file.pdf> [N] [options]
  convert img-pdf <image> [image ...] [-o name] [options]
  convert mp4-frames <video> [--fps N] [--jpg]
  convert frames-mp4 <folder> [--fps N]
  convert mp4-full_video <video> <video> [video ...] [-o name]

Modes:
{modes}

Options:
  -d, --dir <folder>   where to save results (default: current folder)
  -o, --output <name>  output file name, when there is a single result
  -f, --force          overwrite existing files instead of adding _1, _2 ...
      --fps <n>        video to frames: take n frames per second instead of all
                       frames to video: playback speed (default: as in the source video, or 30)
                       video-gif, mp4-gif: frame rate of the GIF
      --jpg            video to frames: save JPG instead of lossless PNG
      --ocr            pdf-epub: recognise the text of scanned pages
  -h, --help           show this help
  -v, --version        show version
      --setup          reinstall Python dependencies

N (pdf-png and pdf-jpg only):
  how many pages to render, from 1 to the page count. Without N all pages
  are rendered. The result is a folder <name>_png or <name>_jpg.

Examples:
  convert heic-jpg IMG_0042.HEIC
  convert heic-png ~/Downloads/*.heic -d ~/Pictures/png
  convert png-heic screenshot.png
  convert img-pdf scan1.jpg scan2.jpg scan3.jpg -o passport
  convert pdf-png report.pdf 3
  convert pdf-txt paper.pdf
  convert pdf-epub book.pdf
  convert word-pdf "Contract.docx" -d ~/Documents
  convert numbers-xlsx budget.numbers
  convert key-pptx slides.key
  convert mov-mp4 screen_recording.mov
  convert mp4-gif clip.mp4 --fps 12
  convert mov-frames clip.mov
  convert mkv-frames clip.mkv --fps 1 --jpg
  convert frames-mp4 clip_frames
  convert mp4-full_video part1.mp4 part2.mp4 part3.mp4 -o movie
  convert djvu-pdf textbook.djvu

Engines:
  images            sips (built into macOS), img-pdf uses PyMuPDF
  pdf-png, pdf-jpg  PyMuPDF at {dpi} dpi
  pdf-txt           PyMuPDF text extraction in reading order
  pdf-word          pdf2docx: paragraphs, tables, images, fonts
  pdf-epub          layout model: paragraphs, headings, chapters from the PDF outline,
                    code, tables, formulas, footnotes; running headers removed
  epub-pdf          Google Chrome or another Chromium browser, otherwise MuPDF
  djvu-pdf          DjVuLibre: page layers are kept, black and white is lossless
  pdf-djvu          DjVuLibre: text and background are compressed separately
  word-pdf          Microsoft Word, then Pages, then LibreOffice
  pptx-pdf          Microsoft PowerPoint, then Keynote, then LibreOffice
  pages, numbers    Pages and Numbers
  key, pptx-key     Keynote
  video             ffmpeg, streams are copied without quality loss when possible
                    (mov-mp4 works without ffmpeg too: avconvert)

DjVu modes need: brew install djvulibre jbig2enc
Video modes need: brew install ffmpeg
"""


def print_help():
    width = max(len(m) for m in MODES)
    lines, group = [], None
    for m, (g, d, _) in MODES.items():
        if g != group:
            if group is not None:
                lines.append("")
            lines.append(f"  {g}:")
            group = g
        lines.append(f"    {m.ljust(width)}   {d}")
    print(HELP.format(version=VERSION, modes="\n".join(lines), dpi=RENDER_DPI))


def parse_args(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print_help()
        sys.exit(0)
    if argv[0] in ("-v", "--version"):
        print(f"convert {VERSION}")
        sys.exit(0)
    mode = argv[0].lower()
    mode = ALIASES.get(mode, mode)
    if mode not in MODES:
        close = difflib.get_close_matches(mode, MODES.keys(), n=1)
        hint = f" Did you mean: {close[0]}?" if close else ""
        raise UsageError(f"unknown mode '{argv[0]}'.{hint}")
    files, pages, out_dir, name, force = [], None, None, None, False
    extra = {"fps": None, "jpg": False, "ocr": False}
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print_help()
            sys.exit(0)
        if a in ("-d", "--dir", "-o", "--output"):
            if i + 1 >= len(argv) or not argv[i + 1]:
                raise UsageError(f"{a} needs a value")
            if a in ("-d", "--dir"):
                out_dir = argv[i + 1]
            else:
                name = argv[i + 1]
            i += 2
            continue
        if a == "--fps" or a.startswith("--fps="):
            value = a[6:] if "=" in a else argv[i + 1] if i + 1 < len(argv) else ""
            if mode not in FPS_MODES:
                raise UsageError("--fps is only allowed for video to frames, frames to video, video-gif and mp4-gif")
            extra["fps"] = video.frac(value.replace(",", "."))
            if extra["fps"] is None or extra["fps"] > 1000:
                raise UsageError("--fps needs a positive number, for example --fps 25")
            i += 1 if "=" in a else 2
            continue
        if a in ("--jpg", "--ocr"):
            if mode not in (TO_FRAMES if a == "--jpg" else ("pdf-epub",)):
                raise UsageError(f"{a} is only allowed for {'video to frames, for example mp4-frames' if a == '--jpg' else 'pdf-epub'}")
            extra[a[2:]] = True
            i += 1
            continue
        if a.startswith("--dir="):
            out_dir = a.split("=", 1)[1]
        elif a.startswith("--output="):
            name = a.split("=", 1)[1]
        elif a in ("-f", "--force"):
            force = True
        elif re.fullmatch(r"[+-]?\d+", a) and not Path(a).exists():
            if mode not in PAGE_MODES:
                raise UsageError("a page count is only allowed for pdf-png and pdf-jpg")
            if pages is not None:
                raise UsageError("the page count is given twice")
            pages = int(a)
            if pages < 1:
                raise UsageError("the page count must be at least 1")
        elif a.startswith("-") and not Path(a).exists():
            raise UsageError(f"unknown option '{a}'")
        else:
            files.append(a)
        i += 1
    if not files:
        raise UsageError(f"no input file given for mode {mode}")
    if name is not None:
        if mode not in ("img-pdf", *FROM_FRAMES, *JOIN_MODES) and len(files) > 1:
            raise UsageError("-o can only be used with a single input file (or when several files make one result)")
        name = Path(name).name
        for ext in (".pdf", ".png", ".jpg", ".heic", ".heif", ".txt", ".docx", ".epub", ".djvu", ".pages", ".xlsx", ".numbers", ".pptx", ".key",
                    *("." + x for x in video.VIDEO_OUT)):
            if name.lower().endswith(ext):
                name = name[: -len(ext)]
        if not name or name in (".", ".."):
            raise UsageError("invalid output name")
    return mode, files, pages, out_dir, name, force, extra


def prepare_out_dir(out_dir):
    if out_dir is None:
        return Path.cwd()
    p = Path(out_dir).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    if p.exists() and not p.is_dir():
        raise UsageError(f"'{out_dir}' exists and is not a folder")
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise UsageError(f"cannot create folder '{out_dir}': {e.strerror}")
    if not os.access(p, os.W_OK):
        raise UsageError(f"no write permission for folder '{out_dir}'")
    return p


def check_source(path, mode):
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    if not p.exists():
        raise ConvertError("file not found")
    exts = MODES[mode][2]
    if mode in (*FROM_FRAMES, *JOIN_MODES) and p.is_dir():
        return p.resolve()
    if p.suffix.lower() not in exts:
        hint = ". For other formats use video-full_video" if mode == "mp4-full_video" and p.suffix.lower() in video.VIDEO_IN else ""
        raise ConvertError(f"mode {mode} expects {' / '.join(exts)}, got '{p.suffix or 'no extension'}'{hint}")
    if p.is_dir() and p.suffix.lower() not in PACKAGE_EXTS:
        raise ConvertError("this is a folder, not a file")
    if not os.access(p, os.R_OK):
        raise ConvertError("no permission to read the file")
    return p.resolve()


def flatten_alpha(path):
    fz = load_fitz()
    pix = fz.Pixmap(str(path))
    if not pix.alpha:
        return path
    doc = fz.open()
    page = doc.new_page(width=pix.width, height=pix.height)
    page.draw_rect(page.rect, color=None, fill=(1, 1, 1))
    page.insert_image(page.rect, pixmap=pix)
    out = path.with_name(path.stem + "_flat.png")
    page.get_pixmap(alpha=False).save(str(out))
    return out


def image_convert(src, out_dir, stem, fmt, force):
    ext = {"jpeg": ".jpg", "png": ".png", "heic": ".heic", "heif": ".heif"}[fmt]
    quality = {"jpeg": 92, "heic": 85, "heif": 85}.get(fmt)
    dst = target(out_dir, stem, ext, force)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / f"out{ext}"
        source = src
        if fmt == "jpeg" and src.suffix.lower() == ".png":
            source = flatten_alpha(Path(shutil.copy2(src, Path(td) / "in.png")))
        sips(source, tmp, "heic" if fmt == "heif" else fmt, quality)
        return place(tmp, dst)


def images_to_pdf(srcs, out_dir, stem, force):
    fz = load_fitz()
    out = fz.open()
    a4w, a4h = 595.28, 841.89
    with tempfile.TemporaryDirectory() as td:
        for i, src in enumerate(srcs, 1):
            if TTY:
                print(f"\r  image {i}/{len(srcs)}", end="", flush=True)
            path = src
            if src.suffix.lower() in (".heic", ".heif", ".webp", ".gif", ".bmp", ".tif", ".tiff"):
                path = Path(td) / f"img{i}.jpg"
                sips(src, path, "jpeg", 92)
            try:
                pix = fz.Pixmap(str(path))
            except Exception as e:
                raise ConvertError(f"cannot read image {src.name}: {e}")
            w, h = (a4w, a4h) if pix.height >= pix.width else (a4h, a4w)
            page = out.new_page(width=w, height=h)
            scale = min(w / pix.width, h / pix.height)
            iw, ih = pix.width * scale, pix.height * scale
            rect = fz.Rect((w - iw) / 2, (h - ih) / 2, (w + iw) / 2, (h + ih) / 2)
            page.insert_image(rect, filename=str(path))
        if TTY:
            print("\r" + " " * 40 + "\r", end="", flush=True)
        out.set_metadata({"title": stem, "creator": "convert"})
        dst = target(out_dir, stem, ".pdf", force)
        tmp = Path(td) / "out.pdf"
        out.save(str(tmp), garbage=3, deflate=True)
        place(tmp, dst)
    return dst, len(srcs)


def pdf_to_images(src, out_dir, stem, ext, pages, force):
    fz = load_fitz()
    doc = open_pdf(src)
    total = doc.page_count
    if pages is not None and pages > total:
        raise ConvertError(f"the document has only {total} pages, {pages} requested. Use a number from 1 to {total}")
    n = total if pages is None else pages
    folder = target(out_dir, f"{stem}_{ext}", "", force)
    created = not folder.exists()
    folder.mkdir(parents=True, exist_ok=True)
    width = max(2, len(str(n)))
    zoom = RENDER_DPI / 72
    i = 0
    try:
        for i in range(n):
            if TTY:
                print(f"\r  page {i + 1}/{n}", end="", flush=True)
            pix = doc[i].get_pixmap(matrix=fz.Matrix(zoom, zoom), alpha=False)
            name = folder / f"{stem}_{str(i + 1).zfill(width)}.{ext}"
            if ext == "jpg":
                pix.save(str(name), jpg_quality=92)
            else:
                pix.save(str(name))
    except KeyboardInterrupt:
        raise
    except Exception as e:
        if created:
            shutil.rmtree(folder, ignore_errors=True)
        raise ConvertError(f"failed to render page {i + 1}: {e}")
    finally:
        if TTY:
            print("\r" + " " * 40 + "\r", end="", flush=True)
    return folder, n


def pdf_to_text(src, out_dir, stem, force):
    doc = open_pdf(src)
    parts = []
    for page in doc:
        parts.append(page.get_text("text", sort=True).strip())
    text = "\n\n".join(p for p in parts if p)
    if len(text) < 20 * doc.page_count:
        warn("the PDF has almost no text layer (looks scanned). OCR is needed to get the text")
    if not text:
        raise ConvertError("no text found in the PDF")
    dst = target(out_dir, stem, ".txt", force)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "out.txt"
        tmp.write_text(text + "\n", encoding="utf-8")
        place(tmp, dst)
    return dst, doc.page_count


def pdf_to_word(src, dst_dir, stem, force):
    doc = open_pdf(src)
    pages = doc.page_count
    text = sum(len(p.get_text("text").strip()) for p in doc)
    doc.close()
    if text < 20 * pages:
        warn("the PDF has almost no text layer (looks scanned). Pages will be images in Word, OCR is needed for text")
    try:
        from pdf2docx import Converter
    except ImportError:
        raise ConvertError("pdf2docx is not installed. Run: convert --setup")
    logging.disable(logging.CRITICAL)
    dst = target(dst_dir, stem, ".docx", force)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "out.docx"
        try:
            cv = Converter(str(src))
            cv.convert(str(tmp), multi_processing=False)
            cv.close()
        except Exception as e:
            raise ConvertError(f"pdf2docx: {e}")
        place(tmp, dst)
    return dst


def app_path(name):
    for base in (Path("/Applications"), Path.home() / "Applications", Path("/System/Applications")):
        p = base / f"{name}.app"
        if p.exists():
            return p
    return None


def soffice_path():
    p = shutil.which("soffice") or shutil.which("libreoffice")
    if p:
        return p
    p = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    return str(p) if p.exists() else None


def osa(script, *args):
    r = run(["osascript", "-e", script, *map(str, args)], timeout=900)
    if r.returncode != 0:
        msg = r.stderr.strip()
        if r.returncode < 0:
            raise ConvertError("osascript was interrupted")
        if "-1743" in msg or "Not authorized" in msg:
            raise ConvertError("no permission to control the app. Open System Settings -> Privacy & Security -> Automation and allow your terminal")
        if "-1712" in msg:
            raise ConvertError("the app did not respond in time (a dialog may be open in it)")
        if "-128" in msg:
            raise ConvertError("the operation was canceled in the app (a dialog may be open in it)")
        msg = re.sub(r"^\d+:\d+: execution error: ", "", msg)
        raise ConvertError(msg or "AppleScript error")
    return r.stdout.strip()


OSA_TEMPLATE = """on run argv
set inPath to item 1 of argv
set outPath to item 2 of argv
set fileName to item 3 of argv
set inFile to POSIX file inPath
set outFile to POSIX file outPath
set wasRunning to application "{app}" is running
if not wasRunning then
tell application "{app}" to launch
repeat 40 times
if application "{app}" is running then exit repeat
delay 0.25
end repeat
delay 1.5
end if
set d to missing value
try
tell application "{app}"
with timeout of 600 seconds
{body}
{close}
set d to missing value
end timeout
end tell
on error errMsg number errNum
if d is not missing value then
try
tell application "{app}" to {close}
end try
end if
my finish(wasRunning)
error errMsg number errNum
end try
my finish(wasRunning)
end run

on finish(wasRunning)
if not wasRunning then
try
tell application "{app}"
if (count of {docs}) is 0 then quit
end tell
end try
end if
end finish"""

IWORK_CLOSE = "close d saving no"

SCRIPTS = {
    "word-pdf": ("Microsoft Word", "documents", "close d saving no", """open inFile
try
set d to first document whose name is fileName
on error
set d to active document
end try
save as d file name outPath file format format PDF"""),
    "ppt-pdf": ("Microsoft PowerPoint", "presentations", "close d", """open inFile
set d to active presentation
save d in (outFile as text) as save as PDF"""),
    "pages-pdf": ("Pages", "documents", IWORK_CLOSE, """set d to open inFile
export d to outFile as PDF with properties {image quality:Best}"""),
    "pages-docx": ("Pages", "documents", IWORK_CLOSE, """set d to open inFile
export d to outFile as Microsoft Word"""),
    "pages-save": ("Pages", "documents", IWORK_CLOSE, """set d to open inFile
save d in outFile"""),
    "numbers-xlsx": ("Numbers", "documents", IWORK_CLOSE, """set d to open inFile
export d to outFile as Microsoft Excel"""),
    "numbers-pdf": ("Numbers", "documents", IWORK_CLOSE, """set d to open inFile
export d to outFile as PDF with properties {image quality:Best}"""),
    "numbers-save": ("Numbers", "documents", IWORK_CLOSE, """set d to open inFile
save d in outFile"""),
    "key-pdf": ("Keynote", "documents", IWORK_CLOSE, """set d to open inFile
export d to outFile as PDF with properties {PDF image quality:Best, skipped slides:false}"""),
    "key-pptx": ("Keynote", "documents", IWORK_CLOSE, """set d to open inFile
export d to outFile as Microsoft PowerPoint"""),
    "key-save": ("Keynote", "documents", IWORK_CLOSE, """set d to open inFile
save d in outFile"""),
}

CONTAINERS = {
    "Microsoft Word": "com.microsoft.Word",
    "Microsoft PowerPoint": "com.microsoft.Powerpoint",
    "Pages": "com.apple.iWork.Pages",
    "Numbers": "com.apple.iWork.Numbers",
    "Keynote": "com.apple.iWork.Keynote",
}


def via_app(kind, src, out_ext):
    app, docs, close, body = SCRIPTS[kind]
    if not app_path(app):
        raise ConvertError(f"{app} is not installed")
    work = None
    base = Path.home() / "Library/Containers" / CONTAINERS[app] / "Data/tmp"
    try:
        if base.parent.exists():
            work = base / f"convert_{uuid.uuid4().hex[:10]}"
            work.mkdir(parents=True, exist_ok=True)
    except OSError:
        work = None
    if work is None:
        work = Path(tempfile.mkdtemp(prefix="convert_"))
    inp = work / src.name
    try:
        if src.is_dir():
            shutil.copytree(src, inp)
        else:
            shutil.copy2(src, inp)
    except OSError as e:
        shutil.rmtree(work, ignore_errors=True)
        raise ConvertError(f"cannot prepare the file: {e.strerror}")
    out = work / f"{src.stem}{out_ext}"
    script = OSA_TEMPLATE.replace("{app}", app).replace("{docs}", docs).replace("{close}", close).replace("{body}", body)
    return work, inp, out, script


def convert_with_app(kind, src, dst):
    work, inp, out, script = via_app(kind, src, dst.suffix)
    try:
        try:
            osa(script, inp, out, inp.name)
        except ConvertError as e:
            if "-609" not in str(e):
                raise
            time.sleep(2)
            osa(script, inp, out, inp.name)
        if not out.exists():
            raise ConvertError(f"{SCRIPTS[kind][0]} did not create the file")
        place(out, dst)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return dst


def convert_with_soffice(src, dst):
    exe = soffice_path()
    if not exe:
        raise ConvertError("LibreOffice is not installed")
    with tempfile.TemporaryDirectory() as td:
        r = run([exe, "--headless", "--norestore", "--convert-to", "pdf", "--outdir", td, str(src)])
        tmp = Path(td) / f"{src.stem}.pdf"
        if r.returncode != 0 or not tmp.exists():
            raise ConvertError("LibreOffice could not convert the file")
        place(tmp, dst)
    return dst


def chain(src, dst, steps):
    errors = []
    for name, fn in steps:
        try:
            fn(src, dst)
            return dst, name
        except ConvertError as e:
            errors.append(f"{name}: {e}")
    raise ConvertError("no app could convert the file:\n    " + "\n    ".join(errors))


APP_MODES = {
    "word-pages": ("pages-save", ".pages"),
    "pages-pdf": ("pages-pdf", ".pdf"),
    "pages-word": ("pages-docx", ".docx"),
    "numbers-xlsx": ("numbers-xlsx", ".xlsx"),
    "numbers-pdf": ("numbers-pdf", ".pdf"),
    "xlsx-numbers": ("numbers-save", ".numbers"),
    "key-pdf": ("key-pdf", ".pdf"),
    "key-pptx": ("key-pptx", ".pptx"),
    "pptx-key": ("key-save", ".key"),
}

SIPS_MODES = {
    "heif-png": "png", "png-heif": "heif", "heic-png": "png", "heic-jpg": "jpeg", "png-heic": "heic", "jpg-heic": "heic",
    "png-jpg": "jpeg", "jpg-png": "png", "webp-png": "png", "webp-jpg": "jpeg",
}


def avconvert(src, dst):
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "out.mp4"
        r = run(["avconvert", "--preset", "PresetHighestQuality", "--source", str(src), "--output", str(tmp)], timeout=7200)
        if r.returncode != 0 or not tmp.exists():
            msg = (r.stderr or r.stdout).strip().splitlines()
            raise ConvertError("avconvert could not convert the video" + (f": {msg[-1]}" if msg else ""))
        return place(tmp, dst)


def convert_movie(mode, src, out_dir, stem, force, fps):
    fmt = mode.split("-")[1]
    if mode in ("mov-mp4", "m4v-mp4"):
        try:
            video.need_tool("ffmpeg", "ffmpeg")
        except ConvertError:
            return avconvert(src, target(out_dir, stem, ".mp4", force))
    dst, how = video.convert_video(src, out_dir, stem, fmt, force, fps)
    return f"{show(dst)} ({how})"


def convert_frames(mode, srcs, out_dir, stem, force, fps):
    files = []
    for s in srcs:
        files += video.list_frames(s) if s.is_dir() else [s]
    fmt = "mp4" if mode == "frame-video" else mode.split("-")[1]
    dst, n, rate, known = video.frames_to_video(files, out_dir, stem, force, fps, fmt)
    return f"{show(dst)} ({n} frames, {video.fmt_rate(rate)} fps{'' if known else ', change it with --fps'})"


def join_movies(mode, srcs, out_dir, stem, force):
    files = []
    for s in srcs:
        files += [p.resolve() for p in video.list_videos(s, MODES[mode][2])] if s.is_dir() else [s]
    if len(files) > 2 and all(p.parent == files[0].parent for p in files) and [p.name for p in files] == sorted(p.name for p in files):
        files.sort(key=video.natural_key)
    for i, p in enumerate(files, 1):
        info(f"  {i}. {show(p)}")
    dst, length, how = video.join_videos(files, out_dir, stem, force)
    length = round(length)
    clock = f"{length // 3600}:{length // 60 % 60:02d}:{length % 60:02d}" if length >= 3600 else f"{length // 60}:{length % 60:02d}"
    return f"{show(dst)} ({len(files)} videos, {clock}, {how})"


def convert_one(mode, src, out_dir, stem, pages, force, extra):
    if mode in SIPS_MODES:
        return image_convert(src, out_dir, stem, SIPS_MODES[mode], force)
    if mode in PAGE_MODES:
        folder, n = pdf_to_images(src, out_dir, stem, mode.split("-")[1], pages, force)
        return f"{show(folder)}/ ({n} pages)"
    if mode == "pdf-txt":
        dst, n = pdf_to_text(src, out_dir, stem, force)
        return f"{show(dst)} ({n} pages)"
    if mode == "epub-pdf":
        dst, note = epub_pdf.epub_to_pdf(src, out_dir, stem, force)
        return f"{show(dst)} ({note})"
    if mode in ("djvu-pdf", "pdf-djvu"):
        dst, note = (djvu.djvu_to_pdf if mode == "djvu-pdf" else djvu.pdf_to_djvu)(src, out_dir, stem, force)
        return f"{show(dst)} ({note})"
    if mode == "pdf-epub":
        dst, note = pdf_epub.pdf_to_epub(src, out_dir, stem, force, extra["ocr"])
        return f"{show(dst)} ({note})"
    if mode == "pdf-word":
        return pdf_to_word(src, out_dir, stem, force)
    if mode in TO_FRAMES:
        folder, n, rate = video.video_to_frames(src, out_dir, stem, force, extra["fps"], "jpg" if extra["jpg"] else "png")
        return f"{show(folder)}/ ({n} frames" + (f", {video.fmt_rate(rate)} fps)" if rate else ")")
    if mode in FROM_FRAMES:
        return convert_frames(mode, [src], out_dir, stem, force, extra["fps"])
    if MODES[mode][0] == "Video":
        return convert_movie(mode, src, out_dir, stem, force, extra["fps"])
    if mode == "word-pdf":
        dst, via = chain(src, target(out_dir, stem, ".pdf", force), [
            ("Microsoft Word", lambda s, d: convert_with_app("word-pdf", s, d)),
            ("Pages", lambda s, d: convert_with_app("pages-pdf", s, d)),
            ("LibreOffice", convert_with_soffice),
        ])
        return f"{show(dst)} (via {via})"
    if mode == "pptx-pdf":
        dst, via = chain(src, target(out_dir, stem, ".pdf", force), [
            ("Microsoft PowerPoint", lambda s, d: convert_with_app("ppt-pdf", s, d)),
            ("Keynote", lambda s, d: convert_with_app("key-pdf", s, d)),
            ("LibreOffice", convert_with_soffice),
        ])
        return f"{show(dst)} (via {via})"
    if mode in APP_MODES:
        kind, ext = APP_MODES[mode]
        return convert_with_app(kind, src, target(out_dir, stem, ext, force))
    raise ConvertError(f"mode {mode} is not implemented")


def fail(label, e):
    print(color(f"  error ({label}): ", "31") + str(e), file=sys.stderr)


def main(argv):
    try:
        mode, files, pages, out_dir, name, force, extra = parse_args(argv)
        out = prepare_out_dir(out_dir)
    except UsageError as e:
        print(color("Error: ", "31") + str(e), file=sys.stderr)
        print("Help: convert -h", file=sys.stderr)
        return 2
    joint = mode in ("img-pdf", *JOIN_MODES) or mode in FROM_FRAMES and any(not Path(f).expanduser().is_dir() for f in files)
    if joint:
        srcs, bad = [], 0
        for f in files:
            try:
                srcs.append(check_source(f, mode))
            except ConvertError as e:
                fail(f, e)
                bad += 1
        if not srcs or bad and mode in JOIN_MODES:
            return 1
        stem = name or ("full_video" if mode in JOIN_MODES else srcs[0].stem if len(srcs) == 1 else f"{srcs[0].stem}_combined")
        try:
            info(f"{mode.split('-')[0]} -> full_video ..." if mode in JOIN_MODES else f"{len(srcs)} image(s) -> {mode.split('-')[1]} ...")
            if mode in JOIN_MODES:
                res = join_movies(mode, srcs, out, stem, force)
            elif mode in FROM_FRAMES:
                res = convert_frames(mode, srcs, out, stem, force, extra["fps"])
            else:
                dst, n = images_to_pdf(srcs, out, stem, force)
                res = f"{show(dst)} ({n} pages)"
            info(color("  done: ", "32") + res)
        except ConvertError as e:
            fail(mode, e)
            return 1
        except KeyboardInterrupt:
            print("\nInterrupted", file=sys.stderr)
            return 130
        return 0 if bad == 0 else 1
    ok, failed = 0, 0
    total = len(files)
    for i, f in enumerate(files, 1):
        prefix = f"[{i}/{total}] " if total > 1 else ""
        try:
            src = check_source(f, mode)
            info(f"{prefix}{show(src)} -> {mode.split('-')[1]} ...")
            res = convert_one(mode, src, out, name or (src.name if src.is_dir() and mode in FROM_FRAMES else src.stem), pages, force, extra)
            info(color("  done: ", "32") + (res if isinstance(res, str) else show(res)))
            ok += 1
        except ConvertError as e:
            fail(f, e)
            failed += 1
        except KeyboardInterrupt:
            print("\nInterrupted", file=sys.stderr)
            return 130
        except Exception as e:
            fail(f, f"unexpected {type(e).__name__}: {e}")
            failed += 1
    if total > 1:
        info(f"Total: {ok} converted, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
