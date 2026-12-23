"""MetaZtechKit Blender 5.2+ Properties, Operators & Sidebar UI (N-Panel -> MetaZtech)."""
from __future__ import annotations

import re
from pathlib import Path
import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, StringProperty

from .alignment import (
    GUIDES_COLLECTION,
    fix_thin_depth,
    get_target_meshes,
    rotate_objects_z_90,
    scale_objects_to_target,
    snap_objects_to_mount,
    to_object_mode,
    toggle_guides,
    use_inches,
)
from .captures import capture_bb_png, capture_df_png, capture_uv_png
from .hygiene import clean_meshes, inspect_meshes
from .spec_loader import apply_job_spec_to_scene, current_job, find_job_spec_for_context
from .validator import (
    delete_deliverable_extras,
    deliverable_extras,
    export_fbx_and_pack_zip,
    move_deliverable_extras,
    run_validator_v2,
)


class MZCheckItem(bpy.types.PropertyGroup):
    check_id: StringProperty()
    label: StringProperty()
    status: StringProperty()
    detail: StringProperty()


class MZKitProperties(bpy.types.PropertyGroup):
    job_dir: StringProperty(name="Job Folder", subtype="DIR_PATH", default="")
    sku_code: StringProperty(name="SKU", default="")
    job_name: StringProperty(name="Product", default="")
    complexity: EnumProperty(
        name="Complexity",
        items=[
            ("Simple", "Simple (200k)", ""),
            ("Medium", "Medium (200k)", ""),
            ("Complex", "Complex (400k)", ""),
            ("Super Complex", "Super Complex (400k)", ""),
            ("Super Complex-1", "Super Complex-1 (400k)", ""),
        ],
        default="Medium",
    )
    mount_type: EnumProperty(
        name="Mount",
        items=[
            ("FLOOR", "Floor (Bottom Z=0)", ""),
            ("WALL", "Wall (Back Y=0)", ""),
            ("CEILING", "Ceiling (Top Z=0)", ""),
        ],
        default="FLOOR",
    )
    target_length_in: FloatProperty(name="L (in)", default=0.0, min=0.0, precision=2)
    target_width_in: FloatProperty(name="W (in)", default=0.0, min=0.0, precision=2)
    target_height_in: FloatProperty(name="H (in)", default=0.0, min=0.0, precision=2)
    sop_category: StringProperty(name="SOP Match", default="")
    sop_front_rule: StringProperty(name="Front +Z Rule", default="")
    lane_label: StringProperty(name="Lane", default="")
    dim_audit_status: StringProperty(name="Dim Audit", default="")
    spec_loaded: BoolProperty(default=False)
    # What the last load filled in, to tell it apart from what the user typed or picked since
    loaded_sku: StringProperty(default="")
    loaded_dir: StringProperty(default="")
    loaded_for: StringProperty(default="", description="Folder of the .blend at that time")

    last_overall: StringProperty(default="")
    last_summary: StringProperty(default="")
    last_lp_glb_mb: FloatProperty(default=-1.0)
    checks: CollectionProperty(type=MZCheckItem)


def _targets(context: bpy.types.Context) -> list[bpy.types.Object]:
    """Target meshes for an operator. Mesh data can only be read and changed safely in Object Mode."""
    to_object_mode(context)
    return get_target_meshes(context)


@persistent
def _inches_on_load(_path) -> None:
    """Switch MetaZtech job files to inches when opened. Other .blend files are left alone."""
    blend = Path(bpy.data.filepath)
    is_job = bool(bpy.data.filepath) and (
        re.match(r"MAYA\d", blend.name, re.IGNORECASE) is not None
        or (blend.parent / "job_spec.json").is_file()
        or (blend.parent.parent / "job_spec.json").is_file()
    )
    for scene in bpy.data.scenes:
        if is_job or scene.mz_kit.sku_code:
            use_inches(scene)


class MZ_OT_load_job_spec(bpy.types.Operator):
    bl_idname = "mz.load_job_spec"
    bl_label = "Load job_spec.json"
    bl_description = "Load Phase 1 job_spec.json from the job folder or current .blend folder"

    def execute(self, context):
        props = context.scene.mz_kit
        cand = find_job_spec_for_context(context)
        if cand is None:
            self.report({"WARNING"}, "No job_spec.json found. Build it in MetaZtech Workbench ('Build job_spec + PureRef') or pick Job Folder.")
            return {"CANCELLED"}
        apply_job_spec_to_scene(context.scene, cand)
        self.report({"INFO"}, f"Loaded {props.sku_code} ({props.sop_category}, {props.mount_type})")
        return {"FINISHED"}


