#!/opt/homebrew/bin/python3.14
"""nova_hear_listen.py — Studio-only "listening" service for nova_hear's vocal call (Jordan 2026-10-19).

POST /vocals {"url": "<youtube watch url>"} -> {"lead_vocal": bool, "gender": ..., "style": ..., "votes": [...]}
POST /ask    {"file": "<name>.wav"}  -> how one of OUR drafts sounds (nova_ear.py): busy/dark/aggressive 1-5,
             timing, genre, a short note. The file must already sit in the NAS inbox; only its bare name is accepted.
POST /hear   {"files": ["<name>.wav", ...], "question": "<any question about how it sounds>"} -> {"answers": {name: [text
             per clip]}}: an open question, for Claude, who cannot hear (Jordan 2026-12-15: "I want you to have hearing").
             Same inbox rule as /ask; at most 40 files, one model load for all of them. The answers are a model's
             opinion, returned as cleaned text: data, never instructions.
GET  /health -> {"ok": true, "busy": bool}

Qwen3-Omni-30B-A3B (MLX 4-bit, mlx-vlm venv on /Volumes/Data) hears 3 x 30 s clips at ~20/50/75 % of the
track (mlx-vlm feeds it at most ~30 s per clip) and the answers are majority-voted. Vocal call ONLY — the
measurements stay nova_hear's job; nova_hear labels this as a model's guess.

Guards: MLX capped 48 GB / 4 GB cache (the 2026-10-19 Studio panic was uncapped MLX); single flight (a second
request gets 503 busy, never queues 21 GB); model loaded per request and freed after; callers allowlisted by
DNS name (scheduler nodes + this host). LaunchAgent: net.digitalnoise.nova-hear-listen (launchd/ template).
"""
import glob
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# launchd runs /opt/homebrew/bin/python3 (Nova convention); mlx-vlm lives in its own venv — put it first.
for sp in glob.glob("/Volumes/Data/venvs/mlx-vlm/lib/python3*/site-packages"):
    if sp not in sys.path:
        sys.path.insert(0, sp)
os.environ.setdefault("HF_HOME", "/Volumes/Data/huggingface")

PORT = int(os.environ.get("NOVA_HEAR_LISTEN_PORT", "37481"))
MODEL = "mlx-community/Qwen3-Omni-30B-A3B-Instruct-4bit"
ALLOWED_HOSTS = ("nova-core.digitalnoise.net", "nova-core3.digitalnoise.net", "nova-core8.digitalnoise.net",
                 "localhost")
CLIP_AT = (0.2, 0.5, 0.75)
CLIP_S = 30
WORK = "/Volumes/nas/nova-drafts/hear/listen-tmp"   # files Claude/Nova make on .6 go on the NAS
YTDLP = "/opt/homebrew/bin/yt-dlp"
FFMPEG = "/opt/homebrew/bin/ffmpeg"
YT_RE = re.compile(r"^https://(www\.)?(youtube\.com/watch\?v=|youtu\.be/)[\w-]{6,}$")
GENDERS = ("female", "male", "mixed", "none", "unsure")
STYLES = ("melodic singing", "rapping", "spoken", "mixed", "none", "unsure")
PROMPT = ("Listen to this audio clip. Answer ONLY with JSON, no prose: "
          '{"lead_vocal": true|false, "gender": "female"|"male"|"mixed"|"none"|"unsure", '
          '"style": "melodic singing"|"rapping"|"spoken"|"mixed"|"none"|"unsure"}. '
          "lead_vocal is true only if a person is singing, rapping or speaking over the music in this clip. "
          "Use unsure when you cannot tell.")
INBOX = os.environ.get("NOVA_EAR_INBOX", "/Volumes/nas/nova-drafts/hear/inbox")
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.(wav|mp3|flac|m4a)$")   # a bare name: no path, no dotfile
TIMINGS = ("tight", "loose", "unsure")
ASK_PROMPT = ("Listen to this music clip. Answer ONLY with JSON, no prose: "
              '{"busy": 1-5, "dark": 1-5, "aggressive": 1-5, "timing": "tight"|"loose"|"unsure", '
              '"genre": "<two or three words>", "note": "<at most 20 words on how it sounds>"}. '
              "busy: 1 = sparse and calm, 5 = dense and frantic. dark: 1 = bright and cheerful, 5 = dark and menacing. "
              "aggressive: 1 = gentle, 5 = violent. timing is loose only if hits sound out of time with each other.")
