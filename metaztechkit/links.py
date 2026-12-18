"""Pairing of one Blender with its own Painter, PureRef and Claude Code, without bpy (testable on its own).

Every Blender gets its own BlenderMCP port. The Painter and Claude it starts get ports of their own, written to a
session file per job: %LOCALAPPDATA%\\MetaZtech\\sessions\\<SKU>.json. Workbench's Close job reads the same file.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import secrets
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BLENDER_PORTS = range(9876, 9950)
LINK_PORTS = range(27290, 27390)     # MetaZtech Link in Painter (never MadPlugin's 27190 or sp_bridge's 27182)
BRIDGE_PORTS = range(27390, 27490)   # SP-MCP sp_bridge in Painter, for Claude
MCP_PORTS = range(27490, 27590)      # substance-painter-mcp bridge, when that plugin is installed too
VIEWER_PORTS = range(27590, 27690)   # GLB viewer page, served by Blender
CREATE_NO_WINDOW = 0x08000000
PLUGIN_NAME = "metaztech_link.py"


# ---------- ports ----------

def port_free(port: int) -> bool:
    """True when nothing listens on 127.0.0.1:port and it can be bound without SO_REUSEADDR."""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        return False
    except OSError:
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_port(ports, taken=()) -> int:
    for p in ports:
        if p not in taken and port_free(p):
            return p
    raise RuntimeError(f"No free port between {ports.start} and {ports.stop - 1}")


def port_up(port: int | None) -> bool:
    if not port:
        return False
    try:
        socket.create_connection(("127.0.0.1", int(port)), timeout=0.5).close()
        return True
    except OSError:
        return False


# ---------- session file ----------

def sessions_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    d = Path(base) / "MetaZtech" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def session_path(sku: str) -> Path:
    return sessions_dir() / f"{sku}.json"


def read_session(sku: str) -> dict:
    try:
        return json.loads(session_path(sku).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_session(sku: str, **changes) -> dict:
    data = read_session(sku)
    data.update(changes)
    data["sku"] = sku
    p = session_path(sku)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return data


def pid_alive(pid: int | None, name: str = "") -> bool:
    """True when pid runs (and its exe name starts with `name`, so a reused pid doesn't count)."""
    if not pid:
        return False
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False
    out = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"], capture_output=True,
                         text=True, creationflags=CREATE_NO_WINDOW).stdout
    return f'"{int(pid)}"' in out and out.strip().strip('"').lower().startswith(name.lower())


# ---------- Painter link (HTTP, JSON) ----------

def link_call(port: int, path: str, data: dict | None = None, timeout: float = 30.0) -> dict:
    """POST to MetaZtech Link (GET when data is None). Returns its JSON; raises RuntimeError with a plain reason."""
    url = f"http://127.0.0.1:{port}{path}"
    if data is None:
        req = urllib.request.Request(url)
    else:
        req = urllib.request.Request(url, json.dumps(data).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except ValueError:
            body = {"ok": False, "error": f"Painter answered {e.code}"}
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"Painter's MetaZtech Link did not answer on port {port}: {e}") from e
    if not body.get("ok"):
        raise RuntimeError(body.get("error") or "Painter refused")
    return body


def painter_python_dir() -> Path:
    """Documents\\Adobe\\Adobe Substance 3D Painter\\python (Documents may be moved, e.g. to OneDrive)."""
    docs = None
    if os.name == "nt":
        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:  # CSIDL_PERSONAL
            docs = Path(buf.value)
    docs = docs or Path.home() / "Documents"
    return docs / "Adobe" / "Adobe Substance 3D Painter" / "python"


def install_painter_plugin() -> Path:
    """Copy the bundled MetaZtech Link into Painter's startup folder when it is missing or different."""
    src = Path(__file__).with_name("painter_plugin") / PLUGIN_NAME
    dest = painter_python_dir() / "startup" / PLUGIN_NAME
    if not dest.is_file() or dest.read_bytes() != src.read_bytes():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
    install_export_presets()
    return dest


