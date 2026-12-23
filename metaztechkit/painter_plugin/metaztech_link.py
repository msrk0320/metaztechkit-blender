"""MetaZtech Link: lets one MetaZtech Kit Blender drive the Painter it started.

Installed by MetaZtech Kit into Painter's python/startup folder. Listens on 127.0.0.1:MZ_LINK_PORT, which the
Blender that starts this Painter sets, so every Blender talks only to its own Painter. A Painter started by hand
has no MZ_LINK_PORT and stays unpaired (the link does not start).

POST routes (JSON in, {"ok": bool, "error": text, ...} out):
- /open         {"mesh", "spp", "size"}: new project from the mesh, Painter's default template, texture size
                2**size (12 = 4K); saved as "spp" once loaded, so exports are named after the job.
- /open_project {"spp"}: open that .spp (the open project is closed first unless it has unsaved changes).
- /reload       {"mesh"}: reload the open project's mesh; strokes stay in UV space.
- /bake         {"bakers": [MeshMapUsage names], "size": log2}: bake those mesh maps on every texture set.
- /export       {"folder", "preset"}: export every texture set with that export preset into folder.
- /status       {}: {"open", "file", "dirty"}
- /save         {}: save the open project.
Also docks the "Client viewer" panel: the page the job's Blender serves (its GLB viewer, lit like the CMS's 3JS tab).
Saving the project, or the panel's Refresh, asks that Blender to put the textures on the job's mesh again; Blender
fetches them through /export into a cache folder, so the job's own Textures folder is not touched.
Project calls must run on Painter's main thread, so the HTTP thread hands each job to a Qt timer.
"""
import ctypes
import importlib
import json
import os
import queue
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PySide6 import QtCore, QtGui, QtWidgets
import substance_painter.baking as sp_baking
import substance_painter.event as sp_event
import substance_painter.export as sp_export
import substance_painter.logging as sp_log
import substance_painter.project as project
import substance_painter.textureset as sp_textureset
import substance_painter.ui as ui
import substance_painter_plugins

VERSION = "1.2.0"
JOB_TIMEOUT_S = 600     # a 4K export of many texture sets takes a while
MAX_BODY = 1 << 20
POLL_MS = 250
LOAD_TIMEOUT_S = 300.0
TITLE = "MetaZtech"

_jobs = queue.Queue()
_server = None
_timer = None
_busy = False
_viewer = None


def _port():
    try:
        return int(os.environ.get("MZ_LINK_PORT", ""))
    except ValueError:
        return 0


def _message(text, error=False):
    """A message that doesn't wait for OK: a waiting one inside a Painter event keeps Painter busy until it is closed."""
    icon = QtWidgets.QMessageBox.Warning if error else QtWidgets.QMessageBox.Information
    box = QtWidgets.QMessageBox(icon, TITLE, text, QtWidgets.QMessageBox.Ok, ui.get_main_window())
    box.setAttribute(QtCore.Qt.WA_DeleteOnClose)
    box.setModal(False)
    box.show()


def _show_window():
    w = ui.get_main_window()
    if w.isMinimized():
        w.showMaximized()
    w.raise_()
    w.activateWindow()


def _ready():
    try:
        return project.is_open() and project.is_in_edition_state() and not project.is_busy()
    except Exception:
        return False


def _when_ready(fn, what, waited=0.0):
    """Run fn() once the project has loaded and Painter is idle."""
    if _ready():
        fn()
    elif waited >= LOAD_TIMEOUT_S:
        _message("Painter was busy for %d s, so %s did not run." % (LOAD_TIMEOUT_S, what), error=True)
    else:
        QtCore.QTimer.singleShot(POLL_MS, lambda: _when_ready(fn, what, waited + POLL_MS / 1000.0))


def _same(a, b):
    return os.path.normcase(os.path.normpath(a or "")) == os.path.normcase(os.path.normpath(b or ""))


