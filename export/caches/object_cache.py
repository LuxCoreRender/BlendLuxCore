import bpy
import os
import re
from array import array
from functools import lru_cache
from time import time

import numpy as np

from ... import utils
import pyluxcore
from .. import mesh_converter
from ..hair import (
    convert_hair,
    warn_about_missing_uvs,
    set_hair_props,
    make_hair_shape_name,
    get_hair_material_index,
    convert_hair_curves,
)
from .exported_data import ExportedObject, ExportedPart
from .. import light, material
from ...utils.errorlog import LuxCoreErrorLog
from ...utils.log import log
from ...utils import node as utils_node
from ...utils import MESH_OBJECTS
from ...utils.node import get_active_output


class TriAOVDataIndices:
    RANDOM_PER_ISLAND_INT = 0
    RANDOM_PER_ISLAND_FLOAT = 1


MAX_PARTICLES_FOR_LIVE_TRANSFORM = 2000


def uses_pointiness(node_tree):
    # TODO better check would be if the node is linked to the output and actually used
    return utils_node.has_nodes(node_tree, "LuxCoreNodeTexPointiness", True)


def uses_random_per_island_uniform_float(node_tree):
    # TODO better check would be if the node is linked to the output and actually used
    return utils_node.has_nodes(
        node_tree, "LuxCoreNodeTexRandomPerIsland", True
    )


def uses_random_per_island_int(node_tree):
    # TODO better check would be if the node is linked to the output and actually used
    for node in utils_node.find_nodes_multi(
        node_tree, {"LuxCoreNodeTexMapping2D", "LuxCoreNodeTexMapping3D"}, True
    ):
        if (
            node.mapping_type in {"uvrandommapping2d", "localrandommapping3d"}
            and node.seed_type == "mesh_islands"
        ):
            return True
    return False


def needs_edge_detector_shape(node_tree):
    # TODO better check would be if the node is linked to the output and actually used
    for node in utils_node.find_nodes(
        node_tree, "LuxCoreNodeTexWireframe", True
    ):
        if node.hide_planar_edges:
            return True
    return False


def uses_shape_modifiers(node_tree):
    """True if define_shapes() defines at least one shape for this node tree"""
    output_node = get_active_output(node_tree)
    return bool(
        (output_node and output_node.inputs["Shape"].is_linked)
        or uses_pointiness(node_tree)
        or uses_random_per_island_uniform_float(node_tree)
        or uses_random_per_island_int(node_tree)
        or needs_edge_detector_shape(node_tree)
    )


def needs_own_shapes(obj):
    """True if obj can't share the final shapes of its mesh with other objects.

    The cached mesh contains the shapes that were defined for the materials of the
    first object (displacement, pointiness etc.). A material linked to the object
    instead of the mesh can need different ones.
    """
    original = obj.original
    for index, slot in enumerate(original.material_slots):
        if slot.link != "OBJECT":
            continue
        mesh_mats = original.data.materials
        mesh_mat = mesh_mats[index] if index < len(mesh_mats) else None
        if slot.material == mesh_mat:
            continue
        for mat in (slot.material, mesh_mat):
            node_tree = mat.luxcore.node_tree if mat else None
            if node_tree and uses_shape_modifiers(node_tree):
                return True
    return False


def uses_displacement(obj):
    for mat_slot in obj.material_slots:
        mat = mat_slot.material
        if (
            mat
            and mat.luxcore.node_tree
            and utils_node.has_nodes_multi(
                mat.luxcore.node_tree,
                {
                    "LuxCoreNodeShapeHeightDisplacement",
                    "LuxCoreNodeShapeVectorDisplacement",
                },
                True,
            )
        ):
            return True
    return False


def uses_object_local_mapping(obj):
    # Textures using object-local 3D mapping (a Mapping node -> localmapping3d,
    # or an image texture with Box projection) are evaluated in the object's
    # local space. On the non-instanced path the object transform is baked into
    # the vertices and the scene object carries an identity transform, so the
    # mapping would degenerate to world space (box projection moving with the
    # object instead of sticking to it). Such objects must keep their transform
    # on the scene object.
    for mat_slot in obj.material_slots:
        mat = mat_slot.material
        if not mat:
            continue
        # Standard Blender shader nodes live in mat.node_tree; LuxCore-specific
        # nodes in mat.luxcore.node_tree — check both
        for node_tree in (mat.node_tree, mat.luxcore.node_tree):
            if not node_tree:
                continue
            if utils_node.has_nodes_multi(node_tree, {"ShaderNodeMapping"}, True):
                return True
            for node in utils_node.find_nodes(node_tree, "ShaderNodeTexImage", True):
                if getattr(node, "projection", "") == "BOX":
                    return True
            # LuxCore nodes that export with mapping.type = localmapping3d:
            # an imagemap with box projection (wrapped in a triplanar helper),
            # a 3D mapping node in Local / Random Local mode, and triplanar
            # textures whose "3D Mapping" input is not linked
            for node in utils_node.find_nodes(node_tree, "LuxCoreNodeTexImagemap", True):
                if getattr(node, "projection", "") == "box":
                    return True
            for node in utils_node.find_nodes(node_tree, "LuxCoreNodeTexMapping3D", True):
                if node.mapping_type in {"localmapping3d", "localrandommapping3d"}:
                    return True
            for node in utils_node.find_nodes_multi(
                node_tree,
                {
                    "LuxCoreNodeTexTriplanar",
                    "LuxCoreNodeTexTriplanarBump",
                    "LuxCoreNodeTexTriplanarNormalmap",
                },
                True,
            ):
                if not utils_node.get_link(node.inputs["3D Mapping"]):
                    return True
    return False


