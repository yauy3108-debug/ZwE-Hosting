"""
ZwE Hosting backend for Render (no Docker needed).

Each bot runs as a subprocess of this service. Modules from the bot's
requirements.txt are installed with pip into the bot's own folder.

Render settings:
    Build Command: pip install -r requirements.txt
    Start Command: gunicorn server:app --workers 1 --threads 8 --bind 0.0.0.0:$PORT
    Environment:   ZWE_ADMIN_KEY = <your secret key>
"""
import json, os, re, shutil, signal, subprocess, sys, threading, zipfile
from pathlib import Path
from flask import Flask, jsonify, request, send_from_directory

BASE = Path(__file__).parent.resolve()
DATA = BASE / "data"
BOTS_DIR = DATA / "bots"
DB = DATA / "bots.json"
BOTS_DIR.mkdir(parents=True, exist_ok=True)

ADMIN_KEY = os.environ.get("ZWE_ADMIN_KEY", "change-me")
NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{2,32}$")
MAIN_RE = re.compile(r"^[A-Za-z0-9_./\-]+\.py$")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
lock = threading.Lock()
procs = {}        # bot id -> Popen
installing = {}   # bot id -> True while pip is running
cancelled = set() # bot ids stopped during install


def load():
    return json.loads(DB.read_text()) if DB.exists() else []

def save(bots):
    DB.write_text(json.dumps(bots, indent=2))

def get_bot(bid):
    return next((b for b in load() if b["id"] == bid), None)

def is_running(bid):
    p = procs.get(bid)
    return installing.get(bid, False) or (p is not None and p.poll() is None)


def kill(bid):
    cancelled.add(bid)
    p = procs.pop(bid, None)
    if p and p.poll() is None:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGTERM)
        except Exception:
            p.terminate()


def run_bot(bot):
    bid = bot["id"]
    folder = BOTS_DIR / str(bid)
    libs = folder / ".libs"
    log = open(folder / "bot.log", "ab", buffering=0)
    try:
        req = folder / "requirements.txt"
        if req.exists() and req.read_text().strip():
            log.write(b"== pip install ==\n")
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-cache-dir",
                 "--target", str(libs), "-r", "requirements.txt"],
                cwd=folder, stdout=log, stderr=subprocess.STDOUT)
            if r.returncode != 0:
                log.write(b"== pip install failed ==\n")
                return
        installing[bid] = False
        if bid in cancelled:
            return
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(folder),
               "PYTHONPATH": str(libs), "PYTHONUNBUFFERED": "1",
               "BOT_TOKEN": bot["token"]}
        log.write(b"== bot start ==\n")
        procs[bid] = subprocess.Popen(
            [sys.executable, "-u", bot["main"]], cwd=folder, env=env,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        installing[bid] = False


def start_bot(bot):
    bid = bot["id"]
    kill(bid)
    cancelled.discard(bid)
    installing[bid] = True
    threading.Thread(target=run_bot, args=(bot,), daemon=True).start()


def safe_extract(zip_path, dest):
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for m in z.namelist():
            if not (dest / m).resolve().is_relative_to(dest):
                raise ValueError("zip ထဲမှာ မလုံခြုံတဲ့ path ပါနေပါတယ်")
        z.extractall(dest)


@app.before_request
def auth():
    if request.path.startswith("/api/") and request.headers.get("X-API-Key") != ADMIN_KEY:
        return jsonify(error="API Key မှားနေပါတယ်"), 401


@app.get("/api/bots")
def list_bots():
    return jsonify(bots=[
        {"id": b["id"], "name": b["name"], "python": b["python"], "main": b["main"],
         "status": "running" if is_running(b["id"]) else "stopped"} for b in load()])


@app.post("/api/bots")
def create_bot():
    f = request.form
    name, token = f.get("name", "").strip(), f.get("token", "").strip()
    py, main = f.get("python", ""), f.get("main", "main.py").strip()
    upload = request.files.get("file")
    if not NAME_RE.match(name): return jsonify(error="Bot နာမည် မမှန်ပါ"), 400
    if not token: return jsonify(error="Bot Token ထည့်ပါ"), 400
    if not MAIN_RE.match(main) or ".." in main: return jsonify(error="Main ဖိုင်နာမည် မမှန်ပါ"), 400
    if not upload: return jsonify(error="ဖိုင်တင်ပါ"), 400

    with lock:
        bots = load()
        bid = max([b["id"] for b in bots], default=0) + 1
        folder = BOTS_DIR / str(bid)
        folder.mkdir(parents=True)
        try:
            fn = upload.filename.lower()
            if fn.endswith(".zip"):
                tmp = folder / "_upload.zip"
                upload.save(tmp)
                safe_extract(tmp, folder)
                tmp.unlink()
            elif fn.endswith(".py"):
                upload.save(folder / main)
            else:
                raise ValueError(".py သို့မဟုတ် .zip ဖိုင်သာ တင်ပါ")
            if not (folder / main).exists():
                raise ValueError(f"{main} ဖိုင်ကို မတွေ့ပါ")
            req = f.get("requirements", "").strip()
            if req:
                (folder / "requirements.txt").write_text(req + "\n")
            bot = {"id": bid, "name": name, "token": token,
                   "python": py or sys.version.split()[0], "main": main}
            bots.append(bot)
            save(bots)
            start_bot(bot)
        except Exception as e:
            shutil.rmtree(folder, ignore_errors=True)
            return jsonify(error=str(e)), 400
    return jsonify(ok=True, id=bid)


@app.post("/api/bots/<int:bid>/<action>")
def control(bid, action):
    bot = get_bot(bid)
    if not bot: return jsonify(error="Bot မတွေ့ပါ"), 404
    if action == "stop": kill(bid); installing[bid] = False
    elif action in ("start", "restart"): start_bot(bot)
    else: return jsonify(error="မသိတဲ့ action"), 400
    return jsonify(ok=True)


@app.get("/api/bots/<int:bid>/logs")
def logs(bid):
    if not get_bot(bid): return jsonify(error="Bot မတွေ့ပါ"), 404
    p = BOTS_DIR / str(bid) / "bot.log"
    text = p.read_text(errors="replace")[-20000:] if p.exists() else ""
    return jsonify(logs=text)


@app.delete("/api/bots/<int:bid>")
def delete(bid):
    with lock:
        bots = load()
        if not any(b["id"] == bid for b in bots): return jsonify(error="Bot မတွေ့ပါ"), 404
        kill(bid)
        shutil.rmtree(BOTS_DIR / str(bid), ignore_errors=True)
        save([b for b in bots if b["id"] != bid])
    return jsonify(ok=True)


@app.get("/")
def index():
    return send_from_directory(BASE, "index.html")


# Restart saved bots when the service boots
for _b in load():
    start_bot(_b)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
