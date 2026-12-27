import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections import Counter
from fractions import Fraction
from pathlib import Path

from .common import (ConvertError, human_size, last_line, natural_key, need_tool, place, progress,
                     progress_end, run, sips, target, warn)

VIDEO_IN = (".mp4", ".m4v", ".mov", ".qt", ".mkv", ".webm", ".avi", ".divx", ".wmv", ".asf", ".flv", ".f4v",
            ".mpg", ".mpeg", ".m2v", ".vob", ".ts", ".mts", ".m2ts", ".3gp", ".3g2", ".ogv", ".ogm",
            ".mxf", ".dv", ".rm", ".rmvb", ".gif")
FRAME_IN = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif")
SIDECAR = ".convert.json"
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
    "ts": (("h264", "hevc", "mpeg2video"), ("aac", "mp3", "mp2", "ac3", "eac3")),
    "mts": (("h264",), ("ac3",)),
    "3gp": (("h264",), ("aac",)),
}
AUDIO = {
    "webm": ["-c:a", "libopus", "-b:a", "128k", "-ac", "2"],
    "avi": ["-c:a", "libmp3lame", "-b:a", "192k", "-ac", "2"],
    "wmv": ["-c:a", "wmav2", "-b:a", "192k", "-ac", "2"],
    "mpg": ["-c:a", "mp2", "-b:a", "256k", "-ac", "2", "-ar", "48000"],
    "mts": ["-c:a", "ac3", "-b:a", "384k", "-ar", "48000"],
}
MUXER = {"mp4": "mp4", "m4v": "mp4", "mov": "mov", "mkv": "matroska", "webm": "webm", "avi": "avi", "wmv": "asf",
         "flv": "flv", "mpg": "mpeg", "ts": "mpegts", "mts": "mpegts", "3gp": "3gp", "gif": "gif"}
VIDEO_OUT = tuple(MUXER)
MPEG_RATES = [Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30),
              Fraction(50), Fraction(60000, 1001), Fraction(60)]
TEXT_SUBS = ("subrip", "ass", "ssa", "webvtt", "mov_text", "text")


def frac(text):
    try:
        f = Fraction(text)
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def probe(src):
    exe = need_tool("ffprobe", "ffmpeg")
    r = run([exe, "-v", "error", "-show_streams", "-show_format", "-of", "json", "--", str(src)], timeout=120)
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
    rate = frac(v.get("avg_frame_rate")) or frac(v.get("r_frame_rate"))
    if rate and rate > 480:
        rate = None
    return {
        "v": v,
        "audio": [s for s in streams if s.get("codec_type") == "audio" and s.get("codec_name")],
        "subs": [s for s in streams if s.get("codec_type") == "subtitle"],
        "duration": dur,
        "rate": rate,
    }


