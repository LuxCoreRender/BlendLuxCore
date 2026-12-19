from ... import utils

class ExportedPart:
    def __init__(self, lux_obj, lux_shape, lux_mat):
        self.lux_obj = lux_obj
        self.lux_shape = lux_shape
        self.lux_mat = lux_mat


class ExportedMesh:
    def __init__(self, mesh_definitions):
        self.mesh_definitions = mesh_definitions


class ExportedData:
    def delete(self, luxcore_scene):
        raise NotImplementedError()


class ExportedObject(ExportedData):
    def __init__(self, lux_name_base, mesh_definitions, mat_names, transform, visible_to_camera, obj_id=-1, display_name=None, holdout=False):
        self.transform = transform
        # User-facing name (plain Blender object name); part names derive from
        # lux_name_base and contain internal details (pointers, part indices)
        # that must never be shown in the UI
        self.display_name = display_name if display_name is not None else lux_name_base
        self.parts = []
        self.visible_to_camera = visible_to_camera
        self.holdout = holdout
        self.obj_id = obj_id
        # Viewport: the geometry changed, has to be converted again
        self.outdated = False

        # Note: a mesh can be exported as several submeshes (UV islands) that
        # share the same material, so the part index is needed to make the
        # object name unique (the material index alone would collide).
        # Parts that end up with the same shape AND material (e.g. all
        # submeshes of an object whose shape tree subdivides the shared
        # envelope) are redundant and merged into a single part.
        seen_parts = set()
        # Parallel name lists (same order as self.parts): used by the bulk
        # Properties.SetObjects C++ call in set_scene_props(), avoiding a
        # per-part Python loop when the object has hundreds of thousands of
        # submesh parts
        self.obj_names = []
        self.shape_names = []
        self.mat_names = []
        for i, (mesh_def, mat_name) in enumerate(zip(mesh_definitions, mat_names)):
            shape_name, mat_index = mesh_def[0], mesh_def[1]
            if (shape_name, mat_name) in seen_parts:
                continue
            seen_parts.add((shape_name, mat_name))
            obj_name = lux_name_base + str(mat_index) + "_" + str(i)

            self.parts.append(ExportedPart(obj_name, shape_name, mat_name))
            self.obj_names.append(obj_name)
            self.shape_names.append(shape_name)
            self.mat_names.append(mat_name)

    def set_scene_props(self, scene_props):
        """Write this object's per-part properties into scene_props.

        Uses the bulk Properties.SetObjects C++ call when available (one
        locked pass for all parts, the transform converted only once);
        falls back to get_props()+Set() on older pyluxcore builds.
        """
        set_objects = getattr(scene_props, "SetObjects", None)
        if set_objects is not None:
            ids = [self.obj_id] * len(self.obj_names) if self.obj_id != -1 else []
            transformation = (
                utils.luxutils.matrix_to_list(self.transform)
                if self.transform is not None
                else []
            )
            set_objects(
                "scene.objects.",
                self.obj_names,
                self.shape_names,
                self.mat_names,
                not self.visible_to_camera,
                ids,
                transformation,
            )
            if self.holdout:
                # Rarely used, so it is not part of SetObjects
                scene_props.SetAll(
                    {f"scene.objects.{name}.holdout": True for name in self.obj_names}
                )
        else:
            scene_props.Set(self.get_props())

    def get_props(self):
        prefix = "scene.objects."
        definitions = {}

        for part in self.parts:
            definitions[part.lux_obj + ".shape"] = part.lux_shape
            definitions[part.lux_obj + ".material"] = part.lux_mat
            definitions[part.lux_obj + ".camerainvisible"] = not self.visible_to_camera
            definitions[part.lux_obj + ".holdout"] = self.holdout
            if self.obj_id != -1:
                definitions[part.lux_obj + ".id"] = self.obj_id

            if self.transform:
                definitions[part.lux_obj + ".transformation"] = utils.luxutils.matrix_to_list(self.transform)

        return utils.luxutils.create_props(prefix, definitions)

    def delete(self, luxcore_scene):
        for part in self.parts:
            luxcore_scene.DeleteObject(part.lux_obj)


class ExportedLight(ExportedData):
    def __init__(self, lux_light_name):
        self.lux_light_name = lux_light_name

    def delete(self, luxcore_scene):
        luxcore_scene.DeleteLight(self.lux_light_name)