def install_export_presets() -> list[Path]:
    """Copy the bundled export presets (MetaExp) into Painter's assets\\export-presets when missing.
    A preset already there is never replaced, so a PC's own edits stay."""
    folder = painter_python_dir().parent / "assets" / "export-presets"
    copied = []
    for src in sorted(Path(__file__).with_name("painter_plugin").glob("*.spexp")):
        dest = folder / src.name
        if not dest.exists():
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            copied.append(dest)
    return copied


def painter_ports(sku: str) -> dict:
    """The job's Painter ports, picked once and kept in the session file."""
    s = read_session(sku)
    if s.get("painter_link_port") and s.get("painter_bridge_port"):
        return s
    taken = {s.get("blender_port")}
    link = pick_port(LINK_PORTS, taken)
    bridge = pick_port(BRIDGE_PORTS, taken | {link})
    return write_session(sku, painter_link_port=link, painter_bridge_port=bridge)


def painter_running(sku: str) -> bool:
    s = read_session(sku)
    return pid_alive(s.get("painter_pid"), "Adobe Substance") and port_up(s.get("painter_link_port"))


def find_painter(preferred: str) -> str:
    """The Painter set in preferences, else the usual install folders. Returns preferred when none exists."""
    name = r"Adobe\Adobe Substance 3D Painter\Adobe Substance 3D Painter.exe"
    return find_exe(preferred, rf"%ProgramFiles%\{name}", rf"C:\Tools\{name}") or preferred


def start_painter(sku: str, exe: str, spp: str | None = None) -> int:
    if not Path(exe).is_file():
        raise RuntimeError(f"Painter not found: {exe} (set it in MetaZtech Kit preferences)")
    install_painter_plugin()
    s = painter_ports(sku)
    if not (port_free(s["painter_link_port"]) and port_free(s["painter_bridge_port"])):  # another job took them since
        write_session(sku, painter_link_port=None, painter_bridge_port=None)
        s = painter_ports(sku)
    # substance-painter-mcp uses 60043 in every Painter unless told otherwise, so a second Painter can't start it
    env = dict(os.environ, MZ_LINK_PORT=str(s["painter_link_port"]), SP_BRIDGE_PORT=str(s["painter_bridge_port"]),
               SP_MCP_BRIDGE_PORT=str(pick_port(MCP_PORTS)))
    # Blender sets OCIO to its own colour config; Painter would use it for new projects instead of its default
    env.pop("OCIO", None)
    args = [exe] + ([spp] if spp else [])
    # Painter crashes (Qt WebEngine, 0x80000003) when it inherits C:\Windows\system32 as its working folder
    p = subprocess.Popen(args, env=env, cwd=str(Path(exe).parent), close_fds=True)
    write_session(sku, painter_pid=p.pid, painter_started=time.strftime("%Y-%m-%dT%H:%M:%S"))
    return p.pid


# ---------- GLB viewer ----------

class _ViewerServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows it would let two Blenders share one port


VIEWS = ("front", "back", "left", "right", "top", "three-quarter")
RENDER_TIMEOUT = 45          # seconds one render may take
RENDER_LIMIT = (20, 60)      # at most 20 renders a minute, so a looping caller can't flood the PC
PAGE_ALIVE = 75              # a page that asked /state this many seconds ago, and did not say bye, is still open
OPEN_GAP = 10                # never open the viewer in the browser twice within this many seconds


