"""Texture packing: blender -b --factory-startup --python-exit-code 1 --python tests/test_pack_textures.py"""
import os
import sys
import tempfile
import threading
import zipfile
from pathlib import Path

import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import metaztechkit
from metaztechkit import validator
from metaztechkit.alignment import snap_objects_to_mount
from metaztechkit.validator import (CORE_MAPS, _build_temp_glb_sizes_mb, export_fbx_and_pack_zip, export_glbs, fbx_problems,
                                    run_validator_v2)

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
    one = [o for o in bpy.data.objects if o.type == "MESH"]
    assert len(one) == 1 and len(one[0].data.polygons) == 12, "both parts, in one mesh"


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


def size_probe_measures_what_the_cms_makes(job, _):
    """The CMS keeps the full mesh and makes 2K PNGs. The probe once compressed both and showed a sixth of the real LP."""
    obj = scene("Wood")
    for i in range(7):
        bpy.ops.object.modifier_add(type="SUBSURF")
        bpy.ops.object.modifier_apply(modifier=obj.modifiers[0].name)
        if len(obj.data.polygons) > 20000:
            break
    for k in CORE_MAPS:
        make_img(job / SKU / "Textures" / f"{SKU}_Wood_{k}.png")
    hp, lp, note = _build_temp_glb_sizes_mb([obj], job / SKU / "Textures", SKU)
    assert note == "OK" and not list(job.glob("*.glb")), "the probe leaves no files behind"
    want = [round(mb, 2) for mb in export_glbs([obj], job, SKU, threading.Lock())]
    assert [hp, lp] == want and lp > 0.5, (hp, lp, want)
    rep = run_validator_v2(bpy.context, [obj], job, SKU)
    assert rep["metrics"]["lp_glb_probe_mb"] == lp and rep["metrics"]["glb_sizes_like_cms"] is True


def an_lp_over_the_limit_fails(job, _):
    obj, limit = scene("Wood"), validator.MAX_LP_GLB_MB
    validator.MAX_LP_GLB_MB = -1  # the cube rounds to 0.00 MB
    try:
        rep = run_validator_v2(bpy.context, [obj], job, SKU)
    finally:
        validator.MAX_LP_GLB_MB = limit
    assert next(c for c in rep["checks"] if c["check_id"] == "lp_glb_size")["status"] == rep["overall"] == "FAIL"


def packs_from_edit_mode(job, other):
    metaztechkit.register()
    textured(job, other)
    p = bpy.context.scene.mz_kit
    p.job_dir, p.sku_code = str(job), SKU
    bpy.ops.object.mode_set(mode="EDIT")
    assert bpy.ops.mz.export_and_pack() == {"FINISHED"}
    metaztechkit.unregister()


