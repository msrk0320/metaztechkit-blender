"""Shift+Q pie and the job's apps: Painter (Send, Update, Bake, Load Textures), Claude Code, PureRef, job folder.

Each Blender gets its own BlenderMCP port and pairs with the Painter and Claude it starts (see links.py).
"""
from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
import webbrowser
from pathlib import Path

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, StringProperty

from . import links, setup
from .alignment import all_meshes, get_target_meshes, to_object_mode
from .spec_loader import current_job
from .validator import MAX_HP_GLB_MB, MAX_LP_GLB_MB, _only_selected, export_glbs

PIE = "MZ_MT_pie"
SIZES = [("11", "2K", "2048 px"), ("12", "4K", "4096 px")]
# Painter's mesh maps (MeshMapUsage names), ticked by default like Painter's Bake window
BAKERS = (("Normal", "Normal"), ("WorldSpaceNormal", "World Space Normal"), ("ID", "ID"),
          ("AO", "Ambient Occlusion"), ("Curvature", "Curvature"), ("Position", "Position"),
          ("Thickness", "Thickness"))
# Export preset map name -> (Principled BSDF input, colour space). AO is multiplied into Base Color (_mix_occlusion).
MAPS = {"BaseColor": ("Base Color", "sRGB"), "Roughness": ("Roughness", "Non-Color"),
        "Metalness": ("Metallic", "Non-Color"), "Normal": ("Normal", "Non-Color"),
        "Occlusion": (None, "Non-Color"), "Opacity": ("Alpha", "Non-Color"),
        "Emissive": ("Emission Color", "sRGB")}
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".tga", ".tif", ".tiff"}
NODE_PREFIX = "MZ_"

_state = {"blender_port": None, "port_note": ""}
_results: queue.Queue = queue.Queue()
_keymaps = []


def _prefs():
    return bpy.context.preferences.addons[__package__].preferences


class MZKitPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    painter_exe: StringProperty(name="Painter", subtype="FILE_PATH",
                                default=r"C:\Tools\Adobe\Adobe Substance 3D Painter\Adobe Substance 3D Painter.exe")
    pureref_exe: StringProperty(name="PureRef", subtype="FILE_PATH", default=r"C:\Program Files\PureRef\PureRef.exe")
    claude_exe: StringProperty(name="Claude Code", subtype="FILE_PATH", default=r"%USERPROFILE%\.local\bin\claude.exe")
    uvx_exe: StringProperty(name="uvx (Blender MCP)", subtype="FILE_PATH", default=r"%USERPROFILE%\.local\bin\uvx.exe")
    sp_mcp_dir: StringProperty(name="SP-MCP folder", subtype="DIR_PATH", default=r"C:\Tools\SP-MCP")
    export_preset: StringProperty(name="Export preset", default="MetaExp 4 5 19")
    texture_size: EnumProperty(name="Texture size", items=SIZES, default="12")

    def draw(self, context):
        col = self.layout.column()
        for name in ("painter_exe", "pureref_exe", "claude_exe", "uvx_exe", "sp_mcp_dir", "export_preset",
                     "texture_size"):
            col.prop(self, name)
        col.label(text="Pie menu: Shift+Q in the 3D View (change it under Keymap > 3D View > Call Menu Pie).")
        col.operator("mz.setup_mcp", icon="TOOL_SETTINGS")


# ---------- helpers ----------

def _say(text: str, error: bool = False) -> None:
    """Status bar line, plus a popup for errors (a fading line reads as 'still working')."""
    for w in bpy.context.window_manager.windows:
        w.workspace.status_text_set(f"MetaZtech: {text}")

    def clear():
        for w in bpy.context.window_manager.windows:
            w.workspace.status_text_set(None)

    bpy.app.timers.register(clear, first_interval=8.0)
    if error:
        bpy.context.window_manager.popup_menu(lambda m, _c: m.layout.label(text=text), title="MetaZtech", icon="ERROR")


def _background(work, done=None, label="") -> None:
    """Run work() off Blender's main thread; done(result) runs back on it. Errors become a popup."""
    def run():
        try:
            _results.put((done, work(), None))
        except Exception as e:  # noqa: BLE001 - shown to the user
            _results.put((None, None, f"{label}: {e}" if label else str(e)))

    threading.Thread(target=run, daemon=True).start()