class _ProcessTree:
    """Starts a program so that it and every process it starts can be ended together.

    On Windows the program goes into a job object that ends all its processes when closed (and when Blender
    exits or crashes). A browser starts several helper processes; ending only the first one leaves them running.
    """

    def __init__(self, args: list[str]):
        self.job = None
        if os.name == "nt":
            k32 = ctypes.windll.kernel32
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            self.job = k32.CreateJobObjectW(None, None)
            if self.job:
                info = (ctypes.c_byte * 144)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (64-bit)
                struct.pack_into("<I", info, 16, 0x2000)  # LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not k32.SetInformationJobObject(ctypes.c_void_p(self.job), 9, info, len(info)):
                    k32.CloseHandle(ctypes.c_void_p(self.job))
                    self.job = None
            # suspended until it is in the job, so no helper process can start outside it
            try:
                self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             creationflags=CREATE_NO_WINDOW | 0x4)  # 0x4 = CREATE_SUSPENDED
            except BaseException:
                if self.job:
                    k32.CloseHandle(ctypes.c_void_p(self.job))
                    self.job = None
                raise
            if self.job and not k32.AssignProcessToJobObject(ctypes.c_void_p(self.job),
                                                             ctypes.c_void_p(int(self.proc._handle))):
                k32.CloseHandle(ctypes.c_void_p(self.job))  # not in the job: end() falls back to taskkill /T
                self.job = None
            _resume(self.proc.pid)
        else:
            self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)

    def end(self) -> None:
        if os.name == "nt":
            if self.job:
                ctypes.windll.kernel32.TerminateJobObject(ctypes.c_void_p(self.job), 1)
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self.job))
                self.job = None
            else:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True,
                               creationflags=CREATE_NO_WINDOW)
        else:
            try:
                os.killpg(self.proc.pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def _resume(pid: int) -> None:
    """Resume every thread of a process started with CREATE_SUSPENDED."""
    ntdll = ctypes.windll.ntdll
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    h = k32.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
    if h:
        ntdll.NtResumeProcess(ctypes.c_void_p(h))
        k32.CloseHandle(ctypes.c_void_p(h))
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def average_color(path: Path, box: tuple[float, ...]) -> dict:
    """Average sRGB colour of part of an image. box is left, top, right, bottom as fractions of its size."""
    import OpenImageIO as oiio  # comes with Blender; unlike bpy it may be used off the main thread
    src = oiio.ImageInput.open(str(path))
    if not src:
        raise ValueError(f"Can't read {path.name}")
    try:
        px = src.read_image("uint8")
    finally:
        src.close()
    h, w = px.shape[:2]
    x0, y0, x1, y1 = (round(v * n) for v, n in zip(box, (w, h, w, h)))
    if len(box) != 4 or not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
        raise ValueError("box must be left,top,right,bottom between 0 and 1")
    part = px[y0:y1, x0:x1].reshape(-1, px.shape[2])
    rgb = [round(float(c)) for c in (part[:, :3] if px.shape[2] >= 3 else part[:, [0, 0, 0]]).mean(axis=0)]
    return {"rgb": rgb, "hex": "#%02x%02x%02x" % tuple(rgb), "image_size": [w, h]}


class GlbViewer:
    """Serves viewer.html and one job's GLBs to this PC only. The page asks /state for changes and reloads itself.

    Claude Code uses /info, /render and /color to compare the model with the references (claude_notes).
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.job, self.folder, self.sku = None, None, ""
        self.render_lock = threading.Lock()  # one headless browser at a time
        self.shot = None  # the render being waited for: its secret id, then its PNG
        self.pages = {}  # visible pages (not renders) that are open: their id -> when they last asked for /state
        self.opened = -1e9  # when the page was last opened in the browser
        self.renders = []  # when recent renders started, for RENDER_LIMIT
        self.browser = ""  # hidden browser for renders; found on first use
        self.server = None

    @property
    def port(self) -> int | None:
        return self.server.server_port if self.server else None

    def show(self, job: Path, sku: str) -> str:
        """Serve this job's GLBs, starting the server the first time. Returns the page's address."""
        self.job, self.folder, self.sku = Path(job), Path(job) / sku, sku
        if not self.server:
            self.server = self._listen()
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.port}/"

    def _listen(self):
        for p in VIEWER_PORTS:
            if port_free(p):
                try:
                    return _ViewerServer(("127.0.0.1", p), self._handler())
                except OSError:  # another Blender took it in between
                    continue
        raise RuntimeError(f"No free port between {VIEWER_PORTS.start} and {VIEWER_PORTS.stop - 1}")

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def page_open(self) -> bool:
        """Whether a viewer page is open. A closing page says bye. A browser slows the timers of tabs in the
        background, so an open page may only ask once a minute; a page silent for PAGE_ALIVE (the browser was
        killed, so it could not say bye) is taken as closed."""
        now = time.monotonic()
        with self.lock:
            self.pages = {k: t for k, t in self.pages.items() if now - t < PAGE_ALIVE}
            return bool(self.pages)

    def page_seen(self, page: str) -> None:
        page = page[:40]
        with self.lock:
            if page in self.pages or len(self.pages) < 50:  # a bound, whatever asks
                self.pages[page] = time.monotonic()

    def page_closed(self, page: str) -> None:
        with self.lock:
            self.pages.pop(page[:40], None)

    def should_open(self) -> bool:
        """Whether to open the page in the browser now: never while a page is open (it reloads itself, even in
        the background), and never twice in OPEN_GAP seconds."""
        now = time.monotonic()
        if now - self.opened < OPEN_GAP or self.page_open():
            return False
        self.opened = now
        return True

    def files(self) -> dict[str, Path]:
        """The job's GLBs: in the job folder, else in <SKU>/ where add-on 1.3.2 and older exported them."""
        out = {}
        for k in ("HP", "LP"):
            for folder in (self.job, self.folder):
                p = folder / f"{self.sku}_{k}.glb" if folder else None
                if p and p.is_file():
                    out[k] = p
                    break
        return out

    def info(self) -> dict:
        """What there is to compare: GLBs with their materials and textures, and the reference images."""
        glbs = {}
        for k, p in self.files().items():
            with p.open("rb") as f:
                doc = json.loads(f.read(struct.unpack("<I", f.read(20)[12:16])[0]))
            mats = doc.get("materials", [])
            glbs[k] = {"path": str(p), "mb": round(p.stat().st_size / 1048576, 2),
                       "materials": [m.get("name") for m in mats],
                       "textures": [i.get("name") for i in doc.get("images", [])],
                       "ao_map": any("occlusionTexture" in m for m in mats)}
        refs = sorted(str(p) for p in (self.job / "Reference").rglob("*") if p.suffix.lower() in IMAGE_SUFFIXES)
        return {"sku": self.sku, "port": self.port, "job": str(self.job), "views": VIEWS, "glbs": glbs,
                "references": refs}

    def render(self, file: str = "HP", view: str = "front", w: str = "1000", h: str = "1000") -> bytes:
        """PNG of a GLB, drawn by viewer.html in a hidden browser window, so it looks the same as the page."""
        if file not in self.files():
            raise ValueError(f"No {self.sku}_{file}.glb. Export it in Blender first: bpy.ops.mz.export_glb()")
        if view not in VIEWS:
            raise ValueError(f"view must be one of: {', '.join(VIEWS)}")
        size = [int(w), int(h)]
        if not all(64 <= n <= 4096 for n in size):
            raise ValueError("w and h must be between 64 and 4096")
        if not self.browser:
            self.browser = find_exe(*(rf"%{d}%\{exe}" for exe in (r"Microsoft\Edge\Application\msedge.exe",
                                                                 r"Google\Chrome\Application\chrome.exe")
                                      for d in ("ProgramFiles(x86)", "ProgramFiles")))
        if not self.browser:
            raise ValueError("Microsoft Edge or Google Chrome is needed to render")
        if not self.render_lock.acquire(timeout=RENDER_TIMEOUT):
            raise RuntimeError("Another render is still running. Wait for it, then ask again")
        try:
            now = time.monotonic()
            self.renders = [t for t in self.renders if now - t < RENDER_LIMIT[1]]
            if len(self.renders) >= RENDER_LIMIT[0]:
                raise ValueError(f"Over {RENDER_LIMIT[0]} renders in {RENDER_LIMIT[1]} seconds. Wait a minute, "
                                 "and render only the views you need")
            self.renders.append(now)
            profile = tempfile.mkdtemp(prefix="mz_render_")
            try:
                shot = self.shot = {"id": secrets.token_urlsafe(16), "done": threading.Event(), "png": b""}
                q = urllib.parse.urlencode({"shot": shot["id"], "file": file, "view": view, "w": size[0],
                                            "h": size[1]})
                tree = _ProcessTree([self.browser, "--headless=new", "--no-first-run", "--no-default-browser-check",
                                     "--disable-extensions", "--disable-background-networking",
                                     f"--user-data-dir={profile}", f"http://127.0.0.1:{self.port}/?{q}"])
                try:
                    shot["done"].wait(RENDER_TIMEOUT)
                finally:
                    tree.end()  # the browser and all its helper processes
            finally:
                self.shot = None  # also when the browser could not start
                for _ in range(20):  # a browser process can hold the profile for a moment after it ends
                    shutil.rmtree(profile, ignore_errors=True)
                    if not os.path.exists(profile):
                        break
                    time.sleep(0.25)
        finally:
            self.render_lock.release()
        if not shot["png"].startswith(b"\x89PNG"):
            raise RuntimeError(shot["png"].decode("utf-8", "replace") or f"The render took over {RENDER_TIMEOUT} seconds")
        return shot["png"]

    def color(self, image: str = "", box: str = "0,0,1,1") -> dict:
        path = (self.job / image).resolve()
        if not path.is_relative_to(self.job.resolve()) or not path.is_file():
            raise ValueError("image must be a file in the job folder")
        return average_color(path, tuple(float(v) for v in box.split(",")))

    def answer(self, path: str, query: dict, headless: bool = False) -> tuple[str, bytes] | None:
        """(content type, body) of a page address, None when there is no such page. ValueError: a wrong request."""
        if path == "/render":
            return "image/png", self.render(**{k: query[k] for k in ("file", "view", "w", "h") if k in query})
        if path == "/color":
            return "application/json", json.dumps(
                self.color(**{k: query[k] for k in ("image", "box") if k in query})).encode()
        if path == "/":
            return "text/html; charset=utf-8", Path(__file__).with_name("viewer.html").read_bytes()
        if path == "/state" and not headless:  # the hidden render browser is not a page the user has open
            self.page_seen(query.get("page", ""))
        with self.lock:
            files = self.files()
            if path == "/state":
                state = {k: {"name": p.name, "stamp": str(p.stat().st_mtime_ns)} for k, p in files.items()}
                return "application/json", json.dumps({"sku": self.sku, "files": state}).encode()
            if path == "/info":
                return "application/json", json.dumps(self.info(), indent=1).encode()
            glb = files.get(path.removeprefix("/").removesuffix(".glb"))
            return ("model/gltf-binary", glb.read_bytes()) if glb else None

    def _handler(viewer):  # noqa: N805 - self is the request handler below
        class Handler(BaseHTTPRequestHandler):
            def ours(self):
                # Other web pages in the browser must not read the job's files or start renders
                return (self.headers.get("Host") == f"127.0.0.1:{viewer.port}"
                        and self.headers.get("Sec-Fetch-Site", "none") in ("none", "same-origin"))

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                try:
                    found = viewer.answer(url.path, dict(urllib.parse.parse_qsl(url.query)),
                                          "Headless" in self.headers.get("User-Agent", "")) if self.ours() else None
                    self.reply(200, *found) if found else self.reply(404, "text/plain", b"Not found")
                except ValueError as e:
                    self.reply(400, "text/plain; charset=utf-8", str(e).encode())
                except (OSError, RuntimeError) as e:
                    self.reply(500, "text/plain; charset=utf-8", str(e).encode())

            def do_POST(self):
                """The hidden browser hands in its render (or why it failed); a closing page says bye."""
                shot, size = viewer.shot, int(self.headers.get("Content-Length") or 0)
                url = urllib.parse.urlsplit(self.path)
                if url.path == "/bye" and self.ours():
                    viewer.page_closed(dict(urllib.parse.parse_qsl(url.query)).get("page", ""))
                    self.reply(200, "text/plain", b"ok")
                    return
                if not (self.ours() and shot and self.path == f"/shot/{shot['id']}" and size < 2 ** 27):
                    self.reply(404, "text/plain", b"Not found")
                    return
                shot["png"] = self.rfile.read(size)
                self.reply(200, "text/plain", b"ok")
                shot["done"].set()

            def reply(self, code, kind, body):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except ConnectionError:  # the page was closed or reloaded meanwhile
                    pass

            def log_message(self, *_args):
                pass

        return Handler


glb_viewer = GlbViewer()


# ---------- PureRef ----------

def find_processes(exe_name: str, needle: str) -> list[int]:
    """Pids of exe_name whose command line contains needle (case-insensitive)."""
    if os.name != "nt":
        return []
    ps = ("$n = $env:MZ_NEEDLE.ToLower(); Get-CimInstance Win32_Process -Filter \"Name='%s'\" | "
          "Where-Object { $_.CommandLine -and $_.CommandLine.ToLower().Contains($n) } | "
          "ForEach-Object { $_.ProcessId }" % exe_name)
    out = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                         env=dict(os.environ, MZ_NEEDLE=needle), creationflags=CREATE_NO_WINDOW).stdout
    return [int(x) for x in out.split() if x.isdigit()]


