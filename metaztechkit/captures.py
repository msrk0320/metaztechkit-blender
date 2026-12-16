"""Automated QA check captures: <SKU>_UV.png, <SKU>_BB.png, and <SKU>_DF.png.

_BB and _DF are drawn with viewport shading (Solid / Material Preview), never a render.
Always restores the user's viewport shading, overlays and object visibility.
"""
from __future__ import annotations

import math
from pathlib import Path

import blf
import bpy
import gpu
import numpy as np
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector

from .alignment import IN_TO_M, combined_world_bbox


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


# Viewport capture: lens 50 mm on a 36 mm sensor, drawn at 2x size and scaled down for clean edges.
_TAN_HALF_FOV = 36.0 / (2.0 * 50.0)
_SUPERSAMPLE = 2
_WIRE_COL = (0.80, 0.80, 0.80, 1.0)
_WIDTH_COL = (1.0, 0.33, 0.37, 1.0)
_LENGTH_COL = (0.54, 0.85, 0.20, 1.0)
_HEIGHT_COL = (0.30, 0.60, 1.0, 1.0)


def _dimension_lines(min_v: Vector, max_v: Vector) -> list[tuple]:
    """(label, colour, dimension line, extension lines) for W (X), L (Y) and H (Z), placed outside the box."""
    dims = max_v - min_v
    off = max(dims) * 0.10
    ox, oy = Vector((off, 0, 0)), Vector((0, off, 0))
    over = 1.15

    def item(name, value, col, a, b, out):
        metres = f"{value:.2f}" if value >= 0.1 else f"{value:.3g}"
        label = f"{name}: {metres} m ({value / IN_TO_M:.2f} in)"
        return label, col, (a + out, b + out), ((a, a + out * over), (b, b + out * over))

    return [
        item("Width", dims.x, _WIDTH_COL, min_v, Vector((max_v.x, min_v.y, min_v.z)), -oy),
        item("Length", dims.y, _LENGTH_COL, min_v, Vector((min_v.x, max_v.y, min_v.z)), -ox),
        item("Height", dims.z, _HEIGHT_COL, Vector((max_v.x, min_v.y, min_v.z)), Vector((max_v.x, min_v.y, max_v.z)), ox),
    ]


def _fit_view(points: list[Vector], aspect: float, fill: float, az_deg: float = -36.0, el_deg: float = 22.0) -> tuple[Matrix, Matrix]:
    """View and projection matrices that centre the points and fill the given share of the frame."""
    az, el = math.radians(az_deg), math.radians(el_deg)
    # Front is -Y in Blender
    back = Vector((math.sin(az) * math.cos(el), -math.cos(az) * math.cos(el), math.sin(el)))
    rot = back.to_track_quat("Z", "Y").to_matrix()
    local = [rot.transposed() @ p for p in points]
    tx, ty = _TAN_HALF_FOV * fill, _TAN_HALF_FOV / aspect * fill

    # Camera on local axes: each side of the frame gives a linear bound, so solve x and y exactly.
    def solve(axis: int, t: float) -> tuple[float, float]:
        hi = max(p[axis] + t * p.z for p in local)
        lo = min(p[axis] - t * p.z for p in local)
        return (hi - lo) / (2 * t), (hi + lo) / 2

    z_x, cx = solve(0, tx)
    z_y, cy = solve(1, ty)
    cz = max(z_x, z_y)
    near_z, far_z = max(p.z for p in local), min(p.z for p in local)
    depth = max(near_z - far_z, 1e-4)
    cz = max(cz, near_z + depth * 0.05)
    # The looser axis still has room: re-centre it on its projected extents.
    if z_x < cz:
        cx = _centre_axis(local, 0, cz)
    if z_y < cz:
        cy = _centre_axis(local, 1, cz)

    cam = Matrix.Translation(rot @ Vector((cx, cy, cz))) @ rot.to_4x4()
    near, far = (cz - near_z) * 0.5, (cz - far_z) * 2.0
    proj = Matrix((
        (1 / _TAN_HALF_FOV, 0, 0, 0),
        (0, aspect / _TAN_HALF_FOV, 0, 0),
        (0, 0, -(far + near) / (far - near), -2 * far * near / (far - near)),
        (0, 0, -1, 0),
    ))
    return cam.inverted(), proj


