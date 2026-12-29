from ...icons import icon_manager
from bl_ui.properties_render import RenderButtonsPanel
from bpy.types import Panel


class LUXCORE_RENDER_PT_legacy(Panel, RenderButtonsPanel):
    bl_label = "Legacy"
    COMPAT_ENGINES = {"LUXCORE"}
    bl_options = {"DEFAULT_CLOSED"}
    bl_order = 105

    @classmethod
    def poll(cls, context):
        return context.scene.render.engine == "LUXCORE"

    def draw_header(self, context):
        layout = self.layout
        layout.label(text="", icon_value=icon_manager.get_icon_id("logotype"))
        layout.prop(context.scene.luxcore.config, "legacy", text="")

    def draw(self, context):
        layout = self.layout
        layout.active = context.scene.luxcore.config.legacy

        col = layout.column(align=True)
        col.label(text="As in earlier versions:")
        col.label(text="Negative scale (v2.4 - v2.11)", icon="DOT")
