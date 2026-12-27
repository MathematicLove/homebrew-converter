import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from threading import Lock

from .common import (ConvertError, human_size, last_line, natural_key, need_tool, place, progress,
                     progress_end, run, sips, target, warn)

VIDEO_IN = (".mp4", ".m4v", ".mov", ".qt", ".mkv", ".webm", ".avi", ".divx", ".wmv", ".asf", ".flv", ".f4v",
            ".mpg", ".mpeg", ".m2v", ".vob", ".ts", ".mts", ".m2ts", ".3gp", ".3g2", ".ogv", ".ogm",
            ".mxf", ".dv", ".rm", ".rmvb", ".gif")
FRAME_IN = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif")
SIDECAR = ".convert.json"
WORKERS = max(2, (os.cpu_count() or 4) - 1)
FRAME_RE = re.compile(r"\d{8}\.(png|jpg)")
HDR = ("smpte2084", "arib-std-b67")
BT709 = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]

MP4_AUDIO = ("aac", "mp3", "ac3", "eac3", "alac")
COPY = {
    "mp4": (("h264", "hevc", "av1"), MP4_AUDIO),
    "m4v": (("h264", "hevc"), MP4_AUDIO),
    "mov": (("h264", "hevc", "prores", "mjpeg"), MP4_AUDIO + ("pcm_s16le", "pcm_s24le")),
    "mkv": (None, None),
    "webm": (("vp8", "vp9", "av1"), ("opus", "vorbis")),
    "avi": (("mpeg4", "mjpeg"), ("mp3", "ac3")),
    "wmv": (("wmv1", "wmv2", "wmv3", "vc1"), ("wmav1", "wmav2", "wmapro")),
    "flv": (("h264",), ("aac", "mp3")),
    "mpg": (("mpeg1video", "mpeg2video"), ("mp2", "ac3")),
    "vob": (("mpeg2video",), ("mp2", "ac3")),
    "ts": (("h264", "hevc", "mpeg2video"), ("aac", "mp3", "mp2", "ac3", "eac3")),
    "mts": (("h264",), ("ac3",)),
    "3gp": (("h264",), ("aac",)),
}
AUDIO = {
    "webm": ["-c:a", "libopus", "-b:a", "128k", "-ac", "2"],
    "avi": ["-c:a", "libmp3lame", "-b:a", "192k", "-ac", "2"],
    "wmv": ["-c:a", "wmav2", "-b:a", "192k", "-ac", "2"],
    "mpg": ["-c:a", "mp2", "-b:a", "256k", "-ac", "2", "-ar", "48000"],
    "vob": ["-c:a", "ac3", "-b:a", "384k", "-ar", "48000"],
    "mts": ["-c:a", "ac3", "-b:a", "384k", "-ar", "48000"],
}
MUXER = {"mp4": "mp4", "m4v": "mp4", "mov": "mov", "mkv": "matroska", "webm": "webm", "avi": "avi", "wmv": "asf",
         "flv": "flv", "mpg": "mpeg", "vob": "vob", "ts": "mpegts", "mts": "mpegts", "3gp": "3gp", "gif": "gif"}
VIDEO_OUT = tuple(MUXER)
MPEG_RATES = [Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30),
              Fraction(50), Fraction(60000, 1001), Fraction(60)]
RATES = MPEG_RATES + [Fraction(10), Fraction(12), Fraction(15), Fraction(20), Fraction(48), Fraction(100), Fraction(120000, 1001),
                      Fraction(120), Fraction(240000, 1001), Fraction(240)]
SD_FORMATS = ("avi", "wmv", "mpg", "vob")
TEXT_SUBS = ("subrip", "ass", "ssa", "webvtt", "mov_text", "text")