def _centre_axis(local: list[Vector], axis: int, cz: float) -> float:
    c = sum(p[axis] for p in local) / len(local)
    for _ in range(8):
        proj = [((p[axis] - c) / (cz - p.z), cz - p.z) for p in local]
        (hi, hi_d), (lo, lo_d) = max(proj), min(proj)
        c += (hi + lo) / (1 / hi_d + 1 / lo_d)
    return c


def _draw_bb_overlay(min_v: Vector, max_v: Vector, persp: Matrix, w: int, h: int) -> None:
    """Draw the box wireframe and the coloured dimension lines with labels over the viewport image."""
    def px(p: Vector) -> Vector:
        v = persp @ p.to_4d()
        return Vector(((v.x / v.w * 0.5 + 0.5) * w, (v.y / v.w * 0.5 + 0.5) * h, 0.0))

    shader = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")

    def lines(points: list[Vector], col: tuple, width: float) -> None:
        batch = batch_for_shader(shader, "LINES", {"pos": points})
        shader.bind()
        shader.uniform_float("viewportSize", (w, h))
        shader.uniform_float("lineWidth", width)
        shader.uniform_float("color", col)
        batch.draw(shader)

    c = [Vector((x, y, z)) for z in (min_v.z, max_v.z) for y in (min_v.y, max_v.y) for x in (min_v.x, max_v.x)]
    edges = [(0, 1), (2, 3), (4, 5), (6, 7), (0, 2), (1, 3), (4, 6), (5, 7), (0, 4), (1, 5), (2, 6), (3, 7)]

    gpu.state.blend_set("ALPHA")
    with gpu.matrix.push_pop(), gpu.matrix.push_pop_projection():
        # Box edges in 3D so the product hides the ones behind it
        gpu.matrix.load_matrix(Matrix.Identity(4))
        gpu.matrix.load_projection_matrix(persp)
        gpu.state.depth_test_set("LESS_EQUAL")
        lines([c[i] for e in edges for i in e], _WIRE_COL, 1.5 * _SUPERSAMPLE)
        gpu.state.depth_test_set("NONE")

        gpu.matrix.load_projection_matrix(Matrix((
            (2 / w, 0, 0, -1), (0, 2 / h, 0, -1), (0, 0, -1, 0), (0, 0, 0, 1),
        )))
        font = 0
        blf.size(font, 20 * _SUPERSAMPLE)
        flat = gpu.shader.from_builtin("UNIFORM_COLOR")
        items = _dimension_lines(min_v, max_v)
        for _, col, dim, ext in items:
            a, b = px(dim[0]), px(dim[1])
            pts = [a, b] + [px(p) for pair in ext for p in pair]
            along = (b - a).normalized() if (b - a).length > 1 else Vector((1, 0, 0))
            tick = Vector((along.x - along.y, along.x + along.y, 0)) * 7 * _SUPERSAMPLE
            pts += [a - tick, a + tick, b - tick, b + tick]
            lines(pts, col, 2.0 * _SUPERSAMPLE)
        for label, col, dim, _ in items:
            mid = (px(dim[0]) + px(dim[1])) / 2
            tw, th = blf.dimensions(font, label)
            pad = 8 * _SUPERSAMPLE
            # Sit beside the line, away from the product: Length to the left, Width and Height to the right
            out = (mid - px((min_v + max_v) / 2)).normalized()
            mid.x += math.copysign(tw / 2 + pad * 2, out.x)
            mid.y += out.y * (th / 2 + pad * 2)
            # Keep the whole label inside the picture
            x = min(max(mid.x - tw / 2, pad * 2), w - tw - pad * 2)
            y = min(max(mid.y - th / 2, pad * 2), h - th - pad * 2)
            x0, y0, x1, y1 = x - pad, y - pad, x + tw + pad, y + th + pad
            flat.bind()
            flat.uniform_float("color", (0.08, 0.08, 0.08, 0.92))
            batch_for_shader(flat, "TRIS", {"pos": [(x0, y0, 0), (x1, y0, 0), (x1, y1, 0), (x0, y0, 0), (x1, y1, 0), (x0, y1, 0)]}).draw(flat)
            blf.color(font, *col)
            blf.position(font, x, y, 0)
            blf.draw(font, label)
    gpu.state.blend_set("NONE")


