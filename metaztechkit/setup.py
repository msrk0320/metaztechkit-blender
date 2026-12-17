"""Set up MCP: check and install what Claude Code needs to drive Blender and Painter on this PC.

- uv (runs the blender-mcp server for Claude)
- the "MCP for Blender" add-on, enabled in this Blender
- SP-MCP (github.com/msrk0320/SP-MCP, branch madsrei) with its own Python in .venv
- SP-MCP's Painter plugin (sp_bridge) in Painter's python\\plugins folder
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path

import bpy

from . import links

CREATE_NO_WINDOW = 0x08000000
SP_MCP_ZIP = "https://codeload.github.com/msrk0320/SP-MCP/zip/refs/heads/madsrei"
BLENDER_MCP_MODULE = "blender_mcp"  # the file name `blender-mcp install-addon` writes
ITEMS = ("uv", "Blender MCP add-on", "SP-MCP", "SP-MCP Python", "Painter plugin")


def _expand(p: str) -> Path:
    return Path(os.path.expandvars(bpy.path.abspath(p)))


def _find_tool(prefs, name: str) -> str:
    """name.exe next to the uvx in preferences, in ~/.local/bin, or on PATH."""
    places = [Path(os.path.expandvars(rf"%USERPROFILE%\.local\bin\{name}.exe"))]
    if (prefs.uvx_exe or "").strip():
        places.insert(0, _expand(prefs.uvx_exe).with_name(f"{name}.exe"))
    for c in places:
        if c.is_file():
            return str(c)
    return shutil.which(name) or ""


def find_uv(prefs) -> str:
    return _find_tool(prefs, "uv")


def find_uvx(prefs) -> str:
    return _find_tool(prefs, "uvx")


def _bridge_up_to_date(prefs) -> bool:
    """Every file of SP-MCP's sp_bridge plugin is in Painter, byte for byte."""
    src = sp_dir(prefs) / "plugin" / "sp_bridge"
    if not src.is_dir():
        return False
    dest = bridge_dest()
    for f in src.rglob("*"):
        if not f.is_file() or "__pycache__" in f.parts or f.suffix == ".pyc":
            continue
        d = dest / f.relative_to(src)
        if not d.is_file() or d.read_bytes() != f.read_bytes():
            return False
    return True


def sp_dir(prefs) -> Path:
    return _expand(prefs.sp_mcp_dir)


def sp_python(prefs) -> Path:
    return sp_dir(prefs) / ".venv" / "Scripts" / "python.exe"


def bridge_dest() -> Path:
    return links.painter_python_dir() / "plugins" / "sp_bridge"


def check(prefs) -> dict[str, bool]:
    return {
        "uv": bool(find_uv(prefs)),
        "Blender MCP add-on": links.blendermcp_module() is not None,
        "SP-MCP": (sp_dir(prefs) / "server" / "sp_mcp.py").is_file(),
        "SP-MCP Python": sp_python(prefs).is_file(),
        # the copy in Painter must be the same as SP-MCP's, which reads the per-job port
        "Painter plugin": _bridge_up_to_date(prefs),
    }


# ---------- installers (background thread, except the Blender add-on) ----------

def _run(cmd: list[str], cwd: str | None = None) -> None:
    out = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd,
                         creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
    if out.returncode != 0:
        lines = (out.stdout + out.stderr).strip().splitlines()
        raise RuntimeError(lines[-1] if lines else f"exit code {out.returncode}")


def install_uv(prefs) -> str:
    _run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
          "irm https://astral.sh/uv/install.ps1 | iex"])
    uv = find_uv(prefs)
    if not uv:
        raise RuntimeError("uv installed but not found in %USERPROFILE%\\.local\\bin")
    return "installed"


def install_sp_mcp(prefs) -> str:
    """Download SP-MCP into the SP-MCP folder. An existing folder is never overwritten."""
    dest = sp_dir(prefs)
    if dest.exists() and any(dest.iterdir()):
        raise RuntimeError(f"{dest} exists but has no server\\sp_mcp.py. Move it away, or set the SP-MCP folder "
                           "in the add-on's preferences")
    with urllib.request.urlopen(SP_MCP_ZIP, timeout=120) as r:
        data = r.read()
    tmp = Path(tempfile.mkdtemp(prefix="sp_mcp_"))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        z.extractall(tmp)
    top = next(p for p in tmp.iterdir() if p.is_dir())  # SP-MCP-madsrei
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(top), str(dest))
    shutil.rmtree(tmp, ignore_errors=True)
    return f"downloaded to {dest}"


def install_sp_python(prefs) -> str:
    uv = find_uv(prefs)
    if not uv:
        raise RuntimeError("uv is needed first")
    d = sp_dir(prefs)
    _run([uv, "venv", str(d / ".venv"), "--python", "3.11"], cwd=str(d))
    _run([uv, "pip", "install", "--python", str(sp_python(prefs)), "-e", str(d)], cwd=str(d))
    return "Python 3.11 set up in .venv"


def install_bridge(prefs) -> str:
    src = sp_dir(prefs) / "plugin" / "sp_bridge"
    if not src.is_dir():
        raise RuntimeError("SP-MCP is needed first")
    dest = bridge_dest()
    shutil.copytree(src, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return "copied into Painter (restart Painter; enable sp_bridge under Python if it is off)"


def copy_blender_mcp(prefs, addons_dir: str) -> None:
    """Let the blender-mcp server copy its own add-on, so the two always match."""
    uvx = find_uvx(prefs)
    if not uvx:
        raise RuntimeError("uv is needed first")
    _run([uvx, "blender-mcp", "install-addon", "--addons-dir", addons_dir])


def enable_blender_mcp() -> str:
    """Main thread only: turn on the copied add-on in this Blender."""
    bpy.utils.refresh_script_paths()
    bpy.ops.preferences.addon_enable(module=BLENDER_MCP_MODULE)
    bpy.ops.wm.save_userpref()
    from . import apps  # late import: apps imports this module
    apps._assign_blender_port()
    return "installed and started on this Blender's own port"


def install_missing(prefs, missing: list[str], report, main_thread) -> None:
    """Install in order; report(item, text) and main_thread(fn) are run on Blender's main thread by the caller."""
    steps = {"uv": install_uv, "SP-MCP": install_sp_mcp, "SP-MCP Python": install_sp_python,
             "Painter plugin": install_bridge}

    addons_dir = bpy.utils.user_resource("SCRIPTS", path="addons", create=True)

    def work():
        for item in ITEMS:
            if item not in missing:
                continue
            try:
                if item == "Blender MCP add-on":
                    copy_blender_mcp(prefs, addons_dir)
                    def enable():
                        try:
                            report("Blender MCP add-on", enable_blender_mcp())
                        except Exception as e:  # noqa: BLE001 - shown to the user
                            report("Blender MCP add-on", f"failed: {e}")
                    main_thread(enable)
                else:
                    report(item, steps[item](prefs))
            except Exception as e:  # noqa: BLE001 - shown to the user
                report(item, f"failed: {e}")
        report(None, "")

    threading.Thread(target=work, daemon=True).start()
