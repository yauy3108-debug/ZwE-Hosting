"""
ZwE Hosting backend (Flask + Docker)

Run:
    pip install flask
    export ZWE_ADMIN_KEY="your-secret-key"
    python server.py

Requires Docker installed on the server. Each bot runs in its own
container using the official python:<version>-slim image, so any
Python version (3.8 - 3.13) and any PyPI module works.
"""
import json, os, re, shutil, subprocess, threading, zipfile
from pathlib import Path
from flask import Flask, jsonify, request, send_from_directory

BASE = Path(__file__).parent.resolve()
DATA = BASE / "data"
BOTS_DIR = DATA / "bots"
DB = DATA / "bots.json"
BOTS_DIR.mkdir(parents=True, exist_ok=True)

ADMIN_KEY = os.environ.get("ZWE_ADMIN_KEY", "ZwEMhan")
VERSIONS = ["3.8", "3.9", "3.10", "3.11", "3.12", "3.13"]
NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{2,32}$")
MAIN_RE = re.compile(r"^[A-Za-z0-9_./\-]+\.py$")
MAX_UPLOAD_MB = 20

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
lock = threading.Lock()


# ---------- tiny JSON "database" ----------
def load():
    return json.loads(DB.read_text()) if DB.exists() else []

def save(bots):
    DB.write_text(json.dumps(bots, indent=2))

def get_bot(bid):
    return next((b for b in load() if b["id"] == bid), None)

def cname(bid):
    return f"zwe-bot-{bid}"

def docker(*args, check=False):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)

def is_running(bid):
    r = docker("inspect", "-f", "{{.State.Running}}", cname(bid))
    return r.returncode == 0 and r.stdout.strip() == "true"


# ---------- auth ----------
@app.before_request
def auth():
    if request.path.startswith("/api/") and request.headers.get("X-API-Key") != ADMIN_KEY:
        return jsonify(error="API Key မှားနေပါတယ်"), 401


# ---------- container control ----------
def start_container(bot):
    docker("rm", "-f", cname(bot["id"]))
    cmd = f'pip install --no-cache-dir -r requirements.txt; exec python -u "{bot["main"]}"'
    r = docker(
        "run", "-d", "--name", cname(bot["id"]),
        "--restart", "unless-stopped",
        "--memory", "256m", "--cpus", "0.5", "--pids-limit", "128",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "-v", f'{BOTS_DIR / str(bot["id"])}:/app',
        "-w", "/app",
        "-e", f'BOT_TOKEN={bot["token"]}',
        f'python:{bot["python"]}-slim',
        "sh", "-c", cmd,
    )
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or "docker run failed")


def safe_extract(zip_path, dest):
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for m in z.namelist():
            if not (dest / m).resolve().is_relative_to(dest):
                raise ValueError("zip ထဲမှာ မလုံခြုံတဲ့ path ပါနေပါတယ်")
        z.extractall(dest)


# ---------- routes ----------
@app.get("/api/bots")
def list_bots():
    out = []
    for b in load():
        out.append({"id": b["id"], "name": b["name"], "python": b["python"], "main": b["main"],
                    "status": "running" if is_running(b["id"]) else "stopped"})
    return jsonify(bots=out)


@app.post("/api/bots")
def create_bot():
    f = request.form
    name, token, py, main = f.get("name", "").strip(), f.get("token", "").strip(), f.get("python", ""), f.get("main", "main.py").strip()
    upload = request.files.get("file")
    if not NAME_RE.match(name): return jsonify(error="Bot နာမည် မမှန်ပါ"), 400
    if not token: return jsonify(error="Bot Token ထည့်ပါ"), 400
    if py not in VERSIONS: return jsonify(error="Python ဗားရှင်း မမှန်ပါ"), 400
    if not MAIN_RE.match(main) or ".." in main: return jsonify(error="Main ဖိုင်နာမည် မမှန်ပါ"), 400
    if not upload: return jsonify(error="ဖိုင်တင်ပါ"), 400

    with lock:
        bots = load()
        bid = max([b["id"] for b in bots], default=0) + 1
        folder = BOTS_DIR / str(bid)
        folder.mkdir(parents=True)
        try:
            if upload.filename.lower().endswith(".zip"):
                tmp = folder / "_upload.zip"
                upload.save(tmp)
                safe_extract(tmp, folder)
                tmp.unlink()
            elif upload.filename.lower().endswith(".py"):
                upload.save(folder / main)
            else:
                raise ValueError(".py သို့မဟုတ် .zip ဖိုင်သာ တင်ပါ")
            if not (folder / main).exists():
                raise ValueError(f"{main} ဖိုင်ကို မတွေ့ပါ")

            req = f.get("requirements", "").strip()
            if req:
                (folder / "requirements.txt").write_text(req + "\n")
            elif not (folder / "requirements.txt").exists():
                (folder / "requirements.txt").write_text("")

            bot = {"id": bid, "name": name, "token": token, "python": py, "main": main}
            start_container(bot)
            bots.append(bot)
            save(bots)
        except Exception as e:
            shutil.rmtree(folder, ignore_errors=True)
            return jsonify(error=str(e)), 400
    return jsonify(ok=True, id=bid)


@app.post("/api/bots/<int:bid>/<action>")
def control(bid, action):
    bot = get_bot(bid)
    if not bot: return jsonify(error="Bot မတွေ့ပါ"), 404
    try:
        if action == "stop": docker("stop", cname(bid))
        elif action in ("start", "restart"): start_container(bot)
        else: return jsonify(error="မသိတဲ့ action"), 400
    except Exception as e:
        return jsonify(error=str(e)), 500
    return jsonify(ok=True)


@app.get("/api/bots/<int:bid>/logs")
def logs(bid):
    if not get_bot(bid): return jsonify(error="Bot မတွေ့ပါ"), 404
    r = docker("logs", "--tail", "300", cname(bid))
    return jsonify(logs=(r.stdout + r.stderr)[-20000:])


@app.delete("/api/bots/<int:bid>")
def delete(bid):
    with lock:
        bots = load()
        if not any(b["id"] == bid for b in bots): return jsonify(error="Bot မတွေ့ပါ"), 404
        docker("rm", "-f", cname(bid))
        shutil.rmtree(BOTS_DIR / str(bid), ignore_errors=True)
        save([b for b in bots if b["id"] != bid])
    return jsonify(ok=True)


@app.get("/")
def index():
    return send_from_directory(BASE, "index.html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