def ffmpeg(args, meta, label):
    exe = need_tool("ffmpeg", "ffmpeg")
    frame = "0"
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as err:
        p = subprocess.Popen([exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-progress", "pipe:1", "-nostats", *args],
                             stdout=subprocess.PIPE, stderr=err, text=True)
        try:
            for line in p.stdout:
                k, _, val = line.strip().partition("=")
                if k == "frame":
                    frame = val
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
            progress_end()
        if code != 0:
            err.seek(0)
            lines = [x.strip() for x in err.read().splitlines() if x.strip()]
            raise ConvertError("ffmpeg: " + (lines[-1] if lines else f"exit code {code}"))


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
    return ["-c:v", "mjpeg", "-q:v", "2"] if ext == "jpg" else ["-c:v", "png"]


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
        args = ["-i", str(src), "-map", f"0:{v['index']}", "-vf", frame_filters(v, ext, fps)]
        args += ["-fps_mode", "passthrough", *frame_codec(ext), "-start_number", "0", "-f", "image2", str(part).replace("%", "%%") + f"/%08d.{ext}"]
        ffmpeg(args, meta, "extracting")
        n = sum(1 for x in os.scandir(part) if FRAME_RE.fullmatch(x.name))
        if not n:
            raise ConvertError("no frames could be decoded")
        rate = fps or meta["rate"]
        if not fps and meta["duration"] and n > 1 and (not rate or abs(n / meta["duration"] / float(rate) - 1) > 0.02):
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


def frames_to_video(files, out_dir, stem, force, fps=None):
    if fps is None:
        try:
            fps = frac(json.loads((files[0].parent / SIDECAR).read_text(encoding="utf-8")).get("fps"))
        except (OSError, ValueError, AttributeError):
            fps = None
    known = fps is not None
    fps = fps or Fraction(30)
    dst = target(out_dir, stem, ".mp4", force)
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
        w, h = w + w % 2, h + h % 2
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=1:flags=lanczos+accurate_rnd+full_chroma_int,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p")
        tmp = Path(td) / "out.mp4"
        codec = ["-c:v", "libx264", "-preset", "medium", "-crf", "16"]
        if max(w, h) > 4096:
            codec = ["-c:v", "libx265", "-preset", "medium", "-crf", "18", "-tag:v", "hvc1", "-x265-params", "log-level=error"]
        ffmpeg(["-framerate", str(fps), "-start_number", "0", "-i", pattern, "-vf", vf, *codec, *BT709,
                "-movflags", "+faststart", str(tmp)], {"duration": len(files) / float(fps)}, "encoding")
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


def video_encode_args(v, fmt, rate):
    chain = ["bwdif=mode=send_frame:deint=interlaced"] if interlaced(v) else []
    chain += sdr(v)
    src = "" if chain and v.get("color_transfer") in HDR else source_matrix(v)
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    if v.get("codec_name") == "gif":
        chain.append("format=rgba,premultiply=inplace=1,geq=r='r(X,Y)+255-alpha(X,Y)':g='g(X,Y)+255-alpha(X,Y)':b='b(X,Y)+255-alpha(X,Y)':a=255")
    out = "bt601" if fmt in ("avi", "wmv", "mpg") and h < 720 else "bt709"
    chain.append(f"scale=trunc((iw+1)/2)*2:trunc((ih+1)/2)*2:{src}out_color_matrix={out}:out_range=tv:flags=bicubic+accurate_rnd,setsar=sar" if w % 2 or h % 2
                 else f"scale={src}out_color_matrix={out}:out_range=tv")
    chain.append("format=yuv420p")
    args = ["-vf", ",".join(chain)]
    if fmt == "webm":
        return args + ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-row-mt", "1", "-deadline", "good", "-cpu-used", "4", *BT709]
    if fmt == "avi":
        return args + ["-c:v", "mpeg4", "-vtag", "XVID", "-q:v", "3", "-bf", "0"]
    if fmt == "wmv":
        return args + ["-c:v", "wmv2", "-q:v", "3"]
    if fmt == "mpg":
        r = min(MPEG_RATES, key=lambda x: abs(float(x) - float(rate or 25)))
        return args + ["-c:v", "mpeg2video", "-q:v", "3", "-r", str(r), "-maxrate", "40M", "-bufsize", "8M"]
    args += ["-c:v", "libx264", "-preset", "medium", "-crf", "18", *BT709]
    if fmt == "mts":
        args += ["-g", "48", "-bf", "2"]
    if fmt == "3gp":
        args += ["-profile:v", "main"]
    return args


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
    mux = ["-f", MUXER[fmt]]
    if fmt in ("mp4", "m4v", "mov", "3gp"):
        mux += ["-movflags", "+faststart"]
    if fmt == "mts":
        mux += ["-mpegts_m2ts_mode", "1"]
    if fmt == "mpg" and not copy_v:
        mux += ["-muxrate", "0"]
    ffmpeg(["-fflags", "+genpts", "-i", str(src), *maps, *video, *audio, *subs, "-map_metadata", "0", "-max_muxing_queue_size", "4096",
            *mux, str(tmp)], meta, "copying" if copy_v else "encoding")
