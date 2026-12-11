"""Final rendering."""

from time import time, sleep
import numpy as np
import pyluxcore as plc
from .. import utils
from ..export.aovs import get_denoiser_imgpipeline_props
from ..properties.denoiser import LuxCoreDenoiser
from ..properties.display import LuxCoreDisplaySettings
from ..utils import view_layer as utils_view_layer
from .utils import ConvertFilmChannelOutput


# Note: RGB_IMAGEPIPELINE and RGBA_IMAGEPIPELINE are missing here because they
# are not imported along with the other AOVs (they have a special code path)
# Note: AOVs with the default settings are not included in the aovs dictionary.

AOVS = {
    "RGB": ConvertFilmChannelOutput(3, np.float32, 3),
    "RGBA": ConvertFilmChannelOutput(4, np.float32, 4),
    "ALPHA": ConvertFilmChannelOutput(1, np.float32, 1),
    "DEPTH": ConvertFilmChannelOutput(1, np.float32, 1, normalize=True),
    "DIRECT_SHADOW_MASK": ConvertFilmChannelOutput(1, np.float32, 1),
    "INDIRECT_SHADOW_MASK": ConvertFilmChannelOutput(1, np.float32, 1),
    "UV": ConvertFilmChannelOutput(2, np.float32, 3),
    "RAYCOUNT": ConvertFilmChannelOutput(1, np.float32, 1, normalize=True),
    "MATERIAL_ID": ConvertFilmChannelOutput(1, np.uint32, 1, is_id=True, normalize=False),
    "OBJECT_ID": ConvertFilmChannelOutput(1, np.uint32, 1, is_id=True, normalize=False),
    "SAMPLECOUNT": ConvertFilmChannelOutput(1, np.uint32, 1, normalize=True),
    "CONVERGENCE": ConvertFilmChannelOutput(1, np.float32, 1),
    "NOISE": ConvertFilmChannelOutput(1, np.float32, 1),
}

AOVS_WITH_ID = {
    "RADIANCE_GROUP",
    "BY_MATERIAL_ID",
    "BY_OBJECT_ID",
    "MATERIAL_ID_MASK",
    "OBJECT_ID_MASK",
}

DEFAULT_AOV_SETTINGS_RGB = ConvertFilmChannelOutput(3, np.float32, 3)
DEFAULT_AOV_SETTINGS_RGBA = ConvertFilmChannelOutput(4, np.float32, 4)