def _drain():
    while True:
        try:
            done, result, error = _results.get_nowait()
        except queue.Empty:
            return 0.25
        try:
            if error:
                _say(error, error=True)
            elif done:
                done(result)
        except Exception as e:  # noqa: BLE001
            _say(str(e), error=True)


def _job(context):
    """(job folder, SKU, .blend folder); raises when the .blend was never saved."""
    if not bpy.data.filepath:
        raise RuntimeError("Save the .blend first")
    folder, sku = current_job(context)
    return Path(folder), sku.upper(), Path(bpy.data.filepath).parent


def _note_blender(folder: Path, sku: str) -> None:
    if __package__ in bpy.context.preferences.addons:  # not when only imported, as in the tests
        links.glb_viewer.preset = _prefs().export_preset
    links.glb_viewer.show(folder, sku)
    links.write_session(sku, blender_pid=os.getpid(), blender_port=_state["blender_port"],
                        blend=bpy.data.filepath, viewer_port=links.glb_viewer.port)


def _painter_mesh(context, folder: Path, sku: str) -> str:
    """Export the product meshes as <SKU>_painter.fbx in the job folder, as the delivery FBX is exported."""
    objs = [o for o in all_meshes(context) if o.visible_get()]
    if not objs:
        raise RuntimeError("No visible product meshes to send")
    no_mat = [o.name for o in objs if not any(s.material for s in o.material_slots)]
    if no_mat:
        raise RuntimeError(f"Give these a material first (it becomes the texture set): {', '.join(no_mat[:4])}")
    to_object_mode(context)
    path = folder / f"{sku}_painter.fbx"
    with _only_selected(objs):
        bpy.ops.export_scene.fbx(filepath=str(path), use_selection=True, object_types={"MESH"},
                                 use_mesh_modifiers=True, apply_scale_options="FBX_SCALE_ALL", axis_forward="-Z",
                                 axis_up="Y", bake_space_transform=True, mesh_smooth_type="FACE",
                                 add_leaf_bones=False, bake_anim=False)
    return str(path)


def _link_port(sku: str) -> int:
    if not links.painter_running(sku):
        raise RuntimeError("This job's Painter isn't open. Open it from the pie (Shift+Q > Painter) first")
    return int(links.read_session(sku)["painter_link_port"])


def _send_when_up(sku: str, mesh: str, spp: str, size: int, waited: float = 0.0):
    """After starting Painter: send the mesh once its MetaZtech Link answers (up to 3 min)."""
    port = links.read_session(sku).get("painter_link_port")
    if links.port_up(port):
        _background(lambda: links.link_call(port, "/open", {"mesh": mesh, "spp": spp, "size": size}),
                    lambda _r: _say(f"Sent {sku} to Painter (4K textures)" if size == 12 else f"Sent {sku} to Painter"),
                    "Send to Painter")
        return None
    if waited > 180:
        _say("Painter took over 3 minutes to start; use Send to Painter once it is open", error=True)
        return None
    bpy.app.timers.register(lambda: _send_when_up(sku, mesh, spp, size, waited + 2), first_interval=2.0)
    return None


# ---------- Blender's own port ----------

def _assign_blender_port():
    """Move BlenderMCP to a port no other Blender uses, so a Claude opened here only reaches this Blender."""
    srv = getattr(bpy.types, "blendermcp_server", None)
    mcp = links.blendermcp_module()
    if srv is None and mcp is not None:
        # add-on enabled but its server not started yet: start it here
        try:
            srv = bpy.types.blendermcp_server = mcp.BlenderMCPServer(port=links.pick_port(links.BLENDER_PORTS))
        except Exception as e:  # noqa: BLE001
            _state["port_note"] = f"BlenderMCP did not start: {e}"
    if srv is None:
        _state["port_note"] = "BlenderMCP add-on not found: Claude can't control this Blender"
        return None
    try:
        if srv.running:
            srv.stop()
        port = links.pick_port(links.BLENDER_PORTS)
        srv.port = port
        srv.start()
        _state["blender_port"] = port if srv.running else None
        _state["port_note"] = "" if srv.running else "BlenderMCP did not start"
        if hasattr(bpy.context.scene, "blendermcp_server_running"):
            bpy.context.scene.blendermcp_server_running = srv.running  # its own panel shows Connected
    except Exception as e:  # noqa: BLE001
        _state["port_note"] = f"BlenderMCP port: {e}"
    _note_open_file()
    for w in bpy.context.window_manager.windows:
        for area in w.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()
    return None