def _find_view3d(context: bpy.types.Context) -> tuple[bpy.types.SpaceView3D, bpy.types.Region]:
    areas = [context.area] if context.area else []
    for win in context.window_manager.windows:
        areas.extend(win.screen.areas)
    for area in areas:
        if area.type == "VIEW_3D":
            return area.spaces.active, next(r for r in area.regions if r.type == "WINDOW")
    raise RuntimeError("Open a 3D Viewport to take QA captures.")


def _capture_viewport(context: bpy.types.Context, objs: list[bpy.types.Object], out_path: Path, mode: str, res_x: int = 1280, res_y: int = 1024) -> Path:
    """Draw the target meshes with viewport shading (Solid for BB, Material Preview for DF) and save a PNG."""
    space, region = _find_view3d(context)
    shading = space.shading
    min_v, max_v = combined_world_bbox(objs)
    points = [Vector((x, y, z)) for x in (min_v.x, max_v.x) for y in (min_v.y, max_v.y) for z in (min_v.z, max_v.z)]
    if mode == "BB":
        points += [p for _, _, dim, ext in _dimension_lines(min_v, max_v) for pair in (dim, *ext) for p in pair]
    view, proj = _fit_view(points, res_x / res_y, fill=0.86 if mode == "BB" else 0.95)

    w, h = res_x * _SUPERSAMPLE, res_y * _SUPERSAMPLE
    old_type, old_overlays = shading.type, space.overlay.show_overlays
    old_hidden = {o: o.hide_get() for o in context.view_layer.objects}
    saved: dict[str, object] = {}

    def set_shading(**values) -> None:
        for key, value in values.items():
            saved[key] = getattr(shading, key)
            setattr(shading, key, value)

    offscreen = gpu.types.GPUOffScreen(w, h)
    img = None
    try:
        for o in old_hidden:
            o.hide_set(o not in objs)
        space.overlay.show_overlays = False
        if mode == "BB":
            shading.type = "SOLID"
            set_shading(light="STUDIO", color_type="SINGLE", single_color=(0.8, 0.8, 0.8),
                        background_type="THEME", show_cavity=True, show_xray=False)
        else:
            shading.type = "MATERIAL"
            set_shading(use_scene_lights=False, use_scene_world=False, studiolight_background_alpha=0.0)
        context.view_layer.update()

        offscreen.draw_view3d(context.scene, context.view_layer, space, region, view, proj, do_color_management=True)
        with offscreen.bind():
            if mode == "BB":
                _draw_bb_overlay(min_v, max_v, proj @ view, w, h)
            buf = gpu.state.active_framebuffer_get().read_color(0, 0, w, h, 4, 0, "FLOAT")
        buf.dimensions = w * h * 4
        s = _SUPERSAMPLE
        px = np.array(buf, dtype=np.float32).reshape(res_y, s, res_x, s, 4).mean(axis=(1, 3))
        px[..., 3] = 1.0

        out_path.parent.mkdir(parents=True, exist_ok=True)
        img = bpy.data.images.new("_MZ_CAPTURE_TMP", width=res_x, height=res_y, alpha=False)
        img.pixels.foreach_set(px.ravel())
        img.filepath_raw = str(out_path)
        img.file_format = "PNG"
        img.save()
    finally:
        offscreen.free()
        if img:
            bpy.data.images.remove(img)
        # Restore mode-specific settings while their shading type is still active
        for key, value in saved.items():
            setattr(shading, key, value)
        shading.type = old_type
        space.overlay.show_overlays = old_overlays
        for o, hidden in old_hidden.items():
            o.hide_set(hidden)
    return out_path


def capture_bb_png(context: bpy.types.Context, objs: list[bpy.types.Object], out_path: Path) -> Path:
    return _capture_viewport(context, objs, out_path, mode="BB")


def capture_df_png(context: bpy.types.Context, objs: list[bpy.types.Object], out_path: Path) -> Path:
    return _capture_viewport(context, objs, out_path, mode="DF")
