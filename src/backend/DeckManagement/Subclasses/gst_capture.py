import os
import time
from typing import Optional

import cv2
import numpy as np
import gi
from loguru import logger as log

gi.require_version("Gst", "1.0")
from gi.repository import Gst


class GstVideoCapture:
    def __init__(self, video_path: str, prefer_gpu_decode: bool = False, target_fps: int | None = None):
        self.video_path = os.path.abspath(video_path)
        self.prefer_gpu_decode = prefer_gpu_decode
        self.target_fps = int(target_fps or 0)
        self.pipeline: Optional[Gst.Pipeline] = None
        self.appsink: Optional[Gst.Element] = None
        self._opened = False
        self._frame_index = -1
        self._fps = 30.0
        self._duration_ns = 0
        self._width = 0
        self._height = 0
        self._prefetched_frame = None
        self._pipeline_index = -1
        self._pipeline_specs: list[tuple[str, str]] = []
        self._selected_pipeline_name = ""
        self.last_error: str = ""
        self._metrics_window_start = time.monotonic()
        self._metrics_window_frames = 0

        Gst.init(None)
        if not self._preflight_supported():
            self._opened = False
            return
        self._pipeline_specs = self._build_pipeline_specs()
        self._open_next_pipeline()

    def _element_exists(self, name: str) -> bool:
        return Gst.ElementFactory.find(name) is not None

    def _preflight_supported(self) -> bool:
        ext = os.path.splitext(self.video_path)[1].lower()
        if ext in (".mp4", ".mov"):
            if not self._element_exists("qtdemux"):
                self.last_error = "Missing GStreamer element 'qtdemux' required for MP4/MOV containers"
                log.warning(self.last_error)
                return False
        return True

    def _build_pipeline_specs(self) -> list[tuple[str, str]]:
        location = self.video_path.replace("\\", "\\\\").replace('"', '\\"')
        uri = f"file://{self.video_path}".replace(" ", "%20")
        # Keep playback clock-synced to avoid fast-forward behavior from aggressive frame dropping.
        appsink_fragment = "appsink name=appsink0 sync=true drop=false max-buffers=1 emit-signals=false"
        queue_fragment = "queue max-size-buffers=4 ! " if self.prefer_gpu_decode else ""
        fps_caps_fragment = f"video/x-raw,framerate={self.target_fps}/1 ! " if self.target_fps > 0 else ""
        final_bgr_caps_fragment = "video/x-raw,format=BGR ! "
        post_decode_fragment = f"videorate ! {fps_caps_fragment}videoconvert ! {final_bgr_caps_fragment}"

        specs: list[tuple[str, str]] = []

        # Generic decode paths are more robust here because they handle dynamic pad
        # linking internally (explicit qtdemux+h264parse chains were fragile).
        specs.append((
            "filesrc+decodebin",
            f'filesrc location="{location}" ! {queue_fragment}decodebin ! {post_decode_fragment}{appsink_fragment}',
        ))
        specs.append((
            "uridecodebin",
            f'uridecodebin uri="{uri}" ! {post_decode_fragment}{appsink_fragment}',
        ))

        return specs

    def _open_next_pipeline(self) -> bool:
        if not self._pipeline_specs:
            return False

        self.release()
        self._pipeline_index += 1
        if self._pipeline_index >= len(self._pipeline_specs):
            self._opened = False
            return False

        name, pipeline_str = self._pipeline_specs[self._pipeline_index]
        try:
            pipeline = Gst.parse_launch(pipeline_str)
        except Exception as e:
            self.last_error = f"parse failure for {name}: {e}"
            log.warning(self.last_error)
            return self._open_next_pipeline()

        appsink = pipeline.get_by_name("appsink0")
        if appsink is None:
            self.last_error = f"{name}: appsink not found"
            log.warning(self.last_error)
            pipeline.set_state(Gst.State.NULL)
            return self._open_next_pipeline()

        state_ret = pipeline.set_state(Gst.State.PLAYING)
        if state_ret == Gst.StateChangeReturn.FAILURE:
            self.last_error = f"{name}: failed to set pipeline to PLAYING"
            log.warning(self.last_error)
            pipeline.set_state(Gst.State.NULL)
            return self._open_next_pipeline()

        self.pipeline = pipeline
        self.appsink = appsink
        self._opened = True
        self._frame_index = -1
        self._selected_pipeline_name = name
        self._refresh_duration()
        if self.target_fps > 0:
            log.info(f"GStreamer pipeline selected: {name} (target_fps={self.target_fps})")
        else:
            log.info(f"GStreamer pipeline selected: {name}")
        return True

    def _refresh_duration(self) -> None:
        if self.pipeline is None:
            return
        ok, duration = self.pipeline.query_duration(Gst.Format.TIME)
        if ok and duration > 0:
            self._duration_ns = int(duration)

    def isOpened(self) -> bool:
        return self._opened and self.pipeline is not None and self.appsink is not None

    def prime(self, attempts: int = 15) -> bool:
        for _ in range(max(1, attempts)):
            try:
                ok, frame = self.read()
            except Exception as e:
                self.last_error = f"GStreamer prime/read exception: {e}"
                log.warning(self.last_error)
                return False
            if ok and frame is not None:
                self._prefetched_frame = frame
                return True
        return False

    def _read_sample_once(self):
        if not self.isOpened():
            return False, None

        sample = self.appsink.emit("try-pull-sample", int(0.2 * Gst.SECOND))
        if sample is None:
            return False, None

        caps = sample.get_caps()
        if caps is not None and caps.get_size() > 0:
            st = caps.get_structure(0)
            self._width = int(st.get_value("width") or self._width or 0)
            self._height = int(st.get_value("height") or self._height or 0)
            if st.has_field("framerate"):
                num = 0
                den = 1
                try:
                    fr_value = st.get_value("framerate")
                    if fr_value is not None:
                        num = int(getattr(fr_value, "num", getattr(fr_value, "numerator", 0)) or 0)
                        den = int(getattr(fr_value, "denom", getattr(fr_value, "denominator", 1)) or 1)
                except Exception:
                    pass

                if num <= 0 or den <= 0:
                    try:
                        fr_tuple = st.get_fraction("framerate")
                        if isinstance(fr_tuple, tuple):
                            if len(fr_tuple) == 3:
                                ok_fr, n_val, d_val = fr_tuple
                                if ok_fr:
                                    num, den = int(n_val), int(d_val)
                            elif len(fr_tuple) == 2:
                                n_val, d_val = fr_tuple
                                num, den = int(n_val), int(d_val)
                    except Exception:
                        pass

                if den > 0 and num > 0:
                    self._fps = max(1e-3, num / den)

        buffer = sample.get_buffer()
        if buffer is None or self._width <= 0 or self._height <= 0:
            return False, None

        ok, map_info = buffer.map(Gst.MapFlags.READ)
        if not ok:
            return False, None
        try:
            frame = np.frombuffer(map_info.data, dtype=np.uint8)
            frame = frame.reshape((self._height, self._width, 3)).copy()
        finally:
            buffer.unmap(map_info)

        self._frame_index += 1
        self._record_metrics()
        return True, frame

    def _record_metrics(self) -> None:
        self._metrics_window_frames += 1
        now = time.monotonic()
        elapsed = now - self._metrics_window_start
        if elapsed < 5.0:
            return
        fps = self._metrics_window_frames / elapsed if elapsed > 0 else 0.0
        log.debug(
            f"[gst-capture] pipeline={self._selected_pipeline_name} read_fps={fps:.1f} "
            f"target_fps={self.target_fps if self.target_fps > 0 else 'auto'}"
        )
        self._metrics_window_start = now
        self._metrics_window_frames = 0

    def read(self):
        if self._prefetched_frame is not None:
            frame = self._prefetched_frame
            self._prefetched_frame = None
            return True, frame

        if not self.isOpened():
            return False, None

        max_pipeline_advances = max(1, len(self._pipeline_specs))
        advances = 0
        while advances <= max_pipeline_advances:
            ok, frame = self._read_sample_once()
            if ok:
                return True, frame

            had_error = self._log_bus_errors()
            if had_error:
                advances += 1
                if not self._open_next_pipeline():
                    return False, None
                continue

            # No sample and no explicit bus error.
            return False, None

        return False, None

    def _restart_from_beginning(self) -> bool:
        if self.pipeline is None:
            return False
        seek_ok = self.pipeline.seek_simple(
            Gst.Format.TIME,
            Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
            0,
        )
        if seek_ok:
            self._frame_index = -1
            return True
        self.release()
        return self._open_next_pipeline()

    def set(self, prop_id, value) -> bool:
        if not self.isOpened():
            return False

        if int(prop_id) == int(cv2.CAP_PROP_POS_FRAMES):
            target = max(0, int(value))
            if target == 0:
                return self._restart_from_beginning()
            if target <= self._frame_index:
                if not self._restart_from_beginning():
                    return False
            while self._frame_index < target - 1:
                ok, _ = self.read()
                if not ok:
                    return False
            return True

        return False

    def get(self, prop_id):
        prop_id = int(prop_id)
        if prop_id == int(cv2.CAP_PROP_FRAME_COUNT):
            if self._duration_ns > 0 and self._fps > 0:
                return float(max(1, int((self._duration_ns / Gst.SECOND) * self._fps)))
            return 0.0
        if prop_id == int(cv2.CAP_PROP_POS_FRAMES):
            return float(max(0, self._frame_index))
        if prop_id == int(cv2.CAP_PROP_FPS):
            return float(self._fps)
        return 0.0

    def release(self):
        if self.pipeline is not None:
            self.pipeline.set_state(Gst.State.NULL)
        self.pipeline = None
        self.appsink = None
        self._opened = False

    def _log_bus_errors(self) -> bool:
        if self.pipeline is None:
            return False
        bus = self.pipeline.get_bus()
        if bus is None:
            return False

        had_error = False
        while True:
            msg = bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.WARNING)
            if msg is None:
                break
            if msg.type == Gst.MessageType.ERROR:
                had_error = True
                err, dbg = msg.parse_error()
                self.last_error = f"GStreamer error: {err}; debug={dbg}"
                log.warning(self.last_error)
            elif msg.type == Gst.MessageType.WARNING:
                warn, dbg = msg.parse_warning()
                log.warning(f"GStreamer warning: {warn}; debug={dbg}")

        return had_error