def bring_to_front(pid: int) -> bool:
    """Show and focus the first visible top-level window of pid."""
    if os.name != "nt" or not pid:
        return False
    user32 = ctypes.windll.user32
    found = []
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd, _):
        owner = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4):  # no owner
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(proto(cb), 0)
    if not found:
        return False
    if user32.IsIconic(found[0]):
        user32.ShowWindow(found[0], 9)  # SW_RESTORE
    return bool(user32.SetForegroundWindow(found[0]))


# ---------- Claude Code ----------

def claude_mcp_config(sku: str, blender_port: int | None, bridge_port: int, uvx: str, sp_mcp_python: str,
                      sp_mcp_server: str) -> Path:
    """A per-job MCP config: this Blender's port and this job's Painter bridge port only."""
    servers = {}
    if blender_port:
        servers["blender"] = {"command": uvx, "args": ["--with", "mcp==1.*", "blender-mcp"],
                              "env": {"BLENDER_PORT": str(blender_port)}}
    if Path(sp_mcp_python).is_file() and Path(sp_mcp_server).is_file():
        env = {"SP_BRIDGE_PORT": str(bridge_port)}
        if os.name == "nt" and not Path("D:\\").exists():  # SP-MCP keeps its backups on D: by default
            env["SP_SNAPSHOT_ROOT"] = str(sessions_dir().parent / "Snapshots")
        servers["substance-painter"] = {"command": sp_mcp_python, "args": [sp_mcp_server], "env": env}
    p = sessions_dir() / f"{sku}.mcp.json"
    p.write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
    return p


