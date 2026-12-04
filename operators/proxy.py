import os
import re

import bpy
import numpy as np
import pyluxcore

from ..export.mesh_converter import get_ndarray


def _safe_filename(name):
    """Make an object name usable as file/folder name.

    Object names may contain path separators (or be ".."), which must not be
    able to lead outside of the proxy folder.
    """
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "object"


def _get_corner_data(mesh):
    """Read points, normals, UVs and colors of mesh, one row per face corner."""
    loop_vertices = get_ndarray(mesh.loops, "vertex_index", 0, np.uint32)
    points = get_ndarray(mesh.vertices, "co", 3, np.float32)[loop_vertices]
    # Corner normals honor flat/smooth faces, sharp edges and custom normals
    normals = get_ndarray(mesh.corner_normals, "vector", 3, np.float32)
    uvs = [
        get_ndarray(layer.uv, "vector", 2, np.float32) for layer in mesh.uv_layers
    ]
    colors = []
    for attribute in mesh.color_attributes:
        rgba = get_ndarray(attribute.data, "color", 4, np.float32)
        colors.append(rgba[loop_vertices] if attribute.domain == "POINT" else rgba)
    return points, normals, uvs, colors


def _save_ply(filepath, triangles, points, normals, uvs, colors):
    """Save the given triangles (indices into the corner data) as PLY file."""
    corners, triangles = np.unique(triangles, return_inverse=True)

    # Merge corners that are identical in all their data, to save memory. Normals are
    # compared with a tolerance (below 0.5 degrees), because custom normals are slightly
    # different in each corner. Adding 0.0 turns -0.0 into 0.0
    rounded_normals = np.round(normals[corners] * 200) + 0.0
    rows = np.hstack(
        [rounded_normals, *(layer[corners] for layer in (points, *uvs, *colors))]
    )
    rows = np.ascontiguousarray(rows)
    rows = rows.view(np.dtype((np.void, rows.dtype.itemsize * rows.shape[1]))).ravel()
    _, first, merged = np.unique(rows, return_index=True, return_inverse=True)
    corners = corners[first]
    triangles = merged.ravel()[triangles.ravel()].reshape(-1, 3).astype(np.uint32)

    # Let LuxCore write the file, so it is read back exactly as it was defined.
    # (Blender's PLY export averages the normals of flat shaded faces and writes
    # n-gons, which LuxCore's PLY reader skips)
    luxcore_scene = pyluxcore.Scene()
    luxcore_scene.DefineMeshExt(
        name="proxy",
        points=points[corners],
        triangles=triangles,
        normals=normals[corners],
        uvs=[uv[corners] for uv in uvs],
        colors=[rgba[corners, :3] for rgba in colors],
        alphas=[rgba[corners, 3] for rgba in colors],
        transformation=None,
    )
    luxcore_scene.SaveMesh("proxy", filepath)


def _export_mesh_by_material(obj, directory, base_name, apply_modifiers=True):
    """Export obj's mesh (in local space) as one PLY file per used material slot.

    Filenames follow "<base_name><material_index:03d>.ply", the naming scheme
    the proxy auto-detection expects (see export/mesh_converter.py).
    """
    eval_obj = None
    if apply_modifiers:
        eval_obj = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
        mesh = eval_obj.to_mesh()
    else:
        mesh = obj.data

    exported_files = []
    try:
        corner_data = _get_corner_data(mesh)
        triangles = get_ndarray(mesh.loop_triangles, "loops", 3, np.uint32)
        materials = get_ndarray(mesh.loop_triangles, "material_index", 0, np.uint32)

        for mat_index in np.unique(materials):
            filepath = os.path.join(directory, f"{base_name}{mat_index:03d}.ply")
            _save_ply(filepath, triangles[materials == mat_index], *corner_data)
            exported_files.append(filepath)
    finally:
        if eval_obj is not None:
            eval_obj.to_mesh_clear()

    return exported_files