class MZ_OT_snap_align(bpy.types.Operator):
    bl_idname = "mz.snap_align"
    bl_label = "Snap Pivot & Mount"
    bl_description = "Snap selected mesh(es) to exact Floor / Wall / Ceiling origin (0,0,0)"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        objs = _targets(context)
        res = snap_objects_to_mount(objs, context.scene.mz_kit.mount_type)
        if not res["ok"]:
            self.report({"ERROR"}, res["error"])
            return {"CANCELLED"}
        self.report({"INFO"}, f"Snapped to {res['mount']} | Dims (in): {res['dims_in']}")
        return {"FINISHED"}


class MZ_OT_scale_to_target(bpy.types.Operator):
    bl_idname = "mz.scale_to_target"
    bl_label = "Scale to Target (Uniform)"
    bl_description = "Scale selected mesh(es) uniformly to match target longest dimension and re-snap"
    bl_options = {"REGISTER", "UNDO"}

    uniform: BoolProperty(default=True)

    def execute(self, context):
        p = context.scene.mz_kit
        objs = _targets(context)
        res = scale_objects_to_target(
            objs, p.target_length_in, p.target_width_in, p.target_height_in, p.mount_type, uniform=self.uniform
        )
        if not res["ok"]:
            self.report({"ERROR"}, res["error"])
            return {"CANCELLED"}
        self.report({"INFO"}, f"Scaled -> {res['dims_in']} in")
        return {"FINISHED"}


class MZ_OT_rotate_90_z(bpy.types.Operator):
    bl_idname = "mz.rotate_90_z"
    bl_label = "Rotate 90° Z"
    bl_description = "Rotate 90° around Z to align front toward Maya +Z (Blender -Y) and re-snap"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        objs = _targets(context)
        res = rotate_objects_z_90(objs, context.scene.mz_kit.mount_type, degrees=90.0)
        if not res["ok"]:
            self.report({"ERROR"}, res["error"])
            return {"CANCELLED"}
        self.report({"INFO"}, "Rotated 90° Z and re-snapped.")
        return {"FINISHED"}


class MZ_OT_fix_thin_depth(bpy.types.Operator):
    bl_idname = "mz.fix_thin_depth"
    bl_label = "Thin Depth (0.0003 m)"
    bl_description = "Apply CMS /status FAQ thin-item depth rule (0.0003 m on thinnest axis)"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        objs = _targets(context)
        res = fix_thin_depth(objs, context.scene.mz_kit.mount_type)
        if not res["ok"]:
            self.report({"ERROR"}, res["error"])
            return {"CANCELLED"}
        self.report({"INFO"}, f"Applied 0.0003 m thin-depth rule -> {res['dims_m']} m")
        return {"FINISHED"}


class MZ_OT_toggle_guides(bpy.types.Operator):
    bl_idname = "mz.toggle_guides"
    bl_label = "Toggle Maya +Z & 1.75m Mannequin"
    bl_description = "Show/Hide non-exportable Maya +Z front arrow, 1.75m mannequin & target bbox"

    def execute(self, context):
        state = toggle_guides(context)
        self.report({"INFO"}, f"MetaZtech guides: {state}")
        return {"FINISHED"}


class MZ_OT_clean_mesh(bpy.types.Operator):
    bl_idname = "mz.clean_mesh"
    bl_label = "Clean Mesh & Kill N-gons"
    bl_description = "Remove loose verts/degenerate faces, triangulate n-gons, recalculate normals outside"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        objs = _targets(context)
        if not objs:
            self.report({"ERROR"}, "No mesh objects found.")
            return {"CANCELLED"}
        res = clean_meshes(objs)
        self.report(
            {"INFO"},
            f"Cleaned {res['cleaned_meshes']} mesh(es): -{res['removed_loose_verts']} loose verts, "
            f"{res['triangulated_ngons']} n-gons triangulated",
        )
        return {"FINISHED"}