def claude_title(sku: str) -> str:
    return f"Claude - {sku}"


def find_wt() -> str:
    """Windows Terminal, also when the WindowsApps folder isn't on this Blender's PATH."""
    return find_exe("wt.exe", r"%LOCALAPPDATA%\Microsoft\WindowsApps\wt.exe")


def claude_notes(sku: str) -> Path:
    """What the job's Claude is told about the GLB viewer. The port is read when used: a restarted Blender gets another."""
    p = sessions_dir() / f"{sku}.claude.md"
    p.write_text(f"""# GLB viewer of {sku}

This job's Blender serves its exported GLBs over HTTP, lit exactly like the CMS's 3JS tab that QA looks at. Use it to
compare the model with the reference photos (colour, roughness, pattern, shape, logos).

Address: http://127.0.0.1:PORT, where PORT is `viewer_port` in `{session_path(sku)}`. Read it each time.

- `GET /info`: JSON with the job folder, GLB paths, materials, textures, AO, the view names and the reference images.
- `GET /render?file=HP&view=front&w=1000&h=1000`: PNG. file is HP or LP. view is one of {", ".join(VIEWS)}.
- `GET /color?image=PATH&box=LEFT,TOP,RIGHT,BOTTOM`: average sRGB colour of part of an image in the job folder.
  PATH is relative to the job folder; box is in fractions of the image, 0 to 1, from the top left.

How to compare:
1. After a change in Blender, export again with the Blender MCP: `bpy.ops.mz.export_glb()`. It writes both GLBs.
2. Save renders in the job's `Renders` folder, for example
   `curl.exe -f --create-dirs -o "<job>/Renders/front.png" "http://127.0.0.1:PORT/render?view=front"`.
   On an error, run it without `-f -o` to read the reason.
3. Look at the render and at the reference photo that shows the same side.
4. Pick the same spot of the same material in both, away from highlights and shadows, and ask `/color` for each.

Limits, to keep the PC responsive: one render at a time, at most {RENDER_LIMIT[0]} a minute, {RENDER_TIMEOUT} seconds
each. Render only the views you need, one after another, never in parallel or in a loop. Never open the viewer page
in a browser yourself (no `start`, `Start-Process` or `msedge` commands): the user opens it from Blender.

Photos have their own lighting and white balance, so use the numbers for direction (lighter, warmer, more saturated)
and to compare parts with each other, not as an exact target. Renders leave out the viewer's axis lines.
""", encoding="utf-8")
    return p


