"""Texture packing: blender -b --factory-startup --python-exit-code 1 --python tests/test_pack_textures.py"""
import os
import sys
import tempfile
import zipfile
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import metaztechkit
from metaztechkit.alignment import snap_objects_to_mount
from metaztechkit.validator import CORE_MAPS, _build_temp_glb_sizes_mb, export_fbx_and_pack_zip, run_validator_v2

SKU = "TEST001"
SOCKETS = {"BaseColor": "Base Color", "Metalness": "Metallic", "Roughness": "Roughness"}


def make_img(path, fmt="PNG", colour=0.5):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = bpy.data.images.new("tmp", 256, 256)
    img.generated_color = (colour, colour, colour, 1)
    img.filepath_raw, img.file_format = str(path), fmt
    img.save()
    bpy.data.images.remove(img)
    return path


def scene(*mat_names):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.mesh.primitive_cube_add()
    obj = bpy.context.object
    for n in mat_names:
        mat = bpy.data.materials.new(n)
        mat.use_nodes = True
        obj.data.materials.append(mat)
    return obj


def link(mat, path, socket=None):
    nt = mat.node_tree
    node = nt.nodes.new("ShaderNodeTexImage")
    node.image = bpy.data.images.load(str(path))
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    if socket == "Normal":
        nm = nt.nodes.new("ShaderNodeNormalMap")
        nt.links.new(node.outputs["Color"], nm.inputs["Color"])
        nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
    elif socket:
        nt.links.new(node.outputs["Color"], bsdf.inputs[socket])
    return node.image


def expect(*mats):
    return {f"{SKU}/{SKU}.fbx"} | {f"{SKU}/Textures/{SKU}_{m}_{k}.png" for m in mats for k in CORE_MAPS}


def packed_names(job):
    with zipfile.ZipFile(job / f"{SKU}.zip") as z:
        for n in z.namelist():
            if n.endswith(".png"):
                assert z.read(n)[:8] == b"\x89PNG\r\n\x1a\n", n
        return set(z.namelist())


def run(name, fn):
    with tempfile.TemporaryDirectory() as td:
        fn(Path(td) / "job", Path(td) / "elsewhere")
    print("[PASS]", name)


def from_material(job, other):
    """Odd names, a JPG and a packed image, outside the job folder."""
    obj = scene("Wood")
    mat = obj.data.materials[0]
    link(mat, make_img(other / "oak_01.jpg", "JPEG"), "Base Color")
    link(mat, make_img(other / "m.png"), "Metallic")
    link(mat, make_img(other / "r.png"), "Roughness").pack()
    (other / "r.png").unlink()
    link(mat, make_img(other / "n.png"), "Normal")
    link(mat, make_img(other / "oak_AO.png"))
    export_fbx_and_pack_zip([obj], job, SKU)
    assert packed_names(job) == expect("Wood"), packed_names(job)
    assert (other / "m.png").exists(), "source must stay"


def from_job_folder(job, _):
    """Painter exports with near-miss names, nothing linked in Blender, Reference photos ignored."""
    obj = scene("Wood", "Steel")
    for m in ("Wood", "Steel"):
        for k in ("Base_color", "Metallic", "Normal_OpenGL", "Mixed_AO", "Roughness"):
            make_img(job / "Textures" / f"{m}_{k}.png")
    make_img(job / "Reference" / "Wood_Height.png")
    export_fbx_and_pack_zip([obj], job, SKU)
    assert packed_names(job) == expect("Wood", "Steel"), packed_names(job)


def fix_names_in_place(job, _):
    """Wrong names and uppercase .PNG inside Textures/ are renamed, and the material keeps its image."""
    obj = scene("Wood")
    tex = job / SKU / "Textures"
    for k in ("BaseColor.PNG", "Metallic.png", "Normal.png", "Occlusion.png", "Roughness.png"):
        make_img(tex / f"{SKU}_Wood_{k}")
    img = link(obj.data.materials[0], tex / f"{SKU}_Wood_Metallic.png", "Metallic")
    export_fbx_and_pack_zip([obj], job, SKU)
    assert packed_names(job) == expect("Wood"), packed_names(job)
    assert sorted(p.name for p in tex.iterdir()) == sorted(f"{SKU}_Wood_{k}.png" for k in CORE_MAPS)
    assert Path(bpy.path.abspath(img.filepath)).name == f"{SKU}_Wood_Metalness.png"


