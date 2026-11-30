"""Sound Sticker Maker — turn YouTube/TikTok links or video files into WhatsApp
sound stickers, optionally sending them straight to WhatsApp (via wa/server.js).

Run:  ./run.sh   then open http://127.0.0.1:5000
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import static_ffmpeg.run
from flask import Flask, abort, jsonify, render_template, request, send_from_directory

from webp_exif import set_sticker_metadata

FFMPEG, FFPROBE = static_ffmpeg.run.get_or_fetch_platform_executables_else_raise()
BASE = Path(__file__).resolve().parent
JOBS = BASE / "jobs"
JOBS.mkdir(exist_ok=True)
YTDLP = shutil.which("yt-dlp", path=str(BASE / ".venv" / "bin")) or "yt-dlp"
WA_URL = f"http://127.0.0.1:{os.environ.get('WA_PORT', '5101')}"

SIZE = 512
MAX_ANIM_BYTES = 500 * 1024      # WhatsApp animated sticker limit
MAX_STATIC_BYTES = 100 * 1024    # WhatsApp static sticker limit
MAX_SECONDS = 10.0               # WhatsApp: sticker anim <= 10 s, sound <= 10 s

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024 * 1024  # 2 GB uploads (bulk)


class ToolError(Exception):
    pass


def run(cmd, timeout=900):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        tail = (p.stderr or p.stdout).strip().splitlines()[-6:]
        raise ToolError("\n".join(tail) or f"{cmd[0]} failed")
    return p.stdout


def probe(path):
    out = run([FFPROBE, "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", str(path)])
    info = json.loads(out)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    if not v:
        raise ToolError("No video stream found in that file.")
    return {
        "duration": float(info["format"].get("duration") or v.get("duration") or 0),
        "width": v.get("width"), "height": v.get("height"),
        "vcodec": v.get("codec_name"), "has_audio": a is not None,
        "format": info["format"].get("format_name", ""),
    }


def probe_audio_seconds(path):
    out = run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    return float(out.strip() or 5)


def new_job():
    job_id = uuid.uuid4().hex
    (JOBS / job_id).mkdir()
    return job_id, JOBS / job_id


def job_dir(job_id):
    if not re.fullmatch(r"[0-9a-f]{32}", job_id or ""):
        abort(404)
    d = JOBS / job_id
    if not d.is_dir():
        abort(404)
    return d


def find_source(d):
    for f in d.iterdir():
        if f.stem == "source":
            return f
    raise ToolError("Source video missing — load it again.")


def title_of(d):
    t = d / "title.txt"
    return t.read_text() if t.exists() else d.name


def download(d, url):
    if not re.match(r"^https?://", url):
        raise ToolError("Paste a full http(s) link (YouTube, TikTok, Instagram, …).")
    try:
        out = run([
            YTDLP, "--no-playlist", "--no-progress", "--ffmpeg-location", str(Path(FFMPEG).parent),
            "-f", "bv*[vcodec^=avc1][height<=720]+ba[ext=m4a]/b[ext=mp4][height<=720]/bv*[height<=720]+ba/b",
            "--merge-output-format", "mp4", "--max-filesize", "500M",
            "--print", "after_move:title", "-o", str(d / "source.%(ext)s"), "--", url,
        ])
    except ToolError as e:
        raise ToolError(f"Download failed:\n{e}") from None
    (d / "title.txt").write_text(out.strip().splitlines()[-1] if out.strip() else url)
    return find_source(d)


def save_upload(d, f):
    ext = re.sub(r"[^a-z0-9]", "", Path(f.filename).suffix.lower())[:5] or "bin"
    src = d / f"source.{ext}"
    f.save(src)
    (d / "title.txt").write_text(Path(f.filename).name)
    return src


def make_preview(d, src, meta):
    """Browsers can't play every codec (e.g. HEVC .mov); transcode when needed."""
    playable = meta["vcodec"] in ("h264", "vp8", "vp9", "av1") and (
        "mp4" in meta["format"] or "webm" in meta["format"] or "mov" in meta["format"])
    if playable:
        return src.name
    run([FFMPEG, "-y", "-v", "error", "-i", str(src),
         "-vf", "scale=-2:'min(480,ih)'", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "28", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
         str(d / "preview.mp4")])
    return "preview.mp4"


def load_result(d, src):
    meta = probe(src)
    meta.update(preview=f"/jobs/{d.name}/{make_preview(d, src, meta)}", job=d.name, title=title_of(d))
    return meta