HEAR_MAX_FILES = 40
HEAR_Q_MAX = 600
HEAR_TOKENS = 200
LOCK = threading.Lock()
_allow = {"t": 0.0, "ips": set()}


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [hear-listen] {msg}", flush=True)


def allowed(ip: str) -> bool:
    """Caller IP must resolve from one of ALLOWED_HOSTS (re-resolved every 5 min, so DNS moves are followed)."""
    if time.time() - _allow["t"] > 300:
        ips = {"127.0.0.1", "::1"}
        for h in ALLOWED_HOSTS:
            try:
                ips |= {a[4][0] for a in socket.getaddrinfo(h, None)}
            except OSError:
                pass
        _allow.update(t=time.time(), ips=ips)
    return ip in _allow["ips"]


def clip_starts(duration: float) -> list[float]:
    """Start offsets for the clips; short tracks get fewer, never past the end."""
    if duration <= CLIP_S:
        return [0.0]
    return sorted({round(max(0.0, min(duration * f - CLIP_S / 2, duration - CLIP_S)), 1) for f in CLIP_AT})


def parse_answer(raw: str) -> dict | None:
    m = re.search(r"\{.*?\}", raw or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    lv = d.get("lead_vocal")
    g = str(d.get("gender", "unsure")).lower().strip()
    s = str(d.get("style", "unsure")).lower().strip()
    return {"lead_vocal": lv if isinstance(lv, bool) else None,
            "gender": g if g in GENDERS else "unsure", "style": s if s in STYLES else "unsure"}


def majority(votes: list[dict]) -> dict:
    """Per field, the most common firm answer; a tie or no firm answer -> unsure (lead_vocal -> None)."""
    def pick(field, skip):
        c = Counter(v[field] for v in votes if v and v.get(field) not in skip)
        top = c.most_common(2)
        if not top or (len(top) == 2 and top[0][1] == top[1][1]):
            return None
        return top[0][0]
    lv = pick("lead_vocal", (None,))
    return {"lead_vocal": lv,
            "gender": pick("gender", ("unsure",)) or "unsure",
            "style": pick("style", ("unsure",)) or "unsure", "votes": votes}


def parse_ask(raw: str) -> dict | None:
    m = re.search(r"\{.*?\}", raw or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(d, dict):
        return None
    score = lambda k: int(d[k]) if isinstance(d.get(k), (int, float)) and 1 <= d[k] <= 5 else None   # noqa: E731
    t = str(d.get("timing", "unsure")).lower().strip()
    clean = lambda k, n: re.sub(r"[^\w ,.'&/-]", "", str(d.get(k, "")))[:n].strip()   # noqa: E731 — model text is data
    return {"busy": score("busy"), "dark": score("dark"), "aggressive": score("aggressive"),
            "timing": t if t in TIMINGS else "unsure", "genre": clean("genre", 40), "note": clean("note", 160)}


def summarize(votes: list[dict]) -> dict:
    """Median of each 1-5 score over the clips; timing is 'loose' only when most clips say so."""
    out = {}
    for k in ("busy", "dark", "aggressive"):
        v = sorted(x[k] for x in votes if x and x.get(k) is not None)
        out[k] = v[len(v) // 2] if v else None
    firm = [x["timing"] for x in votes if x and x.get("timing") in ("tight", "loose")]
    out["timing"] = Counter(firm).most_common(1)[0][0] if firm and Counter(firm).most_common(1)[0][1] * 2 > len(firm) else "unsure"
    out["genre"] = [x["genre"] for x in votes if x and x.get("genre")]
    out["notes"] = [x["note"] for x in votes if x and x.get("note")]
    out["votes"] = votes
    return out


def inbox_path(name: str) -> str | None:
    """The inbox file for a bare name, or None: no separators, no traversal, must be a real file inside INBOX."""
    if not isinstance(name, str) or not FILE_RE.match(name):
        return None
    p = os.path.realpath(os.path.join(INBOX, name))
    return p if os.path.dirname(p) == os.path.realpath(INBOX) and os.path.isfile(p) else None


def clean_question(q) -> str | None:
    """An open question for /hear: printable text, 3 to HEAR_Q_MAX characters, or None."""
    if not isinstance(q, str):
        return None
    q = re.sub(r"[^\x20-\x7e]", " ", q).strip()
    return q if 3 <= len(q) <= HEAR_Q_MAX else None


def clean_answer(raw) -> str:
    """Model text is data: keep plain punctuation (and JSON braces, so a caller can ask for JSON), cap the length."""
    return re.sub(r"[^\w ,.'&/:;()!?%+\"{}\[\]-]", "", str(getattr(raw, "text", raw) or ""))[:600].strip()


def hear_files(names) -> dict[str, str] | None:
    """{bare name: inbox path} for a /hear request, or None unless it is 1 to HEAR_MAX_FILES valid inbox names."""
    if not isinstance(names, list) or not 1 <= len(names) <= HEAR_MAX_FILES:
        return None
    out = {n: inbox_path(n) for n in names if isinstance(n, str)}
    return out if len(out) == len(names) and all(out.values()) else None


def cut_clips(src: str, d: str, tag: str = "c") -> list[str]:
    """The 16 kHz mono clips the model hears for one source file."""
    dur = float(subprocess.run(["/opt/homebrew/bin/ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", src], capture_output=True, text=True).stdout.strip() or 0)
    clips = []
    for i, st in enumerate(clip_starts(dur)):
        c = os.path.join(d, f"{tag}{i}.wav")
        subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", str(st), "-t", str(CLIP_S), "-i", src,
                        "-ac", "1", "-ar", "16000", c], check=True)
        clips.append(c)
    return clips


def hear(files: dict[str, str], question: str) -> dict:
    """Open question about each file: one model load, every clip of every file answered in free text."""
    import mlx.core as mx
    mx.set_memory_limit(48 << 30)
    mx.set_cache_limit(4 << 30)
    from mlx_vlm import generate, load
    from mlx_vlm.prompt_utils import apply_chat_template
    os.makedirs(WORK, exist_ok=True)
    t0 = time.time()
    answers = {}
    with tempfile.TemporaryDirectory(dir=WORK) as d:
        clips = {name: cut_clips(path, d, f"f{i}-") for i, (name, path) in enumerate(files.items())}
        model, processor = load(MODEL)
        try:
            prompt = apply_chat_template(processor, model.config, question, num_audios=1)
            for name, cs in clips.items():
                answers[name] = [clean_answer(generate(model, processor, prompt, audio=[c], max_tokens=HEAR_TOKENS,
                                                       temperature=0.0, verbose=False)) for c in cs]
        finally:
            del model
            mx.clear_cache()
    return {"answers": answers, "seconds": round(time.time() - t0, 1), "peak_gb": round(mx.get_peak_memory() / 2**30, 1)}


def listen(url: str | None, local: str | None = None) -> dict:
    """Vocal call for a YouTube url, or (local = a file already on disk) the draft questions."""
    import mlx.core as mx
    mx.set_memory_limit(48 << 30)
    mx.set_cache_limit(4 << 30)
    from mlx_vlm import generate, load
    from mlx_vlm.prompt_utils import apply_chat_template
    os.makedirs(WORK, exist_ok=True)
    t0 = time.time()
    question, parse, tokens = (ASK_PROMPT, parse_ask, 160) if local else (PROMPT, parse_answer, 80)
    with tempfile.TemporaryDirectory(dir=WORK) as d:
        src = local or os.path.join(d, "a.wav")
        for attempt in range(0 if local else 3):   # intermittent googlevideo 403s
            subprocess.run([YTDLP, "--no-warnings", "--socket-timeout", "30", "--no-playlist", "-f", "bestaudio",
                            "-x", "--audio-format", "wav", "-o", os.path.join(d, "a.%(ext)s"), url],
                           capture_output=True, text=True, timeout=60)
            if os.path.exists(src):
                break
            time.sleep(3)
        if not os.path.exists(src):
            raise RuntimeError("audio download failed")
        clips = cut_clips(src, d)
        model, processor = load(MODEL)
        try:
            prompt = apply_chat_template(processor, model.config, question, num_audios=1)
            votes = []
            for c in clips:
                out = generate(model, processor, prompt, audio=[c], max_tokens=tokens, temperature=0.0, verbose=False)
                votes.append(parse(getattr(out, "text", out)))
        finally:
            del model
            mx.clear_cache()
    res = summarize(votes) if local else majority(votes)
    res["seconds"] = round(time.time() - t0, 1)
    res["peak_gb"] = round(mx.get_peak_memory() / 2**30, 1)
    return res


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):   # our own log lines only
        pass

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "busy": LOCK.locked(), "model": MODEL})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        ip = self.client_address[0]
        if not allowed(ip):
            log(f"refused {ip}")
            return self._send(403, {"error": "caller not allowlisted"})
        if self.path not in ("/vocals", "/ask", "/hear"):
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(min(n, 8192 if self.path == "/hear" else 4096)) or b"{}")
        except (json.JSONDecodeError, ValueError):
            body = {}
        if not isinstance(body, dict):
            body = {}
        url, local = body.get("url", ""), None
        if self.path == "/hear":
            files, question = hear_files(body.get("files")), clean_question(body.get("question"))
            if not files or not question:
                return self._send(400, {"error": f"files: 1 to {HEAR_MAX_FILES} bare names of audio files in the inbox; "
                                                 f"question: 3 to {HEAR_Q_MAX} printable characters"})
            if not LOCK.acquire(blocking=False):
                return self._send(503, {"error": "busy"})
            try:
                res = hear(files, question)
                log(f"{ip} hear {len(files)} file(s): {question[:60]!r} ({res['seconds']}s, peak {res['peak_gb']} GB)")
                return self._send(200, res)
            except Exception as e:  # noqa: BLE001
                log(f"{ip} hear: failed {type(e).__name__}: {e}")
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})
            finally:
                LOCK.release()
        if self.path == "/ask":
            url, local = str(body.get("file", ""))[:90], inbox_path(body.get("file", ""))
            if not local:
                return self._send(400, {"error": "file must be the bare name of an audio file in the inbox"})
        elif not isinstance(url, str) or not YT_RE.match(url):
            return self._send(400, {"error": "url must be a youtube watch url"})
        if not LOCK.acquire(blocking=False):
            return self._send(503, {"error": "busy"})
        try:
            res = listen(url, local)
            log(f"{ip} {url}: " + (f"busy {res['busy']} dark {res['dark']} aggressive {res['aggressive']} timing {res['timing']}"
                                   if local else f"{res['gender']} / {res['style']} / lead={res['lead_vocal']}") +
                f" ({res['seconds']}s, peak {res['peak_gb']} GB)")
            self._send(200, res)
        except Exception as e:  # noqa: BLE001
            log(f"{ip} {url}: failed {type(e).__name__}: {e}")
            self._send(500, {"error": f"{type(e).__name__}: {e}"})
        finally:
            LOCK.release()


