"""
Author: Core447
Year: 2024

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
any later version.

This programm comes with ABSOLUTELY NO WARRANTY!

You should have received a copy of the GNU General Public License
along with this program. If not, see <https://www.gnu.org/licenses/>.
"""
from src.backend.DeckManagement.Subclasses.SingleKeyAsset import SingleKeyAsset
from src.backend.DeckManagement.Subclasses.key_video_cache import VideoFrameCache
from PIL import Image

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from src.backend.DeckManagement.DeckController import ControllerInput

class InputVideo(SingleKeyAsset):
    def __init__(self, controller_input: "ControllerInput", video_path: str, fps: int = 30, loop: bool = True):
        super().__init__(
            controller_input=controller_input,
        )
        self.video_path = video_path
        self.fps = fps
        self.loop = loop

        self.video_cache = VideoFrameCache(
            video_path,
            size=self.controller_input.get_image_size(),
            target_fps=fps,
        )

        self.active_frame: int = -1
        self._frame_accumulator: float = 0.0
        self._last_media_tick: int = -1

    def get_next_frame(self) -> Image:
        if self.video_cache.n_frames <= 0:
            return Image.new("RGBA", self.controller_input.get_image_size(), (0, 0, 0, 0))

        media_player_fps = max(1, int(self.controller_input.deck_controller.media_player.FPS))
        target_fps = max(1, min(media_player_fps, int(self.fps or 1)))
        current_tick = self.controller_input.media_ticks

        if self.active_frame < 0:
            # First visible frame should render immediately.
            self.active_frame = 0
            self._last_media_tick = current_tick
        else:
            delta_ticks = current_tick - self._last_media_tick if self._last_media_tick >= 0 else 1
            if delta_ticks < 0:
                delta_ticks = 1
            self._last_media_tick = current_tick
            self._frame_accumulator += (delta_ticks * target_fps) / media_player_fps
            frames_to_advance = int(self._frame_accumulator)
            if frames_to_advance > 0:
                # Avoid burst frame-skips; prioritize smooth cadence.
                self._frame_accumulator = min(self._frame_accumulator - 1.0, 1.0)
                self.active_frame += 1

        if self.active_frame >= self.video_cache.n_frames:
            if self.loop:
                self.active_frame = self.active_frame % self.video_cache.n_frames
            else:
                self.active_frame = self.video_cache.n_frames - 1
        
        return self.video_cache.get_frame(self.active_frame)
    
    def get_raw_image(self) -> Image.Image:
        return self.get_next_frame()

    def close(self) -> None:
        if getattr(self, "video_cache", None) is not None:
            self.video_cache.close()
            self.video_cache = None
     
