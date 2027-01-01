import bpy
from bl_operators.image_as_planes import (
    IMAGE_OT_import_as_mesh_planes,
    MaterialProperties_MixIn,
    TextureProperties_MixIn,
)
from bpy.props import BoolProperty, EnumProperty, FloatProperty
from bpy_extras.io_utils import ImportHelper
from bpy_extras.object_utils import AddObjectHelper

from .utils import make_nodetree_name


# The file dialog, plane size and alignment are taken from the "Mesh Plane"
# operator of Blender (bl_operators/image_as_planes.py, by the Blender Authors,
# originally the "Import Images as Planes" add-on). They are used at runtime,
# not copied.
# Do not inherit from the operator itself: registering a subclass disables the
# operator of Blender (its poll fails), also in all other render engines.
MeshPlaneMixin = type("MeshPlaneMixin", (), {
    name: value
    for name, value in vars(IMAGE_OT_import_as_mesh_planes).items()
    if not name.startswith(("bl_", "__"))
})
MeshPlaneMixin.__annotations__ = dict(
    IMAGE_OT_import_as_mesh_planes.__annotations__
)


def has_alpha(image):
    """
    The alpha output of a greyscale image is the greyscale value in LuxCore,
    so it can't be used as opacity.
    """
    if image.source == "SEQUENCE":
        # The depth of a sequence is unknown, use its first file
        first_image = bpy.data.images.load(image.filepath)
        result = has_alpha(first_image)
        bpy.data.images.remove(first_image)
        return result

    channels = image.depth // (32 if image.is_float else 8)
    return channels not in {1, 3}


def decals_supported():
    """
    Decals are not implemented yet. The import option shows up by itself as soon
    as the LuxCore object settings have an "is_decal" property.
    """
    object_props = bpy.types.Object.bl_rna.properties["luxcore"].fixed_type
    return "is_decal" in object_props.properties


def get_empty_node_tree(mat):
    node_tree = mat.luxcore.node_tree
    is_shared = any(
        other != mat and other.luxcore.node_tree == node_tree
        for other in bpy.data.materials
    )
    if node_tree is None or node_tree.library or is_shared:
        node_tree = bpy.data.node_groups.new(
            make_nodetree_name(mat.name), "luxcore_material_nodes"
        )
        node_tree.use_fake_user = True
    node_tree.nodes.clear()
    return node_tree


class LUXCORE_OT_import_image_planes(
    MeshPlaneMixin, AddObjectHelper, ImportHelper,
    MaterialProperties_MixIn, TextureProperties_MixIn, bpy.types.Operator,
):
    """Create mesh planes with LuxCore materials from image files"""

    bl_idname = "luxcore.import_image_planes"
    bl_label = "Import Images as LuxCore Planes"
    bl_options = {"REGISTER", "PRESET", "UNDO"}

    # Movies are not supported by the imagemap node
    filter_movie: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    material_items = [
        ("DISNEY", "Disney", "Lit by the scene, with reflections", 0),
        ("MATTE", "Matte", "Lit by the scene, without reflections", 1),
        ("EMITTER", "Emitter", "The image emits light (e.g. screens, signs)", 2),
    ]
    material_type: EnumProperty(
        name="Material",
        items=material_items,
        default="DISNEY",
        description="Type of the LuxCore material",
    )

    sourceless: BoolProperty(
        name="No Light Source",
        default=False,
        description=(
            "Do not create light sources for the plane. It still glows and "
            "lights the scene, but only when a path hits it. Use it for "
            "background images"
        ),
    )

    as_decal: BoolProperty(
        name="Decal",
        default=False,
        description="Project the image onto the surfaces behind the plane",
    )

    emit_strength: FloatProperty(
        name="Gain",
        default=1,
        min=0,
        soft_max=10,
        description="Brightness multiplier",
    )

    @classmethod
    def poll(cls, context):
        return context.scene.render.engine == "LUXCORE"

    def invoke(self, context, event):
        # Skip the render engine check of the Blender operator
        return self.invoke_popup(context)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True

        self.draw_import_config(context)

        header, body = layout.panel(
            "luxcore_image_planes_material", default_closed=False
        )
        header.label(text="Material")
        if body:
            body.prop(self, "material_type")
            if self.material_type == "EMITTER":
                body.prop(self, "emit_strength")
                body.prop(self, "sourceless")
            body.prop(self, "use_transparency")
            body.prop(self, "overwrite_material")
            if decals_supported():
                body.prop(self, "as_decal")

        self.draw_spatial_config(context)

    def import_images(self, context):
        if self.size_mode == "CAMERA" and not context.scene.camera:
            self.report(
                {"ERROR"}, "Scale to Camera Frame needs a camera in the scene"
            )
            return {"CANCELLED"}
        return super().import_images(context)

    def single_image_spec_to_plane(self, context, img_spec):
        image = img_spec.image
        name = bpy.path.display_name_from_filepath(image.filepath)
        self.apply_image_options(image)

        plane = self.create_image_plane(context, name, img_spec)
        plane.data.materials.append(self.create_material(image, name))
        if self.as_decal and decals_supported():
            plane.luxcore.is_decal = True
        return plane

    def create_material(self, image, name):
        mat = bpy.data.materials.get(name) if self.overwrite_material else None
        if mat is None:
            mat = bpy.data.materials.new(name)
        mat.luxcore.use_cycles_nodes = False

        node_tree = get_empty_node_tree(mat)
        nodes = node_tree.nodes
        links = node_tree.links

        output = nodes.new("LuxCoreNodeMatOutput")
        output.location = 550, 200

        imagemap = nodes.new("LuxCoreNodeTexImagemap")
        imagemap.location = -250, 200
        imagemap.image = image
        imagemap.wrap = "clamp"
        if image.colorspace_settings.name != "sRGB":
            imagemap.gamma = 1

        if self.material_type == "EMITTER":
            shader = nodes.new("LuxCoreNodeMatMatte")
            shader.inputs["Diffuse Color"].default_value = (0, 0, 0)

            emission = nodes.new("LuxCoreNodeMatEmission")
            emission.location = 20, -60
            emission.gain = self.emit_strength
            emission.sourceless = self.sourceless
            links.new(imagemap.outputs["Color"], emission.inputs["Color"])
            links.new(emission.outputs["Emission"], shader.inputs["Emission"])
        elif self.material_type == "MATTE":
            shader = nodes.new("LuxCoreNodeMatMatte")
            links.new(imagemap.outputs["Color"], shader.inputs["Diffuse Color"])
        else:
            shader = nodes.new("LuxCoreNodeMatDisney")
            shader.inputs["Roughness"].default_value = 0.5
            links.new(imagemap.outputs["Color"], shader.inputs["Base Color"])
        shader.location = 280, 200

        if self.use_transparency and has_alpha(image):
            links.new(imagemap.outputs["Alpha"], shader.inputs["Opacity"])
        links.new(shader.outputs[0], output.inputs["Material"])

        mat.luxcore.node_tree = node_tree
        return mat


def draw_menu(self, context):
    if context.scene.render.engine == "LUXCORE":
        self.layout.operator(
            LUXCORE_OT_import_image_planes.bl_idname,
            text="LuxCore Mesh Plane...",
            icon="MESH_PLANE",
        )


def register():
    bpy.types.VIEW3D_MT_image_add.append(draw_menu)


def unregister():
    bpy.types.VIEW3D_MT_image_add.remove(draw_menu)
