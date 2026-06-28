import os, base64, subprocess, tempfile, textwrap, urllib.request, json, uuid, shutil, threading
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__)
TOKEN = os.environ.get("FF_TOKEN", "")
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
BIFROST_URL = os.environ.get("BIFROST_URL", "").rstrip("/")
BIFROST_VK = os.environ.get("BIFROST_VK", "")
# TTS configurable (por defecto Edge-TTS; swappeable a Kokoro/OpenAI cambiando estas envs)
TTS_BASE_URL = os.environ.get("TTS_BASE_URL", BIFROST_URL).rstrip("/")
TTS_API_KEY = os.environ.get("TTS_API_KEY", "")
TTS_MODEL = os.environ.get("TTS_MODEL", "tts-1")
TTS_VK = os.environ.get("TTS_VK", "")  # opcional: header x-bf-vk si el TTS va por Bifrost
DEFAULT_VOICE = os.environ.get("DEFAULT_VOICE", "es-CO-SalomeNeural")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "").rstrip("/")
VID_DIR = "/data/videos"
os.makedirs(VID_DIR, exist_ok=True)

JOBS = {}
JOBS_LOCK = threading.Lock()


@app.get("/videos/<path:name>")
def serve_video(name):
    return send_from_directory(VID_DIR, name, mimetype="video/mp4")


@app.get("/health")
def health():
    return "ok"


@app.get("/videos-list")
def videos_list():
    if TOKEN and request.headers.get("x-ff-token") != TOKEN:
        return jsonify(error="unauthorized"), 401
    files = []
    for fn in os.listdir(VID_DIR):
        if fn.endswith(".mp4"):
            files.append({"name": fn, "size": os.path.getsize(os.path.join(VID_DIR, fn))})
    return jsonify(count=len(files), total_bytes=sum(f["size"] for f in files), files=files)


@app.post("/cleanup")
def cleanup():
    if TOKEN and request.headers.get("x-ff-token") != TOKEN:
        return jsonify(error="unauthorized"), 401
    data = request.get_json(silent=True) or {}
    keep = set(data.get("keep") or [])
    deleted = 0
    freed = 0
    for fn in os.listdir(VID_DIR):
        if not fn.endswith(".mp4") or fn in keep:
            continue
        p = os.path.join(VID_DIR, fn)
        try:
            freed += os.path.getsize(p)
            os.remove(p)
            deleted += 1
        except Exception:
            pass
    return jsonify(deleted=deleted, freed_bytes=freed, kept=len(keep))


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def ffprobe_dur(path):
    r = run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration", "-of", "csv=p=0", path])
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def tts(text, voice, model, out):
    headers = {"Content-Type": "application/json"}
    if TTS_API_KEY:
        headers["Authorization"] = "Bearer " + TTS_API_KEY
    if TTS_VK:
        headers["x-bf-vk"] = TTS_VK
    body = json.dumps({"model": model or TTS_MODEL, "voice": voice or DEFAULT_VOICE,
                       "input": text, "response_format": "mp3"}).encode()
    req = urllib.request.Request(TTS_BASE_URL + "/v1/audio/speech", data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=90) as resp, open(out, "wb") as f:
        f.write(resp.read())


def _cs(cs):
    h = cs // 360000; m = (cs % 360000) // 6000; s = (cs % 6000) // 100; c = cs % 100
    return "%d:%02d:%02d.%02d" % (h, m, s, c)


def ass_karaoke(text, sing_dur, total_dur, w, h):
    words = (text or "").strip().split()
    if not words:
        return None
    total = int(total_dur * 100)
    per = max(1, int(sing_dur * 100) // len(words))
    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\nWrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
        "Style: Def,DejaVu Sans,66,&H0000E5FF,&H00FFFFFF,&H00202020,&H64000000,1,0,0,0,100,100,0,0,1,5,2,2,90,90,300,1\n\n"
        "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
    ) % (w, h)
    txt = "".join("{\\k%d}%s " % (per, wd) for wd in words).strip()
    return header + "Dialogue: 0,%s,%s,Def,,0,0,0,,%s\n" % (_cs(0), _cs(total), txt)


class RenderError(Exception):
    pass


