"""A point-and-click page for people who do not use a terminal:   python describe_rename.py --ui

It starts a small web server that listens on this computer only (127.0.0.1), opens the page in your browser and lets you
  * list your Drive folders, say what the photos are (the "event"), choose what should happen,
  * add sample photos of the people it should recognise,
  * press Start, watch the progress, tick or untick what should be written, and stop at any time.
Nothing is reinvented: the page edits settings.toml and starts the same tool (describe_rename.py --ui-events) as a
background process, reading its progress (uiproto.py) and sending back your answers.

Safety: the server answers only requests that carry a secret token (it is in the address that opens the page), only for
the host names 127.0.0.1 / localhost, and it never listens on the network.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import uiproto
from .errors import ConfigError
from .describers import unreachable
from .localnet import urlopen
from .faces import OTHERS
from .folders import DEFAULT_CONFIG, extract_folder_id, find_config, load_config, tomllib
from .naming import make_slug
from .review import preview_id
from .settings import SETTINGS, resolve_faces_dir
from .smart import is_auth_error

SCRIPT = Path(__file__).resolve().parent.parent / "describe_rename.py"
UI_DIR = Path(__file__).resolve().parent / "ui"
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
MAX_UPLOAD = 20 * 1024 * 1024
MAX_LOG_LINES = 3000
NAME_OK = re.compile(r"^[\w][\w .\-]{0,59}$", re.UNICODE)          # a person / file name: letters, digits, space . - _


# --------------------------------------------------------------------------
# settings.toml, read and written without losing anything the page does not know about
# --------------------------------------------------------------------------
def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    return json.dumps(str(v), ensure_ascii=False)                  # a JSON string is a valid TOML basic string


def dump_config(top: dict, folders: list) -> str:
    lines = ["# settings.toml - written by the browser page (describe_rename.py --ui).",
             "# You can still edit it by hand; see settings.example.toml for every option.", ""]
    lines += [f"{k} = {toml_value(v)}" for k, v in top.items()]
    for f in folders:
        lines += ["", "[[folders]]"] + [f"{k} = {toml_value(v)}" for k, v in f.items()]
    return "\n".join(lines) + "\n"


def read_config(path: Path) -> tuple:
    """(top-level settings, folders) exactly as written in the file; ({}, []) when there is no file."""
    if not path or not path.is_file():
        return {}, []
    if tomllib is None:
        raise ConfigError("reading settings.toml needs Python 3.11+ (or: pip install tomli)")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigError(f"{path.name} cannot be read: {exc}")
    folders = data.pop("folders", [])
    return data, folders if isinstance(folders, list) else []


def validate_text(text: str, where: Path) -> None:
    """Parse + check settings text exactly like a real run would, without touching the real file."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d) / where.name
        tmp.write_text(text, encoding="utf-8")
        load_config(tmp)


