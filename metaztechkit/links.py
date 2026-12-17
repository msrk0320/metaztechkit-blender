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
import socket
import subprocess
import threading
import time
import urllib.error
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


class GlbViewer:
    """Serves viewer.html and one job's GLBs to this PC only. The page asks /state for changes and reloads itself."""

    def __init__(self):
        self.lock = threading.Lock()
        self.folder, self.sku = None, ""
        self.seen = 0.0  # when a page last asked for /state
        self.server = None

    @property
    def port(self) -> int | None:
        return self.server.server_port if self.server else None

    def show(self, folder: Path, sku: str) -> str:
        """Serve this job's GLBs, starting the server the first time. Returns the page's address."""
        self.folder, self.sku = Path(folder), sku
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
        return time.monotonic() - self.seen < 3

    def files(self) -> dict[str, Path]:
        paths = {k: self.folder / f"{self.sku}_{k}.glb" for k in ("HP", "LP")}
        return {k: p for k, p in paths.items() if p.is_file()}

    def answer(self, path: str) -> tuple[str, bytes] | None:
        """(content type, body) of a page address, None when there is no such page."""
        if path == "/":
            return "text/html; charset=utf-8", Path(__file__).with_name("viewer.html").read_bytes()
        with self.lock:
            files = self.files()
            if path == "/state":
                self.seen = time.monotonic()
                state = {k: {"name": p.name, "stamp": str(p.stat().st_mtime_ns)} for k, p in files.items()}
                return "application/json", json.dumps({"sku": self.sku, "files": state}).encode()
            glb = files.get(path.removeprefix("/").removesuffix(".glb"))
            return ("model/gltf-binary", glb.read_bytes()) if glb else None

    def _handler(viewer):  # noqa: N805 - self is the request handler below
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                # Only this address: a web page whose name points at 127.0.0.1 must not read the job's files
                ours = self.headers.get("Host") == f"127.0.0.1:{viewer.port}"
                found = viewer.answer(self.path.split("?")[0]) if ours else None
                if not found:
                    self.send_error(404)
                    return
                kind, body = found
                self.send_response(200)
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


def claude_launcher(sku: str, claude: str, mcp_config: Path) -> Path:
    """A per-job .cmd that runs Claude with the job's MCP config.

    When the default Terminal profile runs as administrator, Windows Terminal restarts itself and passes the whole
    command on as one quoted program name, so a command with arguments fails (0x80070002). A .cmd needs none.
    """
    esc = lambda t: str(t).replace("%", "%%")
    p = sessions_dir() / f"{sku}.claude.cmd"
    p.write_text(f'@chcp 65001 >nul\n@title {esc(claude_title(sku))}\n@"{esc(claude)}" --mcp-config "{esc(mcp_config)}" --strict-mcp-config\n',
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