def _set_size(size):
    res = sp_textureset.Resolution(2 ** size, 2 ** size)
    for ts in sp_textureset.all_texture_sets():
        try:
            if ts.get_resolution() != res:
                ts.set_resolution(res)
        except Exception as e:
            sp_log.warning("MetaZtech Link: could not set %s to %d px: %s" % (ts.name(), 2 ** size, e))


# The channels every new job project starts with (Painter's Manage channels window), on every texture set.
# (ChannelType name, format name): Base color, Base metalness, Specular roughness, Emission color, Opacity,
# Height, Normal, Ambient occlusion.
DEFAULT_CHANNELS = (("BaseColor", "sRGB8"), ("Metallic", "L8"), ("Roughness", "L8"), ("Emissive", "sRGB8"),
                    ("Opacity", "L8"), ("Height", "L16F"), ("Normal", "RGB16F"), ("AO", "L8"))


def _add_channels():
    """Add the default channels that a texture set doesn't have yet. Existing channels are left as they are."""
    added, failed = 0, []
    for ts in sp_textureset.all_texture_sets():
        for stack in ts.all_stacks():
            for kind, fmt in DEFAULT_CHANNELS:
                try:
                    ctype = getattr(sp_textureset.ChannelType, kind)
                    if not stack.has_channel(ctype):
                        stack.add_channel(ctype, getattr(sp_textureset.ChannelFormat, fmt))
                        added += 1
                except Exception as e:
                    failed.append("%s/%s: %s" % (ts.name(), kind, e))
    if failed:
        sp_log.warning("MetaZtech Link: could not add channels: %s" % "; ".join(failed))
    return added


# ---------- client viewer ----------

BROWSERS = tuple(os.path.join(os.environ.get(d, ""), exe)
                 for exe in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")
                 for d in ("ProgramFiles(x86)", "ProgramFiles"))
GWL_STYLE, WS_POPUP, WS_CHILD = -16, 0x80000000, 0x40000000
SWP_FLAGS = 0x0004 | 0x0010 | 0x0020 | 0x0040  # no z-order, no activate, frame changed, show
_user32 = ctypes.WinDLL("user32")  # an own copy: argtypes set on ctypes.windll are shared with every other plugin
_WndProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_WndProc, wintypes.LPARAM]
_user32.EnumChildWindows.argtypes = [wintypes.HWND, _WndProc, wintypes.LPARAM]
_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.IsWindow.argtypes = _user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
_user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]


def _windows(class_name, pid=None, parent=None):
    """Visible windows of that class: the top-level ones of pid, or those inside parent."""
    found = []

    def visit(hwnd, _):
        name, owner = ctypes.create_unicode_buffer(64), wintypes.DWORD()
        _user32.GetClassNameW(hwnd, name, 64)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if name.value == class_name and (parent or owner.value == pid) and _user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    if parent:
        _user32.EnumChildWindows(parent, _WndProc(visit), 0)
    else:
        _user32.EnumWindows(_WndProc(visit), 0)
    return found