def save_text(path: Path, text: str) -> None:
    """Write atomically; the previous version stays next to it as <name>.bak."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def merged_config(old_top: dict, form_top: dict, form_folders: list) -> tuple:
    """The page's values on top of what the file had. A value equal to the built-in default is not written
    unless the file already had that key, so the file stays short."""
    top = dict(old_top)
    for key, value in form_top.items():
        if key not in SETTINGS:
            continue
        if value is None or value == "":                          # empty on the page = use the built-in default
            top.pop(key, None)
            continue
        if value == SETTINGS[key].default and key not in top:
            continue
        top[key] = value
    folders = []
    for raw in form_folders:
        fid = extract_folder_id(str(raw.get("id", "")))
        item = {"id": fid}
        for key in ("name", "event", "note", "extra_context", "remote"):
            val = " ".join(str(raw.get(key, "")).split()) if key != "note" else str(raw.get(key, "")).strip()
            if val:
                item[key] = val
        if raw.get("recursive"):
            item["recursive"] = True
        folders.append(item)
    return top, folders


# --------------------------------------------------------------------------
# the running tool
# --------------------------------------------------------------------------
class Session:
    """At most one run at a time; its events are kept until the next run starts."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.events: list = []
        self.run_id = 0
        self.exit_code = None
        self.logs = 0
        self.previews: dict = {}          # preview id -> picture file, for the photos of the batch being reviewed

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def add(self, event: dict) -> None:
        with self.lock:
            self.events.append(event)

    def start(self, cmd: list, cwd: Path) -> None:
        with self.lock:
            if self.running:
                raise ConfigError("a run is already going")
            self.events, self.exit_code, self.logs = [], None, 0
            self.previews = {}
            self.run_id += 1
            env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self.proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                         bufsize=1, creationflags=flags)
            proc, run_id = self.proc, self.run_id
        threading.Thread(target=self._read, args=(proc, run_id), daemon=True).start()

    def _read(self, proc, run_id: int) -> None:
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            if line.startswith(uiproto.PREFIX):
                try:
                    event = json.loads(line[len(uiproto.PREFIX):])
                except ValueError:
                    continue
            elif line.strip():
                self.logs += 1
                if self.logs > MAX_LOG_LINES:
                    continue
                event = {"kind": "log", "line": line}
            else:
                continue
            if event.get("kind") == "ask":
                event = self._publish_previews(event)
            if self.run_id == run_id:
                self.add(event)
        code = proc.wait()
        for pipe in (proc.stdout, proc.stdin):
            try:
                pipe.close()
            except OSError:
                pass
        if self.run_id == run_id:
            self.exit_code = code
            self.add({"kind": "exit", "code": code})

    def _publish_previews(self, event: dict) -> dict:
        """The tool names preview files by path; the page only ever gets an id, and /api/preview serves just the
        files the tool announced here - never a path the page chose."""
        previews = {}
        for item in event.get("items", []):
            path = item.pop("thumb_path", "")
            if path and Path(path).is_file():
                tid = preview_id(item.get("key", ""))
                previews[tid] = Path(path)
                item["thumb"] = tid
        self.previews = previews
        return event

    def answer(self, message: dict) -> bool:
        if not self.running:
            return False
        try:
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def stop(self) -> None:
        proc = self.proc
        if not proc or proc.poll() is not None:
            return
        try:
            proc.stdin.close()                       # a pending question is answered with "stop"
        except OSError:
            pass
        if os.name != "nt":
            proc.send_signal(signal.SIGINT)          # the tool finishes the image in progress and saves
        else:
            proc.terminate()

        def reaper():
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        threading.Thread(target=reaper, daemon=True).start()


class Reconnect:
    """`rclone config reconnect <remote>:` in the background: rclone opens Google's sign-in page in the browser and
    saves the new login itself when you press Allow. Its output is kept so the page can show the link if needed."""

    def __init__(self):
        self.proc = None
        self.lines: list = []
        self.lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, rclone: str, remote: str) -> None:
        if self.running:
            return
        self.lines = []
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self.proc = subprocess.Popen([rclone, "config", "reconnect", f"{remote}:", "--auto-confirm"], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                         errors="replace", creationflags=flags)
        except OSError as exc:
            raise ConfigError(f"could not start rclone: {exc}")
        proc = self.proc
        threading.Thread(target=self._read, args=(proc,), daemon=True).start()
        threading.Timer(600, lambda: proc.poll() is None and proc.kill()).start()      # nobody answered Google: give up

    def _read(self, proc) -> None:
        for line in proc.stdout:
            if line.strip():
                with self.lock:
                    self.lines.append(line.rstrip())
        proc.wait()
        try:
            proc.stdout.close()
        except OSError:
            pass

    def status(self) -> dict:
        with self.lock:
            lines = self.lines[-25:]
        return {"running": self.running, "lines": lines, "code": None if self.proc is None or self.running else self.proc.returncode}

    def stop(self) -> None:
        if self.running:
            self.proc.kill()