def _note_open_file():
    """Write this Blender (pid, port, .blend) to the job's session file, for Workbench's Close job."""
    if not bpy.data.filepath:
        return
    try:
        folder, sku = current_job(bpy.context)
        _note_blender(Path(folder), sku.upper())
    except Exception:  # noqa: BLE001 - refreshed on the next action
        pass


def _watch_requests():
    """Workbench's Close job asks this Blender to save through <SKU>.request; the answer goes to <SKU>.answer."""
    if not bpy.data.filepath:
        return 1.0
    try:
        sku = current_job(bpy.context)[1].upper()
        req = links.sessions_dir() / f"{sku}.request"
        if not req.is_file():
            return 1.0
        data = links.json.loads(req.read_text(encoding="utf-8") or "{}")
        req.unlink()
        if int(data.get("pid") or 0) != os.getpid():
            return 1.0
        error = ""
        if data.get("cmd") == "save":
            try:
                if bpy.data.is_dirty:
                    bpy.ops.wm.save_mainfile()
            except Exception as e:  # noqa: BLE001
                error = str(e) or "save failed"
        ans = links.sessions_dir() / f"{sku}.answer"
        ans.write_text(links.json.dumps({"id": data.get("id"), "ok": not error, "error": error}), encoding="utf-8")
    except Exception:  # noqa: BLE001 - never let the timer die
        pass
    return 1.0


@persistent
def _on_load(_path):
    _note_open_file()


# ---------- operators ----------

class _JobOp:
    @classmethod
    def poll(cls, context):
        return bool(bpy.data.filepath)

    def fail(self, e):
        self.report({"ERROR"}, str(e))
        return {"CANCELLED"}


class MZ_OT_open_painter(_JobOp, bpy.types.Operator):
    bl_idname = "mz.open_painter"
    bl_label = "Painter"
    bl_description = ("Open this job's Painter. First time (no .spp yet): starts Painter and sends the mesh as a "
                      "new 4K project, saved as Substance Saves\\<SKU>.spp")

    def execute(self, context):
        try:
            folder, sku, _ = _job(context)
            _note_blender(folder, sku)
            spp = links.newest_spp(folder, sku)
            size = int(_prefs().texture_size)
            if links.painter_running(sku):
                port = links.read_session(sku)["painter_link_port"]
                if spp:
                    _background(lambda: links.link_call(port, "/open_project", {"spp": str(spp)}), label="Open Painter")
                links.bring_to_front(links.read_session(sku).get("painter_pid"))
                return {"FINISHED"}
            mesh = None if spp else _painter_mesh(context, folder, sku)
            links.start_painter(sku, links.find_painter(os.path.expandvars(_prefs().painter_exe)), str(spp) if spp else None)
            if mesh:
                _send_when_up(sku, mesh, str(links.new_spp(folder, sku)), size)
            self.report({"INFO"}, f"Starting Painter for {sku}…")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


class MZ_OT_send_to_painter(_JobOp, bpy.types.Operator):
    bl_idname = "mz.send_to_painter"
    bl_label = "Send to Painter"
    bl_description = "Export the product meshes and open them in this job's Painter as a new project (4K)"

    def execute(self, context):
        try:
            folder, sku, _ = _job(context)
            old = links.newest_spp(folder, sku)
            if old:
                raise RuntimeError(f"{old.name} already exists. Use Painter to open it, or Update Painter for a new mesh")
            mesh = _painter_mesh(context, folder, sku)
            spp = links.new_spp(folder, sku)
            size = int(_prefs().texture_size)
            if links.painter_running(sku):
                port = links.read_session(sku)["painter_link_port"]
                _background(lambda: links.link_call(port, "/open", {"mesh": mesh, "spp": str(spp), "size": size}),
                            lambda _r: _say(f"Sent {sku} to Painter"), "Send to Painter")
            else:
                links.start_painter(sku, links.find_painter(os.path.expandvars(_prefs().painter_exe)))
                _send_when_up(sku, mesh, str(spp), size)
                self.report({"INFO"}, "Starting Painter…")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