def _viewer_port():
    """Where this job's Blender serves its viewer now; a restarted Blender gets another port."""
    path = os.path.join(os.environ.get("LOCALAPPDATA", ""), "MetaZtech", "sessions", os.environ.get("MZ_SKU", "") + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            return int(json.load(f).get("viewer_port") or 0)
    except (OSError, ValueError):
        return 0


class _Holder(QtWidgets.QWidget):
    """Shows a browser window as its child. Painter's own web engine runs without the GPU, so it can't draw WebGL."""

    def __init__(self):
        super().__init__()
        self.hwnd = None
        self.setAttribute(QtCore.Qt.WA_NativeWindow, True)
        self.setMinimumSize(240, 200)

    def embed(self, hwnd):
        self.hwnd = hwnd
        style = _user32.GetWindowLongPtrW(hwnd, GWL_STYLE)
        _user32.SetWindowLongPtrW(hwnd, GWL_STYLE, (style & ~WS_POPUP) | WS_CHILD)
        _user32.SetParent(hwnd, int(self.winId()))
        self.place()

    def place(self):
        """Fill this widget with the page; the browser's title bar and borders fall outside and are cut off."""
        if not (self.hwnd and _user32.IsWindow(self.hwnd)):
            return
        outer, page = wintypes.RECT(), wintypes.RECT()
        _user32.GetWindowRect(self.hwnd, ctypes.byref(outer))
        inside = _windows("Chrome_RenderWidgetHostHWND", parent=self.hwnd)
        if inside:
            _user32.GetWindowRect(inside[0], ctypes.byref(page))
        else:
            page = outer
        left, top = page.left - outer.left, page.top - outer.top
        dpr = self.devicePixelRatioF()
        want = (-left, -top, round(self.width() * dpr) + left + outer.right - page.right,
                round(self.height() * dpr) + top + outer.bottom - page.bottom)
        origin = wintypes.RECT()
        _user32.GetWindowRect(int(self.winId()), ctypes.byref(origin))
        now = (outer.left - origin.left, outer.top - origin.top, outer.right - outer.left, outer.bottom - outer.top)
        if want != now:
            _user32.SetWindowPos(self.hwnd, None, *want, SWP_FLAGS)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.place()

    def event(self, event):
        if event.type() == QtCore.QEvent.WinIdChange and getattr(self, "hwnd", None):
            QtCore.QTimer.singleShot(0, lambda: self.embed(self.hwnd))  # docking made a new native window
        return super().event(event)


class _ClientViewer(QtWidgets.QWidget):
    answered = QtCore.Signal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Client viewer")
        self.setObjectName("MetaZtechClientViewer")
        self.browser, self.port, self.asking = None, 0, False
        self.holder, self.status = _Holder(), QtWidgets.QLabel("")
        self.status.setWordWrap(True)
        refresh = QtWidgets.QPushButton("Refresh")
        refresh.setToolTip("Show the textures as they are now, saved or not. Saving the project does this too.")
        refresh.clicked.connect(lambda: self.refresh())
        window = QtWidgets.QPushButton("Open in browser")
        window.clicked.connect(self.open_in_browser)
        bar = QtWidgets.QHBoxLayout()
        for w in (refresh, window):
            bar.addWidget(w)
        bar.addWidget(self.status, 1)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(4, 4, 4, 4)
        box.addLayout(bar)
        box.addWidget(self.holder, 1)
        self.answered.connect(self._answered)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(500)

    def _tick(self):
        """Keep the page in the panel: start it when the panel is shown, again when it or its Blender went away."""
        if not self.isVisible():
            return
        if self.holder.hwnd and _user32.IsWindow(self.holder.hwnd):
            self.holder.place()
            if _viewer_port() in (0, self.port):
                return
        if self.browser and self.browser.poll() is None and not self.holder.hwnd:
            found = _windows("Chrome_WidgetWin_1", pid=self.browser.pid)
            if found:
                self.holder.embed(found[0])
            return
        self.close_browser()
        port, exe = _viewer_port(), next((b for b in BROWSERS if os.path.isfile(b)), None)
        if not port or not exe:
            self.status.setText("Open this job's .blend in Blender to see it here" if exe else
                                "Microsoft Edge or Google Chrome is needed")
            return
        self.port = port
        self.profile = tempfile.TemporaryDirectory(prefix="mz_viewer_", ignore_cleanup_errors=True)
        self.browser = subprocess.Popen([
            exe, "--app=http://127.0.0.1:%d/" % port, "--user-data-dir=" + self.profile.name, "--no-first-run",
            "--no-default-browser-check", "--disable-extensions", "--disable-sync", "--disable-background-networking",
            "--disable-features=CalculateNativeWinOcclusion,Translate", "--disable-background-timer-throttling",
            "--window-position=-32000,-32000", "--window-size=800,600"])

    def close_browser(self):
        self.holder.hwnd = None
        if self.browser:
            self.browser.kill()
            self.browser.wait()
            self.browser = None
            self.profile.cleanup()

    def open_in_browser(self):
        port = _viewer_port()
        if port:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl("http://127.0.0.1:%d/" % port))
        else:
            self.status.setText("Open this job's .blend in Blender first")

    def refresh(self, saved=False):
        """Blender does the work and asks this Painter for the textures, so wait for it off the main thread."""
        port = _viewer_port()
        if self.asking or not port:
            if not port and not saved:
                self.status.setText("Open this job's .blend in Blender first")
            return
        self.asking = True
        self.status.setText("Refreshing…")
        query = {"sku": os.environ.get("MZ_SKU", "")}
        if saved:
            query["saved"] = "1"

        def ask():
            try:
                url = "http://127.0.0.1:%d/refresh?%s" % (port, urllib.parse.urlencode(query))
                with urllib.request.urlopen(url, timeout=JOB_TIMEOUT_S + 60) as r:
                    answer = json.loads(r.read())
                bare = answer.get("materials_without_textures")
                text = ("" if "skipped" in answer else "No complete texture set for: %s" % ", ".join(bare) if bare else
                        "Updated " + QtCore.QTime.currentTime().toString("HH:mm:ss"))
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")
            except (OSError, ValueError):
                text = "Blender is not answering. Is this job's .blend open?"
            self.answered.emit(text)

        threading.Thread(target=ask, daemon=True).start()

    def _answered(self, text):
        self.asking = False
        self.status.setText(text)