def claude_launcher(sku: str, claude: str, mcp_config: Path, notes: Path) -> Path:
    """A per-job .cmd that runs Claude with the job's MCP config.

    When the default Terminal profile runs as administrator, Windows Terminal restarts itself and passes the whole
    command on as one quoted program name, so a command with arguments fails (0x80070002). A .cmd needs none.
    """
    esc = lambda t: str(t).replace("%", "%%")
    p = sessions_dir() / f"{sku}.claude.cmd"
    p.write_text(f'@chcp 65001 >nul\n@title {esc(claude_title(sku))}\n@"{esc(claude)}" --mcp-config "{esc(mcp_config)}" --strict-mcp-config '
                 f'--append-system-prompt-file "{esc(notes)}"\n',
                 encoding="utf-8", newline="\r\n")
    return p


def terminal_runs_as_admin() -> bool:
    """True when a Windows Terminal profile (or its defaults) has "Run this profile as Administrator" on."""
    base = Path(os.environ.get("LOCALAPPDATA", ""))
    for f in (*base.glob(r"Packages/Microsoft.WindowsTerminal*/LocalState/settings.json"),
              base / "Microsoft" / "Windows Terminal" / "settings.json"):
        try:
            if re.search(r'"elevate"\s*:\s*true', f.read_text(encoding="utf-8")):
                return True
        except OSError:
            pass
    return False


