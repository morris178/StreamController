import os
from typing import Tuple

import cv2
from loguru import logger as log

import globals as gl
from src.backend.DeckManagement.Subclasses.gst_capture import GstVideoCapture


def _escape_gst_path(path: str) -> str:
    return path.replace("\\", "\\\\").replace('"', '\\"')


def _open_gstreamer_capture(video_path: str, prefer_gpu_decode: bool = False):
    # Prefer decodebin for broad codec/container compatibility.
    # Hardware decode is best-effort via system GStreamer plugin selection.
    location = _escape_gst_path(os.path.abspath(video_path))
    queue_fragment = "queue max-size-buffers=4 leaky=downstream ! " if prefer_gpu_decode else ""
    pipeline = (
        f'filesrc location="{location}" ! '
        f"{queue_fragment}"
        "decodebin ! videoconvert ! video/x-raw,format=BGR ! "
        "appsink sync=false drop=true max-buffers=2"
    )
    cap = cv2.VideoCapture(pipeline, cv2.CAP_GSTREAMER)
    return cap


def _opencv_has_gstreamer() -> bool:
    try:
        return "GStreamer:                   YES" in cv2.getBuildInformation()
    except Exception:
        return False


def open_video_capture(video_path: str, target_fps: int | None = None) -> Tuple[cv2.VideoCapture, str]:
    performance_settings = gl.settings_manager.get_app_settings().get("performance", {})
    backend_pref = str(performance_settings.get("video-render-backend", "auto")).strip().lower()
    prefer_gpu_decode = bool(performance_settings.get("video-prefer-gpu-decode", False))

    gst_supported = _opencv_has_gstreamer()

    if backend_pref in ("gstreamer", "auto"):
        gst_capture = GstVideoCapture(video_path, prefer_gpu_decode=prefer_gpu_decode, target_fps=target_fps)
        if gst_capture.isOpened() and gst_capture.prime():
            log.info(f"Video backend: gstreamer-native ({'gpu-preferred' if prefer_gpu_decode else 'default'})")
            return gst_capture, "gstreamer"
        if gst_capture.isOpened():
            log.warning(f"GStreamer native backend opened but could not decode initial frame. Last error: {gst_capture.last_error}")
        gst_capture.release()

        if prefer_gpu_decode:
            # Auto-retry with conservative settings before falling back to OpenCV.
            gst_capture = GstVideoCapture(video_path, prefer_gpu_decode=False, target_fps=target_fps)
            if gst_capture.isOpened() and gst_capture.prime():
                log.info("Video backend: gstreamer-native (gpu-disabled fallback)")
                return gst_capture, "gstreamer"
            if gst_capture.isOpened():
                log.warning(f"GStreamer fallback (gpu-disabled) could not decode initial frame. Last error: {gst_capture.last_error}")
            gst_capture.release()

        if not gst_supported:
            if backend_pref == "gstreamer":
                log.warning("GStreamer backend requested but OpenCV was built without GStreamer support (Video I/O: GStreamer=NO). Tried native Gst backend first, then falling back to OpenCV backend")
        else:
            cap = _open_gstreamer_capture(video_path, prefer_gpu_decode=prefer_gpu_decode)
            if cap is not None and cap.isOpened():
                log.info(f"Video backend: gstreamer-opencv ({'gpu-preferred' if prefer_gpu_decode else 'default'})")
                return cap, "gstreamer"
            if cap is not None:
                cap.release()
            if backend_pref == "gstreamer":
                log.warning("GStreamer backend failed to open video pipeline; falling back to OpenCV backend")

    cap = cv2.VideoCapture(video_path)
    if cap is not None and cap.isOpened():
        log.info("Video backend: opencv")
    else:
        log.error("Failed to open video with OpenCV backend")
    return cap, "opencv"
