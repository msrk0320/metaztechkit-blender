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
Project calls must run on Painter's main thread, so the HTTP thread hands each job to a Qt timer.
"""
import importlib
import json
import os
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PySide6 import QtCore, QtWidgets
import substance_painter.baking as sp_baking
import substance_painter.event as sp_event
import substance_painter.export as sp_export
import substance_painter.logging as sp_log
import substance_painter.project as project
import substance_painter.textureset as sp_textureset
import substance_painter.ui as ui
import substance_painter_plugins

VERSION = "1.1.0"
JOB_TIMEOUT_S = 600     # a 4K export of many texture sets takes a while
MAX_BODY = 1 << 20
POLL_MS = 250
LOAD_TIMEOUT_S = 300.0
TITLE = "MetaZtech"

_jobs = queue.Queue()
_server = None
_timer = None
_busy = False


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
    try:
        settings = project.Settings(default_texture_resolution=2 ** size, import_cameras=False)
    except TypeError:  # an older Painter without these options: sizes are set after the load
        settings = project.Settings()
    project.create(mesh_file_path=mesh, settings=settings)  # no template: Painter's default + color profile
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
    return {"open": is_open, "file": project.file_path() if is_open else "",
            "dirty": bool(is_open and project.needs_saving())}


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
    if os.environ.get("SP_BRIDGE_PORT"):
        QtCore.QTimer.singleShot(2000, _start_sp_bridge)  # after Painter has loaded its own plugins
    sp_log.info("MetaZtech Link %s listening on 127.0.0.1:%d" % (VERSION, port))


def close_plugin():
    global _server, _timer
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
