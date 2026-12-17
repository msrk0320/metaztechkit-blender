"""Alignment, guides, captures and choosing the job: blender -b --factory-startup --python-exit-code 1 --python tests/test_metaztechkit_blender.py"""
from __future__ import annotations

import json
import math
import sys
import tempfile
from pathlib import Path

import bpy
import bmesh
import gpu
from mathutils import Vector

gpu.init()  # captures draw with the GPU, also in background mode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import metaztechkit
from metaztechkit import spec_loader
from metaztechkit.alignment import (
    GUIDES_COLLECTION,
    combined_world_bbox,
    fix_thin_depth,
    rotate_objects_z_90,
    scale_objects_to_target,
    snap_objects_to_mount,
    toggle_guides,
)
from metaztechkit.captures import capture_bb_png, capture_uv_png
from metaztechkit.hygiene import clean_meshes, inspect_meshes
from metaztechkit.spec_loader import current_job

def test_alignment_guides_and_hygiene():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    # Create a messy box with an n-gon + loose vert + offset location
    me = bpy.data.meshes.new("TestBox")
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=2.0)
    # Add a real non-degenerate 5-vert pentagon n-gon and a loose vertex
    v_extra = [
        bm.verts.new((3.0 + 0.5 * math.cos(2 * math.pi * i / 5), 0.5 * math.sin(2 * math.pi * i / 5), 0.0))
        for i in range(5)
    ]
    bm.faces.new(v_extra)
    bm.verts.new((9.0, 9.0, 9.0))  # loose vert
    bm.to_mesh(me)
    bm.free()
    obj = bpy.data.objects.new("TestBox", me)
    obj.location = (1.5, -2.0, 3.0)
    bpy.context.scene.collection.objects.link(obj)

    # Clean mesh
    clean_res = clean_meshes([obj])
    assert clean_res["removed_loose_verts"] >= 1
    assert clean_res["triangulated_ngons"] >= 1
    geo = inspect_meshes([obj])
    assert geo["ngons"] == 0 and geo["loose_verts"] == 0

    # Floor snap
    r_floor = snap_objects_to_mount([obj], "FLOOR")
    assert abs(r_floor["min_v"][2]) < 1e-4

    # Wall snap (max_Y = 0)
    r_wall = snap_objects_to_mount([obj], "WALL")
    assert abs(r_wall["max_v"][1]) < 1e-4

    # Ceiling snap (max_Z = 0)
    r_ceil = snap_objects_to_mount([obj], "CEILING")
    assert abs(r_ceil["max_v"][2]) < 1e-4

    # Scale to 10 x 20 x 30 in (exact)
    r_sc = scale_objects_to_target([obj], 20.0, 10.0, 30.0, "FLOOR", uniform=False)
    assert abs(r_sc["dims_in"][0] - 10.0) < 0.05
    assert abs(r_sc["dims_in"][2] - 30.0) < 0.05

    # Rotate 90 Z
    rotate_objects_z_90([obj], "FLOOR")
    min_v, max_v = combined_world_bbox([obj])
    assert abs(min_v.z) < 1e-4

    # Thin depth fix
    r_thin = fix_thin_depth([obj], "FLOOR", min_depth_m=0.0003)
    assert abs(min(r_thin["dims_m"]) - 0.0003) < 1e-4

    # Toggle Guides ON then OFF
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    assert toggle_guides(bpy.context) == "SHOWN"
    assert bpy.data.collections.get(GUIDES_COLLECTION) is not None
    assert toggle_guides(bpy.context) == "HIDDEN"
    assert bpy.data.collections.get(GUIDES_COLLECTION) is None
    print("[PASS] Floor/Wall/Ceiling snap, scale, rotate, thin-depth, hygiene & guides")


def cube(name, loc=(0, 0, 0)):
    bpy.ops.mesh.primitive_cube_add(size=1, location=loc)
    bpy.context.object.name = name
    return bpy.context.object


def centre(o):
    bpy.context.view_layer.update()
    return sum((o.matrix_world @ v.co for v in o.data.vertices), Vector()) / len(o.data.vertices)


def gap(a, b):
    return [round(v, 3) for v in centre(b) - centre(a)]


def new_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def faces_out(o):
    c = sum((v.co for v in o.data.vertices), Vector()) / len(o.data.vertices)
    return all((p.center - c).dot(p.normal) > 0 for p in o.data.polygons)


def test_parts_stay_together():
    for arrange in ("separate", "parented", "linked", "under_empty"):
        new_scene()
        a, b = cube("a", (0, 0, 5)), cube("b", (3, 0, 5))
        if arrange == "parented":
            a.rotation_euler.z = 0.5
            bpy.context.view_layer.update()
            b.parent, b.matrix_parent_inverse = a, a.matrix_world.inverted()
        elif arrange == "linked":
            b.data = a.data
        elif arrange == "under_empty":
            bpy.ops.object.empty_add(location=(1, 2, 3), rotation=(0.3, 0.4, 0.5))
            root = bpy.context.object
            bpy.context.view_layer.update()
            for o in (a, b):
                o.parent, o.matrix_parent_inverse = root, root.matrix_world.inverted()
        r = snap_objects_to_mount([a, b], "FLOOR")
        assert gap(a, b) == [3, 0, 0] and r["min_v"][2] == 0, (arrange, gap(a, b), r)
        assert all(tuple(round(v, 5) for v in o.matrix_world.translation) == (0, 0, 0) for o in (a, b)), arrange
        size = r["dims_in"]
        r = scale_objects_to_target([a, b], size[1] * 2, size[0] * 2, size[2] * 2, "FLOOR")
        assert gap(a, b) == [6, 0, 0], (arrange, gap(a, b))
        r = rotate_objects_z_90([a, b], "FLOOR")
        assert gap(a, b) == [0, 6, 0], (arrange, gap(a, b))
        r = scale_objects_to_target([a, b], 10, 20, 30, "FLOOR", uniform=False)
        assert r["dims_in"] == [20, 10, 30], (arrange, r)
    print("[PASS] several parts scale, turn and snap as one")