def _project_saved(_event):
    _when_ready(lambda: _viewer and _viewer.refresh(saved=True), "the client viewer's refresh")


def _start_viewer():
    global _viewer
    _viewer = _ClientViewer()
    ui.add_dock_widget(_viewer)
    sp_event.DISPATCHER.connect_strong(sp_event.ProjectSaved, _project_saved)
    QtWidgets.QApplication.instance().aboutToQuit.connect(_viewer.close_browser)


def _stop_viewer():
    global _viewer
    if _viewer:
        sp_event.DISPATCHER.disconnect(sp_event.ProjectSaved, _project_saved)
        _viewer.timer.stop()
        _viewer.close_browser()
        ui.delete_ui_element(_viewer)
        _viewer = None


# ---------- routes ----------

def _open(data):
    if _busy or project.is_busy():
        return "Painter is busy. Try again in a moment."
    mesh, spp, size = data["mesh"], data.get("spp") or "", int(data.get("size") or 12)
    if not os.path.isfile(mesh):
        return "%s not found." % mesh
    if project.is_open():
        if project.needs_saving():
            return "The open Painter project has unsaved changes. Save or close it first."
        project.close()
    kwargs = {"default_texture_resolution": 2 ** size, "import_cameras": False}
    nf = (data.get("normal_format") or "").strip().lower()
    if nf == "opengl" and hasattr(project, "NormalMapFormat"):
        kwargs["normal_map_format"] = project.NormalMapFormat.OpenGL
    elif nf == "directx" and hasattr(project, "NormalMapFormat"):
        kwargs["normal_map_format"] = project.NormalMapFormat.DirectX
    try:
        settings = project.Settings(**kwargs)
    except TypeError:  # an older Painter without these options: sizes are set after the load
        settings = project.Settings()
    project.create(mesh_file_path=mesh, settings=settings)  # no template: Painter's default + color profile
    if not data.get("silent"):
        _show_window()

    def loaded():
        _set_size(size)
        _add_channels()
        if spp and not os.path.exists(spp):
            try:
                project.save_as(spp, project.ProjectSaveMode.Full)
            except Exception as e:
                _message("Created, but could not save as %s: %s" % (spp, e), error=True)

    _when_ready(loaded, "the first save")
    return None


def _open_project(data):
    spp = data["spp"]
    if _busy or project.is_busy():
        return "Painter is busy. Try again in a moment."
    if not os.path.isfile(spp):
        return "%s not found." % spp
    if project.is_open():
        if _same(project.file_path(), spp):
            _show_window()
            return None
        if project.needs_saving():
            return "The open Painter project has unsaved changes. Save or close it first."

    def go():
        try:
            if project.is_open():
                project.close()
            project.open(spp)
            _show_window()
        except Exception as e:
            _message("Could not open %s: %s" % (os.path.basename(spp), e), error=True)

    QtCore.QTimer.singleShot(0, go)
    return None


