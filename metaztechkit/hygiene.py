"""Mesh hygiene, cleanup, n-gon triangulation, and live polycount/geometry diagnostics."""
from __future__ import annotations

import zlib

import bpy
import bmesh
import numpy as np
from mathutils import Vector

from .alignment import combined_world_bbox, IN_TO_M


def inspect_meshes(objs: list[bpy.types.Object]) -> dict:
    """Compute exact evaluated geometry metrics across target meshes (read-only)."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    total_tris = 0
    total_quads = 0
    total_ngons = 0
    total_loose_verts = 0
    total_zero_area = 0
    uv_counts: list[tuple[str, int]] = []
    materials: list[str] = []

    for o in objs:
        if o.type != "MESH" or not o.data:
            continue
        eo = o.evaluated_get(depsgraph)
        me = eo.to_mesh()
        try:
            bm = bmesh.new()
            bm.from_mesh(me)
            bm.verts.ensure_lookup_table()
            bm.faces.ensure_lookup_table()
            for v in bm.verts:
                if len(v.link_edges) == 0:
                    total_loose_verts += 1
            for f in bm.faces:
                n = len(f.verts)
                if n == 3:
                    total_tris += 1
                elif n == 4:
                    total_quads += 1
                    total_tris += 2
                elif n > 4:
                    total_ngons += 1
                    total_tris += n - 2
                if f.calc_area() < 1e-10:
                    total_zero_area += 1
            bm.free()

            uv_counts.append((o.name, len(me.uv_layers)))
            for mat in me.materials:
                if mat and mat.name not in materials:
                    materials.append(mat.name)
        finally:
            eo.to_mesh_clear()

    min_v, max_v = combined_world_bbox(objs) if objs else (Vector((0, 0, 0)), Vector((0, 0, 0)))
    dims_m = max_v - min_v
    dims_in = [round(dims_m.x / IN_TO_M, 3), round(dims_m.y / IN_TO_M, 3), round(dims_m.z / IN_TO_M, 3)]
    dims_cm = [round(dims_m.x * 100.0, 2), round(dims_m.y * 100.0, 2), round(dims_m.z * 100.0, 2)]

    long_base = max(dims_in[0], dims_in[1])
    short_base = min(dims_in[0], dims_in[1])
    base_ratio = round(long_base / short_base, 3) if short_base > 1e-4 else 0.0
    height_ratio = round(long_base / dims_in[2], 3) if dims_in[2] > 1e-4 else 0.0

    return {
        "mesh_count": len(objs),
        "tris": total_tris,
        "quads": total_quads,
        "ngons": total_ngons,
        "loose_verts": total_loose_verts,
        "zero_area_faces": total_zero_area,
        "uv_counts": uv_counts,
        "materials": materials,
        "min_m": [round(min_v.x, 5), round(min_v.y, 5), round(min_v.z, 5)],
        "max_m": [round(max_v.x, 5), round(max_v.y, 5), round(max_v.z, 5)],
        "dims_m": [round(dims_m.x, 4), round(dims_m.y, 4), round(dims_m.z, 4)],
        "dims_in": dims_in,
        "dims_cm": dims_cm,
        "base_aspect_ratio": base_ratio,
        "height_aspect_ratio": height_ratio,
    }


def model_checksum(objs: list[bpy.types.Object]) -> int:
    """Changes when the exported shape, UVs or material slots change."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    crc = 0
    for o in sorted(objs, key=lambda o: o.name):
        eo = o.evaluated_get(depsgraph)
        me = eo.to_mesh()
        try:
            me.transform(eo.matrix_world)
            co = np.empty(len(me.vertices) * 3, np.float32)
            me.vertices.foreach_get("co", co)
            corners = np.empty(len(me.loops), np.int32)
            me.loops.foreach_get("vertex_index", corners)
            slots = np.empty(len(me.polygons), np.int32)
            me.polygons.foreach_get("material_index", slots)
            arrays = [np.rint(co * 1e6).astype(np.int64), corners, slots]
            for layer in me.uv_layers:
                uv = np.empty(len(me.loops) * 2, np.float32)
                layer.uv.foreach_get("vector", uv)
                arrays.append(np.rint(uv * 1e6).astype(np.int64))
            for arr in arrays:
                crc = zlib.crc32(arr.tobytes(), crc)
            crc = zlib.crc32("|".join(m.name if m else "" for m in me.materials).encode(), crc)
        finally:
            eo.to_mesh_clear()
    return crc


def clean_meshes(objs: list[bpy.types.Object]) -> dict:
    """Remove loose verts, degenerate faces, triangulate n-gons, recalculate normals outside."""
    removed_loose = 0
    triangulated_ngons = 0
    for o in objs:
        if o.type != "MESH" or not o.data:
            continue
        me = o.data
        bm = bmesh.new()
        bm.from_mesh(me)

        # Remove loose verts
        loose = [v for v in bm.verts if len(v.link_edges) == 0]
        removed_loose += len(loose)
        if loose:
            bmesh.ops.delete(bm, geom=loose, context="VERTS")

        # Remove degenerate / zero-area faces
        bmesh.ops.dissolve_degenerate(bm, dist=1e-6, edges=bm.edges)

        # Triangulate only n-gons (> 4 verts) so clean quads are preserved
        ngons = [f for f in bm.faces if len(f.verts) > 4]
        triangulated_ngons += len(ngons)
        if ngons:
            bmesh.ops.triangulate(bm, faces=ngons)

        # Recalculate face normals outside
        if bm.faces:
            bmesh.ops.recalc_face_normals(bm, faces=bm.faces)

        bm.to_mesh(me)
        bm.free()
        me.update()

    return {
        "cleaned_meshes": len(objs),
        "removed_loose_verts": removed_loose,
        "triangulated_ngons": triangulated_ngons,
    }
