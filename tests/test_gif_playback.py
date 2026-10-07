"""GIF timing regressions; runs without GTK, USB devices, or real-time sleeps.

Run with: python -m unittest discover -s tests -p test_gif_playback.py -v
"""

import ast
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from src.backend.DeckManagement.Subclasses.KeyGIF import KeyGIF


def load_controller_method(class_name, method_name):
    # DeckController imports the desktop application. Compile only the real
    # methods under test so these integration checks can also run headlessly.
    path = (Path(__file__).resolve().parents[1]
            / "src/backend/DeckManagement/DeckController.py")
    tree = ast.parse(path.read_text())
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == class_name)
    method = next(node for node in cls.body
                  if isinstance(node, ast.FunctionDef) and node.name == method_name)
    namespace = {
        "KeyGIF": KeyGIF,
        "TASK_PRIORITY_LOW": 0,
        "Input": SimpleNamespace(Key="keys", Dial="dials"),
    }
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[method_name]


class GIFPlaybackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        clock_patch = patch(
            "src.backend.DeckManagement.Subclasses.KeyGIF.time.monotonic_ns",
            return_value=10_000_000_000,
        )
        self.clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def at(self, milliseconds):
        self.clock.return_value = 10_000_000_000 + milliseconds * 1_000_000

    def make_gif(self, delays=(20, 40, 50, 100), loop=True):
        path = self.directory / "animation.gif"
        frames = [Image.new("RGB", (8, 8), (i * 50, 0, 0))
                  for i in range(len(delays))]
        frames[0].save(path, save_all=True, append_images=frames[1:],
                       duration=list(delays), loop=0)
        for frame in frames:
            frame.close()
        gif = KeyGIF(SimpleNamespace(deck_controller=None), str(path), loop=loop)
        self.addCleanup(gif.close)
        return gif

    def assert_frame(self, gif, time_ms, expected):
        self.at(time_ms)
        image = gif.get_raw_image()
        self.assertEqual(gif.active_frame, expected)
        self.assertEqual(image.getpixel((0, 0)), (expected * 50, 0, 0, 255))

    def test_pillow_delays_are_already_milliseconds(self):
        gif = self.make_gif()
        self.assertEqual(gif.frame_delays, [20, 40, 50, 100])
        self.assert_frame(gif, 0, 0)
        self.assertEqual(gif.get_frame_delay(), 0.02)

    def test_variable_durations_and_loop_boundary(self):
        gif = self.make_gif()
        for time_ms, frame in [(0, 0), (19, 0), (20, 1), (59, 1),
                               (60, 2), (109, 2), (110, 3), (209, 3),
                               (210, 0), (230, 1)]:
            with self.subTest(time_ms=time_ms):
                self.assert_frame(gif, time_ms, frame)

    def test_repainting_does_not_advance_animation(self):
        gif = self.make_gif()
        self.assertTrue(gif.is_frame_due())
        self.assert_frame(gif, 0, 0)
        for _ in range(10):
            self.assertFalse(gif.is_frame_due())
            self.assert_frame(gif, 10, 0)
        self.at(20)
        self.assertTrue(gif.is_frame_due())
        self.assert_frame(gif, 20, 1)
        self.assertFalse(gif.is_frame_due())

    def test_thirty_fps_ticks_do_not_slow_fast_gifs(self):
        gif = self.make_gif((20, 20, 20, 20))
        for time_ms, frame in [(0, 0), (33, 1), (66, 3), (100, 1),
                               (133, 2), (166, 0), (200, 2)]:
            with self.subTest(time_ms=time_ms):
                self.assert_frame(gif, time_ms, frame)

    def test_long_stall_catches_up_without_replaying_missed_frames(self):
        gif = self.make_gif()
        self.assert_frame(gif, 0, 0)
        self.assert_frame(gif, 210 * 1_000_000 + 65, 2)

    def test_non_looping_gif_holds_final_frame(self):
        gif = self.make_gif(loop=False)
        self.assert_frame(gif, 0, 0)
        self.assert_frame(gif, 210, 3)
        self.assert_frame(gif, 10_000, 3)
        self.assertFalse(gif.is_frame_due())

    def test_unspecified_or_zero_duration_uses_default(self):
        gif = self.make_gif((0, 20, 0))
        self.assertEqual(gif.frame_delays, [100, 20, 100])
        self.assert_frame(gif, 0, 0)
        self.assert_frame(gif, 100, 1)
        self.assert_frame(gif, 120, 2)

    def test_single_frame_and_replacement_start_on_first_render(self):
        gif = self.make_gif((100,))
        self.assert_frame(gif, 0, 0)
        self.assert_frame(gif, 10_000, 0)
        self.assertFalse(gif.is_frame_due())
        replacement = self.make_gif()
        self.assert_frame(replacement, 20_000, 0)
        self.assert_frame(replacement, 20_020, 1)

    def test_key_ticks_only_render_due_gif_frames(self):
        tick = load_controller_method("ControllerKey", "on_media_player_tick")
        gif = self.make_gif()
        state = SimpleNamespace(
            key_video=gif,
            label_manager=SimpleNamespace(get_has_scroll_labels=lambda: False),
        )
        key = SimpleNamespace(
            media_ticks=0,
            get_active_state=lambda: state,
            deck_controller=SimpleNamespace(background=SimpleNamespace(video=None)),
            update=Mock(side_effect=lambda **kwargs: gif.get_raw_image()),
        )
        tick(key)
        self.assertEqual(gif.active_frame, 0)
        self.at(10)
        tick(key)
        self.assertEqual(key.update.call_count, 1)
        self.at(66)
        tick(key)
        self.assertEqual(key.update.call_count, 2)
        self.assertEqual(gif.active_frame, 2)

        # Animated backgrounds and scrolling labels must keep updating while
        # a GIF's current frame is held; those repaints must not advance it.
        key.deck_controller.background.video = object()
        tick(key)
        self.assertEqual(key.update.call_count, 3)
        key.deck_controller.background.video = None
        state.label_manager.get_has_scroll_labels = lambda: True
        tick(key)
        self.assertEqual(key.update.call_count, 4)
        self.assertEqual(gif.active_frame, 2)

    def test_idle_player_detects_added_and_removed_animations_immediately(self):
        needs_ticks = load_controller_method("MediaPlayerThread", "_needs_key_ticks")
        state = SimpleNamespace(
            key_video=None, video=None,
            label_manager=SimpleNamespace(get_has_scroll_labels=lambda: False),
        )
        for input_type, attribute in [("keys", "key_video"), ("dials", "video")]:
            with self.subTest(input_type=input_type):
                player = SimpleNamespace(
                    media_ticks=1, FPS=30, _cached_needs_ticks=False,
                    deck_controller=SimpleNamespace(inputs={
                        input_type: [SimpleNamespace(get_active_state=lambda: state)],
                    }),
                )
                self.assertFalse(needs_ticks(player))
                setattr(state, attribute, self.make_gif())
                self.assertTrue(needs_ticks(player))
                setattr(state, attribute, None)
                self.assertFalse(needs_ticks(player))


if __name__ == "__main__":
    unittest.main()