def define_shapes(input_shape, node_tree, exporter, depsgraph, scene_props):
    shape = input_shape

    output_node = get_active_output(node_tree)
    if output_node:
        # Convert the whole shape stack
        shape = output_node.inputs["Shape"].export_shape(
            exporter, depsgraph, scene_props, shape
        )

    # Add some shapes at the end that are required by some nodes in the node tree

    if uses_pointiness(node_tree):
        # Note: Since Blender still does not make use of the vertex alpha channel
        # as of 2.82, we use it to store the pointiness information.
        pointiness_shape = input_shape + "_pointiness"
        prefix = "scene.shapes." + pointiness_shape + "."
        scene_props.Set(pyluxcore.Property(prefix + "type", "pointiness"))
        scene_props.Set(pyluxcore.Property(prefix + "source", shape))
        shape = pointiness_shape

    _uses_random_per_island_uniform_float = (
        uses_random_per_island_uniform_float(node_tree)
    )
    _uses_random_per_island_int = uses_random_per_island_int(node_tree)
    if _uses_random_per_island_uniform_float or _uses_random_per_island_int:
        island_aov_index = TriAOVDataIndices.RANDOM_PER_ISLAND_INT

        if not _uses_random_per_island_int:
            # We don't need the int result, so use the float index for it so it gets overwrittten to save memory
            island_aov_index = TriAOVDataIndices.RANDOM_PER_ISLAND_FLOAT

        island_aov_shape = input_shape + "_island_aov"
        prefix = "scene.shapes." + island_aov_shape + "."
        scene_props.Set(pyluxcore.Property(prefix + "type", "islandaov"))
        scene_props.Set(pyluxcore.Property(prefix + "source", shape))
        scene_props.Set(
            pyluxcore.Property(prefix + "dataindex", island_aov_index)
        )
        shape = island_aov_shape

        if _uses_random_per_island_uniform_float:
            # Used to normalize the island indices from ints to floats in 0..1 range
            random_tri_aov_shape = input_shape + "_random_tri_aov_shape"
            prefix = "scene.shapes." + random_tri_aov_shape + "."
            scene_props.Set(
                pyluxcore.Property(prefix + "type", "randomtriangleaov")
            )
            scene_props.Set(pyluxcore.Property(prefix + "source", shape))
            scene_props.Set(
                pyluxcore.Property(prefix + "srcdataindex", island_aov_index)
            )
            scene_props.Set(
                pyluxcore.Property(
                    prefix + "dstdataindex",
                    TriAOVDataIndices.RANDOM_PER_ISLAND_FLOAT,
                )
            )
            shape = random_tri_aov_shape

    if needs_edge_detector_shape(node_tree):
        edge_detector_shape = input_shape + "_edge_detector"
        prefix = "scene.shapes." + edge_detector_shape + "."
        scene_props.Set(pyluxcore.Property(prefix + "type", "edgedetectoraov"))
        scene_props.Set(pyluxcore.Property(prefix + "source", shape))
        shape = edge_detector_shape

    return shape


def warn_about_subdivision_levels(obj):
    for modifier in obj.modifiers:
        if modifier.type == "SUBSURF" and modifier.show_viewport:
            if not modifier.show_render:
                LuxCoreErrorLog.add_warning(
                    "Subdivision modifier enabled in viewport, but not in final render",
                    obj_name=obj.name,
                )
            elif modifier.render_levels < modifier.levels:
                LuxCoreErrorLog.add_warning(
                    f"Final render subdivision level ({modifier.render_levels}) smaller than viewport subdivision level ({modifier.levels})",
                    obj_name=obj.name,
                )


def get_material(obj, material_index, depsgraph):
    material_override = (
        depsgraph.view_layer_eval.material_override
    )  # the view layer override material
    # Evaluate if the override_exclude checkbox is ticked
    override_exclude = False
    material = None
    if material_index < len(obj.material_slots):
        material = obj.material_slots[material_index].material
    if material is not None:
        node_tree = material.luxcore.node_tree
        if (
            node_tree is not None
        ):  # happens e.g. in default cube scene when only cycles nodes are defined
            output_node = get_active_output(node_tree)
            try:
                override_exclude = output_node.override_exclude
            except AttributeError:
                override_exclude = True

    if material_override and material is None:
        mat = material_override
    elif material_override and not override_exclude:
        mat = material_override
    elif material_index < len(obj.material_slots):
        mat = material

        if mat is None:
            # Note: material.convert returns the fallback material in this case
            msg = "No material attached to slot %d" % (material_index + 1)
            LuxCoreErrorLog.add_warning(msg, obj_name=obj.name)
    else:
        # The object has no material slots
        LuxCoreErrorLog.add_warning("No material defined", obj_name=obj.name)
        # Use fallback material
        mat = None

    return mat


def export_material(
    obj, material_index, exporter, depsgraph, is_viewport_render, memo=None
):
    mat = get_material(obj, material_index, depsgraph)

    if mat:
        # We need the original material, not the evaluated one, otherwise
        # Blender gives us "NodeTreeUndefined" as mat.node_tree.bl_idname
        mat = mat.original

        # Memoize per material: the node tree -> props conversion is pure
        # Python and dominates when many objects share few materials
        key = (mat.as_pointer(), is_viewport_render) if memo is not None else None
        if key is not None and key in memo:
            return memo[key]
        lux_mat_name, mat_props = material.convert(
            exporter, depsgraph, mat, is_viewport_render, obj.name
        )
        node_tree = mat.luxcore.node_tree
        result = (lux_mat_name, mat_props, node_tree)
        if key is not None:
            memo[key] = result
        return result
    else:
        lux_mat_name, mat_props = material.fallback()
        return lux_mat_name, mat_props, None


def make_psys_key(obj, psys, is_instance):
    psys_lib_name = psys.settings.library.name if psys.settings.library else ""
    return obj.name_full + psys.name + psys_lib_name + str(is_instance)


def get_total_particle_count(particle_system, is_viewport_render):
    """
    Note: this function does not return the amount of particles that are actually visible in a given
    frame (because it's hard to find that number), but the maximum number the particle system will ever create.
    """
    settings = particle_system.settings

    if (
        settings.render_type in {"NONE", "HALO", "LINE"}
        or (settings.type == "HAIR" and settings.render_type == "PATH")
        or (is_viewport_render and settings.display_method != "RENDER")
    ):
        return 0

    particle_count = settings.count
    if is_viewport_render:
        particle_count *= settings.display_percentage / 100
    if settings.child_type != "NONE":
        particle_count *= (
            settings.child_percent
            if is_viewport_render
            else settings.rendered_child_count
        )
    return particle_count


@lru_cache(maxsize=32)
def supports_live_transform(particle_system):
    if not particle_system:
        return True
    total_particles = get_total_particle_count(particle_system, True)
    return total_particles <= MAX_PARTICLES_FOR_LIVE_TRANSFORM


def _update_stats(
    engine, current_obj_name, extra_obj_info, current_index, total_object_count
):
    engine.update_stats(
        "Export",
        f"Object: {current_obj_name}{extra_obj_info} ({current_index}/{total_object_count})",
    )
    engine.update_progress(current_index / total_object_count)


def get_camera_flags(view_layer, is_viewport_render):
    """Objects that are not simply visible to the camera:
    {pointer of the original object: (visible to camera, holdout)}"""
    camera_flags = {}
    for obj in view_layer.objects:
        if is_viewport_render:
            obj = obj.original
        holdout = obj.holdout_get(view_layer=view_layer)
        visible = obj.luxcore.visible_to_camera and (
            holdout or not obj.indirect_only_get(view_layer=view_layer)
        )
        if holdout or not visible:
            camera_flags[obj.original.as_pointer()] = (visible, holdout)
    return camera_flags