# ---------------------------------------------------------------- sticker encoding

def make_sticker(d, opts):
    """Encode everything for one job. Returns a JSON-able result dict."""
    src = find_source(d)
    meta = probe(src)
    start = max(0.0, float(opts.get("start", 0) or 0))
    if start >= meta["duration"]:
        start = 0.0
    dur = min(MAX_SECONDS, max(0.5, float(opts.get("duration", 5) or 5)))
    dur = min(dur, max(0.5, meta["duration"] - start))
    fit = opts.get("fit", "crop")          # crop | pad
    fps = int(opts.get("fps", 15))
    normalize = bool(opts.get("normalize", True))
    out = d / "out"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()

    if fit == "pad":
        frame = (f"scale={SIZE}:{SIZE}:force_original_aspect_ratio=decrease,format=rgba,"
                 f"pad={SIZE}:{SIZE}:(ow-iw)/2:(oh-ih)/2:color=0x00000000")
        frame_opaque = (f"scale={SIZE}:{SIZE}:force_original_aspect_ratio=decrease,"
                        f"pad={SIZE}:{SIZE}:(ow-iw)/2:(oh-ih)/2:color=white")
    else:
        frame = f"scale={SIZE}:{SIZE}:force_original_aspect_ratio=increase,crop={SIZE}:{SIZE}"
        frame_opaque = frame
    seek = ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(src)]

    def ff(*args):
        return lambda: run([FFMPEG, "-y", "-v", "error", "-threads", "2", *args])

    # 1) Animated WebP sticker (<= 500 KB). Encode a ladder of quality/fps
    #    candidates *in parallel* and keep the best one that fits. Note:
    #    compression_level 6 is ~20x slower than 4 for ~1-2% smaller files.
    ladder = [(fps, 75), (fps, 60), (fps, 45), (fps, 35), (min(fps, 12), 30),
              (10, 25), (10, 15), (8, 12), (6, 8)]
    cands = [d / f"cand_{i}.webp" for i in range(len(ladder))]
    tasks = {c: ff(*seek, "-an", "-vf", f"fps={fr},{frame}", "-c:v", "libwebp_anim",
                    "-lossless", "0", "-q:v", str(q), "-compression_level", "4",
                    "-loop", "0", str(c))
             for c, (fr, q) in zip(cands, ladder)}

    # 2) Static WebP (<= 100 KB) + PNG of the first frame.
    still = out / "sticker_static.webp"
    stills = [d / f"still_{q}.webp" for q in (85, 65, 45, 25)]
    for c in stills:
        tasks[c] = ff("-ss", f"{start:.3f}", "-i", str(src), "-frames:v", "1",
                      "-vf", frame, "-c:v", "libwebp", "-q:v", c.stem.split("_")[1], str(c))
    tasks[out / "sticker_static.png"] = ff("-ss", f"{start:.3f}", "-i", str(src),
                                           "-frames:v", "1", "-vf", frame,
                                           str(out / "sticker_static.png"))

    # 3) Sound clip (<= 10 s).
    sounds = []
    if meta["has_audio"]:
        fade = max(0.0, dur - 0.25)
        af = f"afade=t=in:d=0.05,afade=t=out:st={fade:.3f}:d=0.25"
        if normalize:
            af = "loudnorm=I=-14:TP=-1.0:LRA=11," + af
        for name, codec in [("sound.m4a", ["-c:a", "aac", "-b:a", "128k"]),
                            ("sound.mp3", ["-c:a", "libmp3lame", "-b:a", "128k"]),
                            # WhatsApp sticker sound = Ogg/Opus, mono, 48 kHz
                            ("sound.ogg", ["-c:a", "libopus", "-b:a", "48k", "-ac", "1"])]:
            tasks[out / name] = ff(*seek, "-vn", "-map", "0:a:0", "-af", af, "-ar", "48000",
                                   *codec, str(out / name))
            sounds.append(name)

    # 4) Square video clip with sound — for WhatsApp's own "create sticker from video".
    vcmd = [*seek, "-vf", f"fps=30,{frame_opaque},format=yuv420p", "-c:v", "libx264",
            "-preset", "veryfast", "-crf", "22", "-movflags", "+faststart"]
    if meta["has_audio"]:
        vcmd += ["-af", "loudnorm=I=-14:TP=-1.0" if normalize else "anull",
                 "-ar", "48000", "-c:a", "aac", "-b:a", "128k"]
    tasks[out / "clip_square.mp4"] = ff(*vcmd, str(out / "clip_square.mp4"))

    with ThreadPoolExecutor(max_workers=min(len(tasks), os.cpu_count() or 4)) as pool:
        for fut in [pool.submit(t) for t in tasks.values()]:
            fut.result()

    anim = out / "sticker_animated.webp"
    next((c for c in cands if c.stat().st_size <= MAX_ANIM_BYTES), cands[-1]).replace(anim)
    next((c for c in stills if c.stat().st_size <= MAX_STATIC_BYTES), stills[-1]).replace(still)
    for c in cands + stills:
        c.unlink(missing_ok=True)

    # Pack name / author / emoji, shown when someone taps the sticker in WhatsApp.
    emojis = [e for e in re.split(r"[\s,]+", opts.get("emojis") or "") if e][:3] or None
    for w in (anim, still):
        set_sticker_metadata(w, opts.get("pack", ""), opts.get("author", ""), emojis)

    files = [anim.name, still.name, "sticker_static.png", *sounds, "clip_square.mp4"]
    with zipfile.ZipFile(out / "sound_sticker.zip", "w", zipfile.ZIP_DEFLATED) as z:
        for name in files:
            z.write(out / name, name)
    (out / "info.json").write_text(json.dumps({"seconds": dur, "has_audio": meta["has_audio"]}))

    return dict(
        job=d.name, title=title_of(d), duration=round(dur, 2), has_audio=meta["has_audio"],
        files=[{"name": n, "url": f"/jobs/{d.name}/out/{n}",
                "kb": round((out / n).stat().st_size / 1024, 1)} for n in files],
        zip=f"/jobs/{d.name}/out/sound_sticker.zip",
        sticker=f"/jobs/{d.name}/out/{anim.name}",
        sound=f"/jobs/{d.name}/out/sound.m4a" if meta["has_audio"] else None,
    )