def test_rotated_and_mirrored():
    new_scene()
    a = cube("a")
    a.scale, a.rotation_mode = (1, 2, 1), "QUATERNION"
    bpy.context.view_layer.update()
    assert rotate_objects_z_90([a], "FLOOR")["dims_m"] == [2, 1, 1]

    new_scene()
    a = cube("a")
    a.scale, a.rotation_euler = (1, 1, 0.01), (0, math.pi / 2, 0)
    bpy.context.view_layer.update()
    assert fix_thin_depth([a], "FLOOR")["dims_m"] == [0.0003, 1, 1]

    new_scene()
    a = cube("a")
    a.scale = (-1, 1, 1)
    bpy.context.view_layer.update()
    snap_objects_to_mount([a], "FLOOR")
    assert faces_out(a)
    snap_objects_to_mount([a], "FLOOR")
    assert faces_out(a), "a second snap must not flip again"
    print("[PASS] quaternion, rotated and mirrored objects")


def test_unselected_child_stays():
    new_scene()
    a, b = cube("a", (0, 0, 5)), cube("b", (3, 0, 5))
    b.parent, b.matrix_parent_inverse = a, a.matrix_world.inverted()
    before = centre(b)
    snap_objects_to_mount([a], "FLOOR")
    assert (centre(b) - before).length < 1e-4
    print("[PASS] a child that is not a target stays in place")


def test_edit_mode_buttons():
    new_scene()
    cube("a", (0, 0, 5))
    bpy.ops.object.mode_set(mode="EDIT")
    assert bpy.ops.mz.clean_mesh() == {"FINISHED"}
    bpy.ops.object.mode_set(mode="EDIT")
    assert bpy.ops.mz.snap_align() == {"FINISHED"}
    print("[PASS] buttons work from Edit Mode")


def test_captures(td):
    new_scene()
    a = cube("a")
    for path in (capture_uv_png([a], td / "a_UV.png", size=1024), capture_bb_png(bpy.context, [a], td / "a_BB.png")):
        assert path.stat().st_size > 5000, path
    print("[PASS] UV and BB captures")


def test_current_job(td):
    spec_loader.DEFAULT_JOBS_ROOT = td / "Jobs"
    jobs = {}
    for sku in ("JOBA", "JOBB", "JOBC"):
        jobs[sku] = td / "Jobs" / sku
        jobs[sku].mkdir(parents=True)
        (jobs[sku] / "job_spec.json").write_text(json.dumps({"job": {"job_code": sku}}))

    def where():
        folder, sku = current_job(bpy.context)
        return folder.resolve().name, sku

    def open_as(path):
        bpy.ops.wm.save_as_mainfile(filepath=str(path))
        bpy.ops.wm.open_mainfile(filepath=str(path))
        return bpy.context.scene.mz_kit

    new_scene()
    bpy.ops.wm.save_as_mainfile(filepath=str(jobs["JOBA"] / "JOBA.blend"))
    assert bpy.ops.mz.load_job_spec() == {"FINISHED"}
    assert where() == ("JOBA", "JOBA")

    p = open_as(jobs["JOBB"] / "JOBB.blend")
    assert p.sku_code == "JOBA" and where() == ("JOBB", "JOBB"), "a copied file belongs to its new folder"
    bpy.ops.mz.load_job_spec()
    assert p.sku_code == "JOBB" and where() == ("JOBB", "JOBB")

    p.sku_code = "jobc"
    assert where() == ("JOBC", "JOBC"), "a typed SKU wins"
    bpy.ops.mz.load_job_spec()
    assert p.sku_code == "JOBC" and where() == ("JOBC", "JOBC"), "a loaded job stays, also from another folder"
    p.job_dir = str(jobs["JOBA"])
    assert where() == ("JOBA", "JOBA"), "a picked folder wins"

    p.sku_code, p.job_dir = "NOPE", p.loaded_dir
    assert bpy.ops.mz.load_job_spec() == {"CANCELLED"}, "an unknown SKU must not load another job"
    assert where()[1] == "NOPE"

    # a file saved by 1.0.4 and copied
    bpy.ops.wm.open_mainfile(filepath=str(jobs["JOBB"] / "JOBB.blend"))
    p = bpy.context.scene.mz_kit
    p.job_dir, p.sku_code, p.spec_loaded = str(jobs["JOBA"]), "JOBA", True
    p.loaded_dir = p.loaded_sku = p.loaded_for = ""
    assert where() == ("JOBB", "JOBB")
    print("[PASS] captures and exports go to the right job")


if __name__ == "__main__":
    metaztechkit.register()
    with tempfile.TemporaryDirectory() as tmp:
        test_alignment_guides_and_hygiene()
        test_parts_stay_together()
        test_rotated_and_mirrored()
        test_unselected_child_stays()
        test_edit_mode_buttons()
        test_captures(Path(tmp))
        test_current_job(Path(tmp))
        new_scene()
    metaztechkit.unregister()
    print("ALL KIT TESTS PASSED")