class MZ_OT_update_painter(_JobOp, bpy.types.Operator):
    bl_idname = "mz.update_painter"
    bl_label = "Update Painter"
    bl_description = "Re-export the mesh and reload it in this job's open Painter project; paint is kept"

    def execute(self, context):
        try:
            folder, sku, _ = _job(context)
            port = _link_port(sku)
            mesh = _painter_mesh(context, folder, sku)
            _background(lambda: links.link_call(port, "/reload", {"mesh": mesh}),
                        lambda _r: _say("Painter is reloading the mesh"), "Update Painter")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


class MZ_OT_bake_in_painter(_JobOp, bpy.types.Operator):
    bl_idname = "mz.bake_in_painter"
    bl_label = "Bake in Painter"
    bl_description = "Bake the ticked mesh maps on every texture set in this job's Painter"

    normal: BoolProperty(name="Normal", default=True)
    world_normal: BoolProperty(name="World Space Normal", default=True)
    id_map: BoolProperty(name="ID", default=True)
    ao: BoolProperty(name="Ambient Occlusion", default=True)
    curvature: BoolProperty(name="Curvature", default=True)
    position: BoolProperty(name="Position", default=True)
    thickness: BoolProperty(name="Thickness", default=True)
    size: EnumProperty(name="Size", items=SIZES, default="12")

    _FIELDS = ("normal", "world_normal", "id_map", "ao", "curvature", "position", "thickness")

    def invoke(self, context, event):
        self.size = _prefs().texture_size
        return context.window_manager.invoke_props_dialog(self, title="Bake in Painter", confirm_text="Bake")

    def draw(self, context):
        col = self.layout.column()
        for f in self._FIELDS:
            col.prop(self, f)
        col.prop(self, "size")

    def execute(self, context):
        try:
            _, sku, _ = _job(context)
            port = _link_port(sku)
            bakers = [usage for f, (usage, _l) in zip(self._FIELDS, BAKERS) if getattr(self, f)]
            size = int(self.size)
            _background(lambda: links.link_call(port, "/bake", {"bakers": bakers, "size": size}),
                        lambda _r: _say("Painter is baking"), "Bake in Painter")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


def _mix_occlusion(nt, ao_node, base_node, bsdf) -> None:
    """AO and BaseColor into a Mix Color set to Multiply (Factor 0.5, Clamp Factor), its Result into Base Color:
    the artists' own AO setup. Replaces the older glTF Material Output wiring."""
    for old in (NODE_PREFIX + "glTF", NODE_PREFIX + "OcclusionR"):
        n = nt.nodes.get(old)
        if n:
            nt.nodes.remove(n)
    mix = nt.nodes.get(NODE_PREFIX + "AOMultiply") or nt.nodes.new("ShaderNodeMix")
    mix.name = NODE_PREFIX + "AOMultiply"
    mix.label = "Multiply"
    mix.data_type = "RGBA"
    mix.blend_type = "MULTIPLY"
    mix.clamp_factor = True
    mix.clamp_result = False
    mix.inputs["Factor"].default_value = 0.5
    mix.location = (bsdf.location.x - 250, base_node.location.y)
    a = next(i for i in mix.inputs if i.identifier == "A_Color")
    b = next(i for i in mix.inputs if i.identifier == "B_Color")
    result = next(o for o in mix.outputs if o.identifier == "Result_Color")
    # BaseColor in A: the glTF exporter takes A as the GLB's base colour texture
    nt.links.new(base_node.outputs["Color"], a)
    nt.links.new(ao_node.outputs["Color"], b)
    nt.links.new(result, bsdf.inputs["Base Color"])