class MZ_OT_capture_sheet(bpy.types.Operator):
    bl_idname = "mz.capture_sheet"
    bl_label = "Capture QA Sheet"
    bl_description = "Generate _BB.png, _DF.png, _UV.png, or ALL into the job folder"

    kind: EnumProperty(
        items=[("BB", "BB", ""), ("DF", "DF", ""), ("UV", "UV", ""), ("ALL", "ALL", "")],
        default="ALL",
    )
    missing_only: BoolProperty(default=False, description="Only capture the ones the job folder does not have yet")

    def execute(self, context):
        objs = _targets(context)
        if not objs:
            self.report({"ERROR"}, "No target meshes found.")
            return {"CANCELLED"}
        use_inches(context.scene)
        jdir, sku = current_job(context)

        def wanted(kind: str) -> bool:
            if self.kind not in (kind, "ALL"):
                return False
            return not (self.missing_only and (jdir / f"{sku}_{kind}.png").exists())

        written = []
        if wanted("BB"):
            written.append(capture_bb_png(context, objs, jdir / f"{sku}_BB.png").name)
        if wanted("DF"):
            written.append(capture_df_png(context, objs, jdir / f"{sku}_DF.png").name)
        if wanted("UV"):
            written.append(capture_uv_png(objs, jdir / f"{sku}_UV.png").name)
        if self.missing_only:
            _set_check(context.scene.mz_kit, "required_shots", "PASS", "All 3 present (_BB.png, _DF.png, _UV.png)")
        self.report({"INFO"}, f"Captured: {', '.join(written) or 'nothing missing'} -> {jdir}")
        return {"FINISHED"}


def _set_check(p, check_id: str, status: str, detail: str) -> None:
    """Update one check of the last validator run in the panel and its summary line, without running it all again."""
    item = next((c for c in p.checks if c.check_id == check_id), None)
    if item is None:
        return
    item.status, item.detail = status, detail
    counts = {k: sum(1 for c in p.checks if c.status == k) for k in ("PASS", "WARN", "FAIL")}
    p.last_overall = "FAIL" if counts["FAIL"] else "WARN" if counts["WARN"] else "PASS"
    p.last_summary = f"{p.last_overall} — {counts['PASS']} PASS, {counts['WARN']} WARN, {counts['FAIL']} FAIL"


class MZ_OT_fix_deliverable(bpy.types.Operator):
    bl_idname = "mz.fix_deliverable"
    bl_label = "Clean Deliverable Folder"
    bl_description = "Move or delete everything in <SKU>\\ except <SKU>.fbx and Textures\\"
    bl_options = {"INTERNAL"}

    action: EnumProperty(
        items=[
            ("MOVE", "Move to job folder", "Move the extra items up into the job folder, next to the .blend"),
            ("DELETE", "Delete", "Send the extra items to the Recycle Bin"),
        ],
        default="MOVE",
    )

    @classmethod
    def description(cls, context, props):
        return dict(MOVE="Move the extra items out of the deliverable folder into the job folder (nothing is lost)",
                    DELETE="Send the extra items in the deliverable folder to the Recycle Bin").get(props.action, "")

    def invoke(self, context, event):
        jdir, sku = current_job(context)
        if self.action == "DELETE" and deliverable_extras(jdir, sku):
            return context.window_manager.invoke_confirm(
                self, event, title="Delete extra items?",
                message=", ".join(x.name for x in deliverable_extras(jdir, sku)), confirm_text="Delete", icon="WARNING")
        return self.execute(context)

    def execute(self, context):
        jdir, sku = current_job(context)
        if not deliverable_extras(jdir, sku):
            self.report({"INFO"}, f"Nothing extra in {sku}\\")
        else:
            try:
                if self.action == "MOVE":
                    done = [x.name for x in move_deliverable_extras(jdir, sku)]
                    self.report({"INFO"}, f"Moved to {jdir}: {', '.join(done)}")
                else:
                    done = delete_deliverable_extras(jdir, sku)
                    self.report({"INFO"}, f"Sent to the Recycle Bin: {', '.join(done)}")
            except OSError as exc:
                self.report({"ERROR"}, str(exc))
                return {"CANCELLED"}
        left = [x.name for x in deliverable_extras(jdir, sku)]
        if left:
            _set_check(context.scene.mz_kit, "deliv_clean", "FAIL", f"Unexpected items in {sku}/: {', '.join(left)}")
        elif (jdir / sku).is_dir():
            _set_check(context.scene.mz_kit, "deliv_clean", "PASS", f"Only '{sku}.fbx' and 'Textures/' present")
        return {"FINISHED"}