class FrameBufferFinal:
    """FrameBuffer for final render."""

    def __init__(self, scene):
        filmsize = utils.calc_filmsize(scene)
        self._width = filmsize[0]
        self._height = filmsize[1]
        self._border = utils.calc_blender_border(scene)
        pipeline = scene.camera.data.luxcore.imagepipeline
        self._transparent = pipeline.transparent_film

        if self._transparent:
            self._combined_output_type = plc.FilmOutputType.RGBA_IMAGEPIPELINE
            self._convert_combined = ConvertFilmChannelOutput(4, np.float32, 4)
        else:
            self._combined_output_type = plc.FilmOutputType.RGB_IMAGEPIPELINE
            self._convert_combined = ConvertFilmChannelOutput(3, np.float32, 4)

        # How long the last run of the denoiser took, in seconds
        self.denoiser_last_elapsed_time = 0
        self.denoiser_last_samples = 0
        # True once the denoiser produced a result at least once
        self.has_denoised_result = False

    def draw(self, engine, session, scene, render_stopped):
        """Draw rendering (callback)."""
        active_layer = utils_view_layer.State.active_view_layer
        try:
            scene_layer_name = scene.view_layers[active_layer].name
        except KeyError:
            scene_layer_name = ""

        result = engine.begin_result(
            0, 0, self._width, self._height, layer=scene_layer_name
        )
        # Regardless of the scene render layers, the result always only
        # contains one layer
        render_layer = result.layers[0]

        combined = render_layer.passes["Combined"]
        film = session.GetFilm()
        if self._combined_output_type == plc.FilmOutputType.RGB_IMAGEPIPELINE:
            size = self._width * self._height
            pixels = np.empty([size, 3], dtype=np.float32)
            film.GetOutputFloat(self._combined_output_type, pixels)
            pixels = np.c_[pixels, np.ones(size, dtype=np.float32)]
            combined.rect.foreach_set(pixels.ravel())
        elif (
            self._combined_output_type == plc.FilmOutputType.RGBA_IMAGEPIPELINE
        ):
            size = self._width * self._height
            pixels = np.empty([size, 4], dtype=np.float32)
            film.GetOutputFloat(self._combined_output_type, pixels)
            combined.rect.foreach_set(pixels.ravel())
        else:
            raise ValueError(
                f"Unhandled Output Type {self._combined_output_type}"
            )

        # The "Combined" pass is later replaced by the denoised result (see
        # _refresh_denoiser). Blender saves and composites "Combined", so keep
        # the raw image in its own pass - the same way Cycles exposes the
        # "Noisy Image" pass (issue #364).
        if engine.has_denoiser() and "NOISY" in render_layer.passes:
            self._copy_pass(
                render_layer.passes["Combined"],
                render_layer.passes["NOISY"],
            )

        # Import AOVs, import light groups and trigger denoiser,
        # but only in final render, not in material preview mode
        if not engine.is_preview:
            # AOVs
            scene_layer_aovs = scene.view_layers[active_layer].luxcore.aovs
            enabled_aov_outputs = (
                item
                for item in plc.FilmOutputType.names.items()
                # Check if this AOV is enabled on this render layer:
                if getattr(scene_layer_aovs, item[0].lower(), False)
            )
            for output_name, output_type in enabled_aov_outputs:
                try:
                    self._import_aov(
                        output_name,
                        output_type,
                        render_layer,
                        session,
                        engine,
                    )
                except RuntimeError as error:
                    print(f"Error on import of AOV {output_name}: {error}")

            # Light groups
            lightgroup_pass_names = scene.luxcore.lightgroups.get_pass_names()
            enabled_lightgroups = (
                (i, name)
                for i, name in enumerate(lightgroup_pass_names)
                # A light group not in cache is not used by any lights in the
                # scene, so it was not defined:
                if i in engine.exporter.lightgroup_cache
            )
            for i, name in enabled_lightgroups:
                output_name = "RADIANCE_GROUP"
                output_type = plc.FilmOutputType.RADIANCE_GROUP
                try:
                    self._import_aov(
                        output_name,
                        output_type,
                        render_layer,
                        session,
                        engine,
                        True,
                        i,
                        name,
                    )
                except RuntimeError as error:
                    print(
                        "Error on import of Lightgroup AOV of group "
                        f"{name}: {error}"
                    )

            self._refresh_denoiser(
                engine, session, scene, render_layer, render_stopped
            )

        engine.end_result(result)
        # Reset the refresh button
        LuxCoreDisplaySettings.refresh = False

    def _import_aov(
        self,
        output_name,
        output_type,
        render_layer,
        session,
        engine,
        execute_imagepipeline=True,
        index=0,
        lightgroup_name="",
    ):
        """Import AOV into render layer."""
        # print(output_name)  # Debug

        if output_name == "DENOISED" and self._transparent:
            # Denoised needs an alpha channel conditionally.
            # Other AOV are either explicitly specified in AOVS, or RGB.
            convert_func = AOVS.get(output_name, DEFAULT_AOV_SETTINGS_RGBA)
        else:
            convert_func = AOVS.get(output_name, DEFAULT_AOV_SETTINGS_RGB)

        if output_name in AOVS_WITH_ID:
            # Add the index so we can differentiate between the outputs with id
            output_name += str(index)

        if output_name in engine.aov_imagepipelines:
            index = engine.aov_imagepipelines[output_name]
            output_type = (
                plc.FilmOutputType.RGBA_IMAGEPIPELINE
                if output_name == "DENOISED" and self._transparent
                else plc.FilmOutputType.RGB_IMAGEPIPELINE
            )

        # Depth needs special treatment because it's pre-defined by Blender and
        # not uppercase
        if output_name == "DEPTH":
            pass_name = "Depth"
        elif output_name.startswith("RADIANCE_GROUP"):
            pass_name = lightgroup_name
        else:
            pass_name = output_name

        blender_pass = render_layer.passes[pass_name]

        # Convert and copy the buffer into the blender_pass.rect
        convert_func(
            session.GetFilm(),
            output_type,
            index,
            self._width,
            self._height,
            blender_pass,
            execute_imagepipeline,
        )

    def _refresh_denoiser(
        self, engine, session, scene, render_layer, render_stopped
    ):
        """Refresh denoiser, taking aov into account."""
        if not engine.has_denoiser():
            return

        output_name = engine.DENOISED_OUTPUT_NAME

        output_type = (
            plc.FilmOutputType.RGBA_IMAGEPIPELINE
            if self._transparent
            else plc.FilmOutputType.RGB_IMAGEPIPELINE
        )

        # Refresh when ending the render (Esc/halt condition) or when the user
        # presses the refresh button
        refresh_denoised = render_stopped or LuxCoreDenoiser.refresh

        stats = engine.session.GetStats()
        samples = stats.Get("stats.renderengine.pass").GetInt()

        if render_stopped and samples == self.denoiser_last_samples:
            # No new samples, do not run the denoiser. Saves time when the user
            # cancels the render wile the denoiser is running, for example.
            print(
                "No new samples since last denoiser run, skipping denoising."
            )
            refresh_denoised = False

        refreshed = False
        if refresh_denoised:
            print("Refreshing DENOISED")
            self.denoiser_last_samples = samples

            # Update the imagepipeline
            denoiser_pipeline_index = engine.aov_imagepipelines[output_name]
            denoiser_pipeline_props = get_denoiser_imgpipeline_props(
                None, scene, denoiser_pipeline_index
            )
            session.Parse(denoiser_pipeline_props)

            if not (was_paused := session.IsInPause()):
                session.Pause()

            try:
                # Start the denoiser imagepipeline asynchronous (so it does not
                # lock Blender)
                session.GetFilm().AsyncExecuteImagePipeline(
                    denoiser_pipeline_index
                )
                start = time()

                while not session.GetFilm().HasDoneAsyncExecuteImagePipeline():
                    elapsed = round(time() - start)
                    msg = f"Elapsed: {elapsed} s"
                    if self.denoiser_last_elapsed_time:
                        msg += f" (last: {self.denoiser_last_elapsed_time})"
                    engine.update_stats("Denoising...", msg)
                    sleep(1)

                self.denoiser_last_elapsed_time = round(time() - start)

                # Import the denoised image without executing the imagepipeline
                # again
                self._import_aov(
                    output_name,
                    output_type,
                    render_layer,
                    session,
                    engine,
                    execute_imagepipeline=False,
                )
                self.has_denoised_result = True
                refreshed = True
            except RuntimeError as error:
                print(f"Error on import of denoised result: {error}")

            if not was_paused and session.IsInPause():
                session.Resume()

            # Add denoiser log entry
            elapsed = self.denoiser_last_elapsed_time

            # Reset the refresh button
            LuxCoreDenoiser.refresh = False
            engine.update_stats("Denoiser Done", f"Elapsed: {elapsed} s")
        else:
            # If we do not write something into the result, the image will be
            # black.
            # So we re-use the result from the last denoiser run.
            self._import_aov(
                output_name,
                output_type,
                render_layer,
                session,
                engine,
                execute_imagepipeline=False,
            )

        # Let the denoised image be what Blender saves and what the compositor
        # gets as "Image" (the "Combined" pass), as Cycles does. The raw image
        # is still available in the "NOISY" pass. See issue #364.
        # Note: Blender always displays the "Combined" pass (index 0) in the
        # Render window and there is no Python API to select another pass, so
        # while the render is running we keep the live noisy image in
        # "Combined" (same content as the "NOISY" pass) - otherwise the window
        # would stay black until the first denoiser run. The denoised image
        # replaces "Combined" only once a denoised result exists and the render
        # has stopped (or right after a manual denoiser refresh).
        if (
            "DENOISED" in render_layer.passes
            and self.has_denoised_result
            and (render_stopped or refreshed)
        ):
            self._copy_pass(
                render_layer.passes["DENOISED"],
                render_layer.passes["Combined"],
            )

    @staticmethod
    def _copy_pass(src_pass, dst_pass):
        """Copy the pixels of one render pass into another.

        The number of channels can differ: the denoised pass is RGB when the
        film is opaque, while the "Combined" pass is always RGBA.
        """

        src_channels = src_pass.channels
        dst_channels = dst_pass.channels

        src = np.empty(len(src_pass.rect) * src_channels, dtype=np.float32)
        src_pass.rect.foreach_get(src)

        if src_channels == dst_channels:
            dst_pass.rect.foreach_set(src)
            return

        if (src_channels, dst_channels) == (3, 4):
            rgb = src.reshape(-1, 3)
            rgba = np.ones((rgb.shape[0], 4), dtype=np.float32)
            rgba[:, :3] = rgb
            dst_pass.rect.foreach_set(rgba.ravel())
            return

        raise ValueError(
            f"Cannot copy a {src_channels}-channel pass into a "
            f"{dst_channels}-channel pass"
        )