def get_obj_count_estimate(depsgraph):
    # This is faster than len(depsgraph.object_instances)
    # TODO: count dupliverts and dupliframes
    obj_count = len(depsgraph.objects)
    for obj in depsgraph.objects:
        try:
            for psys in obj.particle_systems:
                obj_count += get_total_particle_count(psys, False)
        except AttributeError:
            pass
    return obj_count


class Duplis:
    def __init__(self, exported_obj):
        self.exported_obj = exported_obj
        self.matrices = array("f", [])
        self.object_ids = array("I", [])
        # Raw (4,4) matrices collected during first_run; flattened into
        # self.matrices in one C++ call after the loop (see first_run)
        self.matrix_list = []

    def get_count(self):
        return len(self.object_ids)


class ObjectCache2:
    def __init__(self):
        self.last_frame = None
        self.exported_objects = {}
        # Per-first_run memo of export_material() results (see export_material)
        self._mat_memo = {}
        self.exported_meshes = {}
        self.exported_hair = {}
        # Meshes of instances with their own geometry (Geometry
        # Nodes), {pointer of the original instancer object: set of mesh keys}
        self.own_geometry_keys = {}
        # Result of get_camera_flags() for the exported objects
        self.camera_flags = {}
        self.bulk_instancers = set()
        self.rebuild_duplis = False
        self._next_camera_flags = None
        # Keys of lights that were re-exported in the last update() pass.
        # Used by the world update (see Exporter._reexport_sky3_sun) to
        # avoid re-exporting the same light twice.
        self.reexported_light_keys = set()

    def first_run(
        self,
        exporter,
        depsgraph,
        view_layer,
        engine,
        luxcore_scene,
        scene_props,
        context,
    ):
        self.last_frame = depsgraph.scene.frame_current_final
        is_viewport_render = bool(context)
        instances = {}

        mesh_export_t0 = time()
        self._mat_memo.clear()
        log("Exporting meshes")

        if engine:
            obj_count_estimate = max(1, get_obj_count_estimate(depsgraph))
        else:
            obj_count_estimate = 0

        # Particle system counts might have changed
        supports_live_transform.cache_clear()

        # Pre-pass: collect the objects whose mesh needs to be (re)converted,
        # and convert them in parallel (Blender data extraction in this
        # thread, compute in a thread pool, LuxCore scene definition back in
        # this thread). Results are consumed by _convert_obj below.
        self._prefetched_meshes = {}
        jobs = []       # (obj, mesh_key, transform, is_viewport_render, use_instancing)
        job_obj_keys = []
        seen_dupli_originals = set()
        queued_mesh_keys = set()
        for index, dg_obj_instance in enumerate(depsgraph.object_instances):
            obj = dg_obj_instance.object
            if (
                dg_obj_instance.is_instance
                and not (
                    is_viewport_render
                    and supports_live_transform(dg_obj_instance.particle_system)
                )
                and obj.type in MESH_OBJECTS
            ):
                # Dupli path: only the first occurrence of each original converts
                ptr = obj.original.as_pointer()
                if ptr in seen_dupli_originals:
                    continue
                seen_dupli_originals.add(ptr)
                # Geometry Nodes instances share obj.original with the base
                # object but carry their own geometry (the base mesh can even
                # be empty), so converting the original would give the wrong
                # mesh. The instance object itself is temporary: it is only
                # valid during this iteration and must not be kept in a job.
                # Leave these instances to the main loop below.
                if obj.data != obj.original.evaluated_get(depsgraph).data:
                    continue
            else:
                if not utils.is_instance_visible(dg_obj_instance, obj, context):
                    continue
                # Viewport: same as above, leave Geometry Nodes instances with
                # their own geometry to the main loop
                if (
                    dg_obj_instance.is_instance
                    and obj.data != obj.original.evaluated_get(depsgraph).data
                ):
                    continue
            if obj.type not in MESH_OBJECTS or obj.data is None:
                continue
            if (
                obj.type == "CURVES"
                and obj.data is not None
                and obj.data.rna_type.name == "Hair Curves"
            ):
                # Hair curves are not mesh-convertible via to_mesh() here;
                # they are exported by convert_hair_curves() in the main loop
                continue
            if not dg_obj_instance.show_self:
                continue
            # Copy the matrix into a plain numpy array here in the main
            # thread: reading a live depsgraph Matrix from a worker thread
            # would crash
            mw = dg_obj_instance.matrix_world
            transform = np.array(
                [[mw[i][j] for j in range(4)] for i in range(4)],
                dtype=np.float32,
            )
            use_instancing = (
                is_viewport_render
                or dg_obj_instance.is_instance
                or utils.can_share_mesh(obj.original)
                or (
                    exporter.motion_blur_enabled and obj.luxcore.enable_motion_blur
                )
                or uses_displacement(obj)
                or uses_object_local_mapping(obj)
            )
            mesh_key = self._get_mesh_key(obj, use_instancing, is_viewport_render)
            if use_instancing:
                if (
                    mesh_key in self.exported_meshes
                    or mesh_key in queued_mesh_keys
                ):
                    # Already cached or converted by an earlier job, the main
                    # loop will use the cache
                    continue
                queued_mesh_keys.add(mesh_key)
            # Store a persistent reference owned by bpy.data (obj.original): the
            # DepsgraphObjectInstance wrappers from the pre-pass iteration must
            # not be kept past the loop.
            jobs.append(
                (obj.original, mesh_key, transform, is_viewport_render,
                 use_instancing)
            )
            job_obj_keys.append(utils.make_key_from_instance(dg_obj_instance))

        if jobs and not os.environ.get("BLC_SERIAL_EXPORT"):
            prefetched_results = mesh_converter.convert_objects(
                jobs, depsgraph, luxcore_scene, exporter=exporter
            )
            for obj_key, result in zip(job_obj_keys, prefetched_results):
                self._prefetched_meshes[obj_key] = result

        log(
            f"Mesh pre-pass finished in {time() - mesh_export_t0:.3f}s "
            f"({len(jobs)} mesh(es) converted)"
        )

        # Bulk matrix flattening for the dupli instances below: one C++ call
        # for all the matrices instead of one pybind call per instance
        bulk_matrices = getattr(pyluxcore, "BlenderMatrices4x4ToFlatList", None)

        log(f"Main loop over {len(depsgraph.object_instances)} instance(s)")
        # Dupli stats are throttled by wall time (not by index): scenes with
        # few object_instances would otherwise show no progress at all
        last_dupli_stats = time()
        # Duplicates copy the camera visibility and holdout flags of their source
        # object, so instancers with different flags need separate groups. The
        # mesh is still shared. Empty in most scenes (no cost per instance).
        camera_flags = get_camera_flags(view_layer, is_viewport_render)
        self.camera_flags = camera_flags
        for index, dg_obj_instance in enumerate(depsgraph.object_instances):
            obj = dg_obj_instance.object

            if (
                dg_obj_instance.is_instance
                and not (
                    is_viewport_render
                    and supports_live_transform(
                        dg_obj_instance.particle_system
                    )
                )
                and obj.type in MESH_OBJECTS
            ):
                # This code is optimized for large amounts of duplis. Drawback is that objects generated from this
                # code can't be transformed later in a viewport render session (due to BlendLuxCore implementation
                # reasons, not because of LuxCore)
                if engine and (index == 0 or time() - last_dupli_stats > 0.2):
                    if engine.test_break():
                        return None
                    _update_stats(
                        engine, obj.name, " (dupli)", index, obj_count_estimate
                    )
                    last_dupli_stats = time()

                # Geometry Nodes can create instances with different geometry. They
                # all have the same obj.original (the instancer), so the mesh has
                # to be part of the key.
                data = obj.data
                dupli_key = (
                    obj.original.as_pointer(),
                    data.as_pointer() if data else None,
                )
                if is_viewport_render:
                    # These copies cannot be edited individually in update().
                    self.bulk_instancers.add(dg_obj_instance.parent.original.as_pointer())
                if camera_flags:
                    dupli_key = (
                        dupli_key,
                        camera_flags.get(
                            dg_obj_instance.parent.original.as_pointer()
                        ),
                    )

                try:
                    # The code in this try block is performance-critical, as it is
                    # executed most often when exporting millions of instances.
                    duplis = instances[dupli_key]
                    # If duplis is None, then a non-exportable object like a curve with zero faces is being duplicated
                    if duplis:
                        obj_id = dg_obj_instance.object.original.luxcore.id
                        if obj_id == -1:
                            obj_id = dg_obj_instance.random_id & 0xFFFFFFFE
                        duplis.object_ids.append(obj_id)
                        if bulk_matrices is not None:
                            # Collect the matrix as a numpy array now (reading a
                            # live depsgraph Matrix later would give identity);
                            # all matrices are flattened in one C++ call after
                            # the loop
                            duplis.matrix_list.append(
                                np.array(dg_obj_instance.matrix_world, dtype=np.float32)
                            )
                        else:
                            # We need a copy of matrix_world here, not sure why, but if we don't
                            # make a copy, we only get an identity matrix in C++
                            duplis.matrices.extend(
                                pyluxcore.BlenderMatrix4x4ToList(
                                    dg_obj_instance.matrix_world.copy()
                                )
                            )
                except KeyError:
                    if engine:
                        if engine.test_break():
                            return None
                        _update_stats(
                            engine,
                            obj.name,
                            " (dupli)",
                            index,
                            obj_count_estimate,
                        )
                    exported_obj = self._convert_obj(
                        exporter,
                        dg_obj_instance,
                        obj,
                        depsgraph,
                        luxcore_scene,
                        scene_props,
                        is_viewport_render,
                        view_layer,
                        engine,
                    )
                    if exported_obj:
                        # Note, the transformation matrix and object ID of this first instance is not added
                        # to the duplication list, since it already exists in the scene
                        instances[dupli_key] = Duplis(
                            exported_obj
                        )
                    else:
                        # Could not export the object, happens e.g. with curve objects with zero faces
                        instances[dupli_key] = None
            else:
                # This code is for singular objects and for duplis that should be movable later in a viewport render
                if not utils.is_instance_visible(
                    dg_obj_instance, obj, context
                ):
                    continue

                if engine:
                    if engine.test_break():
                        return None
                    _update_stats(
                        engine, obj.name, "", index, obj_count_estimate
                    )

                self._convert_obj(
                    exporter,
                    dg_obj_instance,
                    obj,
                    depsgraph,
                    luxcore_scene,
                    scene_props,
                    is_viewport_render,
                    view_layer,
                    engine,
                )

        if bulk_matrices is not None:
            for duplis in instances.values():
                if duplis is None or not duplis.matrix_list:
                    continue
                flat = bulk_matrices(np.array(duplis.matrix_list, dtype=np.float32))
                duplis.matrices.frombytes(flat.tobytes())
                duplis.matrix_list = None

        log(f"Mesh export finished in {time() - mesh_export_t0:.3f}s")

        # self._debug_info()
        return instances

    def duplicate_instances(self, instances, luxcore_scene, stats, engine=None):
        """
        We can only duplicate the instances *after* the scene_props were parsed so the base
        objects are available for luxcore_scene. Needs to happen before this method is called.
        """
        start_time = time()

        # Batch calls when the pyluxcore build supports them: a per-part
        # DuplicateObject loop costs one pybind call per part, which dominates
        # for objects exported as hundreds of thousands of submesh parts.
        # DuplicateObjectsMulti sends ALL dupli groups in ONE C++ call, so the
        # cache reserve and the scene-wide index FinalizeBulk run once for the
        # whole batch instead of once per group (the per-call fixed cost
        # dominated on scenes with hundreds of dupli groups). The destination
        # names are unchanged (src + "dupli" + index).
        multi_duplicate = getattr(luxcore_scene, "DuplicateObjectsMulti", None)
        batch_duplicate = getattr(luxcore_scene, "DuplicateObjects", None)

        # Collect all groups first (reporting progress per group), then issue
        # the duplication call(s): the single multi-group call can take seconds
        # for huge scenes
        total_groups = sum(
            1
            for duplis in instances.values()
            if duplis is not None and duplis.get_count() > 0
        )
        group_index = 0
        last_stats = None
        groups = []  # (src_names, count, matrices, object_ids)

        for duplis in instances.values():
            if duplis is None:
                # If duplis is None, then a non-exportable object like a curve with zero faces is being duplicated
                continue

            if duplis.get_count() == 0:
                # Only one instance was created (and is already present in the luxcore_scene), nothing to duplicate
                continue

            if engine:
                if engine.test_break():
                    return
                exported_obj = duplis.exported_obj
                # Show the Blender object name only: part names are internal
                # (pointer-based base + part index) and meaningless to users
                count = duplis.get_count()
                extra = f" (dupli x{count}, {len(exported_obj.parts)} parts)"
                _update_stats(
                    engine,
                    exported_obj.display_name,
                    extra,
                    group_index,
                    total_groups,
                )
                last_stats = (exported_obj.display_name, extra)
            group_index += 1

            exported_obj = duplis.exported_obj
            src_names = exported_obj.obj_names
            if len(exported_obj.parts) != len(src_names):
                # Parts appended after construction (e.g. hair) are not
                # in the parallel name lists yet
                src_names = src_names + [
                    part.lux_obj for part in exported_obj.parts[len(src_names):]
                ]
            groups.append((src_names, duplis.get_count(), duplis.matrices, duplis.object_ids))

        if groups:
            if multi_duplicate is not None:
                multi_duplicate(groups, "dupli")
            elif batch_duplicate is not None:
                for src_names, count, matrices, object_ids in groups:
                    batch_duplicate(src_names, "dupli", count, matrices, object_ids)
            else:
                for src_names, count, matrices, object_ids in groups:
                    for src_name in src_names:
                        luxcore_scene.DuplicateObject(
                            src_name,
                            src_name + "dupli",
                            count,
                            matrices,
                            object_ids,
                        )

                # TODO: support steps and times (motion blur)
                # steps = 0 # TODO
                # times = array("f", [])
                # luxcore_scene.DuplicateObject(src_name, dst_name, count, steps, times, transformations)

        if engine and last_stats is not None:
            # Artificial final (N/N): the per-group messages stop at (N-1)/N,
            # make the progress reach 100% when the phase is done
            _update_stats(engine, last_stats[0], last_stats[1], total_groups, total_groups)

        if stats:
            stats.export_time_instancing.value = time() - start_time

    def _debug_info(self):
        print("Objects in cache:", len(self.exported_objects))
        print("Meshes in cache:", len(self.exported_meshes))
        # for key, exported_mesh in self.exported_meshes.items():
        #     if exported_mesh:
        #         print(key, exported_mesh.mesh_definitions)
        #     else:
        #         print(key, "mesh is None")

    def _get_instance_mesh_key(
        self, dg_obj_instance, obj, depsgraph, use_instancing, is_viewport_render
    ):
        """Like _get_mesh_key(), but Geometry Nodes instances that carry their own
        geometry get their own key. For them obj.original is the instancer itself,
        so with the normal key every instance got the mesh of the instancer (or
        nothing, if that mesh is empty)."""
        if (
            dg_obj_instance.is_instance
            and obj.type == "MESH"
            and obj.data is not None
        ):
            original = obj.original
            data_ptr = obj.data.as_pointer()
            base = original.evaluated_get(depsgraph).data
            if base is None or base.as_pointer() != data_ptr:
                orig_ptr = original.as_pointer()
                mesh_key = f"{orig_ptr}_geo{data_ptr}_instance"
                self.own_geometry_keys.setdefault(orig_ptr, set()).add(mesh_key)
                return mesh_key
        return self._get_mesh_key(obj, use_instancing, is_viewport_render)

    def _drop_own_geometry(self, orig_ptr):
        """The instancer was evaluated again: data pointers of its instances can be
        reused for other meshes, so convert them again."""
        mesh_keys = self.own_geometry_keys.pop(orig_ptr, None)
        if not mesh_keys:
            return
        for mesh_key in mesh_keys:
            self.exported_meshes.pop(mesh_key, None)
        prefix = str(orig_ptr) + "_"
        for obj_key, exported_obj in self.exported_objects.items():
            if obj_key.startswith(prefix):
                exported_obj.outdated = True

    def _get_mesh_key(self, obj, use_instancing, is_viewport_render=True):
        # Important: we need the data of the original object, not the evaluated one.
        # The instancing state has to be part of the key because a non-instanced mesh
        # has its transformation baked-in and can't be used by other instances.
        modified = utils.has_deforming_modifiers(obj.original)
        source = (
            obj.original.data
            if (
                use_instancing
                and not (modified or obj.type == "META" or needs_own_shapes(obj))
            )
            else obj.original
        )
        key = utils.get_luxcore_name(source, is_viewport_render)
        if use_instancing:
            key += "_instance"
        return key

    def _convert_obj(
        self,
        exporter,
        dg_obj_instance,
        obj,
        depsgraph,
        luxcore_scene,
        scene_props,
        is_viewport_render,
        view_layer=None,
        engine=None,
    ):
        """Convert one DepsgraphObjectInstance amd keep track of it with self.exported_objects"""

        if obj.data is None:
            return None
        warn_about_subdivision_levels(obj)

        obj_key = utils.make_key_from_instance(dg_obj_instance)
        exported_stuff = None
        props = pyluxcore.Properties()

        if dg_obj_instance.show_self:
            if obj.type in MESH_OBJECTS:
                if obj.type == "CURVES" and not obj.data == None:
                    if obj.data.rna_type.name == "Hair Curves":
                        visible_to_cam = utils.visible_to_camera(
                            dg_obj_instance, is_viewport_render, view_layer
                        )
                        is_for_duplication = (
                            is_viewport_render or dg_obj_instance.is_instance
                        )
                        lux_shape = convert_hair_curves(
                            exporter,
                            depsgraph,
                            obj,
                            obj_key,
                            luxcore_scene,
                            is_for_duplication,
                        )
                        if lux_shape:
                            mat = obj.data.materials[0]
                            if mat:
                                node_tree = mat.luxcore.node_tree
                                if node_tree:
                                    lux_shape = define_shapes(
                                        lux_shape,
                                        node_tree,
                                        exporter,
                                        depsgraph,
                                        scene_props,
                                    )

                            self.exported_hair[obj_key] = lux_shape
                        if lux_shape:
                            lux_mat, mat_props, node_tree = export_material(
                                obj, 0, exporter, depsgraph, is_viewport_render,
                                memo=self._mat_memo,
                            )
                            scene_props.Set(mat_props)
                            set_hair_props(
                                scene_props,
                                lux_shape,
                                lux_shape,
                                lux_mat,
                                visible_to_cam,
                                is_for_duplication,
                                dg_obj_instance.matrix_world,
                                False,
                                utils.is_holdout(
                                    dg_obj_instance, is_viewport_render, view_layer
                                ),
                            )

                        # TODO handle case when exported_stuff is None
                        #  (we'll have to create a new ExportedObject just for the hair mesh)
                        if exported_stuff and lux_shape:
                            # Should always be the case because lights can't have particle systems
                            assert isinstance(exported_stuff, ExportedObject)
                            exported_stuff.parts.append(
                                ExportedPart(lux_shape, lux_shape, lux_mat)
                            )
                else:

                    exported_stuff = self._convert_mesh_obj(
                        exporter,
                        dg_obj_instance,
                        obj,
                        obj_key,
                        depsgraph,
                        luxcore_scene,
                        scene_props,
                        is_viewport_render,
                        view_layer,
                    )
                if exported_stuff:
                    # Bulk path: write the per-part object properties directly
                    # into scene_props (one C++ call) instead of building an
                    # intermediate Properties and merging it per object
                    exported_stuff.set_scene_props(scene_props)
                    props = None
            elif obj.type == "LIGHT":
                props, exported_stuff = light.convert_light(
                    exporter,
                    obj,
                    obj_key,
                    depsgraph,
                    luxcore_scene,
                    dg_obj_instance.matrix_world.copy(),
                    is_viewport_render,
                )
                if isinstance(exported_stuff, ExportedObject):
                    # An area light is a mesh. Keep its own visibility restrictions.
                    visible = exported_stuff.visible_to_camera and utils.visible_to_camera(
                        dg_obj_instance, is_viewport_render, view_layer
                    )
                    holdout = utils.is_holdout(dg_obj_instance, is_viewport_render, view_layer)
                    exported_stuff.visible_to_camera = visible
                    exported_stuff.holdout = holdout
                    exported_stuff.area_flags = self.camera_flags.get(obj.original.as_pointer())
                    prefix = "scene.objects." + exported_stuff.obj_names[0] + "."
                    props.Set(pyluxcore.Property(prefix + "camerainvisible", not visible))
                    props.Set(pyluxcore.Property(prefix + "holdout", holdout))

        # Convert hair
        for psys in obj.particle_systems:
            settings = psys.settings

            if (
                psys.particles
                and settings.type == "HAIR"
                and settings.render_type == "PATH"
            ):
                # Can't use the memory address of the psys as key because it changes
                # when the psys is updated (e.g. because some hair moves)
                is_for_duplication = (
                    is_viewport_render or dg_obj_instance.is_instance
                )
                psys_key = make_psys_key(obj, psys, is_for_duplication)
                lux_obj = make_hair_shape_name(obj_key, psys)
                visible_to_cam = utils.visible_to_camera(
                    dg_obj_instance, is_viewport_render, view_layer
                )
                mat_index = get_hair_material_index(psys)

                try:
                    lux_shape = self.exported_hair[psys_key]
                except KeyError:
                    lux_shape = convert_hair(
                        exporter,
                        obj,
                        obj_key,
                        psys,
                        depsgraph,
                        luxcore_scene,
                        scene_props,
                        is_viewport_render,
                        is_for_duplication,
                        dg_obj_instance.matrix_world,
                        visible_to_cam,
                        engine,
                    )
                    if lux_shape:
                        mat = get_material(obj, mat_index, depsgraph)
                        if mat:
                            node_tree = mat.luxcore.node_tree
                            if node_tree:
                                lux_shape = define_shapes(
                                    lux_shape,
                                    node_tree,
                                    exporter,
                                    depsgraph,
                                    scene_props,
                                )

                        self.exported_hair[psys_key] = lux_shape

                if lux_shape:
                    lux_mat, mat_props, node_tree = export_material(
                        obj, mat_index, exporter, depsgraph, is_viewport_render,
                        memo=self._mat_memo,
                    )
                    scene_props.Set(mat_props)
                    set_hair_props(
                        scene_props,
                        lux_obj,
                        lux_shape,
                        lux_mat,
                        visible_to_cam,
                        is_for_duplication,
                        dg_obj_instance.matrix_world,
                        settings.luxcore.hair.instancing == "enabled",
                        utils.is_holdout(
                            dg_obj_instance, is_viewport_render, view_layer
                        ),
                    )

                # TODO handle case when exported_stuff is None
                #  (we'll have to create a new ExportedObject just for the hair mesh)
                if exported_stuff and lux_shape:
                    # Should always be the case because lights can't have particle systems
                    assert isinstance(exported_stuff, ExportedObject)
                    exported_stuff.parts.append(
                        ExportedPart(lux_obj, lux_shape, lux_mat)
                    )

        if exported_stuff:
            if props is not None:
                scene_props.Set(props)
            self.exported_objects[obj_key] = exported_stuff

        return exported_stuff

    def _convert_mesh_obj(
        self,
        exporter,
        dg_obj_instance,
        obj,
        obj_key,
        depsgraph,
        luxcore_scene,
        scene_props,
        is_viewport_render,
        view_layer,
    ):
        transform = dg_obj_instance.matrix_world

        # Objects with displacement in the node tree are instanced to avoid discrepancies between viewport and final render.
        # Same for object-local texture mapping (box projection etc.): the transform must stay on the scene object.
        use_instancing = (
            is_viewport_render
            or dg_obj_instance.is_instance
            or utils.can_share_mesh(obj.original)
            or (
                exporter.motion_blur_enabled and obj.luxcore.enable_motion_blur
            )
            or uses_displacement(obj)
            or uses_object_local_mapping(obj)
        )

        mesh_key = self._get_instance_mesh_key(
            dg_obj_instance, obj, depsgraph, use_instancing, is_viewport_render
        )

        prefetched_meshes = getattr(self, "_prefetched_meshes", None)
        if prefetched_meshes is not None and obj_key in prefetched_meshes:
            # Mesh was converted in parallel by first_run's pre-pass
            exported_mesh = prefetched_meshes.pop(obj_key)
            self.exported_meshes[mesh_key] = exported_mesh
            loaded_from_cache = False
        elif use_instancing and mesh_key in self.exported_meshes:
            exported_mesh = self.exported_meshes[mesh_key]
            loaded_from_cache = True
        else:
            exported_mesh = mesh_converter.convert(
                obj,
                mesh_key,
                depsgraph,
                luxcore_scene,
                is_viewport_render,
                use_instancing,
                transform,
                exporter,
            )
            self.exported_meshes[mesh_key] = exported_mesh
            loaded_from_cache = False

        if exported_mesh:
            mat_names = []
            # Export the materials first, then define the shape chain(s).
            # All submeshes of the object are grouped in ONE LuxCore Shape
            # (named after the mesh key, see mesh_converter), so the chain
            # is defined ONCE per distinct node tree, sourced from that
            # object Shape; shape modifiers (displacement, merge, tessellate,
            # subdiv) then run once on the merged envelope and resplit per
            # submesh on the C++ side. Objects reference MESH names, so a
            # multi-submesh result is referenced as "<result>i<idx>"
            # (single submesh: "<result>").
            node_trees = []
            # Export each distinct material index only once (the memoized
            # export_material result is identical for repeated indices): one
            # scene_props.Set per unique material instead of one pybind call
            # per submesh part
            mat_index_memo = {}
            for mesh_def in exported_mesh.mesh_definitions:
                mat_index = mesh_def[1]
                entry = mat_index_memo.get(mat_index)
                if entry is None:
                    entry = export_material(
                        obj, mat_index, exporter, depsgraph, is_viewport_render,
                        memo=self._mat_memo,
                    )
                    scene_props.Set(entry[1])
                    mat_index_memo[mat_index] = entry
                mat_names.append(entry[0])
                node_trees.append(entry[2])

            grouped = not loaded_from_cache
            # Without any node tree the loop below only rewrites each
            # mesh_def in place with unchanged values: skip it entirely
            if grouped and any(nt is not None for nt in node_trees):
                multi_submesh = len(exported_mesh.mesh_definitions) > 1
                n_distinct = len({id(nt) for nt in node_trees if nt is not None})
                # id(node_tree) -> (input_name, result shape name)
                chain_results = {}
                for idx, mesh_def in enumerate(
                    exported_mesh.mesh_definitions
                ):
                    shape_name, mat_index = mesh_def[0], mesh_def[1]
                    slot = mesh_def[2] if len(mesh_def) > 2 else mat_index
                    node_tree = node_trees[idx]
                    shape = shape_name
                    if node_tree is not None:
                        key = id(node_tree)
                        if key not in chain_results:
                            warn_about_missing_uvs(obj, node_tree)
                            # Name the chain after the object Shape (the mesh
                            # key) when there is a single node tree, else after
                            # the first submesh using this tree (unique names)
                            input_name = (
                                str(mesh_key) if n_distinct == 1 else shape_name
                            )
                            chain_results[key] = (
                                input_name,
                                define_shapes(
                                    input_name, node_tree, exporter,
                                    depsgraph, scene_props
                                ),
                            )
                        input_name, result = chain_results[key]
                        if result != input_name:
                            # The chain defined new shapes: the result
                            # submeshes are named "<result>i<idx>" by the
                            # C++ side (or "<result>" for a single submesh)
                            shape = (
                                result
                                if not multi_submesh
                                else f"{result}i{idx}"
                            )
                        # else: no shape modifier was defined, keep the
                        # original submesh name
                    exported_mesh.mesh_definitions[idx] = [shape, mat_index, slot]
            # else (loaded_from_cache): the cached mesh_definitions already
            # hold the final shape names (instances reuse the same materials
            # as the original mesh), nothing to redefine

            obj_transform = transform.copy() if use_instancing else None
            obj_id = utils.make_object_id(dg_obj_instance)

            return ExportedObject(
                obj_key,
                exported_mesh.mesh_definitions,
                mat_names,
                obj_transform,
                utils.visible_to_camera(
                    dg_obj_instance, is_viewport_render, view_layer
                ),
                obj_id,
                display_name=obj.name,
                holdout=utils.is_holdout(
                    dg_obj_instance, is_viewport_render, view_layer
                ),
            )

    def diff(self, depsgraph):
        only_scene = len(depsgraph.updates) == 1 and isinstance(
            depsgraph.updates[0].id, bpy.types.Scene
        )
        self.rebuild_duplis = False
        self._next_camera_flags = None
        objects_changed = depsgraph.id_type_updated("OBJECT") and not only_scene
        if not objects_changed and not depsgraph.id_type_updated("SCENE"):
            return False

        flags = get_camera_flags(depsgraph.view_layer_eval, False)
        self.rebuild_duplis = any(
            flags.get(ptr) != self.camera_flags.get(ptr) for ptr in self.bulk_instancers
        )
        self._next_camera_flags = flags
        return objects_changed or flags != self.camera_flags

    def _get_unchanged_data(self, depsgraph):
        """
        Return the original meshes that were not edited in this update.
        Empty if the update is not caused by a material.
        If a mesh or a modifier is edited, Blender flags the geometry of the
        object and of its mesh. If a material is edited, it only flags the
        geometry of the object.
        """
        frame = depsgraph.scene.frame_current_final
        frame_changed = frame != self.last_frame
        self.last_frame = frame
        if frame_changed or not depsgraph.id_type_updated("MATERIAL"):
            return set()
        return {
            dg_update.id.original
            for dg_update in depsgraph.updates
            if isinstance(dg_update.id, bpy.types.Mesh)
            and not dg_update.is_updated_geometry
        }

    def _can_keep_mesh(self, obj, mesh_key, exporter, depsgraph, shape_memo):
        """
        True if the exported mesh does not depend on the materials of the object,
        neither before nor after the edit (no displacement, pointiness etc.)
        """
        exported_mesh = self.exported_meshes.get(mesh_key)
        if not exported_mesh or obj.particle_systems:
            return False

        # The names are different if a material added a shape
        own_name = re.compile(re.escape(mesh_key) + r"\d*(i\d+)?")
        if not all(
            own_name.fullmatch(mesh_def[0])
            for mesh_def in exported_mesh.mesh_definitions
        ):
            return False

        for slot in obj.material_slots:
            node_tree = slot.material and slot.material.original.luxcore.node_tree
            if not node_tree:
                continue
            key = node_tree.as_pointer()
            if key not in shape_memo:
                shape_memo[key] = define_shapes(
                    "", node_tree, exporter, depsgraph, pyluxcore.Properties()
                )
            if shape_memo[key]:
                return False
        return True

    def update(self, exporter, depsgraph, luxcore_scene, scene_props, context):
        is_viewport_render = bool(context)
        # Visibility changes can also request an update without a scene edit.
        self.camera_flags = self._next_camera_flags
        self._next_camera_flags = None
        if self.camera_flags is None:
            self.camera_flags = get_camera_flags(depsgraph.view_layer_eval, False)
        redefine_objs_with_these_mesh_keys = []
        # Always instance in viewport so we can move objects around
        use_instancing = True

        # Keys of light objects that were updated (moved or settings changed)
        # in this depsgraph evaluation, and keys of lights that were already
        # re-exported by the geometry update loop below.
        # Lights are only re-exported if they actually changed, because
        # re-exporting a light deletes and re-creates it in LuxCore, which can
        # be expensive (e.g. the Prague Sky Model dataset is loaded again).
        updated_light_ptrs = set()
        reexported_light_keys = set()
        self.reexported_light_keys = reexported_light_keys
        for dg_update in depsgraph.updates:
            if (isinstance(dg_update.id, bpy.types.Object)
                    and dg_update.id.type == "LIGHT"):
                updated_light_ptrs.add(utils.make_key(dg_update.id))

        if self.own_geometry_keys:
            for dg_update in depsgraph.updates:
                if dg_update.is_updated_geometry and isinstance(
                    dg_update.id, bpy.types.Object
                ):
                    self._drop_own_geometry(dg_update.id.original.as_pointer())

        # Editing a material also flags the geometry of all objects that use it
        unchanged_data = self._get_unchanged_data(depsgraph)
        shape_memo = {}
        updated_materials = set()

        # Geometry updates (mesh edit, modifier edit etc.)
        if depsgraph.id_type_updated("OBJECT"):
            for dg_update in depsgraph.updates:
                if dg_update.is_updated_geometry and isinstance(
                    dg_update.id, bpy.types.Object
                ):
                    obj = dg_update.id
                    if not utils.is_obj_visible(
                        obj
                    ) or not obj.visible_in_viewport_get(context.space_data):
                        continue

                    if obj.type in MESH_OBJECTS:
                        if obj.type == "CURVES" and not obj.data == None:
                            if obj.data.rna_type.name == "Hair Curves":
                                obj_key = utils.make_key(obj)
                                # Not in the dict if it was hidden before
                                self.exported_hair.pop(obj_key, None)
                        else:
                            mesh_key = self._get_mesh_key(obj, use_instancing)

                            if (
                                unchanged_data
                                and obj.original.data in unchanged_data
                                and self._can_keep_mesh(
                                    obj, mesh_key, exporter, depsgraph, shape_memo
                                )
                            ):
                                # Blender does not always report the edited
                                # material, so update all materials of the object
                                for mat_index in range(len(obj.material_slots)):
                                    mat_name, mat_props, _ = export_material(
                                        obj,
                                        mat_index,
                                        exporter,
                                        depsgraph,
                                        is_viewport_render,
                                        memo=self._mat_memo,
                                    )
                                    if mat_name not in updated_materials:
                                        updated_materials.add(mat_name)
                                        scene_props.Set(mat_props)
                                continue

                            # if mesh_key not in self.exported_meshes:
                            # TODO this can happen if a deforming modifier is added
                            #  to an already-exported object. how to handle this case?

                            transform = None  # In viewport render, everything is instanced
                            exported_mesh = mesh_converter.convert(
                                obj,
                                mesh_key,
                                depsgraph,
                                luxcore_scene,
                                is_viewport_render,
                                use_instancing,
                                transform,
                            )

                            if exported_mesh:
                                for i in range(
                                    len(exported_mesh.mesh_definitions)
                                ):
                                    mesh_def = exported_mesh.mesh_definitions[i]
                                    shape, mat_index = mesh_def[0], mesh_def[1]
                                    slot = mesh_def[2] if len(mesh_def) > 2 else mat_index
                                    mat = get_material(
                                        obj, mat_index, depsgraph
                                    )

                                    if mat:
                                        node_tree = mat.luxcore.node_tree
                                        if node_tree:
                                            result = define_shapes(
                                                shape,
                                                node_tree,
                                                exporter,
                                                depsgraph,
                                                scene_props,
                                            )
                                            # The chain is sourced from the
                                            # object Shape (all submeshes
                                            # grouped): result submeshes are
                                            # named "<result>i<i>" by the
                                            # C++ side
                                            if result != shape:
                                                n_defs = len(
                                                    exported_mesh.mesh_definitions
                                                )
                                                shape = (
                                                    result
                                                    if n_defs == 1
                                                    else f"{result}i{i}"
                                                )

                                    exported_mesh.mesh_definitions[i] = (
                                        shape,
                                        mat_index,
                                        slot,
                                    )

                            self.exported_meshes[mesh_key] = exported_mesh

                            # We arrive here not only when the mesh is edited, but also when the material
                            # of the object is changed in Blender. In this case we have to re-define all
                            # objects using this mesh (just the properties, the mesh is not re-exported).
                            redefine_objs_with_these_mesh_keys.append(mesh_key)

                        # Re-export hair systems of objects with updated geometry
                        for psys in obj.particle_systems:
                            settings = psys.settings

                            if (
                                psys.particles
                                and settings.type == "HAIR"
                                and settings.render_type == "PATH"
                            ):
                                # Can't use the memory address of the psys as key because it changes
                                # when the psys is updated (e.g. because some hair moves)
                                psys_key = make_psys_key(obj, psys, True)
                                del self.exported_hair[psys_key]
                    elif obj.type == "LIGHT" and obj.data.type != "AREA":
                        # Area lights need the instance and layer in the loop below.
                        obj_key = utils.make_key(obj)
                        props, exported_stuff = light.convert_light(
                            exporter,
                            obj,
                            obj_key,
                            depsgraph,
                            luxcore_scene,
                            obj.matrix_world.copy(),
                            is_viewport_render,
                        )
                        if exported_stuff:
                            self.exported_objects[obj_key] = exported_stuff
                            scene_props.Set(props)
                        reexported_light_keys.add(obj_key)

        # TODO maybe not loop over all instances, instead only loop over updated
        #  objects and check if they have a particle system that needs to be updated?
        #  Would be better for performance with many particles, however I'm not sure
        #  we can find all instances corresponding to one particle system?

        # Currently, every update that doesn't require a mesh re-export happens here
        for dg_obj_instance in depsgraph.object_instances:
            if not supports_live_transform(dg_obj_instance.particle_system):
                continue

            obj = dg_obj_instance.object
            if not utils.is_instance_visible(dg_obj_instance, obj, context):
                continue

            obj_key = utils.make_key_from_instance(dg_obj_instance)
            mesh_key = self._get_instance_mesh_key(
                dg_obj_instance, obj, depsgraph, use_instancing, is_viewport_render
            )

            old_obj = self.exported_objects.get(obj_key)
            outdated = getattr(old_obj, "outdated", False)
            if (
                old_obj is not None and obj.type != "LIGHT" and not outdated
            ) and not mesh_key in redefine_objs_with_these_mesh_keys:
                exported_obj = self.exported_objects[obj_key]
                updated = False

                if exported_obj.transform != dg_obj_instance.matrix_world:
                    exported_obj.transform = (
                        dg_obj_instance.matrix_world.copy()
                    )
                    updated = True

                obj_id = utils.make_object_id(dg_obj_instance)
                if exported_obj.obj_id != obj_id:
                    exported_obj.obj_id = obj_id
                    updated = True

                if exported_obj.visible_to_camera != utils.visible_to_camera(
                    dg_obj_instance, is_viewport_render
                ):
                    exported_obj.visible_to_camera = utils.visible_to_camera(
                        dg_obj_instance, is_viewport_render
                    )
                    updated = True

                holdout = utils.is_holdout(dg_obj_instance, is_viewport_render)
                if exported_obj.holdout != holdout:
                    exported_obj.holdout = holdout
                    updated = True

                if updated:
                    scene_props.Set(exported_obj.get_props())
            elif obj.type == "LIGHT" and not dg_obj_instance.is_instance and (
                    obj_key in reexported_light_keys
                    or (obj_key in self.exported_objects
                        and utils.make_key(dg_obj_instance.object) not in updated_light_ptrs
                        and (obj.data.type != "AREA" or
                             getattr(old_obj, "area_flags", None) ==
                             self.camera_flags.get(obj.original.as_pointer())))):
                # Already exported light that was not updated, nothing to do.
                # (Instanced lights are always re-exported because we can not
                # tell if their emitter moved)
                continue
            else:
                # Object is new and not in LuxCore yet, or it is a light, do a full export
                replaced = old_obj is not None and obj.type != "LIGHT"
                if replaced:
                    self.exported_objects.pop(obj_key)
                self._convert_obj(
                    exporter,
                    dg_obj_instance,
                    obj,
                    depsgraph,
                    luxcore_scene,
                    scene_props,
                    is_viewport_render,
                )
                if replaced:
                    # Parts with the same name are overwritten. Only delete the
                    # parts that the new geometry does not have (DeleteObject()
                    # is slow with many instances)
                    new_obj = self.exported_objects.get(obj_key)
                    new_names = {part.lux_obj for part in new_obj.parts} if new_obj else set()
                    for part in old_obj.parts:
                        if part.lux_obj not in new_names:
                            luxcore_scene.DeleteObject(part.lux_obj)

        # self._debug_info()