# ---------------------------------------------------------------- WhatsApp bridge

def wa(path, body=None, timeout=120):
    req = urllib.request.Request(
        WA_URL + path, method="POST" if body is not None else "GET",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except Exception:
            msg = None
        raise ToolError(msg or f"WhatsApp service error {e.code}") from None
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        raise ToolError("WhatsApp service isn't running. Start the app with ./run.sh") from None


def send_job(d, to="me", with_sound=True):
    out = d / "out"
    anim = out / "sticker_animated.webp"
    if not anim.exists():
        raise ToolError("Make the sticker first.")
    info_file = out / "info.json"
    info = json.loads(info_file.read_text()) if info_file.exists() else {}
    ogg = out / "sound.ogg"
    if not info and ogg.exists():   # sticker made by an older version
        info["seconds"] = float(probe_audio_seconds(ogg))
    return wa("/send", {
        "to": to or "me", "webp": str(anim), "animated": True,
        "ogg": str(ogg) if with_sound and ogg.exists() else None,
        "seconds": info.get("seconds", 5),
    })


# ---------------------------------------------------------------- bulk

BATCHES = {}
BATCH_LOCK = threading.Lock()


def parse_time(s):
    """'12', '12.5', '1:05', '0:01:05' → seconds."""
    parts = s.split(":")
    if not all(re.fullmatch(r"\d+(\.\d+)?", p) for p in parts):
        raise ValueError(s)
    return sum(float(p) * 60 ** i for i, p in enumerate(reversed(parts)))


def parse_line(line):
    """'URL [start] [length]' → (url, start|None, length|None)."""
    bits = line.split()
    url, start, length = bits[0], None, None
    nums = []
    for b in bits[1:]:
        try:
            nums.append(parse_time(b))
        except ValueError:
            pass
    if nums:
        start = nums[0]
    if len(nums) > 1:
        length = nums[1]
    return url, start, length


def run_batch(bid):
    b = BATCHES[bid]

    def work(item):
        try:
            d = JOBS / item["job"]
            if item.get("url"):
                item["state"] = "downloading"
                download(d, item["url"])
                item["label"] = title_of(d)
            item["state"] = "encoding"
            opts = dict(b["opts"])
            if item.get("start") is not None:
                opts["start"] = item["start"]
            if item.get("length") is not None:
                opts["duration"] = item["length"]
            item["result"] = make_sticker(d, opts)
            if b["send"]:
                item["state"] = "sending"
                send_job(d, b["to"])
                item["sent"] = True
            item["state"] = "done"
        except Exception as e:  # keep the batch going
            item["state"], item["error"] = "error", str(e)[-500:]

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(work, b["items"]))
    b["finished"] = time.time()