def shared_image(job, _):
    """Two materials using the same file: both get it, neither loses it."""
    obj = scene("A", "B")
    tex = job / SKU / "Textures"
    for k in CORE_MAPS:
        p = make_img(tex / f"{SKU}_A_{k}.png")
        for m in obj.data.materials:
            link(m, p)
    export_fbx_and_pack_zip([obj], job, SKU)
    assert packed_names(job) == expect("A", "B"), packed_names(job)


def newer_wins(job, other):
    obj = scene("Wood")
    for k in CORE_MAPS:
        link(obj.data.materials[0], make_img(other / f"Wood_{k}.png", colour=0.2))
    export_fbx_and_pack_zip([obj], job, SKU)
    src, dest = other / "Wood_BaseColor.png", job / SKU / "Textures" / f"{SKU}_Wood_BaseColor.png"
    make_img(src, colour=0.9)
    os.utime(src, (dest.stat().st_mtime + 10,) * 2)
    export_fbx_and_pack_zip([obj], job, SKU)
    assert dest.read_bytes() == src.read_bytes()
    make_img(dest, colour=0.6)
    os.utime(dest, (src.stat().st_mtime + 10,) * 2)
    kept = dest.read_bytes()
    export_fbx_and_pack_zip([obj], job, SKU)
    assert dest.read_bytes() == kept, "newer deliverable must not be overwritten"


def missing_map(job, other):
    obj = scene("Wood")
    link(obj.data.materials[0], make_img(other / "Wood_BaseColor.png"))
    try:
        export_fbx_and_pack_zip([obj], job, SKU)
    except ValueError as e:
        assert f"{SKU}_Wood_Roughness.png" in str(e) and "BaseColor" not in str(e), e
    else:
        raise AssertionError("must refuse an FBX-only ZIP")
    assert not (job / f"{SKU}.zip").exists()


def operator_reports(job, _):
    metaztechkit.register()
    obj = scene("Bad_Name")
    bpy.context.scene.mz_kit.job_dir, bpy.context.scene.mz_kit.sku_code = str(job), SKU
    try:
        bpy.ops.mz.export_and_pack()
    except RuntimeError as e:
        assert "Bad_Name" in str(e), e
    else:
        raise AssertionError("bad material name must be reported")
    metaztechkit.unregister()


def refuses(fn, *words):
    try:
        fn()
    except (ValueError, RuntimeError) as e:
        assert all(w in str(e) for w in words), e
    else:
        raise AssertionError(f"must refuse: {words}")


def textured(job, other):
    """One cube with all maps linked from outside the job folder."""
    obj = scene("Wood")
    for k in CORE_MAPS:
        link(obj.data.materials[0], make_img(other / f"Wood_{k}.png"), SOCKETS.get(k))
    return obj


def check(obj, job, cid, **kw):
    rep = run_validator_v2(bpy.context, [obj], job, SKU, run_glb_probe=False, **kw)
    return next((c["status"], c["detail"]) for c in rep["checks"] if c["check_id"] == cid)


def never_leaves_parts_out(job, other):
    a = textured(job, other)
    bpy.ops.mesh.primitive_cube_add(location=(3, 0, 0))
    b = bpy.context.object
    b.name = "Second"
    b.data.materials.append(a.data.materials[0])
    refuses(lambda: export_fbx_and_pack_zip([a], job, SKU), "Second")
    assert check(a, job, "all_parts")[0] == "FAIL"
    b.hide_set(True)
    refuses(lambda: export_fbx_and_pack_zip([a, b], job, SKU), "Second")
    b.hide_set(False)
    b.hide_select = True
    refuses(lambda: export_fbx_and_pack_zip([a, b], job, SKU), "Second")
    assert not job.exists() or not list(job.rglob("*.zip"))
    b.hide_select, b.hide_viewport = False, True
    export_fbx_and_pack_zip([a], job, SKU)
    b.hide_viewport = False
    export_fbx_and_pack_zip([a, b], job, SKU)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(filepath=str(job / SKU / f"{SKU}.fbx"))
    assert sum(o.type == "MESH" for o in bpy.data.objects) == 2