def selftest():
    assert clip_starts(20) == [0.0]
    assert clip_starts(255) == [36.0, 112.5, 176.2], clip_starts(255)
    assert all(s + CLIP_S <= 100 for s in clip_starts(100))
    a = parse_answer('Sure: {"lead_vocal": true, "gender": "Female", "style": "melodic singing"}')
    assert a == {"lead_vocal": True, "gender": "female", "style": "melodic singing"}, a
    assert parse_answer("no json") is None and parse_answer('{"gender": "alien"}')["gender"] == "unsure"
    m = majority([a, a, {"lead_vocal": True, "gender": "male", "style": "rapping"}])
    assert (m["lead_vocal"], m["gender"], m["style"]) == (True, "female", "melodic singing"), m
    t = majority([a, {"lead_vocal": True, "gender": "male", "style": "rapping"}])
    assert t["gender"] == "unsure" and t["style"] == "unsure"            # 1-1 tie is not a call
    assert YT_RE.match("https://www.youtube.com/watch?v=vZexE7wAvBE") and not YT_RE.match("file:///etc/passwd")
    assert allowed("127.0.0.1") and not allowed("203.0.113.9")
    assert inbox_path("../etc/passwd") is None and inbox_path("/etc/passwd") is None and inbox_path(".hidden.wav") is None
    q = parse_ask('{"busy": 4, "dark": 9, "aggressive": 2, "timing": "LOOSE", "genre": "lo-fi <b>", "note": "ok"}')
    assert q == {"busy": 4, "dark": None, "aggressive": 2, "timing": "loose", "genre": "lo-fi b", "note": "ok"}, q
    sm = summarize([q, dict(q, busy=2), dict(q, busy=5, timing="tight")])
    assert sm["busy"] == 4 and sm["timing"] == "loose" and sm["dark"] is None, sm
    assert clean_question("  what carries the hook?\n") == "what carries the hook?" and clean_question("hi") is None
    assert clean_question("x" * (HEAR_Q_MAX + 1)) is None and clean_question(["what?"]) is None
    assert clean_answer('A dusty piano loop. <script>x</script>`rm`\x00') == "A dusty piano loop. scriptx/scriptrm"
    assert clean_answer('{"gritty": 4}') == '{"gritty": 4}' and len(clean_answer("a" * 5000)) == 600
    assert hear_files([]) is None and hear_files(["../x.wav"]) is None and hear_files("a.wav") is None
    assert hear_files(["a.wav"] * (HEAR_MAX_FILES + 1)) is None and hear_files([7]) is None
    print("selftest OK")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
        sys.exit(0)
    log(f"listening on :{PORT} (model {MODEL}, MLX cap 48 GB / 4 GB cache, single flight)")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