def delivers_one_textured_mesh(job, other):
    """Hard rules: one mesh named after the SKU, its maps connected even behind an AO Multiply, the scene untouched."""
    a = scene("Wood", "Steel")
    for p in a.data.polygons:
        p.material_index = p.index % 2
    a.data.uv_layers[0].name = "Odd"
    a.data.normals_split_custom_set([(0.6, 0, 0.8)] * len(a.data.loops))
    bpy.ops.mesh.primitive_cube_add(location=(3, 0, 1))
    b = bpy.context.object
    b.name = SKU  # a part may already have the name
    b.scale.x = -0.5
    b.modifiers.new("Bevel", "BEVEL")
    b.data.materials.append(a.data.materials[1])
    for m in a.data.materials:
        nt = m.node_tree
        for k in CORE_MAPS:
            link(m, make_img(other / f"{m.name}_{k}.png"), {**SOCKETS, "Normal": "Normal"}.get(k))
        bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
        base = bsdf.inputs["Base Color"].links[0].from_node
        mix = nt.nodes.new("ShaderNodeMix")
        mix.data_type, mix.blend_type = "RGBA", "MULTIPLY"
        nt.links.new(base.outputs["Color"], next(i for i in mix.inputs if i.identifier == "A_Color"))
        nt.links.new(next(o for o in mix.outputs if o.identifier == "Result_Color"), bsdf.inputs["Base Color"])

    def state():
        return (sorted((o.name, o.data.name, o.select_get()) for o in bpy.data.objects), sorted(m.name for m in bpy.data.meshes),
                sorted((m.name, l.from_node.name, l.to_node.name, l.to_socket.name) for m in bpy.data.materials for l in m.node_tree.links),
                bpy.context.view_layer.objects.active.name)

    before = state()
    export_fbx_and_pack_zip([a, b], job, SKU)
    export_glbs([a, b], job, SKU, threading.Lock())
    assert state() == before, state()
    fbx = job / SKU / f"{SKU}.fbx"
    assert fbx_problems(fbx, SKU) == ("", ""), fbx_problems(fbx, SKU)
    assert check(a, job, "single_mesh")[0] == check(a, job, "fbx_materials")[0] == "PASS"
    for f in (fbx, job / f"{SKU}_HP.glb", job / f"{SKU}_LP.glb"):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        (bpy.ops.import_scene.fbx if f.suffix == ".fbx" else bpy.ops.import_scene.gltf)(filepath=str(f))
        one = [o for o in bpy.data.objects if o.type == "MESH"]
        assert [o.name for o in one] == [SKU] and len(one[0].data.uv_layers) == 1, (f.name, one)
        co = [one[0].matrix_world @ v.co for v in one[0].data.vertices]
        size = [round(max(c[i] for c in co) - min(c[i] for c in co), 2) for i in range(3)]
        assert size == [4.5, 2, 3], (f.name, size)
        assert {m.name for m in one[0].data.materials} == {"Wood", "Steel"}
        for m in one[0].data.materials:
            bsdf = next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
            assert bsdf.inputs["Base Color"].links and bsdf.inputs["Roughness"].links, (f.name, m.name)
        for p in one[0].data.polygons:
            c = one[0].matrix_world @ p.center
            if c.x > 2:  # the mirrored part must not be inside out
                n = one[0].matrix_world.to_3x3() @ p.normal
                assert n.dot(c - Vector((3, 0, 1))) > 0, f.name


def hard_rules_fail_loudly(job, other):
    """An FBX with two meshes and no textures fails both checks, and a part without a material is refused."""
    a = textured(job, other)
    export_fbx_and_pack_zip([a], job, SKU)
    bpy.ops.mesh.primitive_cube_add(location=(3, 0, 0))
    b = bpy.context.object
    b.name = "Bare"
    refuses(lambda: export_fbx_and_pack_zip([a, b], job, SKU), "Bare", "material")
    assert not bpy.data.objects.get(SKU), "no temporary mesh left behind"
    a.select_set(True)
    bpy.ops.export_scene.fbx(filepath=str(job / SKU / f"{SKU}.fbx"), use_selection=True)
    assert "2" in check(a, job, "single_mesh")[1] and check(a, job, "single_mesh")[0] == "FAIL"
    for n in [n for n in a.data.materials[0].node_tree.nodes if n.type == "TEX_IMAGE"]:
        a.data.materials[0].node_tree.nodes.remove(n)
    bpy.ops.export_scene.fbx(filepath=str(job / SKU / f"{SKU}.fbx"), use_selection=True)
    status, detail = check(a, job, "fbx_materials")
    assert status == "FAIL" and "BaseColor" in detail, detail


for f in (delivers_one_textured_mesh, hard_rules_fail_loudly, from_material, from_job_folder, fix_names_in_place, shared_image, newer_wins, missing_map, operator_reports,
          never_leaves_parts_out, zip_check, packed_edit_reaches_zip, lying_down_fails, size_probe_keeps_material,
          size_probe_measures_what_the_cms_makes, an_lp_over_the_limit_fails,
          packs_from_edit_mode):
    run(f.__name__, f)
print("ALL PACK TESTS PASSED")
