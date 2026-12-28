from time import time

_needs_reload = "bpy" in locals()

import bpy
import pyluxcore
from .. import utils
from ..utils import render as utils_render
from ..utils import compatibility as utils_compatibility
from ..utils.errorlog import LuxCoreErrorLog
from ..utils.log import log
from . import (
    caches,
    camera,
    config,
    imagepipeline,
    light,
    material,
    motion_blur,
    hair,
    halt,
    world,
    mesh_converter,
)
from .light import WORLD_BACKGROUND_LIGHT_NAME
from .caches.object_cache import supports_live_transform
from .image import ImageExporter

if _needs_reload:
    import importlib

    modules = (
        caches,
        camera,
        config,
        imagepipeline,
        light,
        material,
        motion_blur,
        hair,
        halt,
        world,
        utils,
        mesh_converter,
    )
    for module in modules:
        importlib.reload(module)


class Change:
    NONE = 0

    CONFIG = 1 << 0
    CAMERA = 1 << 1
    OBJECT = 1 << 2
    MATERIAL = 1 << 3
    VISIBILITY = 1 << 4
    WORLD = 1 << 5
    IMAGEPIPELINE = 1 << 6
    HALT = 1 << 7
    REBUILD_DUPLIS = 1 << 8

    REQUIRES_SCENE_EDIT = CAMERA | OBJECT | MATERIAL | VISIBILITY | WORLD
    REQUIRES_VIEW_UPDATE = CONFIG | REBUILD_DUPLIS
    REQUIRES_SESSION_PARSE = IMAGEPIPELINE | HALT

    @staticmethod
    def to_string(changes):
        s = ""
        members = [
            attr
            for attr in dir(Change)
            if not callable(getattr(Change, attr))
            and not attr.startswith("__")
        ]
        for changetype in members:
            if changes & getattr(Change, changetype):
                if s:
                    s += " | "
                s += changetype

        return s if changes else "NONE"