# ---------------------------------------------------------------- routes

@app.get("/")
def index():
    return render_template("index.html")


@app.post("/api/load-url")
def load_url():
    url = (request.json or {}).get("url", "").strip()
    job_id, d = new_job()
    try:
        return jsonify(load_result(d, download(d, url)))
    except (ToolError, subprocess.TimeoutExpired) as e:
        shutil.rmtree(d, ignore_errors=True)
        return jsonify(error=str(e)), 400


@app.post("/api/upload")
def upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="No file received."), 400
    job_id, d = new_job()
    try:
        return jsonify(load_result(d, save_upload(d, f)))
    except ToolError as e:
        shutil.rmtree(d, ignore_errors=True)
        return jsonify(error=str(e)), 400


@app.post("/api/make")
def make():
    p = request.json or {}
    d = job_dir(p.get("job"))
    try:
        return jsonify(make_sticker(d, p))
    except (ToolError, ValueError, subprocess.TimeoutExpired) as e:
        return jsonify(error=str(e)), 400


@app.post("/api/send")
def send():
    p = request.json or {}
    d = job_dir(p.get("job"))
    try:
        return jsonify(send_job(d, p.get("to") or "me", p.get("sound", True)))
    except ToolError as e:
        return jsonify(error=str(e)), 400


@app.get("/api/wa/status")
def wa_status():
    try:
        return jsonify(wa("/status", timeout=5))
    except ToolError as e:
        return jsonify(state="offline", error=str(e))


@app.post("/api/wa/pair")
def wa_pair():
    try:
        return jsonify(wa("/pair", {"phone": (request.json or {}).get("phone", "")}))
    except ToolError as e:
        return jsonify(error=str(e)), 400


@app.post("/api/wa/logout")
def wa_logout():
    try:
        return jsonify(wa("/logout", {}))
    except ToolError as e:
        return jsonify(error=str(e)), 400


@app.post("/api/bulk")
def bulk():
    opts = json.loads(request.form.get("opts") or "{}")
    items = []
    for line in (request.form.get("links") or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url, start, length = parse_line(line)
        job_id, _ = new_job()
        items.append(dict(job=job_id, url=url, label=url, start=start, length=length, state="queued"))
    for f in request.files.getlist("files"):
        if not f or not f.filename:
            continue
        job_id, d = new_job()
        save_upload(d, f)
        items.append(dict(job=job_id, label=f.filename, state="queued"))
    if not items:
        return jsonify(error="Add at least one link or video file."), 400
    if len(items) > 100:
        return jsonify(error="Max 100 stickers per batch."), 400

    bid = uuid.uuid4().hex
    with BATCH_LOCK:
        BATCHES[bid] = dict(items=items, opts=opts, send=bool(opts.get("send")),
                            to=opts.get("to") or "me", finished=None)
    threading.Thread(target=run_batch, args=(bid,), daemon=True).start()
    return jsonify(batch=bid)


@app.get("/api/bulk/<bid>")
def bulk_status(bid):
    b = BATCHES.get(bid) or abort(404)
    return jsonify(finished=bool(b["finished"]), send=b["send"], items=[
        {k: it.get(k) for k in ("job", "label", "state", "error", "result", "sent")}
        for it in b["items"]])


@app.post("/api/bulk/<bid>/zip")
def bulk_zip(bid):
    b = BATCHES.get(bid) or abort(404)
    zpath = JOBS / f"batch_{bid}.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for i, it in enumerate(b["items"], 1):
            out = JOBS / it["job"] / "out"
            if it.get("state") == "done" and out.is_dir():
                for f in ("sticker_animated.webp", "sound.ogg", "clip_square.mp4"):
                    if (out / f).exists():
                        z.write(out / f, f"{i:02d}/{f}")
    return jsonify(url=f"/batch/{bid}.zip")


@app.get("/batch/<bid>.zip")
def batch_file(bid):
    if not re.fullmatch(r"[0-9a-f]{32}", bid):
        abort(404)
    return send_from_directory(JOBS, f"batch_{bid}.zip", as_attachment=True)


@app.get("/jobs/<job_id>/<path:name>")
def job_file(job_id, name):
    d = job_dir(job_id)
    return send_from_directory(d, name, as_attachment=request.args.get("dl") == "1")


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    print(f"Sound Sticker Maker → http://{host}:{port}")
    app.run(host=host, port=port, threaded=True)