# --------------------------------------------------------------------------
# the server
# --------------------------------------------------------------------------
class App:
    def __init__(self, config_path: Path, home: Path, token: str):
        self.config_path, self.home, self.token = config_path, home, token
        self.session = Session()
        self.reconnect = Reconnect()
        self.server = None

    # ---- settings
    def state(self) -> dict:
        top, folders = read_config(self.config_path if self.config_path.is_file() else None)
        return {
            "config_path": str(self.config_path), "exists": self.config_path.is_file(), "home": str(self.home),
            "settings": top, "folders": folders,
            "defaults": {k: s.default for k, s in SETTINGS.items()},
            "choices": {k: list(s.choices) for k, s in SETTINGS.items() if s.choices},
            "running": self.session.running,
        }

    def save(self, body: dict) -> dict:
        old_top, _ = read_config(self.config_path if self.config_path.is_file() else None)
        top, folders = merged_config(old_top, body.get("settings", {}), body.get("folders", []))
        text = dump_config(top, folders)
        validate_text(text, self.config_path)
        save_text(self.config_path, text)
        return {"ok": True}

    # ---- files that can be edited as text
    def files(self) -> list:
        names = [self.config_path.name]
        for p in sorted(self.home.iterdir()):
            if p.is_file() and p.suffix.lower() in (".md", ".txt") and p.name not in names:
                names.append(p.name)
        return names

    def file_path(self, name: str) -> Path:
        if name not in self.files() and name != self.config_path.name:
            raise ConfigError("that file is not on the list")
        return self.home / name if name != self.config_path.name else self.config_path

    # ---- checks shown as chips at the top
    def check(self) -> dict:
        top, _ = read_config(self.config_path if self.config_path.is_file() else None)
        get = lambda k: top.get(k, SETTINGS[k].default)       # noqa: E731
        out = {}
        rclone = str(get("rclone") or "rclone")
        found = shutil.which(rclone)
        remotes = []
        if found:
            try:
                res = subprocess.run([found, "listremotes"], capture_output=True, text=True, timeout=20)
                remotes = [r.strip().rstrip(":") for r in res.stdout.splitlines() if r.strip()]
            except (OSError, subprocess.SubprocessError):
                pass
        wanted = str(get("drive_remote") or "")
        out["rclone"] = {"ok": bool(found), "remotes": remotes, "wanted": wanted,
                         "drive_ok": bool(found) and (wanted in remotes if wanted else len(remotes) == 1),
                         "text": "rclone found" if found else f"rclone not found ('{rclone}') - install it from rclone.org"}
        out["model"] = self.check_model(get)
        try:
            fdir = resolve_faces_dir(str(get("faces") or ""), self.home) or str(self.home / "faces")
        except ConfigError:
            fdir = str(self.home / "faces")
        people = len([p for p in Path(fdir).iterdir() if p.is_dir()]) if Path(fdir).is_dir() else 0
        import importlib.util
        have = all(importlib.util.find_spec(m) for m in ("onnxruntime", "numpy", "PIL"))
        out["faces"] = {"ok": have, "people": people, "text": f"{people} people" if have else
                        "face recognition needs:  pip install onnxruntime numpy pillow"}
        out["python"] = sys.executable                  # which Python (which venv) this page is running on
        return out

    def drive_remote(self) -> tuple:
        """(rclone binary, remote name) from settings; the remote is the only one rclone has if none is set."""
        top, _ = read_config(self.config_path if self.config_path.is_file() else None)
        binary = shutil.which(str(top.get("rclone") or "rclone"))
        if not binary:
            raise ConfigError("rclone was not found - install it from rclone.org")
        remote = str(top.get("drive_remote") or "")
        if not remote:
            res = subprocess.run([binary, "listremotes"], capture_output=True, text=True, timeout=20)
            names = [r.strip().rstrip(":") for r in res.stdout.splitlines() if r.strip()]
            if len(names) != 1:
                raise ConfigError("choose your Google Drive on the Setup tab first")
            remote = names[0]
        return binary, remote

    def login_test(self) -> dict:
        """Does Google still accept the saved login? (`rclone about` makes rclone renew the access token itself.)"""
        try:
            binary, remote = self.drive_remote()
        except ConfigError as exc:
            return {"ok": False, "expired": False, "text": str(exc)}
        try:
            res = subprocess.run([binary, "about", f"{remote}:"], capture_output=True, text=True, timeout=45,
                                 stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "expired": False, "text": f"could not test the login: {exc}", "remote": remote}
        if res.returncode == 0:
            return {"ok": True, "expired": False, "text": "Google login works", "remote": remote}
        expired = is_auth_error(res.stderr)
        return {"ok": False, "expired": expired, "remote": remote,
                "text": "Google login expired - reconnect it" if expired else (res.stderr.strip().splitlines() or ["rclone failed"])[-1][:200]}

    def start_reconnect(self) -> dict:
        binary, remote = self.drive_remote()
        self.reconnect.start(binary, remote)
        return {"ok": True, "remote": remote}

    @staticmethod
    def check_model(get) -> dict:
        describer = str(get("describer"))
        urls = []
        if describer in ("auto", "openai", "llama-server", "local"):
            urls.append(("openai", str(get("api_url")).rstrip("/") + "/models"))
        if describer in ("auto", "ollama"):
            urls.append(("ollama", str(get("ollama_url")).rstrip("/") + "/api/tags"))
        if describer in ("mock", "command"):
            return {"ok": True, "text": f"describer: {describer}", "models": []}
        key = str(get("api_key") or os.environ.get("DESCRIBE_API_KEY", "")).strip()
        tried = []
        for kind, url in urls:
            headers = {"User-Agent": "describe-rename-tool/1.0"}
            if key and kind == "openai":
                headers["Authorization"] = f"Bearer {key}"          # a hosted API wants the key even for /models
            try:
                with urlopen(urllib.request.Request(url, headers=headers), timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                names = [m.get("id") or m.get("name") for m in (data.get("data") or data.get("models") or [])]
                return {"ok": True, "kind": kind, "models": [n for n in names if n],
                        "text": f"model server ready ({names[0] if names else kind})"}
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code in (401, 403):             # the server is there, but it does not accept the key
                    why = "no key was found (.env DESCRIBE_API_KEY / settings.toml api_key), so it" if not key else "it"
                    return {"ok": False, "kind": kind, "models": [], "text": f"the model server answered but {why} rejected the API key - check the key (.env or settings.toml)"}
                return {"ok": True, "kind": kind, "models": [], "text": "model server answered"}   # it is up; some do not offer /models
            except Exception as exc:
                tried.append(unreachable(url.rsplit("/", 1)[0] if kind == "openai" else url, exc))
                continue
        return {"ok": False, "models": [], "tried": tried,
                "text": "no model server answered: " + "; ".join(tried)}

    # ---- faces
    def faces_dir(self) -> Path:
        top, _ = read_config(self.config_path if self.config_path.is_file() else None)
        try:
            return Path(resolve_faces_dir(str(top.get("faces", "")), self.home) or self.home / "faces")
        except ConfigError:
            return self.home / "faces"

    def person_dir(self, name: str) -> Path:
        if not NAME_OK.match(name or "") or name.strip() != name:
            raise ConfigError("use letters, digits, spaces, - or _ for a name")
        return self.faces_dir() / name

    def faces(self) -> dict:
        root = self.faces_dir()
        people = []
        if root.is_dir():
            for d in sorted(p for p in root.iterdir() if p.is_dir()):
                files = sorted(f.name for f in d.iterdir() if f.is_file() and f.suffix.lower() in PHOTO_EXTS)
                people.append({"name": d.name, "count": len(files), "files": files[:40]})
        return {"dir": str(root), "people": people}

    # ---- find people (extract.py keeps what it found in <workdir>/extract; the page only reads it and names people)
    def workdir(self) -> Path:
        """Where the tool keeps its work - the same folder a run resolves (settings.toml's workdir, else a fixed one)."""
        top, _ = read_config(self.config_path if self.config_path.is_file() else None)
        raw = str(top.get("workdir") or "").strip()
        if not raw:
            return self.home / "describe_rename_work"
        path = Path(raw).expanduser()
        return path if path.is_absolute() else self.home / path

    def extract_cfg(self) -> dict:
        top, _ = read_config(self.config_path if self.config_path.is_file() else None)

        def get(key, cast):
            try:
                return cast(top.get(key, SETTINGS[key].default))
            except (TypeError, ValueError):
                return cast(SETTINGS[key].default)
        return {"min_photos": get("extract_min_photos", int), "keep_min": get("extract_keep_min", int),
                "keep_max": get("extract_keep_max", int), "threshold": get("extract_threshold", float)}

    def open_extract(self):
        """The store of found people, or None when no scan has been done yet (nothing is created)."""
        from .extract import Store, store_dir
        folder = store_dir(self.workdir())
        return Store(folder) if (folder / "people.sqlite3").is_file() else None

    def extract_people(self) -> dict:
        from . import extract as X
        cfg = self.extract_cfg()
        out = {"running": self.session.running, "min_photos": cfg["min_photos"], "people": [], "named": [], "stats": None,
               "folder": str(X.staging_dir(self.workdir()))}
        store = self.open_extract()
        if store is None:
            return out
        try:
            out["people"] = X.found_people(store, cfg["min_photos"])
            out["named"] = [{"name": p["name"], "photos": p["photos"]} for p in X.ranked(store, 1) if p["status"] == "named"]
            out["stats"] = store.stats()
        finally:
            store.close()
        return out

    def extract_change(self, body: dict, action: str) -> dict:
        """name / ignore / drop. Refused while a scan is running (it is writing the same file)."""
        from . import extract as X
        if self.session.running:
            raise ConfigError("a scan is running - stop it or wait until it has finished")
        cfg = self.extract_cfg()
        store = self.open_extract()
        if store is None:
            raise ConfigError("nothing has been scanned yet")
        try:
            if action == "drop":
                X.drop_face(store, self._int(body.get("face"), "picture"), cfg["keep_min"], cfg["keep_max"], cfg["threshold"])
                return {"ok": True}
            person = self._int(body.get("person"), "person")
            row = store.db.execute("SELECT status FROM people WHERE id=?", (person,)).fetchone()
            if row is None or row["status"] != "open":
                raise ConfigError("that person is no longer waiting for a name - the list is out of date")
            if action == "ignore":
                X.ignore_person(store, person)
                return {"ok": True}
            name = str(body.get("name", "")).strip()
            if name.lower() == OTHERS:
                raise ConfigError(f"'{OTHERS}' is reserved for faces that must never be recognised")
            copied = X.name_person(store, person, self.person_dir(name))
            return {"ok": True, "copied": copied, "name": name}
        finally:
            store.close()

    @staticmethod
    def _int(value, what: str) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ConfigError(f"no such {what}")

    # ---- review: what file name a title / description would give (the same rule the write step uses)
    def name_preview(self, body: dict) -> dict:
        top, _ = read_config(self.config_path if self.config_path.is_file() else None)
        get = lambda k: top.get(k, SETTINGS[k].default)       # noqa: E731
        try:
            max_words, max_chars = int(get("max_words")), int(get("max_chars"))
        except (TypeError, ValueError):
            max_words, max_chars = int(SETTINGS["max_words"].default), int(SETTINGS["max_chars"].default)
        short = str(body.get("short") or "")[:2000]
        description = str(body.get("description") or "")[:4000]
        slug = make_slug(short.strip() or description, max_words, max_chars)
        ext = posixpath.splitext(str(body.get("original") or ""))[1]
        return {"name": slug + ext if slug else ""}

    # ---- starting a run
    def start(self, body: dict) -> dict:
        if not self.config_path.is_file():
            raise ConfigError("save your folders on the Setup tab first")
        mode = body.get("mode", "review")
        cmd = [sys.executable, "-X", "utf8", str(SCRIPT), "--config", str(self.config_path), "--ui-events"]
        if mode == "extract":                      # "Find people": scan the folders, describe nothing
            cmd.append("--extract")
            try:
                limit = int(body.get("limit") or 0)
            except (TypeError, ValueError):
                raise ConfigError("the number of photos to scan must be a whole number")
            if not 0 <= limit <= 1_000_000:
                raise ConfigError("the number of photos to scan must be between 0 and 1,000,000")
            if limit:
                cmd += ["--extract-limit", str(limit)]
            if body.get("reset"):
                cmd.append("--extract-reset")
        else:
            if mode == "preview":
                cmd.append("--dry-run")
            elif mode == "auto":
                cmd.append("--yes")
            if body.get("redo"):
                cmd += ["--overwrite-description", "--reset-state"]
        _, folders = read_config(self.config_path)
        chosen = [str(x) for x in body.get("folders", [])]
        if chosen and len(chosen) != len(folders):
            for fid in chosen:
                cmd += ["--folder-id", fid]
        self.session.start(cmd, self.home)
        return {"ok": True, "run_id": self.session.run_id}

    def quit(self) -> None:
        self.session.stop()
        self.reconnect.stop()
        threading.Thread(target=self.server.shutdown, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    app: App = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    # -- plumbing
    def _json(self, obj, code=200) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, code: int, message: str) -> None:
        self._json({"error": message}, code)

    def _allowed(self, url) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if host not in ("127.0.0.1", "localhost"):                 # DNS-rebinding guard
            return False
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost"):
            return False
        token = self.headers.get("X-Token") or parse_qs(url.query).get("t", [""])[0]
        return secrets.compare_digest(token, self.app.token)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_UPLOAD:
            raise ConfigError("that file is too big (20 MB at most)")
        return self.rfile.read(n) if n else b""

    def _read_json(self) -> dict:
        raw = self._body()
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            raise ConfigError("the page sent something unreadable")
        return data if isinstance(data, dict) else {}

    def _dispatch(self, method: str) -> None:
        url = urlparse(self.path)
        if url.path == "/favicon.ico":                              # browsers ask for it without the token: just say "none"
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not self._allowed(url):
            if method == "GET" and not url.path.startswith("/api/"):   # someone opened the bare address: explain, do not show JSON
                page = ("<!DOCTYPE html><meta charset=utf-8><title>Photo describer</title><body style='font:16px system-ui;max-width:34em;margin:4em auto'>"
                        "<h2>This link has expired</h2><p>The page needs its private link, which changes every time the program starts. "
                        "Close this tab and start the program again (double-click Start-Interface.bat); it opens the right link by itself.</p>").encode()
                self.send_response(403)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return
            return self._fail(403, "forbidden")
        try:
            if method == "GET" and url.path == "/":
                page = (UI_DIR / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(page)
                return
            handler = getattr(self, "api_" + url.path.removeprefix("/api/").replace("/", "_"), None) \
                if url.path.startswith("/api/") else None
            if handler is None:
                return self._fail(404, "not found")
            handler(url, parse_qs(url.query))
        except ConfigError as exc:
            self._fail(400, str(exc))
        except Exception as exc:                                    # never leave the page hanging
            self._fail(500, f"{type(exc).__name__}: {exc}")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    # -- API
    def api_state(self, url, q):
        self._json(self.app.state())

    def api_save(self, url, q):
        try:
            self._json(self.app.save(self._read_json()))
        except ConfigError as exc:
            self._fail(400, str(exc))

    def api_check(self, url, q):
        self._json(self.app.check())

    def api_login_test(self, url, q):
        self._json(self.app.login_test())

    def api_reconnect(self, url, q):
        self._json(self.app.start_reconnect())

    def api_reconnect_status(self, url, q):
        self._json(self.app.reconnect.status())

    def api_files(self, url, q):
        self._json({"files": self.app.files()})

    def api_file(self, url, q):
        if self.command == "GET":
            path = self.app.file_path(q.get("name", [""])[0])
            self._json({"name": path.name, "text": path.read_text(encoding="utf-8") if path.is_file() else ""})
            return
        body = self._read_json()
        path = self.app.file_path(str(body.get("name", "")))
        text = str(body.get("text", ""))
        if path == self.app.config_path:
            validate_text(text, path)
        save_text(path, text)
        self._json({"ok": True})

    def api_run(self, url, q):
        self._json(self.app.start(self._read_json()))

    def api_events(self, url, q):
        s = self.app.session
        since = int(q.get("since", ["0"])[0] or 0)
        run_id = int(q.get("run", ["0"])[0] or 0)
        if run_id != s.run_id:                                      # a new run started: send it from the top
            since = 0
        with s.lock:
            events = s.events[since:]
            total = len(s.events)
        self._json({"run": s.run_id, "events": events, "next": total, "running": s.running, "exit": s.exit_code})

    def api_answer(self, url, q):
        ok = self.app.session.answer(self._read_json())
        self._json({"ok": ok})

    def api_name_preview(self, url, q):
        self._json(self.app.name_preview(self._read_json()))

    def api_preview(self, url, q):
        path = self.app.session.previews.get(q.get("id", [""])[0])
        if path is None or not path.is_file():
            return self._fail(404, "not found")
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
                                           ".bmp": "image/bmp"}.get(path.suffix.lower(), "image/jpeg"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=300")
        self.end_headers()
        self.wfile.write(data)

    def api_stop(self, url, q):
        self.app.session.stop()
        self._json({"ok": True})

    def api_quit(self, url, q):
        self._json({"ok": True})
        self.app.quit()

    # -- faces
    def api_faces(self, url, q):
        self._json(self.app.faces())

    def api_faces_person(self, url, q):
        name = str(self._read_json().get("name", "")).strip()
        self.app.person_dir(name).mkdir(parents=True, exist_ok=True)
        self._json({"ok": True})

    def api_faces_upload(self, url, q):
        folder = self.app.person_dir(q.get("person", [""])[0])
        original = Path(q.get("file", ["photo.jpg"])[0]).name
        stem, ext = Path(original).stem[:40] or "photo", Path(original).suffix.lower()
        if ext not in PHOTO_EXTS:
            raise ConfigError(f"{original}: only {', '.join(sorted(PHOTO_EXTS))} photos can be used")
        data = self._body()
        if not data:
            raise ConfigError("empty file")
        folder.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w.\- ]", "_", stem) or "photo"
        target, n = folder / f"{safe}{ext}", 1
        while target.exists():
            n += 1
            target = folder / f"{safe}-{n}{ext}"
        target.write_bytes(data)
        self._json({"ok": True, "file": target.name})

    def api_faces_delete(self, url, q):
        body = self._read_json()
        folder = self.app.person_dir(str(body.get("person", "")))
        if not folder.is_dir():
            raise ConfigError("no such person")
        if body.get("file"):
            target = folder / Path(str(body["file"])).name
            if target.is_file() and target.suffix.lower() in PHOTO_EXTS:
                target.unlink()
        else:
            shutil.rmtree(folder)
        self._json({"ok": True})

    def api_faces_img(self, url, q):
        folder = self.app.person_dir(q.get("person", [""])[0])
        target = folder / Path(q.get("file", [""])[0]).name
        if not target.is_file() or target.suffix.lower() not in PHOTO_EXTS:
            return self._fail(404, "not found")
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", {".png": "image/png", ".webp": "image/webp", ".bmp": "image/bmp"}.get(
            target.suffix.lower(), "image/jpeg"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=60")
        self.end_headers()
        self.wfile.write(data)


    # -- find people
    def api_extract_people(self, url, q):
        self._json(self.app.extract_people())

    def api_extract_img(self, url, q):
        from .extract import store_dir
        try:
            face = int(q.get("id", [""])[0])
        except ValueError:
            return self._fail(404, "not found")
        target = store_dir(self.app.workdir()) / "crops" / f"{face}.jpg"      # only ever <id>.jpg inside the crops folder
        if not target.is_file():
            return self._fail(404, "not found")
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=300")
        self.end_headers()
        self.wfile.write(data)

    def api_extract_name(self, url, q):
        self._json(self.app.extract_change(self._read_json(), "name"))

    def api_extract_ignore(self, url, q):
        self._json(self.app.extract_change(self._read_json(), "ignore"))

    def api_extract_drop(self, url, q):
        self._json(self.app.extract_change(self._read_json(), "drop"))


class _Server(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR lets a second program bind a port that is already in use, and the browser then talks to
    # the OLD one (with its old secret). So: never share a port.
    allow_reuse_address = os.name != "nt"


def make_server(config_path: Path, port: int = 0, token: str = "") -> tuple:
    """(server, app). Uses `port` (0 = any free one, the default), else any free port. Listens on 127.0.0.1 only."""
    app = App(config_path, config_path.parent, token or secrets.token_urlsafe(18))
    handler = type("BoundHandler", (Handler,), {"app": app})
    try:
        server = _Server(("127.0.0.1", port), handler)
    except OSError:
        server = _Server(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    app.server = server
    return server, app


def serve(args) -> int:
    from .runner import SCRIPT_DIR
    try:
        found = find_config(args.config, SCRIPT_DIR)
    except ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    config_path = (found or SCRIPT_DIR / DEFAULT_CONFIG).resolve()
    server, app = make_server(config_path, args.ui_port)
    url = f"http://127.0.0.1:{server.server_address[1]}/?t={app.token}"
    print(f"\n  The page is open at  {url}\n  Settings file: {config_path}\n  Keep this window open while you use it; close it (or press Quit on the page) to stop.\n")
    if not args.ui_no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.session.stop()
        server.server_close()
    return 0