def _hook_textures(files: list[str], project: str) -> tuple[int, list[str]]:
    """Connect <project>_<Material>_<Map>.png to each material's Principled BSDF. Returns (maps linked, missing)."""
    by_mat: dict[str, dict[str, str]] = {}
    for f in files:
        stem = Path(f).stem
        if project and stem.lower().startswith(project.lower() + "_"):
            stem = stem[len(project) + 1:]
        mat, _, kind = stem.rpartition("_")
        if kind in MAPS and mat:
            by_mat.setdefault(mat.lower(), {})[kind] = f
    linked, missing = 0, []
    for mat in {s.material for o in all_meshes(bpy.context) for s in o.material_slots if s.material}:
        maps = by_mat.get(mat.name.lower())
        if not maps:
            missing.append(mat.name)
            continue
        mat.use_nodes = True
        nt = mat.node_tree
        bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None) or nt.nodes.new("ShaderNodeBsdfPrincipled")
        for i, (kind, path) in enumerate(sorted(maps.items())):
            socket, space = MAPS[kind]
            node = nt.nodes.get(NODE_PREFIX + kind) or nt.nodes.new("ShaderNodeTexImage")
            node.name = node.label = NODE_PREFIX + kind
            node.location = (bsdf.location.x - 700, bsdf.location.y - 280 * i)
            img = bpy.data.images.load(path, check_existing=True)
            img.reload()
            img.colorspace_settings.name = space
            node.image = img
            if socket == "Normal":
                nm = nt.nodes.get(NODE_PREFIX + "NormalMap") or nt.nodes.new("ShaderNodeNormalMap")
                nm.name = nm.label = NODE_PREFIX + "NormalMap"
                nm.location = (bsdf.location.x - 250, node.location.y)
                nt.links.new(node.outputs["Color"], nm.inputs["Color"])
                nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
            elif socket == "Alpha":
                # Auto-detect cutout (MASK) vs translucent glass (BLEND) from the Opacity image.
                # Blender 5.2 glTF exporter emits alphaMode="MASK" (keeping depthWrite=true so 3JS never Z-sorts
                # opaque meshes wrong) only when Alpha is driven by Math(GREATER_THAN, 0.5) / ROUND.
                is_translucent = False
                try:
                    import numpy as _np
                    w_i, h_i = img.size[0], img.size[1]
                    if w_i > 0 and h_i > 0:
                        px = _np.empty(w_i * h_i * 4, dtype=_np.float32)
                        img.pixels.foreach_get(px)
                        r_ch = px[0::4]
                        mid_ratio = float(_np.mean((r_ch > 0.08) & (r_ch < 0.92)))
                        is_translucent = mid_ratio > 0.01
                except Exception:
                    is_translucent = False
                old_clip = nt.nodes.get(NODE_PREFIX + "AlphaClip")
                if is_translucent:
                    if old_clip:
                        nt.nodes.remove(old_clip)
                    nt.links.new(node.outputs["Color"], bsdf.inputs["Alpha"])
                    if hasattr(mat, "blend_method"):
                        mat.blend_method = "BLEND"
                else:
                    clip = old_clip or nt.nodes.new("ShaderNodeMath")
                    clip.name = clip.label = NODE_PREFIX + "AlphaClip"
                    clip.operation = "GREATER_THAN"
                    clip.inputs[1].default_value = 0.5
                    clip.location = (bsdf.location.x - 250, node.location.y)
                    nt.links.new(node.outputs["Color"], clip.inputs[0])
                    nt.links.new(clip.outputs["Value"], bsdf.inputs["Alpha"])
                    if hasattr(mat, "blend_method"):
                        mat.blend_method = "CLIP"
            elif socket:
                nt.links.new(node.outputs["Color"], bsdf.inputs[socket])
                if socket == "Emission Color" and "Emission Strength" in bsdf.inputs:
                    bsdf.inputs["Emission Strength"].default_value = 1.0
            linked += 1
        if "Occlusion" in maps and "BaseColor" in maps:
            _mix_occlusion(nt, nt.nodes[NODE_PREFIX + "Occlusion"], nt.nodes[NODE_PREFIX + "BaseColor"], bsdf)
    return linked, missing


class MZ_OT_load_textures(_JobOp, bpy.types.Operator):
    bl_idname = "mz.load_textures"
    bl_label = "Load Textures"
    bl_description = ("Export this job's textures from Painter with the MetaExp preset into <SKU>\\Textures, then "
                      "connect them to the materials here (again: reloads them)")

    def execute(self, context):
        try:
            folder, sku, _ = _job(context)
            port = _link_port(sku)
            out = folder / sku / "Textures"
            preset = _prefs().export_preset

            def done(r):
                linked, missing = _hook_textures(r.get("files") or [], r.get("project") or sku)
                if r.get("project") and r["project"].upper() != sku:
                    _say(f"Painter project is '{r['project']}', not {sku}: texture names won't match the delivery",
                         error=True)
                elif missing:
                    _say(f"Loaded {linked} maps; no textures for: {', '.join(missing[:4])}", error=True)
                else:
                    _say(f"Loaded {linked} maps from {out}")

            _background(lambda: links.link_call(port, "/export", {"folder": str(out), "preset": preset}, timeout=620),
                        done, "Load Textures")
            self.report({"INFO"}, "Painter is exporting textures…")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


