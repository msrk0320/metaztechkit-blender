"""Exact Scale, Floor/Wall/Ceiling Pivot Snapping, Maya +Z Front Arrow & 1.75m Mannequin Guide."""
from __future__ import annotations

import math
import bpy
import bmesh
from mathutils import Matrix, Vector

GUIDES_COLLECTION = "_MZ_GUIDES"
IN_TO_M = 0.0254


def use_inches(scene: bpy.types.Scene) -> None:
    """Show the scene in Imperial inches. 1 Blender unit stays 1 m, so geometry and FBX size do not change."""
    units = scene.unit_settings
    units.system = "IMPERIAL"
    units.length_unit = "INCHES"
    units.scale_length = 1.0


def all_meshes(context: bpy.types.Context) -> list[bpy.types.Object]:
    """Every product mesh. Guides, *_HP meshes and anything disabled or excluded in the Outliner are not part of it."""
    return [
        o for o in context.view_layer.objects
        if o and o.type == "MESH" and not o.hide_viewport and not _is_guide(o) and not o.name.endswith("_HP")
    ]


def product_meshes(context: bpy.types.Context, sku: str) -> list[bpy.types.Object]:
    """The mesh named after the SKU, or every product mesh."""
    obj = context.view_layer.objects.get(sku) if sku else None
    return [obj] if obj and obj.type == "MESH" else all_meshes(context)


def get_target_meshes(context: bpy.types.Context) -> list[bpy.types.Object]:
    """Selected non-guide meshes, or the product when nothing is selected."""
    sel = [o for o in context.selected_objects if o.type == "MESH" and not _is_guide(o)]
    return sel or product_meshes(context, (context.scene.mz_kit.sku_code or "").strip())


def not_delivered(context: bpy.types.Context, objs: list[bpy.types.Object]) -> list[str]:
    """Names of product meshes that exporting `objs` would leave out: not a target, hidden or not selectable."""
    return [o.name for o in all_meshes(context) if o not in objs] + [
        o.name for o in objs if not o.visible_get() or o.hide_select
    ]


def to_object_mode(context: bpy.types.Context) -> None:
    if context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")


def _is_guide(obj: bpy.types.Object) -> bool:
    return any(c.name == GUIDES_COLLECTION for c in obj.users_collection) or obj.name.startswith("_MZ_")