class Exporter(object):
    def __init__(self, stats=None):
        self.scene = None  # TODO I would like to remove this, the evaluated scene is temporary
        self.stats = stats

        self.config_cache = caches.StringCache()
        self.camera_cache = caches.CameraCache()
        # self.object_cache = caches.ObjectCache()
        self.object_cache2 = caches.ObjectCache2()
        self.material_cache = caches.MaterialCache()
        self.visibility_cache = caches.VisibilityCache()
        self.world_cache = caches.WorldCache()
        self.imagepipeline_cache = caches.StringCache()
        self.halt_cache = caches.StringCache()
        self.motion_blur_enabled = False

        # Viewport only: the exported LuxCore scene. Kept so that a new session
        # can be created on it, see restart_session()
        self.luxcore_scene = None
        self.image_resize_policy = None
        self.legacy = False
        # True if the LuxCore scene has a default world volume
        self.has_world_volume = False

        # A dictionary with the following mapping:
        # {node_key: luxcore_name}
        # Most of the time node_key == luxcore_name, but some nodes have to insert
        # implicit textures n front of themselves which changes their luxcore_name.
        # Avoids re-exporting the same node multiple times.
        # TODO: currently the node cache has to be cleared when an output node starts
        # to export, because we don't have one global properties object.
        self.node_cache = {}

        # If a light/material uses a lightgroup, the id is stored here during export
        self.lightgroup_cache = set()

    def create_session(
        self, depsgraph, context=None, engine=None, view_layer=None
    ):
        # Notes:
        # In final render, context is None

        if view_layer is None:
            # The viewport path passes context but not view_layer
            view_layer = (
                context.view_layer if context is not None else bpy.context.view_layer
            )

        print("[Exporter] Creating session")
        start = time()
        # TODO 2.8 I'm not too happy about this, we shouldn't keep any
        # reference to temporary data, even if only for a while
        self.scene = depsgraph.scene_eval
        scene = self.scene
        stats = self.stats
        if stats:
            stats.reset()

        # We have to run the compatibility code before export because it could
        # be that the user has linked/appended assets with node trees from
        # previous versions of the addon since opening the .blend file.
        utils_compatibility.run()

        # Unpack all packed images to temp files in parallel, up front:
        # the per-texture exports below then only hit the cache
        ImageExporter.unpack_packed_images(bpy.data.images)

        # Scene
        image_resize_policy_props = (
            scene.luxcore.config.image_resize_policy.convert()
        )
        luxcore_scene = pyluxcore.Scene(
            pyluxcore.Properties(), image_resize_policy_props
        )
        scene_props = pyluxcore.Properties()

        # Compatibility options (have to be parsed before defining any mesh)
        legacy = scene.luxcore.config.legacy
        luxcore_scene.Parse(
            utils.luxutils.create_props(
                "scene.compatibility.", {"legacynegativescale": legacy}
            )
        )

        # Camera (needs to be parsed first because it is needed for hair
        # tesselation)
        self.camera_cache.diff(
            self, scene, depsgraph, context
        )  # Init camera cache
        # The early camera Parse is only needed when hair curves are present
        # (strands tessellation reads the camera while shapes are parsed).
        # Without hair, fold the camera props into the single full Parse
        # below instead of parsing the scene twice.
        # Hair can also come from HAIR particle systems on mesh objects
        # (the strands tessellation needs the camera parsed first in that
        # case too)
        has_hair = any(
            (
                obj.type == "CURVES"
                and obj.data is not None
                and obj.data.rna_type.name == "Hair Curves"
            )
            or any(
                ps.settings.type == "HAIR"
                and ps.settings.render_type == "PATH"
                for ps in obj.particle_systems
            )
            for obj in view_layer.objects
        )
        if has_hair:
            luxcore_scene.Parse(self.camera_cache.props)
        else:
            scene_props.Set(self.camera_cache.props)

        if utils.is_valid_camera(scene.camera):
            blur_settings = scene.camera.data.luxcore.motion_blur
            # Don't export camera blur in viewport
            camera_blur = blur_settings.camera_blur and not context
            self.motion_blur_enabled = (
                blur_settings.enable
                and (blur_settings.object_blur or camera_blur)
                and (blur_settings.shutter > 0)
            )

        # Objects and lights
        is_viewport_render = context is not None
        instances = self.object_cache2.first_run(
            self,
            depsgraph,
            view_layer,
            engine,
            luxcore_scene,
            scene_props,
            context,
        )
        if instances is None:
            # Export was cancelled by user
            return None

        if is_viewport_render:
            self.visibility_cache.init(depsgraph, context)

        # Motion blur
        # Motion blur seems not to work in viewport render, i.e. matrix_world
        # is the same on every frame
        if not context and utils.is_valid_camera(scene.camera):
            if self.motion_blur_enabled:
                motion_blur_props, cam_moving = motion_blur.convert(
                    context,
                    engine,
                    scene,
                    depsgraph,
                    self.object_cache2.exported_objects,
                )

                if cam_moving:
                    # Re-export the camera with motion blur enabled
                    # (This is fast and we only have to step through the scene once in total, not twice)
                    camera_props = camera.convert(
                        self, scene, depsgraph, context, cam_moving
                    )
                    motion_blur_props.Set(camera_props)

                scene_props.Set(motion_blur_props)

        # World
        world_props = world.convert(self, depsgraph, scene, is_viewport_render)
        scene_props.Set(world_props)
        # Inititalize the world_cache
        self.world_cache.world_name = scene.world.name_full if scene.world else None

        if (
            scene.luxcore.debug.enabled
            and scene.luxcore.debug.print_properties
        ):
            print("-" * 50)
            print("DEBUG: Scene Properties:\n")
            print(
                "(Note: does not contain dupli props, only the props of the base object)\n"
            )
            print(scene_props)
            print("-" * 50)
        t = time()
        luxcore_scene.Parse(scene_props)
        log(f"Scene.Parse finished in {time() - t:.3f}s")
        # We can only duplicate the instances *after* the scene_props were
        # parsed so the base objects are available for luxcore_scene
        t = time()
        self.object_cache2.duplicate_instances(instances, luxcore_scene, stats, engine)
        log(f"Instance duplication finished in {time() - t:.3f}s")
        # The instances dict can be quite large, delete explicitely (TODO maybe
        # even call gc.collect()?)
        del instances

        # Regularly check if we should abort the export (important in heavy scenes)
        if engine and engine.test_break():
            return None

        # Convert config at last because all lightgroups and passes have to be
        # already defined
        config_props = self._convert_config(scene, context, engine)

        light_count = luxcore_scene.GetLightCount()
        if light_count > 1000:
            msg = (
                f"The scene contains a lot of light sources ({light_count}), "
                "performance might suffer "
                f"(each triangle of a meshlight counts as a separate light)"
            )
            LuxCoreErrorLog.add_warning(msg)
        if stats:
            stats.light_count.value = light_count

        # Create the renderconfig
        if (
            scene.luxcore.debug.enabled
            and scene.luxcore.debug.print_properties
        ):
            print("-" * 50)
            print("DEBUG: Config Properties:\n")
            print(config_props)
            print("-" * 50)
        renderconfig = pyluxcore.RenderConfig(config_props, luxcore_scene)

        # Regularly check if we should abort the export (important in heavy
        # scenes)
        if engine and engine.test_break():
            return None

        export_time = time() - start
        print("Export took %.1f s" % export_time)
        if stats:
            stats.export_time.value = export_time
            self._init_stats(stats, config_props, scene)

        # Pre-compile CUDA or OpenCL kernels for viewport and final.
        renderengine_type = config_props.Get("renderengine.type").GetString()
        if (
            renderengine_type.endswith("OCL")
            and not renderconfig.HasCachedKernels()
        ):
            if engine:
                gpu_backend = utils.get_addon_preferences(
                    bpy.context
                ).gpu_backend
                message = (
                    f"Compiling {gpu_backend} kernels (just once, "
                    "usually takes 15-30 minutes)"
                )
                engine.report({"INFO"}, message)
                engine.update_stats(message, "")

            # Copy config props so we can pass scene.epsilon.min,
            # scene.epsilon.max and opencl.devices.select to the kernel
            config_props_copy = pyluxcore.Properties(config_props)
            engines = ["PATHOCL", "RTPATHOCL"]
            if renderengine_type == "TILEPATHOCL":
                # Only pre-compile for tiled path if requested, since it's
                # rarely used
                engines.append("TILEPATHOCL")
            config_props_copy.Set(
                pyluxcore.Property(
                    "kernelcachefill.renderengine.types", engines
                )
            )
            pyluxcore.KernelCacheFill(config_props_copy)

        # Inform about pre-computations that can take a long time to complete,
        # like caches
        if engine:
            message = "Creating RenderSession"

            # Caches are never used in viewport render
            if not is_viewport_render:
                # The second argument of Get() is used as fallback if the
                # property is not set
                cache_indirect = config_props.Get(
                    "path.photongi.indirect.enabled", [False]
                ).GetBool()
                cache_caustics = config_props.Get(
                    "path.photongi.caustic.enabled", [False]
                ).GetBool()
                cache_envlight = scene.luxcore.config.envlight_cache.enabled
                cache_dls = (
                    config_props.Get("lightstrategy.type", [""]).GetString()
                    == "DLS_CACHE"
                )

                if stats:
                    stats.cache_indirect.value = cache_indirect
                    stats.cache_caustics.value = cache_caustics
                    stats.cache_envlight.value = cache_envlight
                    stats.cache_dls.value = cache_dls

                cache_state = {
                    "Indirect Light": cache_indirect,
                    "Caustics": cache_caustics,
                    "Env. Light": cache_envlight,
                    "DLSC": cache_dls,
                }
                enabled_caches = [
                    key for key, value in cache_state.items() if value
                ]

                if any(enabled_caches):
                    message += (
                        ", computing caches ("
                        + ", ".join(enabled_caches)
                        + ")"
                    )

            message += " ..."
            engine.update_stats(
                "Export Finished (%.1f s)" % export_time, message
            )

        # Report the packed images that were skipped because already exported
        ImageExporter.print_skipped_summary()

        if is_viewport_render:
            self.luxcore_scene = luxcore_scene
            self.image_resize_policy = str(image_resize_policy_props)
            self.legacy = legacy

        # Do not hold reference to temporary data
        self.scene = None
        return pyluxcore.RenderSession(renderconfig)

    def _convert_config(self, scene, context, engine=None):
        """
        Convert all properties needed to create a RenderConfig (config,
        imagepipeline, halt conditions) and initialize their caches.
        """
        config_props = config.convert(self, scene, context, engine)
        if str(config_props) == "":
            # Config props are empty: there was a critical error in config
            # export, we can't render
            raise Exception("Errors in config, check error log")

        # Init config cache (convert to string here because config_props gets
        # changed below)
        self.config_cache.diff(str(config_props))

        # Imagepipeline
        imagepipeline_props = imagepipeline.convert(scene, context)
        self.imagepipeline_cache.diff(
            imagepipeline_props
        )  # Init imagepipeline cache
        # Add imagepipeline to config props
        config_props.Set(imagepipeline_props)

        # Halt conditions
        halt_props = halt.convert(scene)
        self.halt_cache.diff(halt_props)
        config_props.Set(halt_props)

        return config_props

    def is_world_volume_removed(self, depsgraph):
        """
        LuxCore can't unset the default world volume of a scene, so a full export
        is necessary if this returns True.
        """
        world = depsgraph.scene_eval.world
        return self.has_world_volume and not (world and world.luxcore.volume)

    def update_kept_scene(self, depsgraph, context, changes):
        """
        Viewport only: apply scene edits to the exported LuxCore scene while no
        session is running. Needed even if only a render setting was edited:
        Blender then also reports all objects that depend on the scene, e.g.
        through a driver.

        Returns False if a full export is necessary.
        """
        if changes & Change.REBUILD_DUPLIS:
            return False
        if self.luxcore_scene is None or self.is_world_volume_removed(depsgraph):
            return False
        if not changes & Change.REQUIRES_SCENE_EDIT:
            return True

        self.scene = depsgraph.scene_eval
        self.node_cache.clear()
        try:
            props = self._update_scene(
                depsgraph, context, changes, self.luxcore_scene
            )
            self.luxcore_scene.Parse(props)
            return True
        except Exception as error:
            print("[Exporter] Could not update the kept scene:", error)
            return False
        finally:
            # Do not hold reference to temporary data
            self.scene = None

    def restart_session(self, depsgraph, context):
        """
        Viewport only: create a new session with the current film size and
        render settings on the already exported LuxCore scene. The old session
        has to be stopped before.

        A new RenderConfig is created every time, because parsing the new
        properties into the old one leaks memory (see issue #577).

        Returns None if a full export is necessary.
        """
        scene = depsgraph.scene_eval
        policy_props = scene.luxcore.config.image_resize_policy.convert()
        if str(policy_props) != self.image_resize_policy:
            # Only evaluated when the images are loaded
            return None
        if scene.luxcore.config.legacy != self.legacy:
            # Only evaluated when the meshes are defined
            return None

        self.scene = scene
        self.node_cache.clear()

        try:
            # The screen window of the camera depends on the film size
            self.camera_cache.diff(self, scene, depsgraph, context)
            self.luxcore_scene.Parse(self.camera_cache.props)

            config_props = self._convert_config(scene, context)
            renderconfig = pyluxcore.RenderConfig(
                config_props, self.luxcore_scene
            )

            engine_type = config_props.Get("renderengine.type").GetString()
            if (
                engine_type.endswith("OCL")
                and not renderconfig.HasCachedKernels()
            ):
                # create_session() compiles the kernels and informs the user
                return None

            return pyluxcore.RenderSession(renderconfig)
        finally:
            # Do not hold reference to temporary data
            self.scene = None

    def get_viewport_changes(self, depsgraph, context=None):
        self.scene = depsgraph.scene_eval
        changes = Change.NONE

        config_props = config.convert(self, self.scene, context)
        if self.config_cache.diff(config_props):
            changes |= Change.CONFIG

        if self.camera_cache.diff(self, self.scene, depsgraph, context):
            changes |= Change.CAMERA

        # Do not hold reference to temporary data
        self.scene = None
        return changes

    def get_changes(self, depsgraph, context=None, changes=None):
        self.scene = depsgraph.scene_eval
        final = context is None

        # Particle system counts might have changed
        supports_live_transform.cache_clear()

        if not final:
            if changes is None:
                changes = self.get_viewport_changes(depsgraph, context)

            if self.object_cache2.diff(depsgraph):
                changes |= Change.OBJECT
                if self.object_cache2.rebuild_duplis:
                    changes |= Change.REBUILD_DUPLIS

            if self.material_cache.diff(depsgraph):
                changes |= Change.MATERIAL
                # Materials changed: drop the per-material export memo
                self.object_cache2._mat_memo.clear()

            if self.visibility_cache.diff(depsgraph, context):
                changes |= Change.VISIBILITY

                if self.visibility_cache.has_new_objects:
                    changes |= Change.OBJECT

            if self.world_cache.diff(depsgraph):
                changes |= Change.WORLD

        if changes is None:
            changes = Change.NONE

        # Relevant during final render
        imagepipeline_props = imagepipeline.convert(depsgraph.scene, context)
        if self.imagepipeline_cache.diff(imagepipeline_props):
            changes |= Change.IMAGEPIPELINE

        if final:
            # Halt conditions are only used during final render
            halt_props = halt.convert(depsgraph.scene)
            if self.halt_cache.diff(halt_props):
                changes |= Change.HALT

        # Do not hold reference to temporary data
        self.scene = None
        return changes

    def update(self, depsgraph, context, session, changes):
        self.scene = depsgraph.scene_eval
        print("[Exporter] Update because of:", Change.to_string(changes))
        # Invalidate node cache
        self.node_cache.clear()

        if changes & Change.CONFIG:
            # We already converted the new config settings during
            # get_changes(), re-use them
            session = self._update_config(session, self.config_cache.props)

        if changes & Change.REQUIRES_SCENE_EDIT:
            luxcore_scene = session.GetRenderConfig().GetScene()
            session.BeginSceneEdit()

            try:
                props = self._update_scene(
                    depsgraph, context, changes, luxcore_scene
                )
                luxcore_scene.Parse(props)
            except Exception as error:
                LuxCoreErrorLog.add_error(error)
                import traceback

                traceback.print_exc()

            try:
                session.EndSceneEdit()
            except RuntimeError as error:
                import traceback

                traceback.print_exc()
                LuxCoreErrorLog.add_error(error)
                print("Fatal error, stopping session.")
                session.Stop()  # TODO not sure if this works
                raise

            if session.IsInPause():
                session.Resume()

        if changes & Change.REQUIRES_SESSION_PARSE:
            self.update_session(changes, session)

        # Do not hold reference to temporary data
        self.scene = None

        # We have to return and re-assign the session in the RenderEngine,
        # because it might have been replaced in _update_config()
        return session

    def update_session(self, changes, session):
        if changes & Change.IMAGEPIPELINE:
            session.Parse(self.imagepipeline_cache.props)
        if changes & Change.HALT:
            session.Parse(self.halt_cache.props)

    def _update_config(self, session, config_props):
        # Note: Currently not used, see the comment on force_session_restart() in engine/viewport.py
        raise NotImplementedError(
            "_update_config() currently not supported due to memory leak "
            "(see https://github.com/LuxCoreRender/BlendLuxCore/issues/577)"
        )
        # renderconfig = session.GetRenderConfig()
        # session.Stop()
        #
        # renderconfig.Parse(config_props)
        # session = pyluxcore.RenderSession(renderconfig)
        # session.Start()
        # return session

    def _update_scene(self, depsgraph, context, changes, luxcore_scene):
        props = pyluxcore.Properties()

        if changes & Change.CAMERA:
            # We already converted the new camera settings during
            # get_changes(), re-use them
            props.Set(self.camera_cache.props)

        if changes & Change.OBJECT:
            self.object_cache2.update(
                self, depsgraph, luxcore_scene, props, context
            )

        if changes & Change.MATERIAL:
            self.material_cache.update(self, depsgraph, context, props)

        if changes & Change.VISIBILITY:
            for key in self.visibility_cache.objects_to_remove:
                print("Removing object with key", key)

                try:
                    exported_obj = self.object_cache2.exported_objects.pop(key)
                    exported_obj.delete(luxcore_scene)
                except KeyError:
                    # This is ok, not every exportable object is added to exported_objects.
                    # Hair curves are only in exported_hair, their LuxCore object
                    # has the name of the shape.
                    lux_hair = self.object_cache2.exported_hair.pop(key, None)
                    if lux_hair:
                        luxcore_scene.DeleteObject(lux_hair)

            if self.visibility_cache.objects_to_remove:
                # luxcore_scene.RemoveUnusedMeshes()  # TODO for some reason this deletes even some meshes that are still in use
                luxcore_scene.RemoveUnusedMaterials()
                luxcore_scene.RemoveUnusedTextures()
                luxcore_scene.RemoveUnusedImageMaps()

        if changes & Change.WORLD:
            if (
                not context.scene.world
                or context.scene.world.luxcore.light == "none"
            ):
                luxcore_scene.DeleteLight(WORLD_BACKGROUND_LIGHT_NAME)

            world_props = world.convert(
                self, depsgraph, context.scene, is_viewport_render=True
            )
            props.Set(world_props)

            # The attached sun of a Prague Sky world is exported as a sun3
            # light whose parameters (atmosphere) depend on the world.
            # Re-export it so it stays in sync when the world changes.
            self._reexport_sky3_sun(depsgraph, luxcore_scene, props, context.scene)

        return props

    def _reexport_sky3_sun(self, depsgraph, luxcore_scene, scene_props, scene):
        """
        Re-export the sun lamps of a Prague Sky world when the world changes
        (e.g. visibility, altitude, groundalbedo are edited) so their sun3
        lights pick up the new atmosphere parameters.
        """
        world = scene.world
        if (not world or world.luxcore.use_cycles_settings
                or world.luxcore.light != "sky3"):
            return

        # Collect the sun lamps whose export depends on the world settings:
        # the attached sun and all explicit Prague Sun (sun3) lamps
        suns = set()
        attached = world.luxcore.sun
        if (attached and attached.type == "LIGHT" and attached.data
                and attached.data.luxcore.light_type in ("sun", "sun3")):
            suns.add(attached)
        for obj in scene.objects:
            if (obj.type == "LIGHT" and obj.data and obj.data.type == "SUN"
                    and obj.data.luxcore.light_type == "sun3"):
                suns.add(obj)

        for sun in suns:
            obj_key = utils.make_key(sun)
            if obj_key not in self.object_cache2.exported_objects:
                # Not exported (e.g. hidden in this view layer), nothing to do
                continue
            if obj_key in self.object_cache2.reexported_light_keys:
                # Already re-exported during this update pass, e.g. because
                # the sun object itself was updated
                continue

            light_props, exported_light = light.convert_light(
                self, sun, obj_key, depsgraph, luxcore_scene,
                sun.matrix_world.copy(), True)
            if exported_light:
                self.object_cache2.exported_objects[obj_key] = exported_light
                scene_props.Set(light_props)

    def _init_stats(self, stats, config_props, scene):
        render_engine = config_props.Get("renderengine.type").GetString()
        stats.render_engine.value = utils_render.engine_to_str(render_engine)
        sampler = config_props.Get("sampler.type").GetString()
        stats.sampler.value = utils_render.sampler_to_str(sampler)

        config_settings = scene.luxcore.config
        path_settings = config_settings.path

        if render_engine == "BIDIRCPU":
            path_depths = (
                config_settings.bidir_path_maxdepth,
                config_settings.bidir_light_maxdepth,
            )
        else:
            path_depths = (
                path_settings.depth_total,
                path_settings.depth_diffuse,
                path_settings.depth_glossy,
                path_settings.depth_specular,
            )
        stats.path_depths.value = path_depths

        if path_settings.use_clamping:
            stats.clamping.value = path_settings.clamping
        else:
            stats.clamping.value = 0

        stats.use_hybridbackforward.value = (
            config_props.Get(
                "path.hybridbackforward.enable", [False]
            ).GetBool()
            and render_engine != "BIDIRCPU"
        )
