"""Addon Preferences user interface."""

from importlib.metadata import version

_needs_reload = "bpy" in locals()

import bpy
from bpy.types import AddonPreferences
from bpy.props import IntProperty, StringProperty, EnumProperty, BoolProperty

from .. import ui
from .. import icons
from .. import utils
from ..utils import luxutils
from ..utils.lol import utils as lol_utils


if _needs_reload:
    import importlib

    ui = importlib.reload(ui)
    utils = importlib.reload(utils)
    luxutils = importlib.reload(luxutils)
    lol_utils = importlib.reload(lol_utils)


SPLIT_FACTOR = 1 / 3

film_device_items = []

enum_wheel_sources = (
    (
        "PyPI",
        "PyPI (default)",
        "Get PyLuxCore from Python Package Index (PyPI)",
    ),
    (
        "LocalWheel",
        "Local Wheel",
        "Get PyLuxCore from a local wheel file, not including dependencies",
    ),
    (
        "LocalFolder",
        "Local Wheel + dependencies",
        "Get PyLuxCore from a local folder, containing PyLuxCore wheel "
        "and all its dependencies",
    ),
)


class LuxCoreAddonPreferences(AddonPreferences):
    """Addon Preference panel."""

    # id name for 4.2
    bl_idname = utils.get_module_id()

    gpu_backend_items = [
        ("OPENCL", "OpenCL", "Use OpenCL for GPU acceleration", 0),
        (
            "CUDA",
            "CUDA/OptiX",
            "Use CUDA/OptiX for GPU acceleration. "
            "OptiX acceleration is used only when supported hardware is detected",
            1,
        ),
    ]
    gpu_backend: EnumProperty(items=gpu_backend_items, default="OPENCL")

    def film_device_items_callback(self, context):
        """List items for Film Device property (callback)."""
        backend_to_type = {
            "OPENCL": "OPENCL_GPU",
            "CUDA": "CUDA_GPU",
        }

        devices = context.scene.luxcore.devices.devices
        device_type_filter = backend_to_type[self.gpu_backend]
        gpu_devices = [
            (index, device)
            for (index, device) in enumerate(devices)
            if (
                device.type == device_type_filter
            )
        ]

        items = [
            (str(index), f"{device.name} ({self.gpu_backend})", "", i)
            for i, (index, device) in enumerate(gpu_devices)
        ]
        # The first item in the list is the default, so we append the CPU
        # fallback at the end
        items += [("none", "CPU", "", len(items))]

        # There is a known bug with using a callback,
        # Python must keep a reference to the strings
        # returned or Blender will misbehave or even crash.
        global film_device_items
        film_device_items = items
        return items

    film_device: EnumProperty(
        name="Film Device",
        items=film_device_items_callback,
        description="Which device to use to compute the imagepipeline",
    )

    image_node_thumb_default: BoolProperty(
        name="Show Thumbnails by Default",
        default=True,
        description=(
            "Decide wether the thumbnail is visible on new image nodes "
            "(changes do not affect existing nodes)"
        ),
    )

    # LuxCore online library properties
    global_dir: StringProperty(
        name="Global Files Directory",
        description=(
            "Global storage for your assets, "
            "will use subdirectories for the contents"
        ),
        subtype="DIR_PATH",
        default=lol_utils.get_default_directory(),
    )
    lol_host: StringProperty(
        name="Host URL",
        description="Address of the LuxCore Online Library server",
        default="https://luxcorerender.org/lol",
    )
    lol_http_host: StringProperty(
        name="HTTP Host",
        description=(
            " FOR DEVELOPERS ONLY! DO NOT EDIT! "
            "Hostname transferred with HTTP(s) request. Needed for technical reasons."
        ),
        default="www.luxcorerender.org",
    )
    lol_version: StringProperty(
        name="Library Version",
        description="Version of the LuxCore Online Library.",
        default="v2.5",
    )
    lol_useragent: StringProperty(
        name="HTTP User-Agent",
        description="User Agent transmitted with requests",
        default=f"BlendLuxCore/{utils.get_version_string()}",
    )

    max_assetbar_rows: IntProperty(
        name="Max Assetbar Rows",
        description="max rows of assetbar in the 3d view",
        default=1,
        min=0,
        max=20,
    )
    thumb_size: IntProperty(
        name="Assetbar Thumbnail Size", default=96, min=-1, max=256
    )
    use_library: BoolProperty(name="Use LuxCore Online Library", default=True)

    display_luxcore_logs: BoolProperty(name="Show LuxCore Logs", default=True)

    skymodel_dataset_path: StringProperty(
        name="Prague Sky Model Dataset",
        description=(
            "Path to the Prague Sky Model dataset file (SkyModelDataset.dat, "
            "available from github.com/PetrVevoda/pragueskymodel). "
            "Required by the Prague Sky and Prague Sun light sources"
        ),
        subtype="FILE_PATH",
        default="",
    )

    # Read-only string property, returns the current date
    def get_pyluxcore_version(self):
        """Provide pyluxcore version."""
        try:
            pyluxcore_version = version("pyluxcore")
        except ModuleNotFoundError:
            pyluxcore_version = "ERROR: could not find pyluxcore"
        return pyluxcore_version

    pyluxcore_version: StringProperty(name="", get=get_pyluxcore_version)

    def _draw_general(self):
        """Draw general settings."""

        layout = self.layout
        row = layout.row()
        row.label(text="General settings:")

        # Selector
        row = layout.row()
        split = row.split(factor=SPLIT_FACTOR)
        split.label(text="GPU API:")
        gpu_col = split.row()

        if utils.luxutils.is_cuda_build():
            gpu_col.prop(self, "gpu_backend", expand=True)
        elif utils.luxutils.is_opencl_build():
            gpu_col.label(text="OpenCL")
        else:
            gpu_col.label(text="Not available in this build")


        # Hint
        gpu_hint = (
            "GPU device selection is to be made directy in the scene, "
            "in the Render properties (Devices > GPU Devices panel)"
        )

        row = layout.row()
        split = row.split(factor=SPLIT_FACTOR)
        split.label(text="")
        hint_col = split.column()
        hint_col.enabled = False
        hint_col.label(text=gpu_hint)

        # Film device
        if utils.luxutils.is_cuda_build() or utils.luxutils.is_opencl_build():
            row = layout.row()
            split = row.split(factor=SPLIT_FACTOR)
            split.label(text="Film Device:")
            split.prop(self, "film_device", text="")

        # Kernel cache
        row = layout.row()
        split = row.split(factor=SPLIT_FACTOR)
        split.label(text="GPU Kernel Cache:")
        cache_col = split.column()
        cache_col.operator("luxcore.reset_kernel_cache", text="Reset Kernel Cache")

        layout.separator()

        row = layout.row()
        split = row.split(factor=SPLIT_FACTOR)
        split.label(text="Image Nodes:")
        split.prop(self, "image_node_thumb_default")

        row = layout.row()
        row.label(text="Community:")
        op = row.operator(
            "luxcore.open_website", text="Forums", icon=icons.URL
        )
        op.url = "https://forums.luxcorerender.org/"
        op = row.operator(
            "luxcore.open_website", text="Discord", icon=icons.URL
        )
        op.url = "https://discord.gg/chPGsKV"

        row = layout.row()
        row.label(text="Download:")
        op = row.operator(
            "luxcore.open_website",
            text="BlendLuxCore Releases",
            icon=icons.URL,
        )
        op.url = "https://github.com/LuxCoreRender/BlendLuxCore/releases"
        row.label(text="")

        # LuxCore logging
        row = layout.row()
        split = row.split(factor=SPLIT_FACTOR)
        split.label(text="LuxCore Logs:")
        split.prop(self, "display_luxcore_logs")

        # pyluxcore version
        row = layout.row()
        split = row.split(factor=SPLIT_FACTOR)
        split.label(text="Pyluxcore version:")
        split.prop(self, "pyluxcore_version")

        # Prague Sky Model dataset path
        row = layout.row()
        split = row.split(factor=SPLIT_FACTOR)
        split.label(text="Prague Sky Model Dataset:")
        split.prop(self, "skymodel_dataset_path", text="")

        # Final separator (keep at the end)
        layout.separator()

    def _draw_lol(self):
        """Draw LuxCore Online Library (lol)."""

        layout = self.layout

        row = layout.row()
        split = row.split(factor=SPLIT_FACTOR)
        split.label(text="LuxCore Online Library (LOL):")
        split.prop(self, "use_library")

        if self.use_library:
            row = layout.row()
            split = row.split(factor=SPLIT_FACTOR)
            split.label(text="Global Files Directory:")
            split.prop(self, "global_dir", text="")

            row = layout.row()
            split = row.split(factor=SPLIT_FACTOR)
            split.label(text="Host URL:")
            split.prop(self, "lol_host", text="")

            row = layout.row()
            split = row.split(factor=SPLIT_FACTOR)
            split.label(text="HTTP Host:")
            split.prop(self, "lol_http_host", text="")

            row = layout.row()
            split = row.split(factor=SPLIT_FACTOR)
            split.label(text="Thumb Size:")
            split.prop(self, "thumb_size", text="")

        layout.separator()


    def draw(self, context):
        """Draw addon preferences panel (callback)."""

        # General settings
        self._draw_general()

        # LuxCore Online Library
        self._draw_lol()
