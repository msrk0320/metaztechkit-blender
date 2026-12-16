"""Load Phase 1 job_spec.json into MetaZtechKit scene properties with smart auto-discovery."""
from __future__ import annotations

import json
from pathlib import Path
import bpy

from .alignment import use_inches

DEFAULT_JOBS_ROOT = Path(r"D:\SharedFolder\MetaZTech_Nitesh\Jobs")


def find_job_spec_for_context(context: bpy.types.Context | None = None) -> Path | None:
    """Auto-discover job_spec.json from:
    1. Explicit Job Folder in scene.mz_kit.job_dir
    2. Current .blend folder or its parent
    3. Default Jobs root using typed SKU code
    4. Default Jobs root using active/selected/first non-guide mesh name
    """
    candidates: list[Path] = []

    if context and hasattr(context.scene, "mz_kit"):
        props = context.scene.mz_kit
        if props.job_dir:
            candidates.append(Path(bpy.path.abspath(props.job_dir)) / "job_spec.json")
        sku = (props.sku_code or "").strip().upper()
        if sku:
            candidates.append(DEFAULT_JOBS_ROOT / sku / "job_spec.json")

    fp = bpy.data.filepath
    if fp:
        base = Path(fp).resolve().parent
        candidates.append(base / "job_spec.json")
        candidates.append(base.parent / "job_spec.json")

    # Auto-detect from active or scene mesh name
    mesh_names: list[str] = []
    if context and context.active_object and context.active_object.type == "MESH":
        mesh_names.append(context.active_object.name)
    if context:
        for o in context.selected_objects:
            if o.type == "MESH" and o.name not in mesh_names:
                mesh_names.append(o.name)
    for o in bpy.data.objects:
        if o.type == "MESH" and not o.name.startswith("_MZ_") and not o.name.endswith("_HP") and o.name not in mesh_names:
            mesh_names.append(o.name)

    for name in mesh_names:
        stem = name.split(".")[0].strip().upper()
        if stem:
            candidates.append(DEFAULT_JOBS_ROOT / stem / "job_spec.json")

    for c in candidates:
        if c.is_file():
            return c
    return None


def find_job_spec_for_blend() -> Path | None:
    return find_job_spec_for_context(bpy.context)


def apply_job_spec_to_scene(scene: bpy.types.Scene, spec_path: Path) -> dict:
    data = json.loads(spec_path.read_text(encoding="utf-8"))
    use_inches(scene)
    props = scene.mz_kit
    job = data.get("job") or {}
    vb = data.get("validation_budget") or {}
    da = data.get("dimensions_audit") or {}
    sop = data.get("sop_match") or {}
    tr = data.get("triage") or {}

    props.job_dir = str(spec_path.parent)
    props.sku_code = (job.get("job_code") or "").strip().upper()
    props.job_name = (job.get("job_name") or "")[:140]

    comp = job.get("complexity") or "Medium"
    if comp in ("Simple", "Medium", "Complex", "Super Complex-1"):
        props.complexity = comp
    else:
        props.complexity = "Medium"

    props.poly_cap = int(vb.get("max_tris") or (400000 if comp in ("Complex", "Super Complex-1") else 200000))

    align = (sop.get("effective_alignment") or "Floor").strip().upper()
    if align in ("FLOOR", "WALL", "CEILING"):
        props.mount_type = align
    else:
        props.mount_type = "FLOOR"

    t_in = da.get("target_dims_in") or {}
    props.target_length_in = float(t_in.get("length") or 0.0)
    props.target_width_in = float(t_in.get("width") or 0.0)
    props.target_height_in = float(t_in.get("height") or 0.0)

    props.sop_category = sop.get("matched_category") or "General"
    props.sop_front_rule = (sop.get("front_z_rule_maya") or "")[:200]
    props.lane_label = tr.get("lane") or ""
    props.dim_audit_status = da.get("status") or "INFO"
    rules = sop.get("style_rules") or []
    props.sop_style_summary = " | ".join(r[:110] for r in rules[:2])
    props.spec_loaded = True
    return data