def _reload(data):
    global _busy
    mesh = data["mesh"]
    if _busy or not _ready():
        return "Painter is busy or no project is open."
    if not os.path.isfile(mesh):
        return "%s not found." % mesh
    _busy = True

    def done(status):
        global _busy
        _busy = False
        if status == project.ReloadMeshStatus.SUCCESS:
            _message("Mesh updated. Check it, then save (Ctrl+S).")
        else:
            _message("Reloading %s failed; see Painter's log." % os.path.basename(mesh), error=True)

    try:
        project.reload_mesh(mesh, project.MeshReloadingSettings(import_cameras=False, preserve_strokes=False), done)
    except Exception as e:
        _busy = False
        return "Painter could not reload the mesh: %s" % e
    return None


def _bake(data):
    global _busy
    if _busy or not _ready():
        return "Painter is busy or no project is open."
    usage = sp_textureset.MeshMapUsage
    bakers = [getattr(usage, n) for n in data.get("bakers") or [] if hasattr(usage, n)]
    if not bakers:
        return "Pick at least one map to bake."
    size = int(data.get("size") or 12)
    sets = list(sp_textureset.all_texture_sets())
    _busy = True

    def finish(ok):
        global _busy
        _busy = False
        try:
            ui.switch_to_mode(ui.UIMode.Edition)
        except Exception:
            pass
        if not data.get("silent"):
            if ok:
                _message("Baked %d texture set(s) at %d px. Check the maps, then save (Ctrl+S)." % (len(sets_all), 2 ** size))
            else:
                _message("Baking failed or was stopped.", error=True)

    sets_all = list(sets)

    def step(evt=None):
        if evt is not None:
            sp_event.DISPATCHER.disconnect(sp_event.BakingProcessEnded, step)
            if evt.status != sp_baking.BakingStatus.Success:
                return finish(False)
        if not sets:
            return finish(True)
        ts = sets.pop(0)

        def start():
            try:
                params = sp_baking.BakingParameters.from_texture_set(ts)
                params.set_enabled_bakers(bakers)
                common = params.common()
                sp_baking.BakingParameters.set({common["OutputSize"]: (size, size)})
                sp_event.DISPATCHER.connect_strong(sp_event.BakingProcessEnded, step)
                sp_baking.bake_async(ts)
            except Exception as e:
                sp_event.DISPATCHER.disconnect(sp_event.BakingProcessEnded, step)
                _message("Could not bake %s: %s" % (ts.name(), e), error=True)
                finish(False)

        _when_ready(start, "baking")

    step()
    return None


def _preset_url(name):
    for p in sp_export.list_resource_export_presets():
        rid = getattr(p, "resource_id", None)
        if rid is not None and rid.name == name:
            return rid.url()
    for p in sp_export.list_predefined_export_presets():
        if p.name == name:
            return p.url
    return None


def _export(data):
    if _busy or not _ready():
        return "Painter is busy or no project is open."
    folder, preset = data["folder"], data.get("preset") or ""
    url = _preset_url(preset)
    if not url:
        return ("Export preset '%s' not found in Painter's shelf. Put '%s.spexp' in Documents\\Adobe\\"
                "Adobe Substance 3D Painter\\assets\\export-presets and restart Painter." % (preset, preset))
    os.makedirs(folder, exist_ok=True)
    config = {
        "exportShaderParams": False,
        "exportPath": folder,
        "defaultExportPreset": url,
        "exportList": [{"rootPath": ts.name()} for ts in sp_textureset.all_texture_sets()],
        "exportParameters": [{"parameters": {"paddingAlgorithm": "infinite"}}],
    }
    result = sp_export.export_project_textures(config)
    if result.status not in (sp_export.ExportStatus.Success, sp_export.ExportStatus.Warning):
        return "Export failed: %s" % result.message
    files = [str(f) for fs in (result.textures or {}).values() for f in fs]
    return {"files": files, "project": os.path.splitext(os.path.basename(project.file_path() or ""))[0]}