def frac(text):
    try:
        f = Fraction(text)
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def probe(src):
    exe = need_tool("ffprobe", "ffmpeg")
    r = run([exe, "-v", "error", "-show_streams", "-show_format", "-show_data_hash", "md5", "-of", "json", "--", str(src)], timeout=120)
    try:
        data = json.loads(r.stdout)
    except ValueError:
        data = {}
    streams = data.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    if not video:
        raise ConvertError("no video stream found" if streams else "cannot read the video: " + last_line(r.stderr, "unknown format"))
    v = video[0]
    dur = v.get("duration") or (data.get("format") or {}).get("duration")
    try:
        dur = float(dur)
    except (TypeError, ValueError):
        dur = None
    try:
        length = max(float((data.get("format") or {}).get("duration")), dur or 0)
    except (TypeError, ValueError):
        length = dur
    rate = frac(v.get("avg_frame_rate")) or frac(v.get("r_frame_rate"))
    if rate and rate > 480:
        rate = None
    return {
        "v": v,
        "audio": [s for s in streams if s.get("codec_type") == "audio" and s.get("codec_name")],
        "subs": [s for s in streams if s.get("codec_type") == "subtitle"],
        "duration": dur,
        "length": length,
        "start": float((data.get("format") or {}).get("start_time") or 0),
        "container": (data.get("format") or {}).get("format_name", "").split(",")[0],
        "rate": rate,
    }