class MZ_OT_validate_v2(bpy.types.Operator):
    bl_idname = "mz.validate_v2"
    bl_label = "Run Validator v2 (+ LP GLB Probe)"
    bl_description = "Run all 21 MetaZtech v2 QA checks including local LP GLB <= 15 MB size probe"

    run_glb_probe: BoolProperty(default=True)

    def execute(self, context):
        p = context.scene.mz_kit
        objs = _targets(context)
        jdir, sku = current_job(context)
        target_in = (
            (p.target_length_in, p.target_width_in, p.target_height_in)
            if (p.target_length_in > 0 and p.target_width_in > 0 and p.target_height_in > 0)
            else None
        )
        rep = run_validator_v2(
            context=context,
            objs=objs,
            job_dir=jdir,
            sku=sku,
            mount_type=p.mount_type,
            complexity=p.complexity,
            target_dims_in=target_in,
            run_glb_probe=self.run_glb_probe,
        )
        p.last_overall = rep["overall"]
        c = rep["counts"]
        p.last_summary = f"{rep['overall']} — {c['PASS']} PASS, {c['WARN']} WARN, {c['FAIL']} FAIL"
        p.last_lp_glb_mb = float(rep["metrics"]["lp_glb_probe_mb"] or -1.0)
        p.checks.clear()
        for ch in rep["checks"]:
            it = p.checks.add()
            it.check_id = ch["check_id"]
            it.label = ch["label"]
            it.status = ch["status"]
            it.detail = ch["detail"]

        level = {"ERROR"} if rep["overall"] == "FAIL" else {"WARNING"} if rep["overall"] == "WARN" else {"INFO"}
        self.report(level, p.last_summary)
        return {"FINISHED"}


class MZ_OT_export_and_pack(bpy.types.Operator):
    bl_idname = "mz.export_and_pack"
    bl_label = "Export FBX & Pack ZIP"
    bl_description = "Export Maya-aligned <SKU>.fbx, all parts joined into one mesh, into <SKU>/ and pack <SKU>.zip with exactly named Textures/<SKU>_<Material>_<Map>.png"

    def execute(self, context):
        objs = _targets(context)
        if not objs:
            self.report({"ERROR"}, "No target meshes found.")
            return {"CANCELLED"}
        use_inches(context.scene)
        jdir, sku = current_job(context)
        try:
            res = export_fbx_and_pack_zip(objs, jdir, sku)
        except ValueError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report(
            {"INFO"},
            f"Exported {sku}.fbx ({res['fbx_mb']} MB) & packed {sku}.zip ({res['zip_mb']} MB, {res['png_count']} PNGs)",
        )
        return {"FINISHED"}


class MZ_PT_main(bpy.types.Panel):
    bl_label = "1. Job Spec & SOP"
    bl_idname = "MZ_PT_main"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MetaZtech"

    def draw(self, context):
        layout = self.layout
        p = context.scene.mz_kit
        layout.prop(p, "job_dir")
        row = layout.row(align=True)
        row.operator("mz.load_job_spec", icon="FILE_REFRESH")
        layout.prop(p, "sku_code")
        row = layout.row(align=True)
        row.prop(p, "complexity", text="")
        row.prop(p, "mount_type", text="")
        col = layout.column(align=True)
        row = col.row(align=True)
        row.prop(p, "target_length_in")
        row.prop(p, "target_width_in")
        row.prop(p, "target_height_in")
        if p.sop_category:
            box = layout.box()
            box.label(text=f"SOP: {p.sop_category}", icon="BOOKMARKS")
            if p.lane_label:
                box.label(text=f"Lane: {p.lane_label} | Dim: {p.dim_audit_status}")
            if p.sop_front_rule:
                box.label(text=p.sop_front_rule[:62])


class MZ_PT_align(bpy.types.Panel):
    bl_label = "2. Alignment, Scale & Guides"
    bl_idname = "MZ_PT_align"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MetaZtech"

    def draw(self, context):
        layout = self.layout
        guides_on = bpy.data.collections.get(GUIDES_COLLECTION) is not None
        layout.operator(
            "mz.toggle_guides",
            text="Hide Guides (Maya +Z & 1.75m)" if guides_on else "Show Guides (Maya +Z & 1.75m)",
            icon="HIDE_OFF" if guides_on else "ORIENTATION_GLOBAL",
        )
        row = layout.row(align=True)
        row.operator("mz.snap_align", icon="SNAP_ON")
        row.operator("mz.rotate_90_z", icon="FILE_REFRESH")
        row = layout.row(align=True)
        op_u = row.operator("mz.scale_to_target", text="Scale Uniform", icon="FULLSCREEN_ENTER")
        op_u.uniform = True
        op_e = row.operator("mz.scale_to_target", text="Scale Exact")
        op_e.uniform = False
        layout.operator("mz.fix_thin_depth", icon="MOD_SOLIDIFY")


