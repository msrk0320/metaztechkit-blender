"""Automated QA check captures: <SKU>_UV.png, <SKU>_BB.png, and <SKU>_DF.png.

Works in both interactive Blender 4.5 and headless (-b) mode with zero external Python packages.
Always restores the user's scene render engine, camera, resolution, and object visibility.
"""
from __future__ import annotations

import math
from pathlib import Path

import bpy
import bmesh
from mathutils import Vector

from .alignment import combined_world_bbox, GUIDES_COLLECTION


def _draw_line_buf(buf: list[float], w: int, h: int, x0: int, y0: int, x1: int, y1: int, rgba: tuple[float, float, float, float]) -> None:
    """Fast Bresenham line directly into flat RGBA float buffer."""
    dx = abs(x1 - x0)
    dy = -abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    err = dx + dy
    r, g, b, a = rgba
    while True:
        if 0 <= x0 < w and 0 <= y0 < h:
            idx = (y0 * w + x0) * 4
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b
            buf[idx + 3] = a
        if x0 == x1 and y0 == y1:
            break
        e2 = 2 * err
        if e2 >= dy:
            err += dy
            x0 += sx
        if e2 <= dx:
            err += dx
            y0 += sy


def capture_uv_png(objs: list[bpy.types.Object], out_path: Path, size: int = 2048) -> Path:
    """Render a crisp 2048x2048 UV layout PNG directly from evaluated UV loops."""
    if not objs:
        raise ValueError("No target meshes to capture UVs from.")

    depsgraph = bpy.context.evaluated_depsgraph_get()
    # Dark neutral studio background (0.13, 0.14, 0.16, 1.0)
    bg = [0.13, 0.14, 0.16, 1.0]
    buf = bg * (size * size)
    edge_col = (0.86, 0.88, 0.92, 1.0)

    # Subtle 10% grid lines
    grid_col = (0.20, 0.22, 0.26, 1.0)
    for step in range(1, 10):
        pos = int(step * size / 10)
        _draw_line_buf(buf, size, size, pos, 0, pos, size - 1, grid_col)
        _draw_line_buf(buf, size, size, 0, pos, size - 1, pos, grid_col)

    # Draw UV edges
    for o in objs:
        if o.type != "MESH" or not o.data:
            continue
        eo = o.evaluated_get(depsgraph)
        me = eo.to_mesh()
        try:
            if not me.uv_layers:
                continue
            uv_data = me.uv_layers.active.data
            for poly in me.polygons:
                loops = poly.loop_indices
                n = len(loops)
                for i in range(n):
                    uv0 = uv_data[loops[i]].uv
                    uv1 = uv_data[loops[(i + 1) % n]].uv
                    x0 = max(0, min(size - 1, int(uv0.x * (size - 1))))
                    y0 = max(0, min(size - 1, int(uv0.y * (size - 1))))
                    x1 = max(0, min(size - 1, int(uv1.x * (size - 1))))
                    y1 = max(0, min(size - 1, int(uv1.y * (size - 1))))
                    _draw_line_buf(buf, size, size, x0, y0, x1, y1, edge_col)
        finally:
            eo.to_mesh_clear()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img = bpy.data.images.new("_MZ_UV_TMP", width=size, height=size, alpha=False)
    try:
        img.pixels.foreach_set(buf)
        img.filepath_raw = str(out_path)
        img.file_format = "PNG"
        img.save()
    finally:
        bpy.data.images.remove(img)
    return out_path


def _frame_camera_for_bbox(cam_obj: bpy.types.Object, min_v: Vector, max_v: Vector, az_deg: float = -36.0, el_deg: float = 22.0) -> None:
    center = (min_v + max_v) * 0.5
    size = max_v - min_v
    radius = max(size.length * 0.5, 0.05)

    cam_obj.data.lens = 50.0
    cam_obj.data.clip_start = 0.005
    cam_obj.data.clip_end = 1000.0

    # Distance to comfortably frame bounding sphere with ~18% margin
    fov = 2.0 * math.atan(cam_obj.data.sensor_width / (2.0 * cam_obj.data.lens))
    dist = (radius / math.sin(fov * 0.5)) * 1.28

    az = math.radians(az_deg)
    el = math.radians(el_deg)
    # Front is -Y in Blender
    dir_vec = Vector((
        math.sin(az) * math.cos(el),
        -math.cos(az) * math.cos(el),
        math.sin(el),
    ))
    cam_obj.location = center + dir_vec * dist
    look = (center - cam_obj.location).normalized()
    cam_obj.rotation_euler = look.to_track_quat("-Z", "Y").to_euler()