def _remove_outdated_files(directory, base_name, exported_files):
    """Remove parts of a previous export whose material slot is no longer used.

    They would be picked up by the auto-detection as additional materials.
    """
    pattern = re.compile(rf"{re.escape(base_name)}\d{{3}}\.ply")
    current = {os.path.basename(filepath) for filepath in exported_files}
    for entry in os.listdir(directory):
        if pattern.fullmatch(entry) and entry not in current:
            os.remove(os.path.join(directory, entry))


def _to_relative_proxy_path(filepath):
    """Convert an absolute proxy file path to a path relative to the .blend file.

    bpy.path.relpath() can return the path unchanged (absolute) when the .blend
    file lives on a network share, so os.path.relpath() is used instead.
    """
    rel = os.path.relpath(filepath, os.path.dirname(bpy.data.filepath))
    return "//" + rel.replace(os.sep, "/")


def _generate_proxy_for_object(obj):
    """Export obj's mesh to "//proxy/<object name>/" and set obj up to use it.

    Returns the list of exported (absolute) file paths, or an empty list if
    nothing was exported (e.g. empty mesh).
    """
    base_name = _safe_filename(obj.name)
    directory = os.path.join(os.path.dirname(bpy.data.filepath), "proxy", base_name)
    os.makedirs(directory, exist_ok=True)

    files = _export_mesh_by_material(
        obj, directory, base_name, apply_modifiers=obj.luxcore.proxy_apply_modifiers
    )
    if not files:
        return []

    _remove_outdated_files(directory, base_name, files)
    obj.luxcore.proxy_path = _to_relative_proxy_path(files[0])
    obj.luxcore.use_proxy = True
    obj.update_tag()
    return files


class LUXCORE_OT_generate_proxy(bpy.types.Operator):
    bl_idname = "luxcore.generate_proxy"
    bl_label = "Generate Proxy"
    bl_description = (
        "Export this object's mesh, split into one PLY file per material, into "
        "proxy/<object name>/ next to the .blend file, and set it up as proxy"
    )
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.object
        return obj is not None and obj.type == "MESH"

    def execute(self, context):
        if not bpy.data.filepath:
            self.report({"ERROR"}, "Save the .blend file first (proxy files are saved next to it)")
            return {"CANCELLED"}

        obj = context.object
        files = _generate_proxy_for_object(obj)

        if not files:
            self.report({"ERROR"}, "No geometry exported (empty mesh?)")
            return {"CANCELLED"}

        self.report({"INFO"}, f"Generated {len(files)} proxy file(s) in {os.path.dirname(files[0])}")
        return {"FINISHED"}


class LUXCORE_OT_generate_proxy_selected(bpy.types.Operator):
    bl_idname = "luxcore.generate_proxy_selected"
    bl_label = "Generate Proxy for Selected"
    bl_description = (
        "Export the mesh of every selected mesh object, split into one PLY file per "
        "material, into proxy/<object name>/ next to the .blend file, and set each up as proxy"
    )
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        return any(obj.type == "MESH" for obj in context.selected_objects)

    def execute(self, context):
        if not bpy.data.filepath:
            self.report({"ERROR"}, "Save the .blend file first (proxy files are saved next to it)")
            return {"CANCELLED"}

        mesh_objects = [obj for obj in context.selected_objects if obj.type == "MESH"]
        total_files = 0
        failed = []

        for obj in mesh_objects:
            files = _generate_proxy_for_object(obj)
            if files:
                total_files += len(files)
            else:
                failed.append(obj.name)

        succeeded = len(mesh_objects) - len(failed)
        if failed:
            self.report(
                {"WARNING"},
                f"Generated proxies for {succeeded}/{len(mesh_objects)} object(s). "
                f"No geometry exported for: {', '.join(failed)}",
            )
        else:
            self.report(
                {"INFO"}, f"Generated {total_files} proxy file(s) for {succeeded} object(s)"
            )

        return {"FINISHED"}