def ffmpeg(args, meta, label, on_frame=None, procs=None):
    exe = need_tool("ffmpeg", "ffmpeg")
    frame = "0"
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as err:
        p = subprocess.Popen([exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-progress", "pipe:1", "-nostats", *args],
                             stdout=subprocess.PIPE, stderr=err, text=True)
        if procs is not None:
            procs.append(p)
        try:
            for line in p.stdout:
                k, _, val = line.strip().partition("=")
                if k == "frame":
                    frame = val
                    if on_frame and val.strip().isdigit():
                        on_frame(int(val))
                elif on_frame:
                    continue
                elif k == "out_time_us" and val.lstrip("-").isdigit():
                    d = meta.get("duration") if meta else None
                    pct = f"{min(100, max(0, int(val)) / 1e4 / d):.0f}%" if d else ""
                    progress(f"{label} {pct} (frame {frame.strip()})")
            code = p.wait()
        except BaseException:
            p.kill()
            p.wait()
            raise
        finally:
            if not on_frame:
                progress_end()
        if code != 0:
            err.seek(0)
            lines = [x.strip() for x in err.read().splitlines() if x.strip()]
            raise ConvertError("ffmpeg: " + (lines[-1] if lines else f"exit code {code}"))


def in_parallel(jobs, total, label):
    done, procs, lock = [0] * len(jobs), [], Lock()

    def one(i):
        def tick(n):
            with lock:
                done[i] = n
                progress(f"{label} {min(100, 100 * sum(done) / max(total, 1)):.0f}% (frame {sum(done)})")
        ffmpeg(jobs[i], None, label, tick, procs)

    pool = ThreadPoolExecutor(WORKERS)
    try:
        for f in [pool.submit(one, i) for i in range(len(jobs))]:
            f.result()
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        for p in procs:
            if p.poll() is None:
                p.kill()
        raise
    finally:
        pool.shutdown(wait=True)
        progress_end()


def frame_times(src, meta):
    exe = need_tool("ffprobe", "ffmpeg")
    r = run([exe, "-v", "error", "-select_streams", str(meta["v"]["index"]), "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(src)], timeout=1800)
    times = []
    for line in r.stdout.splitlines():
        at, _, flags = line.strip().partition(",")
        if "D" in flags:
            continue
        try:
            times.append(float(at))
        except ValueError:
            return []
    times.sort()
    return times if r.returncode == 0 and all(b - a > 1e-4 for a, b in zip(times, times[1:])) else []


def extract_parallel(src, meta, ext, part):
    v = meta["v"]
    if meta["container"] not in ("mov", "matroska") or interlaced(v):
        return 0
    times = frame_times(src, meta)
    count = min(WORKERS * 2, len(times) // 24)
    if count < 2:
        return 0
    cuts = [len(times) * i // count for i in range(count + 1)]
    edges = [None] + [(times[c - 1] + times[c]) / 2 - meta["start"] for c in cuts[1:-1]] + [None]
    jobs, folders = [], []
    for i in range(count):
        folder = part / f"part{i:03d}"
        folder.mkdir()
        folders.append(folder)
        seek = ["-ss", f"{edges[i]:.6f}"] if edges[i] is not None else []
        stop = f"trim=end={edges[i + 1] - (edges[i] or 0):.6f}," if edges[i + 1] is not None else ""
        jobs.append(["-threads", "1", "-filter_threads", "1", *seek, "-i", str(src), "-map", f"0:{v['index']}", "-vf", stop + frame_filters(v, ext, None),
                     "-fps_mode", "passthrough", *frame_codec(ext), "-threads", "1", "-start_number", "0", "-f", "image2",
                     str(folder).replace("%", "%%") + f"/%08d.{ext}"])
    try:
        in_parallel(jobs, len(times), "extracting")
        if any(sum(1 for _ in os.scandir(f)) != cuts[i + 1] - cuts[i] for i, f in enumerate(folders)):
            return 0
        for i, f in enumerate(folders):
            for n in range(cuts[i + 1] - cuts[i]):
                os.rename(f / f"{n:08d}.{ext}", part / f"{cuts[i] + n:08d}.{ext}")
        return len(times)
    except ConvertError:
        return 0
    finally:
        for f in folders:
            shutil.rmtree(f, ignore_errors=True)


def source_matrix(v):
    if v.get("color_space") in (None, "unknown", "reserved") and "yuv" in v.get("pix_fmt", ""):
        return "in_color_matrix=" + ("bt709" if int(v.get("height") or 0) >= 720 else "bt601") + ":"
    return ""


def sdr(v):
    if v.get("color_transfer") in HDR:
        return ["scale=out_primaries=bt709:out_transfer=bt709:out_color_matrix=bt709:intent=perceptual"]
    return []


def interlaced(v):
    return v.get("field_order") in ("tt", "bb", "tb", "bt")


def frame_filters(v, ext, fps):
    f = []
    if interlaced(v):
        f.append("bwdif=mode=send_frame:deint=interlaced")
    if fps:
        f.append(f"fps={fps}")
    f += sdr(v)
    flags = "flags=bicubic+accurate_rnd+full_chroma_int"
    src = "" if v.get("color_transfer") in HDR else source_matrix(v)
    if ext == "jpg":
        f.append(f"scale={src}out_color_matrix=bt601:out_range=full:{flags},format=yuvj420p")
    else:
        alpha = "a" in v.get("pix_fmt", "").replace("gray", "") and v.get("codec_name") in ("gif", "png", "prores", "vp9", "webp")
        f.append(f"scale={src}{flags},format={'rgba' if alpha else 'rgb24'}")
    return ",".join(f)


def frame_codec(ext):
    return ["-enc_time_base", "1:90000", *(["-c:v", "mjpeg", "-q:v", "2"] if ext == "jpg" else ["-c:v", "png", "-compression_level", "1"])]


def check_space(src, meta, ext, fps, out_dir, td):
    v, dur = meta["v"], meta["duration"]
    rate = Fraction(fps) if fps else meta["rate"]
    total = None if fps else (int(v["nb_frames"]) if str(v.get("nb_frames", "")).isdigit() else None)
    if total is None and dur and rate:
        total = int(dur * rate) + 1
    if not total or not dur:
        return
    sizes = []
    for i, at in enumerate((0.1, 0.5, 0.9)):
        p = Path(td) / f"probe{i}.{ext}"
        try:
            ffmpeg(["-ss", f"{dur * at:.3f}", "-i", str(src), "-map", f"0:{v['index']}", "-frames:v", "1", "-update", "1",
                    "-vf", frame_filters(v, ext, None), *frame_codec(ext), str(p)], None, "checking")
        except ConvertError:
            continue
        if p.exists() and p.stat().st_size:
            sizes.append(p.stat().st_size)
    if not sizes:
        return
    need = total * sum(sizes) / len(sizes)
    free = shutil.disk_usage(out_dir).free
    if need > free - 1024 ** 3:
        tips = "--fps 1 takes one frame per second"
        if ext == "png":
            tips = "--jpg makes files several times smaller, " + tips
        raise ConvertError(f"about {total} frames need {human_size(need)}, only {human_size(free)} is free. {tips}")


def video_to_frames(src, out_dir, stem, force, fps=None, ext="png"):
    meta = probe(src)
    v = meta["v"]
    folder = target(out_dir, f"{stem}_frames", "", force)
    part = out_dir / f".{folder.name}.{uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory() as td:
        check_space(src, meta, ext, fps, out_dir, td)
    part.mkdir()
    try:
        if fps or not extract_parallel(src, meta, ext, part):
            args = ["-i", str(src), "-map", f"0:{v['index']}", "-vf", frame_filters(v, ext, fps)]
            args += ["-fps_mode", "passthrough", *frame_codec(ext), "-start_number", "0", "-f", "image2", str(part).replace("%", "%%") + f"/%08d.{ext}"]
            ffmpeg(args, meta, "extracting")
        n = sum(1 for x in os.scandir(part) if FRAME_RE.fullmatch(x.name))
        if not n:
            raise ConvertError("no frames could be decoded")
        rate = fps or meta["rate"]
        if not fps and meta["duration"] and n > 1 and (not rate or abs(n - meta["duration"] * float(rate)) > max(3, 0.02 * n)):
            rate = Fraction(n / meta["duration"]).limit_denominator(1001)
        if rate:
            (part / SIDECAR).write_text(json.dumps({"fps": str(rate), "frames": n, "source": src.name}, ensure_ascii=False) + "\n", encoding="utf-8")
        if folder.is_dir():
            for x in list(folder.iterdir()):
                if FRAME_RE.fullmatch(x.name) or x.name == SIDECAR:
                    x.unlink()
            for x in list(part.iterdir()):
                x.replace(folder / x.name)
            part.rmdir()
        else:
            if folder.exists():
                folder.unlink()
            part.rename(folder)
    finally:
        shutil.rmtree(part, ignore_errors=True)
    return folder, n, rate


def list_frames(folder):
    files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in FRAME_IN]
    if not files:
        raise ConvertError("no images found in the folder")
    return sorted(files, key=natural_key)


def frames_to_video(files, out_dir, stem, force, fps=None, fmt="mp4"):
    note = {}
    try:
        note = json.loads((files[0].parent / SIDECAR).read_text(encoding="utf-8"))
        fps = fps or frac(note.get("fps"))
    except (OSError, ValueError, AttributeError):
        note = {}
    known = fps is not None
    fps = fps or Fraction(30)
    dst = target(out_dir, stem, "." + fmt, force)
    with tempfile.TemporaryDirectory() as td:
        seq = Path(td) / "seq"
        seq.mkdir()
        kinds = Counter(p.suffix.lower().replace("jpeg", "jpg") for p in files)
        same = len(kinds) == 1 and next(iter(kinds)) in (".png", ".jpg", ".bmp", ".webp", ".tif", ".tiff")
        ext = next(iter(kinds)) if same else ".png"
        for i, p in enumerate(files):
            link = seq / f"{i:08d}{ext}"
            if p.suffix.lower().replace("jpeg", "jpg") == ext:
                link.symlink_to(p.resolve())
            else:
                progress(f"reading image {i + 1}/{len(files)}")
                sips(p, link, "png")
        progress_end()
        pattern = str(seq).replace("%", "%%") + f"/%08d{ext}"
        first = probe(seq / f"{0:08d}{ext}")["v"]
        w, h = int(first["width"]), int(first["height"])
        tmp = Path(td) / f"out.{fmt}"
        source = ["-framerate", str(fps), "-start_number", "0", "-i", pattern]
        meta = {"duration": len(files) / float(fps)}
        fit = "force_original_aspect_ratio=decrease:force_divisible_by=1:flags=lanczos+accurate_rnd+full_chroma_int"
        if fmt == "gif":
            if w > 640 and not str(note.get("source", "")).lower().endswith(".gif"):
                w, h = 640, max(1, round(h * 640 / w))
            chain = f"[0:v]scale={w}:{h}:{fit},format=rgba,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black@0,setsar=1"
            if fps > 50:
                chain += ",fps=50"
            ffmpeg([*source, "-filter_complex", chain + ",split[a][b];[a]palettegen=reserve_transparent=1[p];"
                    "[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle:alpha_threshold=128[o]",
                    "-map", "[o]", "-loop", "0", "-f", "gif", str(tmp)], meta, "encoding")
            return place(tmp, dst), len(files), fps, known
        w, h = w + w % 2, h + h % 2
        matrix = "bt601" if fmt in SD_FORMATS and h < 720 else "bt709"
        vf = (f"scale={w}:{h}:{fit},pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
              f"scale=out_color_matrix={matrix}:out_range=tv,format=yuv420p")
        codec = codec_args(fmt, fps, 16)
        if max(w, h) > 4096 and fmt in ("mp4", "m4v", "mov", "mkv"):
            codec = ["-c:v", "libx265", "-preset", "medium", "-crf", "18", "-tag:v", "hvc1", "-x265-params", "log-level=error", *BT709]
        ffmpeg([*source, "-vf", vf, *codec, *mux_args(fmt), str(tmp)], meta, "encoding")
        place(tmp, dst)
    return dst, len(files), fps, known


def fmt_rate(r):
    return f"{float(r):.3f}".rstrip("0").rstrip(".")


def can_copy_video(v, fmt):
    allowed = COPY[fmt][0]
    codec = v.get("codec_name")
    if allowed is None:
        return codec not in ("gif", "rv10", "rv20", "rv30", "rv40", "wmv1", "wmv2")
    if codec not in allowed:
        return False
    if codec == "h264" and fmt != "mkv":
        return v.get("pix_fmt") in ("yuv420p", "yuvj420p")
    if codec == "hevc":
        return v.get("pix_fmt") in ("yuv420p", "yuvj420p", "yuv420p10le")
    return True


def codec_args(fmt, rate, crf=18):
    if fmt == "webm":
        return ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-row-mt", "1", "-deadline", "good", "-cpu-used", "4", *BT709]
    if fmt == "avi":
        return ["-c:v", "mpeg4", "-vtag", "XVID", "-q:v", "3", "-bf", "0"]
    if fmt == "wmv":
        return ["-c:v", "wmv2", "-q:v", "3"]
    if fmt in ("mpg", "vob"):
        r = min(MPEG_RATES, key=lambda x: abs(float(x) - float(rate or 25)))
        return ["-c:v", "mpeg2video", "-q:v", "3", "-r", str(r), "-maxrate", "40M", "-bufsize", "8M"]
    args = ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf), *BT709]
    if fmt == "mts":
        args += ["-g", "48", "-bf", "2"]
    if fmt == "3gp":
        args += ["-profile:v", "main"]
    return args


def mux_args(fmt, copied=False):
    mux = ["-f", MUXER[fmt]]
    if fmt in ("mp4", "m4v", "mov", "3gp"):
        mux += ["-movflags", "+faststart"]
    if fmt == "mts":
        mux += ["-mpegts_m2ts_mode", "1"]
    if fmt == "mpg" and not copied:
        mux += ["-muxrate", "0"]
    return mux


def video_encode_args(v, fmt, rate):
    chain = ["bwdif=mode=send_frame:deint=interlaced"] if interlaced(v) else []
    chain += sdr(v)
    src = "" if chain and v.get("color_transfer") in HDR else source_matrix(v)
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    if v.get("codec_name") == "gif":
        chain.append("format=rgba,premultiply=inplace=1,geq=r='r(X,Y)+255-alpha(X,Y)':g='g(X,Y)+255-alpha(X,Y)':b='b(X,Y)+255-alpha(X,Y)':a=255")
    out = "bt601" if fmt in SD_FORMATS and h < 720 else "bt709"
    chain.append(f"scale=trunc((iw+1)/2)*2:trunc((ih+1)/2)*2:{src}out_color_matrix={out}:out_range=tv:flags=bicubic+accurate_rnd,setsar=sar" if w % 2 or h % 2
                 else f"scale={src}out_color_matrix={out}:out_range=tv")
    chain.append("format=yuv420p")
    return ["-vf", ",".join(chain), *codec_args(fmt, rate)]


def to_gif(src, meta, tmp, fps):
    v = meta["v"]
    rate = Fraction(fps) if fps else min(meta["rate"] or Fraction(15), Fraction(15))
    w = int(v.get("width") or 640)
    rot = any(abs(int(float(s.get("rotation") or 0))) % 180 == 90 for s in v.get("side_data_list") or [])
    if rot:
        w = int(v.get("height") or 640)
    chain = (["bwdif=mode=send_frame:deint=interlaced"] if interlaced(v) else []) + sdr(v) + [f"fps={rate}"]
    src_m = "" if v.get("color_transfer") in HDR else source_matrix(v)
    chain.append(f"scale={min(w, 640)}:-1:{src_m}flags=lanczos+accurate_rnd+full_chroma_int,format=rgb24")
    graph = (f"[0:{v['index']}]" + ",".join(chain) + ",split[a][b];[a]palettegen=stats_mode=diff[p];"
             "[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle[o]")
    ffmpeg(["-i", str(src), "-filter_complex", graph, "-map", "[o]", "-loop", "0", "-f", "gif", str(tmp)], meta, "encoding")


def convert_video(src, out_dir, stem, fmt, force, fps=None):
    meta = probe(src)
    v = meta["v"]
    dst = target(out_dir, stem, "." + fmt, force)
    if dst.exists() and dst.resolve() == src:
        dst = target(out_dir, stem, "." + fmt, False)
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".convert_") as td:
        tmp = Path(td) / f"out.{fmt}"
        if fmt == "gif":
            to_gif(src, meta, tmp, fps)
            return place(tmp, dst), "encoded"
        copy_v = fps is None and can_copy_video(v, fmt)
        try:
            encode_video(src, meta, tmp, fmt, copy_v, fps)
        except ConvertError:
            if not copy_v:
                raise
            copy_v = False
            encode_video(src, meta, tmp, fmt, False, fps)
        return place(tmp, dst), "video copied without quality loss" if copy_v else "encoded"


def encode_video(src, meta, tmp, fmt, copy_v, fps):
    v = meta["v"]
    maps = ["-map", f"0:{v['index']}"]
    allowed = COPY[fmt][1]
    audio = []
    tracks = meta["audio"] if fmt in ("mp4", "m4v", "mov", "mkv", "ts", "webm") else meta["audio"][:1]
    for i, a in enumerate(tracks):
        maps += ["-map", f"0:{a['index']}"]
        codec = a.get("codec_name")
        if (codec in allowed) if allowed is not None else not codec.startswith("wma"):
            audio += [f"-c:a:{i}", "copy"]
        else:
            enc = AUDIO.get(fmt, ["-c:a", "aac", "-b:a", "192k"])
            audio += [f"{x}:{i}" if x in ("-c:a", "-b:a") else x for x in enc]
            if fmt == "webm" and int(a.get("channels") or 2) == 1:
                audio[-1] = "1"
    subs = []
    if fmt in ("mp4", "m4v", "mov", "mkv", "webm"):
        k = 0
        for s in meta["subs"]:
            text = s.get("codec_name") in TEXT_SUBS
            if not text and fmt != "mkv":
                continue
            maps += ["-map", f"0:{s['index']}"]
            subs += [f"-c:s:{k}", {"mkv": "copy" if text and s["codec_name"] != "mov_text" else "srt" if text else "copy", "webm": "webvtt"}.get(fmt, "mov_text")]
            k += 1
    video = ["-c:v", "copy"] if copy_v else video_encode_args(v, fmt, fps or meta["rate"])
    if not copy_v and fps:
        video += ["-r", str(fps)]
    if fmt in ("mp4", "m4v", "mov") and copy_v and v.get("codec_name") == "hevc":
        video += ["-tag:v", "hvc1"]
    ffmpeg(["-fflags", "+genpts", "-i", str(src), *maps, *video, *audio, *subs, "-map_metadata", "0", "-max_muxing_queue_size", "4096",
            *mux_args(fmt, copy_v), str(tmp)], meta, "copying" if copy_v else "encoding")


def rotation(v):
    for s in v.get("side_data_list") or []:
        if s.get("rotation") is not None:
            return int(float(s["rotation"])) % 360
    return 0


def shown_size(v):
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    sar = frac((v.get("sample_aspect_ratio") or "1:1").replace(":", "/")) or Fraction(1)
    w = round(w * sar)
    if rotation(v) % 180 == 90:
        w, h = h, w
    return w + w % 2, h + h % 2


def exact_rate(rate):
    if not rate:
        return Fraction(30)
    near = min(RATES, key=lambda r: abs(float(r) / float(rate) - 1))
    return near if abs(float(near) / float(rate) - 1) < 0.004 else rate.limit_denominator(1001)


def stream_key(meta):
    v = meta["v"]
    video = tuple(v.get(k) for k in ("index", "codec_name", "width", "height", "pix_fmt", "time_base", "sample_aspect_ratio", "color_transfer",
                                     "color_primaries", "field_order", "extradata_hash"))
    audio = tuple(tuple(a.get(k) for k in ("index", "codec_name", "sample_rate", "channels", "time_base", "extradata_hash")) for a in meta["audio"])
    return video, rotation(v), audio


def join_list(td, paths):
    names = []
    for i, p in enumerate(paths):
        link = td / f"part{i:05d}{p.suffix.lower()}"
        if p != link:
            link.symlink_to(p)
        names.append(f"file '{link.name}'")
    text = td / "list.txt"
    text.write_text("\n".join(names) + "\n", encoding="utf-8")
    return ["-f", "concat", "-safe", "0", "-i", str(text)]


def join_copy(files, metas, td, tmp, total):
    v = metas[0]["v"]
    maps = ["-map", f"0:{v['index']}"]
    for a in metas[0]["audio"]:
        maps += ["-map", f"0:{a['index']}"]
    tag = ["-tag:v", "hvc1"] if v.get("codec_name") == "hevc" else []
    ffmpeg([*join_list(td, files), *maps, "-c", "copy", *tag, "-max_muxing_queue_size", "4096", *mux_args("mp4", True), str(tmp)],
           {"duration": total}, "joining")
    done = probe(tmp)
    count = [str(m["v"].get("nb_frames", "")) for m in metas]
    if all(c.isdigit() for c in count) and int(done["v"].get("nb_frames") or 0) != sum(map(int, count)):
        raise ConvertError("frames were lost")
    if abs((done["length"] or 0) - total) > 0.5 + total * 0.005 or rotation(done["v"]) != rotation(v):
        raise ConvertError("the streams do not match")


def join_encode(files, metas, td, tmp, total):
    sizes = [shown_size(m["v"]) for m in metas]
    w, h = max(sizes, key=lambda s: s[0] * s[1])
    rates = [exact_rate(m["rate"]) for m in metas]
    rate = rates[0] if len(set(rates)) == 1 else min(max(rates), Fraction(60))
    sound = any(m["audio"] for m in metas)
    wide = sound and all(int(m["audio"][0].get("channels") or 2) >= 6 for m in metas if m["audio"])
    layout = "5.1" if wide else "stereo"
    parts = []
    for i, (src, m) in enumerate(zip(files, metas)):
        v = m["v"]
        chain = ["bwdif=mode=send_frame:deint=interlaced"] if interlaced(v) else []
        chain += sdr(v)
        matrix = "" if v.get("color_transfer") in HDR else source_matrix(v)
        chain += [f"scale=w='trunc(iw*sar/2+0.5)*2':h=ih:{matrix}flags=lanczos+accurate_rnd,setsar=1",
                  f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2:out_color_matrix=bt709:out_range=tv:flags=lanczos+accurate_rnd",
                  f"format=yuv420p,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=fps={rate}:start_time=0"]
        args = ["-i", str(src)]
        graph = f"[0:{v['index']}]" + ",".join(chain) + "[v]"
        maps = ["-map", "[v]"]
        if sound:
            end = f"apad,atrim=end={m['length']:.6f}" if m["length"] else "anull"
            if m["audio"]:
                graph += f";[0:{m['audio'][0]['index']}]aresample=48000:async=1:min_hard_comp=0.02:first_pts=0,aformat=sample_fmts=s16:channel_layouts={layout},{end}[a]"
            else:
                graph += f";anullsrc=r=48000:cl={layout},aformat=sample_fmts=s16,atrim=end={m['length'] or 0.1:.6f}[a]"
            maps += ["-map", "[a]", "-c:a", "pcm_s16le"]
        part = td / f"part{i:05d}.mov"
        ffmpeg([*args, "-filter_complex", graph, *maps, *codec_args("mp4", rate), "-video_track_timescale", str(rate.numerator if rate.numerator > 1000 else rate.numerator * 1000),
                "-f", "mov", str(part)], m, f"video {i + 1}/{len(files)}")
        parts.append(part)
    audio = ["-map", "0:a", "-c:a", "aac", "-b:a", "384k" if wide else "192k"] if sound else []
    ffmpeg([*join_list(td, parts), "-map", "0:v", "-c:v", "copy", *audio, *mux_args("mp4"), str(tmp)], {"duration": total}, "joining")
    return f"{w}x{h}, {fmt_rate(rate)} fps"


def list_videos(folder, exts):
    files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in exts]
    if not files:
        raise ConvertError("no videos found in the folder")
    return sorted(files, key=natural_key)