def _status(_data):
    is_open = project.is_open()
    return {
        "open": is_open,
        "ready": bool((not _busy) and _ready()),
        "busy": bool(_busy or (is_open and project.is_busy())),
        "file": project.file_path() if is_open else "",
        "dirty": bool(is_open and project.needs_saving()),
    }


def _save(_data):
    if not project.is_open():
        return None
    if not project.file_path():
        return "The Painter project was never saved, so it has no file to save to."
    if project.needs_saving():
        project.save(project.ProjectSaveMode.Incremental)
    return None


ROUTES = {"/open": _open, "/open_project": _open_project, "/reload": _reload, "/bake": _bake,
          "/export": _export, "/status": _status, "/save": _save}


def _process_jobs():
    while not _jobs.empty():
        handler, data, reply, dropped = _jobs.get()
        if dropped.is_set():
            continue
        try:
            reply.put(handler(data))
        except Exception as e:
            reply.put("Painter could not do that: %s" % e)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._send(200, {"ok": True, "version": VERSION, "pid": os.getpid()})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            return self._send(413, {"ok": False, "error": "Request body missing or too large"})
        body = self.rfile.read(length)
        if self.headers.get("Host", "").rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
            return self._send(403, {"ok": False, "error": "Unknown host"})  # DNS rebinding
        handler = ROUTES.get(self.path)
        if handler is None:
            return self._send(404, {"ok": False, "error": "Unknown path"})
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self._send(415, {"ok": False, "error": "Send JSON"})  # web pages can't post JSON without CORS
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            return self._send(400, {"ok": False, "error": "Not valid JSON"})
        reply, dropped = queue.Queue(), threading.Event()
        _jobs.put((handler, data, reply, dropped))
        try:
            result = reply.get(timeout=JOB_TIMEOUT_S)
        except queue.Empty:
            dropped.set()
            result = "Painter did not respond in time."
        if isinstance(result, dict):
            return self._send(200, dict(ok=True, **result))
        self._send(200 if result is None else 409, {"ok": result is None, "error": result})

    def _send(self, code, body):
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows reuse would let a second Painter take this port
    daemon_threads = True


def _start_sp_bridge():
    """Turn on SP-MCP's bridge for this job's Claude; Painter leaves it off until it is ticked in the Python menu."""
    try:
        substance_painter_plugins.start_plugin(importlib.import_module("sp_bridge"))
    except Exception as e:
        sp_log.warning("MetaZtech Link: Claude can't reach this Painter, sp_bridge did not start: %s" % e)


def start_plugin():
    global _server, _timer
    port = _port()
    if not port:
        return  # not started by MetaZtech Kit
    _timer = QtCore.QTimer()
    _timer.timeout.connect(_process_jobs)
    _timer.start(200)
    try:
        _server = _Server(("127.0.0.1", port), _Handler)
    except OSError as e:
        sp_log.warning("MetaZtech Link not started; port %d is taken: %s" % (port, e))
        return
    threading.Thread(target=_server.serve_forever, daemon=True).start()
    if os.environ.get("MZ_SKU"):  # an older MetaZtech Kit doesn't set it
        try:
            _start_viewer()
        except Exception as e:  # the link must work without the panel
            sp_log.warning("MetaZtech Link: no client viewer panel: %s" % e)
    if os.environ.get("SP_BRIDGE_PORT"):
        QtCore.QTimer.singleShot(2000, _start_sp_bridge)  # after Painter has loaded its own plugins
    sp_log.info("MetaZtech Link %s listening on 127.0.0.1:%d" % (VERSION, port))


def close_plugin():
    global _server, _timer
    _stop_viewer()
    if _server:
        while not _jobs.empty():
            _jobs.get()[2].put("MetaZtech Link was stopped.")
        _server.shutdown()
        _server.server_close()
        _server = None
    if _timer:
        _timer.stop()
        _timer = None


if __name__ == "__main__":
    start_plugin()