def _create_wire_bbox_object(min_v: Vector, max_v: Vector) -> bpy.types.Object:
    mesh = bpy.data.meshes.new("_MZ_TMP_BB_WIRE")
    bm = bmesh.new()
    # Build 12 thin tubes so the wireframe renders cleanly in Workbench & Eevee/Cycles
    corners = [
        Vector((min_v.x, min_v.y, min_v.z)),
        Vector((max_v.x, min_v.y, min_v.z)),
        Vector((max_v.x, max_v.y, min_v.z)),
        Vector((min_v.x, max_v.y, min_v.z)),
        Vector((min_v.x, min_v.y, max_v.z)),
        Vector((max_v.x, min_v.y, max_v.z)),
        Vector((max_v.x, max_v.y, max_v.z)),
        Vector((min_v.x, max_v.y, max_v.z)),
    ]
    edges = [
        (0, 1), (1, 2), (2, 3), (3, 0),
        (4, 5), (5, 6), (6, 7), (7, 4),
        (0, 4), (1, 5), (2, 6), (3, 7),
    ]
    thickness = max((max_v - min_v).length * 0.0022, 0.0012)
    for a, b in edges:
        p0, p1 = corners[a], corners[b]
        vec = p1 - p0
        length = vec.length
        if length < 1e-6:
            continue
        mid = (p0 + p1) * 0.5
        rot = vec.normalized().to_track_quat("Z", "Y").to_matrix().to_4x4()
        mat = rot.copy()
        mat.translation = mid
        bmesh.ops.create_cone(
            bm,
            cap_ends=True,
            cap_tris=False,
            segments=6,
            radius1=thickness,
            radius2=thickness,
            depth=length,
            matrix=mat,
        )
    bm.to_mesh(mesh)
    bm.free()
    obj = bpy.data.objects.new("_MZ_TMP_BB_WIRE", mesh)
    mat = bpy.data.materials.new("_MZ_TMP_BB_MAT")
    mat.diffuse_color = (0.78, 0.82, 0.88, 1.0)
    obj.data.materials.append(mat)
    return obj