def join_videos(files, out_dir, stem, force):
    if len(files) < 2:
        raise ConvertError("at least two videos are needed")
    metas = []
    for p in files:
        try:
            metas.append(probe(p))
        except ConvertError as e:
            raise ConvertError(f"{p.name}: {e}")
    if any(m["subs"] for m in metas):
        warn("subtitles are not kept when videos are joined")
    dst = target(out_dir, stem, ".mp4", force)
    if any(dst.resolve() == p for p in files):
        dst = target(out_dir, stem, ".mp4", False)
    total = sum(m["length"] or 0 for m in metas)
    first = metas[0]
    same = all(stream_key(m) == stream_key(first) for m in metas) and all(m["length"] for m in metas)
    same = same and can_copy_video(first["v"], "mp4") and all(a.get("codec_name") in MP4_AUDIO for a in first["audio"])
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".convert_") as td:
        if same:
            work = Path(td) / "copy"
            work.mkdir()
            try:
                join_copy(files, metas, work, work / "out.mp4", total)
                return place(work / "out.mp4", dst), total, "video copied without quality loss"
            except ConvertError:
                shutil.rmtree(work, ignore_errors=True)
        note = join_encode(files, metas, Path(td), Path(td) / "out.mp4", total)
        return place(Path(td) / "out.mp4", dst), total, f"encoded, {note}"