class MZ_OT_load_textures_folder(_JobOp, bpy.types.Operator):
    bl_idname = "mz.load_textures_folder"
    bl_label = "Load from Textures folder"
    bl_description = ("Connect the textures already in <SKU>\\Textures to the materials here, without Painter "
                      "(again: reloads them)")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        try:
            folder, sku, _ = _job(context)
            src = folder / sku / "Textures"
            # oldest first, so when a map is there as .png and .jpg the newest one is used
            files = sorted((f for f in src.glob("*") if f.suffix.lower() in IMAGE_TYPES),
                           key=lambda f: f.stat().st_mtime)
            if not files:
                raise RuntimeError(f"No textures in {src}")
            linked, missing = _hook_textures([str(f) for f in files], sku)
            if missing:
                self.report({"WARNING"}, f"Loaded {linked} maps; no textures named {sku}_<Material>_<Map> for: "
                                         f"{', '.join(missing[:4])}")
            else:
                self.report({"INFO"}, f"Loaded {linked} maps from {src}")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


def _show_glbs(folder: Path, sku: str) -> bool:
    """Open the viewer page in the browser, at most once: an open page reloads itself.
    Returns whether a browser tab was opened."""
    _note_blender(folder, sku)
    if not links.glb_viewer.files():
        raise RuntimeError(f"No {sku}_HP.glb yet. Use Export & Preview first")
    if not links.glb_viewer.should_open():
        return False
    webbrowser.open(f"http://127.0.0.1:{links.glb_viewer.port}/")
    return True


class MZ_OT_export_glb(_JobOp, bpy.types.Operator):
    bl_idname = "mz.export_glb"
    bl_label = "Export GLB (HP + LP)"
    bl_description = ("Export the selected meshes, or the whole product, joined into one mesh, as <SKU>_HP.glb (up to 4K textures) and "
                      "<SKU>_LP.glb (2K textures) in the job folder")

    preview: BoolProperty(name="Preview", default=False, options={"SKIP_SAVE"})

    def execute(self, context):
        try:
            folder, sku, _ = _job(context)
            to_object_mode(context)
            objs = get_target_meshes(context)
            if not objs:
                raise RuntimeError("No target meshes found")
            hp, lp = export_glbs(objs, folder, sku, links.glb_viewer.lock)
            if self.preview:
                _show_glbs(folder, sku)
            big = hp > MAX_HP_GLB_MB or lp > MAX_LP_GLB_MB
            self.report({"WARNING" if big else "INFO"},
                        f"Exported {len(objs)} mesh(es): HP {hp:.1f} MB (max {MAX_HP_GLB_MB:.0f}), "
                        f"LP {lp:.1f} MB (max {MAX_LP_GLB_MB:.0f})")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


class MZ_OT_preview_glb(_JobOp, bpy.types.Operator):
    bl_idname = "mz.preview_glb"
    bl_label = "Preview"
    bl_description = "Open the job's exported GLBs in the browser, lit like the CMS's 3JS tab"

    def execute(self, context):
        try:
            folder, sku, _ = _job(context)
            if not _show_glbs(folder, sku):
                self.report({"INFO"}, "The viewer is already open in your browser. If the browser was closed "
                            "without closing the tab, try again in a minute" if links.glb_viewer.page_open()
                            else "The viewer was opened a moment ago. Wait a few seconds")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