def _render_with_temp_setup(
    context: bpy.types.Context,
    objs: list[bpy.types.Object],
    out_path: Path,
    mode: str,
    res_x: int = 1280,
    res_y: int = 1024,
) -> Path:
    scene = context.scene
    min_v, max_v = combined_world_bbox(objs)

    # Save user state
    old_engine = scene.render.engine
    old_cam = scene.camera
    old_rx, old_ry, old_pct = scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage
    old_fp = scene.render.filepath
    old_fmt = scene.render.image_settings.file_format
    old_stamp_use = scene.render.use_stamp
    old_stamp_note_use = scene.render.use_stamp_note
    old_stamp_note = scene.render.stamp_note_text
    old_stamp_fields = (
        scene.render.use_stamp_date,
        scene.render.use_stamp_time,
        scene.render.use_stamp_render_time,
        scene.render.use_stamp_frame,
        scene.render.use_stamp_camera,
        scene.render.use_stamp_scene,
        scene.render.use_stamp_filename,
    )
    old_hide = {o.name: o.hide_render for o in scene.objects}

    temp_objs: list[bpy.types.Object] = []
    temp_data = []

    try:
        target_names = {o.name for o in objs}
        for o in scene.objects:
            if o.type == "MESH":
                o.hide_render = o.name not in target_names
            elif any(c.name == GUIDES_COLLECTION for c in o.users_collection):
                o.hide_render = True

        cam_data = bpy.data.cameras.new("_MZ_TMP_CAM")
        cam_obj = bpy.data.objects.new("_MZ_TMP_CAM", cam_data)
        scene.collection.objects.link(cam_obj)
        temp_objs.append(cam_obj)
        temp_data.append(cam_data)
        _frame_camera_for_bbox(cam_obj, min_v, max_v)
        scene.camera = cam_obj

        scene.render.resolution_x = res_x
        scene.render.resolution_y = res_y
        scene.render.resolution_percentage = 100
        scene.render.image_settings.file_format = "PNG"
        scene.render.filepath = str(out_path)

        dims_m = max_v - min_v
        dims_in = dims_m / 0.0254

        if mode == "BB":
            wire_obj = _create_wire_bbox_object(min_v, max_v)
            scene.collection.objects.link(wire_obj)
            temp_objs.append(wire_obj)
            temp_data.append(wire_obj.data)
            scene.render.engine = "BLENDER_WORKBENCH"
            scene.display.shading.light = "STUDIO"
            scene.display.shading.color_type = "SINGLE"
            scene.display.shading.single_color = (0.55, 0.56, 0.58)
            scene.display.shading.show_cavity = True

            # Stamp exact dimensions cleanly onto the _BB capture
            scene.render.use_stamp = True
            scene.render.use_stamp_date = False
            scene.render.use_stamp_time = False
            scene.render.use_stamp_render_time = False
            scene.render.use_stamp_frame = False
            scene.render.use_stamp_camera = False
            scene.render.use_stamp_scene = False
            scene.render.use_stamp_filename = False
            scene.render.use_stamp_note = True
            scene.render.stamp_font_size = 24
            scene.render.stamp_note_text = (
                f"W(X): {dims_m.x:.2f}m ({dims_in.x:.2f}in)  |  "
                f"L(Y): {dims_m.y:.2f}m ({dims_in.y:.2f}in)  |  "
                f"H(Z): {dims_m.z:.2f}m ({dims_in.z:.2f}in)"
            )
        else:
            # DF: Clean textured/diffuse render (Workbench TEXTURE if no lights/Cycles/Eevee)
            # In headless (-b), BLENDER_WORKBENCH + TEXTURE or CYCLES works reliably without OpenGL context crashes
            if bpy.app.background:
                scene.render.engine = "CYCLES"
                scene.cycles.device = "CPU"
                scene.cycles.samples = 16
                scene.cycles.use_denoising = False
                # Add neutral 3-point studio light if scene has no lights
                has_light = any(o.type == "LIGHT" and not o.hide_render for o in scene.objects)
                if not has_light:
                    span = max(dims_m.length, 0.5)
                    center = (min_v + max_v) * 0.5
                    for lname, loc, energy in (
                        ("_MZ_KEY", center + Vector((span * 1.5, -span * 1.8, span * 1.5)), 250 * span * span),
                        ("_MZ_FILL", center + Vector((-span * 1.8, -span * 1.2, span * 0.8)), 120 * span * span),
                        ("_MZ_RIM", center + Vector((0.0, span * 2.0, span * 1.4)), 140 * span * span),
                    ):
                        ldata = bpy.data.lights.new(lname, type="AREA")
                        ldata.energy = max(energy, 40.0)
                        ldata.size = span
                        lobj = bpy.data.objects.new(lname, ldata)
                        lobj.location = loc
                        lobj.rotation_euler = (center - loc).normalized().to_track_quat("-Z", "Y").to_euler()
                        scene.collection.objects.link(lobj)
                        temp_objs.append(lobj)
                        temp_data.append(ldata)
            else:
                avail_engines = {item.identifier for item in scene.render.bl_rna.properties["engine"].enum_items}
                scene.render.engine = "BLENDER_EEVEE" if "BLENDER_EEVEE" in avail_engines else "BLENDER_EEVEE_NEXT"
            scene.render.use_stamp = False

        out_path.parent.mkdir(parents=True, exist_ok=True)
        bpy.ops.render.render(write_still=True)
    finally:
        # Clean up temporary helpers and restore scene completely
        for o in temp_objs:
            if o.name in bpy.data.objects:
                bpy.data.objects.remove(o, do_unlink=True)
        for d in temp_data:
            if d and d.users == 0:
                if isinstance(d, bpy.types.Mesh):
                    bpy.data.meshes.remove(d)
                elif isinstance(d, bpy.types.Camera):
                    bpy.data.cameras.remove(d)
                elif isinstance(d, bpy.types.Light):
                    bpy.data.lights.remove(d)
        for name, hr in old_hide.items():
            if name in bpy.data.objects:
                bpy.data.objects[name].hide_render = hr
        scene.render.engine = old_engine
        scene.camera = old_cam
        scene.render.resolution_x = old_rx
        scene.render.resolution_y = old_ry
        scene.render.resolution_percentage = old_pct
        scene.render.filepath = old_fp
        scene.render.image_settings.file_format = old_fmt
        scene.render.use_stamp = old_stamp_use
        scene.render.use_stamp_note = old_stamp_note_use
        scene.render.stamp_note_text = old_stamp_note
        (
            scene.render.use_stamp_date,
            scene.render.use_stamp_time,
            scene.render.use_stamp_render_time,
            scene.render.use_stamp_frame,
            scene.render.use_stamp_camera,
            scene.render.use_stamp_scene,
            scene.render.use_stamp_filename,
        ) = old_stamp_fields

    return out_path


def capture_bb_png(context: bpy.types.Context, objs: list[bpy.types.Object], out_path: Path) -> Path:
    return _render_with_temp_setup(context, objs, out_path, mode="BB")


def capture_df_png(context: bpy.types.Context, objs: list[bpy.types.Object], out_path: Path) -> Path:
    return _render_with_temp_setup(context, objs, out_path, mode="DF")