def zip_check(job, other):
    obj = textured(job, other)
    assert check(obj, job, "zip_verify")[0] == "WARN"
    export_fbx_and_pack_zip([obj], job, SKU)
    assert check(obj, job, "zip_verify")[0] == "PASS", check(obj, job, "zip_verify")
    assert not list(job.glob("*.part"))

    blend = other / "saved.blend"  # Workbench checks the saved file in another Blender
    bpy.ops.wm.save_as_mainfile(filepath=str(blend))
    bpy.ops.wm.open_mainfile(filepath=str(blend))
    obj = next(o for o in bpy.data.objects if o.type == "MESH")
    assert check(obj, job, "zip_verify")[0] == "PASS"

    obj.data.vertices[0].co.x += 0.01
    obj.data.update()
    assert check(obj, job, "zip_verify")[0] == "WARN"
    obj.data.vertices[0].co.x -= 0.01
    make_img(job / SKU / "Textures" / f"{SKU}_Wood_Normal.png", colour=0.1)
    status, detail = check(obj, job, "zip_verify")
    assert status == "FAIL" and "Normal" in detail, detail
    with zipfile.ZipFile(job / f"{SKU}.zip", "w") as z:
        z.write(job / SKU / f"{SKU}.fbx", f"{SKU}/{SKU}.fbx")
        z.writestr(f"{SKU}/Textures/junk.png", b"1")
    status, detail = check(obj, job, "zip_verify")
    assert status == "FAIL" and "junk.png" in detail and "Roughness" in detail, detail


def packed_edit_reaches_zip(job, other):
    obj = textured(job, other)
    img = next(i for i in bpy.data.images if "BaseColor" in i.name)
    img.pack()
    export_fbx_and_pack_zip([obj], job, SKU)
    dest = job / SKU / "Textures" / f"{SKU}_Wood_BaseColor.png"
    first = dest.read_bytes()
    img.pixels = [0.0, 0.0, 1.0, 1.0] * (256 * 256)
    img.update()
    img.pack()
    export_fbx_and_pack_zip([obj], job, SKU)
    edited = dest.read_bytes()
    assert edited != first, "the edited image must replace the old PNG"
    make_img(dest, colour=0.3)
    painter = dest.read_bytes()
    export_fbx_and_pack_zip([obj], job, SKU)
    assert dest.read_bytes() == painter, "an export on disk is kept while the packed image is unchanged"
    (job / f"{SKU}.zip").unlink()
    refuses(lambda: export_fbx_and_pack_zip([obj], job, SKU), dest.name)
    assert dest.read_bytes() == painter
    dest.unlink()
    export_fbx_and_pack_zip([obj], job, SKU)
    assert dest.read_bytes() == edited


def lying_down_fails(job, _):
    obj = scene("Wood")
    obj.scale = (46 * 0.0127, 71 * 0.0127, 20 * 0.0127)  # the default cube is 2 m
    snap_objects_to_mount([obj], "FLOOR")
    status, detail = check(obj, job, "dimensions", target_dims_in=(20, 46, 71))
    assert status == "FAIL" and "lying" in detail, detail
    assert check(obj, job, "dimensions", target_dims_in=(46, 71, 20))[0] == "PASS", "length and width may be swapped"
    assert check(obj, job, "dimensions", target_dims_in=(46, 90, 20))[0] == "FAIL"


def size_probe_keeps_material(job, _):
    obj = scene("Wood")
    nt = obj.data.materials[0].node_tree
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    noise = nt.nodes.new("ShaderNodeTexNoise")
    nt.links.new(noise.outputs["Color"], bsdf.inputs["Base Color"])
    for k in CORE_MAPS:
        make_img(job / f"{SKU}_Wood_{k}.png")
    count = len(nt.nodes)
    assert _build_temp_glb_sizes_mb([obj], job, SKU)[2] == "OK"
    assert len(nt.nodes) == count and bsdf.inputs["Base Color"].links[0].from_node == noise


def packs_from_edit_mode(job, other):
    metaztechkit.register()
    textured(job, other)
    p = bpy.context.scene.mz_kit
    p.job_dir, p.sku_code = str(job), SKU
    bpy.ops.object.mode_set(mode="EDIT")
    assert bpy.ops.mz.export_and_pack() == {"FINISHED"}
    metaztechkit.unregister()


for f in (from_material, from_job_folder, fix_names_in_place, shared_image, newer_wins, missing_map, operator_reports,
          never_leaves_parts_out, zip_check, packed_edit_reaches_zip, lying_down_fails, size_probe_keeps_material,
          packs_from_edit_mode):
    run(f.__name__, f)
print("ALL PACK TESTS PASSED")