def console_args(launcher: Path) -> list[str]:
    """A plain console window with normal rights: Close job can't see or close a Claude that runs as administrator."""
    return ["conhost.exe", "cmd.exe", "/c", str(launcher)]


def wt_args(folder: str, title: str, launcher: Path, wt: str = "wt.exe") -> list[str]:
    """Windows Terminal: new window, fixed title, started in folder, running the job's Claude launcher."""
    esc = lambda t: str(t).replace(";", "\\;")  # wt splits its command line at ';'
    return [wt, "-w", "new", "--title", esc(title), "--suppressApplicationTitle", "-d", esc(folder), esc(launcher)]


def find_exe(*candidates: str) -> str:
    for c in candidates:
        if c and Path(os.path.expandvars(c)).is_file():
            return os.path.expandvars(c)
        found = c and shutil.which(c)
        if found:
            return found
    return ""


def newest_spp(folder: Path, sku: str) -> Path | None:
    """The job's newest Painter project, in the job folder or its Substance Saves (autosaves don't count)."""
    spps = [p for d in (folder, folder / "Substance Saves") for p in d.glob("*.spp")
            if p.name.lower().startswith(sku.lower()) and "_autosave" not in p.name.lower()]
    return max(spps, key=lambda p: p.stat().st_mtime) if spps else None


def new_spp(folder: Path, sku: str) -> Path:
    """Where a new Painter project is saved; Workbench looks for it there."""
    d = folder / "Substance Saves"
    d.mkdir(exist_ok=True)
    return d / f"{sku}.spp"


def blendermcp_module():
    """The enabled "MCP for Blender" add-on's module, whatever file name it was installed under."""
    import sys
    import bpy
    for name in bpy.context.preferences.addons.keys():
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "BlenderMCPServer"):
            return mod
    return None