class MZ_PT_hygiene(bpy.types.Panel):
    bl_label = "3. Mesh Hygiene & Budget"
    bl_idname = "MZ_PT_hygiene"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MetaZtech"

    def draw(self, context):
        layout = self.layout
        layout.operator("mz.clean_mesh", icon="BRUSH_DATA")
        objs = get_target_meshes(context)
        if objs:
            box = layout.box()
            box.label(text=f"Target Meshes: {len(objs)} ({objs[0].name})")
            p = context.scene.mz_kit
            cap = 400000 if "complex" in p.complexity.lower() else 200000
            tris = sum(len(o.data.loops) - 2 * len(o.data.polygons) for o in objs)
            box.label(text=f"Base Tris: {tris:,} / {cap:,}", icon="MESH_DATA")


class MZ_PT_captures(bpy.types.Panel):
    bl_label = "4. QA Captures (_BB / _DF / _UV)"
    bl_idname = "MZ_PT_captures"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MetaZtech"

    def draw(self, context):
        layout = self.layout
        op_all = layout.operator("mz.capture_sheet", text="Capture ALL (_BB + _DF + _UV)", icon="RENDER_STILL")
        op_all.kind = "ALL"
        row = layout.row(align=True)
        op_bb = row.operator("mz.capture_sheet", text="_BB")
        op_bb.kind = "BB"
        op_df = row.operator("mz.capture_sheet", text="_DF")
        op_df.kind = "DF"
        op_uv = row.operator("mz.capture_sheet", text="_UV")
        op_uv.kind = "UV"


def _draw_fix(box, ch) -> None:
    """Buttons under a failed or warned check that fix it from here."""
    if ch.check_id == "deliv_clean" and ch.status == "FAIL":
        row = box.row(align=True)
        row.operator("mz.fix_deliverable", text="Move out", icon="FORWARD").action = "MOVE"
        row.operator("mz.fix_deliverable", text="Delete", icon="TRASH").action = "DELETE"
    elif ch.check_id == "required_shots":
        op = box.operator("mz.capture_sheet", text="Capture missing", icon="RESTRICT_RENDER_OFF")
        op.kind, op.missing_only = "ALL", True
    elif ch.check_id in ("zip_verify", "single_mesh", "fbx_materials") or (ch.check_id == "fbx_size" and ch.status == "WARN"):
        box.operator("mz.export_and_pack", text="Export FBX & Pack ZIP again", icon="PACKAGE")


class MZ_PT_validator(bpy.types.Panel):
    bl_label = "5. Validator v2 & Pack ZIP"
    bl_idname = "MZ_PT_validator"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MetaZtech"

    def draw(self, context):
        layout = self.layout
        p = context.scene.mz_kit
        layout.operator("mz.validate_v2", icon="CHECKMARK")
        layout.operator("mz.export_and_pack", icon="PACKAGE")
        if p.last_summary:
            box = layout.box()
            ic = "ERROR" if p.last_overall == "FAIL" else "INFO" if p.last_overall == "WARN" else "CHECKMARK"
            box.label(text=p.last_summary, icon=ic)
            if p.last_lp_glb_mb >= 0:
                box.label(text=f"LP GLB Probe: {p.last_lp_glb_mb:.2f} MB / 15.0 MB")
            for ch in p.checks:
                if ch.status in ("FAIL", "WARN"):
                    row = box.row()
                    row.label(text=f"[{ch.status}] {ch.label}: {ch.detail[:52]}")
                    _draw_fix(box, ch)


CLASSES = (
    MZCheckItem,
    MZKitProperties,
    MZ_OT_load_job_spec,
    MZ_OT_snap_align,
    MZ_OT_scale_to_target,
    MZ_OT_rotate_90_z,
    MZ_OT_fix_thin_depth,
    MZ_OT_toggle_guides,
    MZ_OT_clean_mesh,
    MZ_OT_capture_sheet,
    MZ_OT_fix_deliverable,
    MZ_OT_validate_v2,
    MZ_OT_export_and_pack,
    MZ_PT_main,
    MZ_PT_align,
    MZ_PT_hygiene,
    MZ_PT_captures,
    MZ_PT_validator,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.mz_kit = bpy.props.PointerProperty(type=MZKitProperties)
    bpy.app.handlers.load_post.append(_inches_on_load)


def unregister():
    if _inches_on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_inches_on_load)
    if hasattr(bpy.types.Scene, "mz_kit"):
        del bpy.types.Scene.mz_kit
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