def combined_world_bbox(objs: list[bpy.types.Object]) -> tuple[Vector, Vector]:
    """Compute exact evaluated world-space bounding box (min_v, max_v)."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    xs, ys, zs = [], [], []
    for o in objs:
        eo = o.evaluated_get(depsgraph)
        mw = eo.matrix_world
        for corner in eo.bound_box:
            wc = mw @ Vector(corner)
            xs.append(wc.x)
            ys.append(wc.y)
            zs.append(wc.z)
    if not xs:
        return Vector((0, 0, 0)), Vector((0, 0, 0))
    return Vector((min(xs), min(ys), min(zs))), Vector((max(xs), max(ys), max(zs)))


def _transform_and_apply(objs: list[bpy.types.Object], matrix: Matrix) -> None:
    """Move all meshes by one world-space matrix and write it into the mesh, leaving every origin at (0,0,0)."""
    bpy.context.view_layer.update()
    # Other objects parented to these meshes stay where they are, as with Blender's own Apply.
    goal = {o: o.matrix_world.copy() for o in bpy.context.view_layer.objects if o.parent in objs}
    for o in objs:
        world = matrix @ o.matrix_world
        if o.data.users > 1:
            o.data = o.data.copy()
        o.data.transform(world, shape_keys=True)
        if world.determinant() < 0:
            o.data.flip_normals()  # a mirrored object would be inside out
        goal[o] = Matrix.Identity(4)

    def depth(o):
        return 0 if o.parent is None else 1 + depth(o.parent)

    for o in sorted(goal, key=depth):
        o.matrix_world = goal[o]
        bpy.context.view_layer.update()


def snap_objects_to_mount(objs: list[bpy.types.Object], mount_type: str) -> dict:
    """Snap meshes to exact Floor / Wall / Ceiling origin (0,0,0) and set object origins to (0,0,0)."""
    if not objs:
        return {"ok": False, "error": "No mesh objects found."}

    min_v, max_v = combined_world_bbox(objs)
    cx = (min_v.x + max_v.x) * 0.5
    cy = (min_v.y + max_v.y) * 0.5
    cz = (min_v.z + max_v.z) * 0.5

    mt = mount_type.upper()
    if mt == "WALL":
        # Back surface at Y=0, centered X & Z (protruding toward -Y = Maya +Z front)
        delta = Vector((-cx, -max_v.y, -cz))
    elif mt == "CEILING":
        # Highest point at Z=0, centered X & Y
        delta = Vector((-cx, -cy, -max_v.z))
    else:
        # FLOOR: lowest point at Z=0, centered X & Y
        delta = Vector((-cx, -cy, -min_v.z))

    _transform_and_apply(objs, Matrix.Translation(delta))
    new_min, new_max = combined_world_bbox(objs)
    dims_m = new_max - new_min
    return {
        "ok": True,
        "mount": mt,
        "dims_m": [round(dims_m.x, 4), round(dims_m.y, 4), round(dims_m.z, 4)],
        "dims_in": [round(dims_m.x / IN_TO_M, 3), round(dims_m.y / IN_TO_M, 3), round(dims_m.z / IN_TO_M, 3)],
        "min_v": [round(new_min.x, 5), round(new_min.y, 5), round(new_min.z, 5)],
        "max_v": [round(new_max.x, 5), round(new_max.y, 5), round(new_max.z, 5)],
    }


def scale_objects_to_target(
    objs: list[bpy.types.Object],
    target_l_in: float,
    target_w_in: float,
    target_h_in: float,
    mount_type: str,
    uniform: bool = True,
) -> dict:
    """Scale meshes to target L x W x H (inches), apply scale, and re-snap to mount."""
    if not objs:
        return {"ok": False, "error": "No mesh objects found."}

    min_v, max_v = combined_world_bbox(objs)
    cur = max_v - min_v
    if cur.length < 1e-6:
        return {"ok": False, "error": "Object has zero size."}

    t_vals = [v * IN_TO_M for v in (target_l_in, target_w_in, target_h_in) if v > 0]
    if not t_vals:
        return {"ok": False, "error": "Target dimensions are zero."}

    if uniform:
        # Match longest dimension cleanly (preserves exact proportions)
        cur_max = max(cur.x, cur.y, cur.z)
        tgt_max = max(t_vals)
        factor = tgt_max / cur_max
        scale_vec = Vector((factor, factor, factor))
    else:
        # Map sorted target X/Y/Z or direct W(X), L(Y), H(Z)
        tx = (target_w_in * IN_TO_M) if target_w_in > 0 else cur.x
        ty = (target_l_in * IN_TO_M) if target_l_in > 0 else cur.y
        tz = (target_h_in * IN_TO_M) if target_h_in > 0 else cur.z
        scale_vec = Vector((
            tx / cur.x if cur.x > 1e-6 else 1.0,
            ty / cur.y if cur.y > 1e-6 else 1.0,
            tz / cur.z if cur.z > 1e-6 else 1.0,
        ))

    _transform_and_apply(objs, Matrix.Diagonal((*scale_vec, 1.0)))
    return snap_objects_to_mount(objs, mount_type)


def rotate_objects_z_90(objs: list[bpy.types.Object], mount_type: str, degrees: float = 90.0) -> dict:
    _transform_and_apply(objs, Matrix.Rotation(math.radians(degrees), 4, "Z"))
    return snap_objects_to_mount(objs, mount_type)


def fix_thin_depth(objs: list[bpy.types.Object], mount_type: str, min_depth_m: float = 0.0003) -> dict:
    """Enforce thin-item depth rule (~0.0003 m) on the thinnest axis per CMS /status FAQ."""
    if not objs:
        return {"ok": False, "error": "No mesh objects found."}
    min_v, max_v = combined_world_bbox(objs)
    cur = max_v - min_v
    axes = [(cur.x, 0), (cur.y, 1), (cur.z, 2)]
    thin_val, thin_idx = min(axes, key=lambda x: x[0])
    if thin_val < 1e-6:
        return {"ok": False, "error": "Thinnest axis is 0 (flat plane); add Solidify modifier first."}
    scale = [1.0, 1.0, 1.0, 1.0]
    scale[thin_idx] = min_depth_m / thin_val
    _transform_and_apply(objs, Matrix.Diagonal(scale))
    return snap_objects_to_mount(objs, mount_type)


def _get_or_create_guides_collection(scene: bpy.types.Scene) -> bpy.types.Collection:
    col = bpy.data.collections.get(GUIDES_COLLECTION)
    if col is None:
        col = bpy.data.collections.new(GUIDES_COLLECTION)
        scene.collection.children.link(col)
    col.hide_render = True
    return col


def remove_guides() -> bool:
    col = bpy.data.collections.get(GUIDES_COLLECTION)
    if col is None:
        return False
    for obj in list(col.objects):
        data = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        if data and data.users == 0:
            if isinstance(data, bpy.types.Mesh):
                bpy.data.meshes.remove(data)
            elif isinstance(data, bpy.types.Curve):
                bpy.data.curves.remove(data)
    bpy.data.collections.remove(col)
    return True


def toggle_guides(context: bpy.types.Context) -> str:
    """Toggle Maya +Z Front Arrow, 1.75m Mannequin silhouette, and Target BBox wireframe."""
    if bpy.data.collections.get(GUIDES_COLLECTION) is not None:
        remove_guides()
        return "HIDDEN"

    scene = context.scene
    col = _get_or_create_guides_collection(scene)
    props = scene.mz_kit
    objs = get_target_meshes(context)
    if objs:
        min_v, max_v = combined_world_bbox(objs)
    elif props.target_length_in > 0 and props.target_width_in > 0 and props.target_height_in > 0:
        tl = props.target_length_in * IN_TO_M
        tw = props.target_width_in * IN_TO_M
        th = props.target_height_in * IN_TO_M
        mt = props.mount_type.upper()
        if mt == "CEILING":
            min_v, max_v = Vector((-tw * 0.5, -tl * 0.5, -th)), Vector((tw * 0.5, tl * 0.5, 0.0))
        elif mt == "WALL":
            min_v, max_v = Vector((-tw * 0.5, -tl, -th * 0.5)), Vector((tw * 0.5, 0.0, th * 0.5))
        else:
            min_v, max_v = Vector((-tw * 0.5, -tl * 0.5, 0.0)), Vector((tw * 0.5, tl * 0.5, th))
    else:
        min_v, max_v = Vector((-0.25, -0.25, 0.0)), Vector((0.25, 0.25, 0.5))
    span = max((max_v - min_v).length, 0.4)

    # 1. Maya +Z Front Arrow pointing along Blender -Y (origin placed at arrow center so label never collides)
    arrow_mesh = bpy.data.meshes.new("_MZ_MayaFrontZ_Mesh")
    bm = bmesh.new()
    s = max(0.12, min(span * 0.22, 0.45))
    y_center = min_v.y - s * 1.05
    v0 = bm.verts.new((-s * 0.14, s * 0.65, 0.0))
    v1 = bm.verts.new((s * 0.14, s * 0.65, 0.0))
    v2 = bm.verts.new((s * 0.14, -s * 0.20, 0.0))
    v3 = bm.verts.new((s * 0.36, -s * 0.20, 0.0))
    v4 = bm.verts.new((0.0, -s * 0.80, 0.0))
    v5 = bm.verts.new((-s * 0.36, -s * 0.20, 0.0))
    v6 = bm.verts.new((-s * 0.14, -s * 0.20, 0.0))
    bm.faces.new((v0, v1, v2, v6))
    bm.faces.new((v5, v6, v2, v3, v4))
    bm.to_mesh(arrow_mesh)
    bm.free()
    arrow_obj = bpy.data.objects.new("_MZ_FRONT_MAYA_PLUS_Z", arrow_mesh)
    arrow_obj.location = (0.0, y_center, 0.002)
    arrow_obj.show_name = True
    arrow_obj.hide_select = True
    arrow_obj.color = (0.15, 0.55, 1.0, 1.0)
    col.objects.link(arrow_obj)

    # 2. 1.75m (5'9") Scale Mannequin beside the object (origin at mannequin feet so label sits cleanly under it)
    man_mesh = bpy.data.meshes.new("_MZ_Mannequin_175cm_Mesh")
    bm = bmesh.new()
    x_off = max_v.x + max(0.35, span * 0.25) + 0.25
    parts = [
        # (local_x, local_y, local_z, sx, sy, sz)
        (-0.09, 0.0, 0.44, 0.12, 0.14, 0.88),  # left leg
        (0.09, 0.0, 0.44, 0.12, 0.14, 0.88),   # right leg
        (0.0, 0.0, 1.16, 0.38, 0.20, 0.56),    # torso
        (-0.26, 0.0, 1.12, 0.10, 0.11, 0.58),  # left arm
        (0.26, 0.0, 1.12, 0.10, 0.11, 0.58),   # right arm
        (0.0, 0.0, 1.61, 0.18, 0.20, 0.28),    # head (top = 1.75m)
    ]
    for cx, cy, cz, sx, sy, sz in parts:
        res = bmesh.ops.create_cube(bm, size=1.0)
        for v in res["verts"]:
            v.co.x = v.co.x * sx + cx
            v.co.y = v.co.y * sy + cy
            v.co.z = v.co.z * sz + cz
    bm.to_mesh(man_mesh)
    bm.free()
    man_obj = bpy.data.objects.new("_MZ_MANNEQUIN_175cm", man_mesh)
    man_obj.location = (x_off, 0.0, 0.0)
    man_obj.display_type = "WIRE"
    man_obj.show_name = True
    man_obj.hide_select = True
    col.objects.link(man_obj)

    # 3. Target Bounding Box wireframe (origin at top-center so label floats cleanly above the box)
    tl = props.target_length_in * IN_TO_M
    tw = props.target_width_in * IN_TO_M
    th = props.target_height_in * IN_TO_M
    if tl > 0 and tw > 0 and th > 0:
        box_mesh = bpy.data.meshes.new("_MZ_TargetBBox_Mesh")
        bm = bmesh.new()
        res = bmesh.ops.create_cube(bm, size=1.0)
        mt = props.mount_type.upper()
        # Local mesh spans [-tw/2..tw/2, -tl/2..tl/2, -th..0] so object origin sits at top-center
        for v in res["verts"]:
            v.co.x *= tw
            v.co.y *= tl
            v.co.z = (v.co.z - 0.5) * th
        bm.to_mesh(box_mesh)
        bm.free()
        box_obj = bpy.data.objects.new("_MZ_TARGET_BBOX", box_mesh)
        if mt == "CEILING":
            box_obj.location = (0.0, 0.0, 0.0)
        elif mt == "WALL":
            box_obj.location = (0.0, -tl * 0.5, th * 0.5)
        else:
            box_obj.location = (0.0, 0.0, th)
        box_obj.display_type = "WIRE"
        box_obj.show_name = True
        box_obj.hide_select = True
        col.objects.link(box_obj)

    return "SHOWN"
