from ... import utils

class ExportedPart:
    def __init__(self, lux_obj, lux_shape, lux_mat):
        self.lux_obj = lux_obj
        self.lux_shape = lux_shape
        self.lux_mat = lux_mat


class ExportedMesh:
    def __init__(self, mesh_definitions, is_grouped=True):
        self.mesh_definitions = mesh_definitions
        # True if the submeshes are grouped in one LuxCore Shape, named after
        # the mesh key. False if each of them is a separate Shape (proxies)
        self.is_grouped = is_grouped


class ExportedData:
    def delete(self, luxcore_scene):
        raise NotImplementedError()


class ExportedObject(ExportedData):
    def __init__(self, lux_name_base, mesh_definitions, mat_names, transform, visible_to_camera, obj_id=-1):
        self.transform = transform
        self.parts = []
        self.visible_to_camera = visible_to_camera
        self.obj_id = obj_id

        # Note: a mesh can be exported as several submeshes (UV islands) that
        # share the same material, so the part index is needed to make the
        # object name unique (the material index alone would collide).
        # Parts that end up with the same shape AND material (e.g. all
        # submeshes of an object whose shape tree subdivides the shared
        # envelope) are redundant and merged into a single part.
        seen_parts = set()
        for i, (mesh_def, mat_name) in enumerate(zip(mesh_definitions, mat_names)):
            shape_name, mat_index = mesh_def[0], mesh_def[1]
            if (shape_name, mat_name) in seen_parts:
                continue
            seen_parts.add((shape_name, mat_name))
            obj_name = lux_name_base + str(mat_index) + "_" + str(i)

            self.parts.append(ExportedPart(obj_name, shape_name, mat_name))

    def get_props(self):
        prefix = "scene.objects."
        definitions = {}

        for part in self.parts:
            definitions[part.lux_obj + ".shape"] = part.lux_shape
            definitions[part.lux_obj + ".material"] = part.lux_mat
            definitions[part.lux_obj + ".camerainvisible"] = not self.visible_to_camera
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