class MZ_OT_open_claude(_JobOp, bpy.types.Operator):
    bl_idname = "mz.open_claude"
    bl_label = "Claude Code"
    bl_description = ("Open Claude Code in Windows Terminal in this .blend's folder, connected only to this Blender "
                      "and this job's Painter")

    def execute(self, context):
        try:
            folder, sku, blend_dir = _job(context)
            _note_blender(folder, sku)
            title = links.claude_title(sku)
            cfg = links.sessions_dir() / f"{sku}.mcp.json"
            if cfg.is_file() and links.find_processes("claude.exe", str(cfg)):
                self.report({"INFO"}, "Claude Code is already open for this job")
                return {"FINISHED"}
            p = _prefs()
            claude = links.find_exe(p.claude_exe, "claude.exe", "claude")
            if not claude:
                raise RuntimeError("Claude Code not found; set its path in MetaZtech Kit preferences")
            uvx = links.find_exe(p.uvx_exe, "uvx.exe", "uvx")
            sp_dir = Path(bpy.path.abspath(p.sp_mcp_dir))
            ports = links.painter_ports(sku)
            cfg = links.claude_mcp_config(sku, _state["blender_port"] if uvx else None, ports["painter_bridge_port"],
                                          uvx, str(sp_dir / ".venv" / "Scripts" / "python.exe"),
                                          str(sp_dir / "server" / "sp_mcp.py"))
            launcher = links.claude_launcher(sku, claude, cfg, links.claude_notes(sku))
            wt = links.find_wt()
            if wt and not links.terminal_runs_as_admin():
                subprocess.Popen(links.wt_args(str(blend_dir), title, launcher, wt), close_fds=True)
            else:
                subprocess.Popen(links.console_args(launcher), cwd=str(blend_dir), close_fds=True)
            links.write_session(sku, claude_title=title, claude_mcp=str(cfg))
            note = f" (Blender port {_state['blender_port']})" if _state["blender_port"] else f" ({_state['port_note']})"
            self.report({"INFO"}, f"Opening Claude Code in {blend_dir.name}{note}")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


class MZ_OT_open_pureref(_JobOp, bpy.types.Operator):
    bl_idname = "mz.open_pureref"
    bl_label = "PureRef board"
    bl_description = "Open this job's <SKU>.pur board, or bring it forward when it is open"

    def execute(self, context):
        try:
            folder, sku, _ = _job(context)
            board = folder / f"{sku}.pur"
            if not board.is_file():
                raise RuntimeError(f"{board.name} not found; build it in Workbench first")

            def work():
                pids = links.find_processes("PureRef.exe", str(board))
                if pids:
                    links.bring_to_front(pids[0])
                    return "PureRef board is open"
                exe = os.path.expandvars(_prefs().pureref_exe)
                if not Path(exe).is_file():
                    raise RuntimeError(f"PureRef not found: {exe}")
                pid = subprocess.Popen([exe, str(board)], close_fds=True).pid
                links.write_session(sku, pureref_pid=pid, pureref_board=str(board))
                return f"Opened {board.name}"

            _background(work, _say, "PureRef")
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


class MZ_OT_open_job_folder(_JobOp, bpy.types.Operator):
    bl_idname = "mz.open_job_folder"
    bl_label = "Job folder"
    bl_description = "Open the job folder in Explorer"

    def execute(self, context):
        try:
            folder, _, _ = _job(context)
            os.startfile(str(folder))  # noqa: S606 - Windows only, a folder path
        except Exception as e:  # noqa: BLE001
            return self.fail(e)
        return {"FINISHED"}


class MZ_OT_setup_mcp(bpy.types.Operator):
    bl_idname = "mz.setup_mcp"
    bl_label = "Set up MCP"
    bl_description = ("Check what Claude Code needs to drive Blender and Painter on this PC (uv, Blender MCP "
                      "add-on, SP-MCP and its Painter plugin) and install what is missing")

    _found: dict = {}

    def invoke(self, context, event):
        MZ_OT_setup_mcp._found = setup.check(_prefs())
        if all(self._found.values()):
            self.report({"INFO"}, "MCP setup is complete on this PC")
            return {"FINISHED"}
        return context.window_manager.invoke_props_dialog(self, title="Set up MCP", confirm_text="Install missing",
                                                          width=420)

    def draw(self, context):
        col = self.layout.column()
        for item in setup.ITEMS:
            ok = self._found.get(item)
            col.label(text=f"{item}: {'OK' if ok else 'missing'}", icon="CHECKMARK" if ok else "ERROR")
        col.separator()
        col.label(text="Downloads from astral.sh and GitHub. Takes a few minutes.")

    def execute(self, context):
        missing = [k for k, ok in self._found.items() if not ok]
        results = []

        def report(item, text):
            def show(_r=None):
                if item is None:
                    failed = [r for r in results if "failed" in r]
                    _say("Set up MCP: " + ("; ".join(results) if results else "nothing to do"), error=bool(failed))
                    return
                results.append(f"{item} {text}")
                _say(f"Set up MCP: {item} {text}")
            _results.put((show, None, None))

        setup.install_missing(_prefs(), missing, report, lambda fn: _results.put((lambda _r: fn(), None, None)))
        self.report({"INFO"}, f"Installing: {', '.join(missing)}…")
        return {"FINISHED"}