def _render(data):
    scenes = data.get("scenes", [])
    fps = int(data.get("fps", 30))
    w = int(data.get("width", 1080))
    h = int(data.get("height", 1920))
    subs = data.get("subtitles", True)
    voice = data.get("voice") or DEFAULT_VOICE
    model = data.get("tts_model") or TTS_MODEL
    music_url = data.get("music_url")
    fallback_dur = float(data.get("duration", 4))
    min_dur = float(data.get("min_dur", 4.0))
    tail = float(data.get("tail", 0.8))
    if not scenes:
        raise RenderError("no scenes")

    with tempfile.TemporaryDirectory() as d:
        segs = []
        narrated = 0
        for i, s in enumerate(scenes):
            img = os.path.join(d, "img%d.png" % i)
            with open(img, "wb") as f:
                f.write(base64.b64decode(s["image_b64"]))
            aud = os.path.join(d, "a%d.mp3" % i)
            have_audio = False
            if s.get("audio_b64"):
                with open(aud, "wb") as f:
                    f.write(base64.b64decode(s["audio_b64"]))
                have_audio = True
            elif s.get("narration") and BIFROST_URL and BIFROST_VK:
                try:
                    tts(s["narration"], voice, model, aud); have_audio = True; narrated += 1
                except Exception:
                    have_audio = False
            adur = ffprobe_dur(aud) if have_audio else 0.0
            if adur < 0.3:
                have_audio = False
            dur = max((adur + tail) if have_audio else fallback_dur, min_dur)
            frames = max(1, int(dur * fps))
            zexpr = "min(zoom+0.0012,1.20)" if i % 2 == 0 else "if(lte(zoom,1.0),1.20,max(1.001,zoom-0.0012))"
            vf = ("scale=2160:3840:force_original_aspect_ratio=increase,crop=2160:3840,"
                  "zoompan=z='%s':d=%d:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=%dx%d:fps=%d,setsar=1"
                  % (zexpr, frames, w, h, fps))
            cap = s.get("caption") or s.get("narration") or ""
            if subs and cap:
                a = ass_karaoke(cap, adur if have_audio else dur, dur, w, h)
                if a:
                    af = os.path.join(d, "s%d.ass" % i)
                    with open(af, "w") as f:
                        f.write(a)
                    vf += ",ass='%s'" % af
            seg = os.path.join(d, "seg%d.mp4" % i)
            if have_audio:
                cmd = ["ffmpeg", "-y", "-loop", "1", "-i", img, "-i", aud, "-t", "%.3f" % dur,
                       "-filter_complex", "[0:v]%s[v];[1:a]apad,aresample=44100[a]" % vf,
                       "-map", "[v]", "-map", "[a]", "-r", str(fps), "-pix_fmt", "yuv420p",
                       "-c:v", "libx264", "-c:a", "aac", "-b:a", "160k", seg]
            else:
                cmd = ["ffmpeg", "-y", "-loop", "1", "-i", img, "-f", "lavfi",
                       "-i", "anullsrc=channel_layout=stereo:sample_rate=44100", "-t", "%.3f" % dur,
                       "-vf", vf, "-r", str(fps), "-pix_fmt", "yuv420p",
                       "-c:v", "libx264", "-c:a", "aac", "-b:a", "160k", "-map", "0:v", "-map", "1:a", seg]
            r = run(cmd)
            if r.returncode != 0:
                raise RenderError("segment %d failed: %s" % (i, r.stderr[-800:]))
            segs.append(seg)

        inputs = []
        for seg in segs:
            inputs += ["-i", seg]
        n = len(segs)
        fc = "".join("[%d:v][%d:a]" % (k, k) for k in range(n)) + "concat=n=%d:v=1:a=1[v][a]" % n
        full = os.path.join(d, "full.mp4")
        r = run(["ffmpeg", "-y"] + inputs + ["-filter_complex", fc, "-map", "[v]", "-map", "[a]",
                 "-c:v", "libx264", "-c:a", "aac", "-pix_fmt", "yuv420p", full])
        if r.returncode != 0:
            raise RenderError("concat failed: %s" % r.stderr[-800:])

        av = full
        if music_url:
            mus = os.path.join(d, "music")
            try:
                rq = urllib.request.Request(music_url, headers={"User-Agent": "ffmpeg-sidecar"})
                with urllib.request.urlopen(rq, timeout=40) as resp, open(mus, "wb") as f:
                    f.write(resp.read())
                out2 = os.path.join(d, "av.mp4")
                fcm = ("[1:a]volume=0.5[bg];[bg][0:a]sidechaincompress=threshold=0.06:ratio=8:attack=5:release=300[duck];"
                       "[0:a][duck]amix=inputs=2:duration=first:normalize=0[a]")
                r = run(["ffmpeg", "-y", "-i", full, "-stream_loop", "-1", "-i", mus,
                         "-filter_complex", fcm, "-map", "0:v", "-map", "[a]",
                         "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest", out2])
                if r.returncode == 0:
                    av = out2
            except Exception:
                pass

        out = os.path.join(d, "out.mp4")
        r = run(["ffmpeg", "-y", "-i", av, "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
                 "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", out])
        if r.returncode != 0:
            out = av

        vid_id = uuid.uuid4().hex + ".mp4"
        url = None
        try:
            shutil.copy(out, os.path.join(VID_DIR, vid_id))
            url = (PUBLIC_BASE + "/videos/" + vid_id) if PUBLIC_BASE else ("/videos/" + vid_id)
        except Exception:
            pass
        with open(out, "rb") as f:
            vid = base64.b64encode(f.read()).decode()
    return {"video_b64": vid, "url": url, "count": len(scenes), "narrated": narrated, "music": bool(music_url)}


def _run_job(job_id, data):
    try:
        res = _render(data)
        res["status"] = "done"
        with JOBS_LOCK:
            JOBS[job_id] = res
    except Exception as e:
        with JOBS_LOCK:
            JOBS[job_id] = {"status": "error", "error": str(e)[:500]}


@app.post("/render")
def render():
    if TOKEN and request.headers.get("x-ff-token") != TOKEN:
        return jsonify(error="unauthorized"), 401
    data = request.get_json(force=True)
    if data.get("async"):
        job_id = uuid.uuid4().hex
        with JOBS_LOCK:
            JOBS[job_id] = {"status": "running"}
        threading.Thread(target=_run_job, args=(job_id, data), daemon=True).start()
        return jsonify(job_id=job_id, status="running")
    try:
        return jsonify(_render(data))
    except Exception as e:
        return jsonify(error=str(e)[:800]), 500


@app.get("/jobs/<job_id>")
def job_status(job_id):
    if TOKEN and request.headers.get("x-ff-token") != TOKEN:
        return jsonify(error="unauthorized"), 401
    with JOBS_LOCK:
        j = JOBS.get(job_id)
    if not j:
        return jsonify(status="unknown"), 404
    # respuesta liviana para polling: sin el video_b64 (se descarga por url)
    return jsonify({k: v for k, v in j.items() if k != "video_b64"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