class MZ_MT_pie(bpy.types.Menu):
    """West Painter, East Claude Code, South PureRef, North job folder. The Painter tools are in the sidebar."""
    bl_label = "MetaZtech"

    def draw(self, context):
        pie = self.layout.menu_pie()
        if not bpy.data.filepath:
            pie.label(text="Save the .blend first", icon="ERROR")
            return
        pie.operator("mz.open_painter", text="Painter", icon="BRUSH_DATA")        # W
        pie.operator("mz.open_claude", text="Claude Code", icon="CONSOLE")       # E
        pie.operator("mz.open_pureref", text="PureRef board", icon="IMAGE_REFERENCE")  # S
        pie.operator("mz.open_job_folder", text="Job folder", icon="FILE_FOLDER")  # N


class MZ_PT_apps(bpy.types.Panel):
    bl_label = "6. Painter & Claude"
    bl_idname = "MZ_PT_apps"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MetaZtech"

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        row = col.row(align=True)
        row.operator("mz.open_painter", icon="BRUSH_DATA")
        row.operator("mz.open_claude", icon="CONSOLE")
        row = col.row(align=True)
        row.operator("mz.open_pureref", icon="IMAGE_REFERENCE")
        row.operator("mz.open_job_folder", icon="FILE_FOLDER")
        col = layout.column(align=True)
        col.operator("mz.send_to_painter", icon="EXPORT")
        col.operator("mz.update_painter", icon="FILE_REFRESH")
        col.operator("mz.bake_in_painter", icon="RENDER_STILL")
        col.operator("mz.load_textures", icon="TEXTURE")
        col.operator("mz.load_textures_folder", icon="FILE_IMAGE")
        layout.operator("mz.export_glb", icon="EXPORT")
        box = layout.box()
        if _state["blender_port"]:
            box.label(text=f"This Blender: port {_state['blender_port']}", icon="LINKED")
        else:
            box.label(text=_state["port_note"] or "Blender port: starting…", icon="UNLINKED")
        box.label(text="Pie: Shift+Q")
        layout.operator("mz.setup_mcp", icon="TOOL_SETTINGS")


class MZ_PT_glb_viewer(bpy.types.Panel):
    bl_label = "GLB Viewer"
    bl_idname = "MZ_PT_glb_viewer"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "GLB Viewer"

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        col.operator("mz.export_glb", text="Export & Preview", icon="FILE_REFRESH").preview = True
        col.operator("mz.preview_glb", icon="HIDE_OFF")
        if not bpy.data.filepath:
            layout.label(text="Save the .blend first", icon="ERROR")
        elif links.glb_viewer.port:
            layout.label(text=f"Viewer: port {links.glb_viewer.port}", icon="LINKED")


CLASSES = (MZKitPreferences, MZ_OT_open_painter, MZ_OT_send_to_painter, MZ_OT_update_painter, MZ_OT_bake_in_painter,
           MZ_OT_load_textures, MZ_OT_load_textures_folder, MZ_OT_export_glb,
           MZ_OT_preview_glb, MZ_OT_open_claude, MZ_OT_setup_mcp, MZ_OT_open_pureref, MZ_OT_open_job_folder, MZ_MT_pie, MZ_PT_apps,
           MZ_PT_glb_viewer)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    kc = bpy.context.window_manager.keyconfigs.addon
    if kc:  # none in background mode
        km = kc.keymaps.new(name="3D View", space_type="VIEW_3D")
        kmi = km.keymap_items.new("wm.call_menu_pie", "Q", "PRESS", shift=True)
        kmi.properties.name = PIE
        _keymaps.append((km, kmi))
    bpy.app.handlers.load_post.append(_on_load)
    bpy.app.timers.register(_drain, persistent=True)
    if not bpy.app.background:
        # after the other add-ons, so BlenderMCP has started its server on the shared default port
        # persistent: opening a .blend at startup drops the other timers before they run
        bpy.app.timers.register(_assign_blender_port, first_interval=3.0, persistent=True)
        bpy.app.timers.register(_watch_requests, first_interval=2.0, persistent=True)


def unregister():
    links.glb_viewer.stop()
    for km, kmi in _keymaps:
        km.keymap_items.remove(kmi)
    _keymaps.clear()
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    for fn in (_drain, _assign_blender_port, _watch_requests):
        if bpy.app.timers.is_registered(fn):
            bpy.app.timers.unregister(fn)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
