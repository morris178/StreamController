import bz2
import hashlib
import json
import os
import pickle
import struct
import sys
import threading
import time
import zlib
from collections import OrderedDict
from PIL import Image, ImageOps
import cv2
from StreamDeck.ImageHelpers import PILHelper
import indexed_bzip2 as ibz2
from loguru import logger as log

import globals as gl
from src.backend.DeckManagement.Subclasses.video_backend import open_video_capture

VID_CACHE = os.path.join(gl.DATA_PATH, "cache", "videos")
os.makedirs(VID_CACHE, exist_ok=True)
_VIDEO_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_VIDEO_HASH_CACHE_LOCK = threading.Lock()

# Import typing
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from src.backend.DeckManagement.DeckController import DeckController

class BackgroundVideoCache:
    def __init__(self, video_path, deck_controller: "DeckController") -> None:
        self.deck_controller = deck_controller
        self.lock = threading.Lock()

        self.video_path = video_path
        self.cap = None
        self.backend_name = "opencv"
        self._open_capture()
        self.n_frames = self._read_n_frames()
        self.cache = OrderedDict()
        self.last_decoded_frame = None
        self.last_frame_index = -1

        self.video_md5 = self.get_video_hash()

        self.key_layout = self.deck_controller.deck.key_layout()
        self.key_layout_str = f"{self.key_layout[0]}x{self.key_layout[1]}"
        self.key_count = self.deck_controller.deck.key_count()
        self.key_size = self.deck_controller.deck.key_image_format()['size']
        self.spacing = self.deck_controller.key_spacing

        self.cache_stored = False
        self._closed = False
        app_performance_settings = gl.settings_manager.get_app_settings().get("performance", {})
        self.max_cached_frames = int(app_performance_settings.get("background-max-cached-frames", 180))
        self.native_cache = OrderedDict()
        self.max_native_cached_frames = int(app_performance_settings.get("background-max-native-cached-frames", self.max_cached_frames))
        self.pre_render_native_cache = bool(app_performance_settings.get("background-pre-render-native", False))
        self.native_disk_cache_version = 3
        rotation = int(self.deck_controller.deck.get_rotation())
        self.native_disk_cache_dir = os.path.join(
            VID_CACHE,
            "native",
            self.key_layout_str,
            f"{self.video_md5}_rot{rotation}",
        )
        self.native_manifest_path = os.path.join(self.native_disk_cache_dir, "manifest.json")
        self.native_data_path = os.path.join(self.native_disk_cache_dir, "frames.zbin")
        self.native_index_path = os.path.join(self.native_disk_cache_dir, "frames.idx")
        self._native_cache_building = False
        self._native_disk_cache_loaded_logged = False
        self._native_disk_cache_miss_logged = False
        self._native_frame_index: list[tuple[int, int, int]] = []
        self._native_frame_index_loaded = False
        self._native_prefetch_depth = int(app_performance_settings.get("background-native-prefetch-depth", 8))
        self._native_prefetch_lock = threading.Lock()
        self._native_prefetch_event = threading.Event()
        self._native_prefetch_stop = False
        self._native_prefetch_target = -1
        self._native_prefetch_last_hint = -1
        self._native_prefetch_thread: threading.Thread | None = None

        thread = threading.Thread(target=self.load_cache, name="load_video_cache")
        thread.daemon = True
        thread.start()

        if self.is_cache_complete():
            log.info("Cache is complete. Closing the video capture.")
            self.release()
        else:
            log.info("Cache is not complete. Continuing with video capture.")

        self.last_tiles: list[Image.Image] = []

        self.do_caching = gl.settings_manager.get_app_settings().get("performance", {}).get("cache-videos", True)
        self._ensure_native_disk_cache()
        self._start_native_prefetch_thread_if_needed()

    def _open_capture(self) -> None:
        if self.cap is not None:
            self.cap.release()
        target_fps = int(getattr(self, "fps", 0) or 0)
        self.cap, self.backend_name = open_video_capture(self.video_path, target_fps=target_fps)

    def _switch_to_opencv_fallback(self) -> bool:
        if self.cap is not None:
            self.cap.release()
        self.cap = cv2.VideoCapture(self.video_path)
        self.backend_name = "opencv"
        if self.cap is not None and self.cap.isOpened():
            log.warning("GStreamer runtime decode failed; switched background video backend to OpenCV")
            return True
        log.error("Failed to switch background video backend to OpenCV after GStreamer runtime failure")
        return False

    def _read_n_frames(self) -> int:
        if self.cap is None:
            return 0
        n_frames = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if n_frames > 0:
            return n_frames
        # Some backends (notably GStreamer) may not expose frame count;
        # probe once with plain OpenCV for metadata.
        fallback_cap = cv2.VideoCapture(self.video_path)
        fallback_n_frames = int(fallback_cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fallback_cap.release()
        if fallback_n_frames > 0:
            return fallback_n_frames
        return 1

    def _seek_to_frame(self, n: int) -> bool:
        if self.cap is None:
            return False
        seek_ok = self.cap.set(cv2.CAP_PROP_POS_FRAMES, n)
        if seek_ok:
            return True
        # Non-seekable backend path: reopen capture and decode from start.
        self._open_capture()
        self.last_frame_index = -1
        return True

    def get_tiles(self, n):
        if self._closed:
            return [self.deck_controller.generate_alpha_key() for _ in range(self.deck_controller.deck.key_count())]
        # Check if cache is available (video may have been closed)
        if not hasattr(self, 'cache') or self.cache is None:
            return [self.deck_controller.generate_alpha_key() for _ in range(self.deck_controller.deck.key_count())]
        
        n = min(n, self.n_frames - 1)
        tiles = None
        with self.lock:
            if self.is_cache_complete():
                if self.cap is not None:
                    self.cap.release()
                return self.cache.get(n, None)
            
            # Otherwise, continue with video capture
            # Check if the frame is already decoded
            if n in self.cache:
                return self.cache[n]
            
            # If the requested frame is before the last decoded one, reset the capture
            if n < self.last_frame_index:
                if self._seek_to_frame(n):
                    self.last_frame_index = n - 1
                else:
                    self.last_frame_index = -1

            # Decode frames until the nth frame
            tried_runtime_failover = False
            while self.last_frame_index < n:
                success, frame = self.cap.read()
                if not success:
                    if self.backend_name == "gstreamer" and not tried_runtime_failover:
                        tried_runtime_failover = True
                        if self._switch_to_opencv_fallback():
                            continue
                    break  # Reached the end of the video
                self.last_frame_index += 1
                
                frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)  
                pil_image = Image.fromarray(frame_rgb)

                # Resize the image
                full_sized = self.create_full_deck_sized_image(pil_image)

                tiles: list[Image.Image] = []
                for key in range(self.key_count):
                    current_tiles = self.crop_key_image_from_deck_sized_image(full_sized, key)
                    tiles.append(current_tiles)

                if self.do_caching and self.cache is not None:
                    self.cache[self.last_frame_index] = tiles
                    self._trim_cache_to_limit()
                self.last_tiles = tiles
                

                full_sized.close()
                pil_image.close()


        # Return the last decoded frame if the nth frame is not available
        if len(self.last_tiles) > 0:
            tiles = self.last_tiles
        if tiles is None:
            tiles = [self.deck_controller.generate_alpha_key() for _ in range(self.deck_controller.deck.key_count())]
        
        if self.cache is not None:
            return self.cache.get(n, tiles)
        return tiles

    def get_tiles_for_keys(self, n: int, key_indices: list[int]) -> dict[int, Image.Image]:
        if self._closed or not key_indices:
            return {}
        if not hasattr(self, "cache") or self.cache is None:
            return {}

        normalized_keys = sorted({k for k in key_indices if 0 <= k < self.key_count})
        if not normalized_keys:
            return {}

        n = min(n, self.n_frames - 1)
        with self.lock:
            if self.is_cache_complete():
                if self.cap is not None:
                    self.cap.release()
                frame_tiles = self.cache.get(n, None)
                if frame_tiles is None:
                    return {}
                return {k: frame_tiles[k].copy() for k in normalized_keys}

            if n in self.cache:
                frame_tiles = self.cache[n]
                return {k: frame_tiles[k].copy() for k in normalized_keys}

            if n < self.last_frame_index:
                if self._seek_to_frame(n):
                    self.last_frame_index = n - 1
                else:
                    self.last_frame_index = -1

            tried_runtime_failover = False
            subset_tiles: dict[int, Image.Image] | None = None
            while self.last_frame_index < n:
                success, frame = self.cap.read()
                if not success:
                    if self.backend_name == "gstreamer" and not tried_runtime_failover:
                        tried_runtime_failover = True
                        if self._switch_to_opencv_fallback():
                            continue
                    break
                self.last_frame_index += 1

                frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                pil_image = Image.fromarray(frame_rgb)
                full_sized = self.create_full_deck_sized_image(pil_image)

                if self.last_frame_index == n:
                    subset_tiles = {k: self.crop_key_image_from_deck_sized_image(full_sized, k) for k in normalized_keys}
                elif self.do_caching and self.cache is not None:
                    # Preserve original caching behavior for intermediate frames only when full frame caching is enabled.
                    tiles: list[Image.Image] = []
                    for key in range(self.key_count):
                        tiles.append(self.crop_key_image_from_deck_sized_image(full_sized, key))
                    self.cache[self.last_frame_index] = tiles
                    self._trim_cache_to_limit()
                    self.last_tiles = tiles

                full_sized.close()
                pil_image.close()

            if subset_tiles is not None:
                return subset_tiles

        return {}
    
    def create_full_deck_sized_image(self, frame: Image.Image) -> Image.Image:
        key_rows, key_cols = self.key_layout
        key_width, key_height = self.key_size
        spacing_x, spacing_y = self.spacing
        key_width *= key_cols
        key_height *= key_rows

        # Compute the total number of extra non-visible pixels that are obscured by
        # the bezel of the StreamDeck.
        spacing_x *= key_cols - 1
        spacing_y *= key_rows - 1

        # Compute final full deck image size, based on the number of buttons and
        # obscured pixels.
        full_deck_image_size = (key_width + spacing_x, key_height + spacing_y)

        # Resize the image to suit the StreamDeck's full image size. We use the
        # helper function in Pillow's ImageOps module so that the image's aspect
        # ratio is preserved.
        return ImageOps.fit(frame, full_deck_image_size, Image.Resampling.HAMMING)
    
    def crop_key_image_from_deck_sized_image(self, image: Image.Image, key):
        # deck = self.deck_controller.deck
        key_rows, key_cols = self.key_layout
        key_width, key_height = self.key_size
        spacing_x, spacing_y = self.spacing

        # Determine which row and column the requested key is located on.
        row = key // key_cols
        col = key % key_cols

        # Compute the starting X and Y offsets into the full size image that the
        # requested key should display.
        start_x = col * (key_width + spacing_x)
        start_y = row * (key_height + spacing_y)

        # Compute the region of the larger deck image that is occupied by the given
        # key, and crop out that segment of the full image.
        region = (start_x, start_y, start_x + key_width, start_y + key_height)
        segment = image.crop(region)

        # Create a new key-sized image, and paste in the cropped section of the
        # larger image.

        return segment

    def get_video_hash(self) -> str:
        try:
            stat = os.stat(self.video_path)
            cache_key = (self.video_path, int(stat.st_mtime_ns), int(stat.st_size))
        except Exception:
            cache_key = None

        if cache_key is not None:
            with _VIDEO_HASH_CACHE_LOCK:
                cached_hash = _VIDEO_HASH_CACHE.get(cache_key)
            if cached_hash is not None:
                return cached_hash

        sha1sum = hashlib.md5()
        with open(self.video_path, 'rb') as video:
            block = video.read(2**16)
            while len(block) != 0:
                sha1sum.update(block)
                block = video.read(2**16)
            digest = sha1sum.hexdigest()

        if cache_key is not None:
            with _VIDEO_HASH_CACHE_LOCK:
                _VIDEO_HASH_CACHE[cache_key] = digest
        return digest
        
    def save_cache_threaded(self):
        t = threading.Thread(target=self.save_cache, name="save_video_cache")
        t.start()
        
    @log.catch
    def save_cache(self):
        """
        Store cache using pickle
        """
        if self.cache_stored:
            return
        self.cache_stored = True
        
        start = time.time()
        cache_path = os.path.join(VID_CACHE, self.key_layout_str, f"{self.video_md5}.cache")
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)

        data = self.cache.copy()

        with bz2.open(cache_path, "wb") as f:
            pickle.dump(data, f)

        log.success(f"Saved cache in {time.time() - start:.2f} seconds")
        self.last_save = time.time()
        del data


    @log.catch
    def load_cache(self, key_index: int = None):
        if self._closed:
            return
        cache_path = os.path.join(VID_CACHE, self.key_layout_str, f"{self.video_md5}.cache")
        if not os.path.exists(cache_path):
            return
        
        # with open(os.path.join(VID_CACHE, "3x5", f"{self.video_md5}.pkl"), "rb") as f:
            # self.cache = pickle.load(f)
        
        # return
        _time = time.time()
        try:
            with ibz2.open(cache_path, parallelization=os.cpu_count()) as f:
                loaded_cache = pickle.load(f)
            with self.lock:
                if self._closed:
                    return
                self.cache = OrderedDict(sorted(loaded_cache.items(), key=lambda x: x[0]))
                self._trim_cache_to_limit()
            del loaded_cache
            log.success(f"Loaded cache in {time.time() - _time:.2f} seconds")
        except Exception as e:
            os.remove(cache_path)
            log.error(f"Failed to load cache: {e}")
            return

        self._ensure_native_disk_cache()

    def is_cache_complete(self) -> bool:
        if not hasattr(self, 'cache') or self.cache is None:
            return False
        if self.n_frames != len(self.cache):
            return False
        
        for key in self.cache:
            if len(self.cache[key]) != self.key_count:
                return False

        return True

    def _trim_cache_to_limit(self) -> None:
        # Disabled for legacy frame cache to preserve smooth/low-CPU looped
        # background video playback behavior (full cache can become complete).
        return

    def _trim_native_cache_to_limit(self) -> None:
        if self.native_cache is None:
            return
        if self.max_native_cached_frames <= 0:
            return
        while len(self.native_cache) > self.max_native_cached_frames:
            self.native_cache.popitem(last=False)

    def _store_native_cache_frame(self, frame_index: int, native_tiles: list[bytes]) -> None:
        if self.native_cache is None:
            return
        self.native_cache[frame_index] = native_tiles
        self.native_cache.move_to_end(frame_index)
        self._trim_native_cache_to_limit()

    def _decode_native_tiles_from_bytes(self, payload: bytes) -> list[bytes]:
        if self.key_count <= 0:
            return []
        header_len = self.key_count * 4
        if len(payload) < header_len:
            raise ValueError(f"native frame payload too small: got {len(payload)}, header={header_len}")
        lengths = struct.unpack(f"<{self.key_count}I", payload[:header_len])
        body = payload[header_len:]
        expected_size = sum(lengths)
        if len(body) != expected_size:
            raise ValueError(f"native frame payload body mismatch: got {len(body)}, expected {expected_size}")
        tiles: list[bytes] = []
        pos = 0
        for tile_len in lengths:
            tiles.append(body[pos:pos + tile_len])
            pos += tile_len
        return tiles

    def _load_native_frame_from_disk(self, frame_index: int) -> list[bytes] | None:
        if not self._native_disk_cache_complete():
            return None
        if not self._load_native_frame_index():
            return None
        if frame_index < 0 or frame_index >= len(self._native_frame_index):
            return None

        try:
            offset, compressed_len, raw_len = self._native_frame_index[frame_index]
            with open(self.native_data_path, "rb") as f:
                f.seek(offset)
                compressed = f.read(compressed_len)
            raw = zlib.decompress(compressed)
            if len(raw) != raw_len:
                raise ValueError(f"native frame raw size mismatch: got {len(raw)}, expected {raw_len}")
            native_tiles = self._decode_native_tiles_from_bytes(raw)
            if not self._native_disk_cache_loaded_logged:
                log.info("Streaming background frames from native disk cache")
                self._native_disk_cache_loaded_logged = True
            return native_tiles
        except Exception as e:
            log.warning(f"Failed to load native cached frame {frame_index}: {e}")
            return None

    def prefetch_native_frames(self, current_frame: int) -> None:
        if self._native_prefetch_depth <= 0:
            return
        if current_frame < 0:
            return
        if self._native_prefetch_last_hint == current_frame:
            return
        self._native_prefetch_last_hint = current_frame
        with self._native_prefetch_lock:
            self._native_prefetch_target = current_frame
        self._native_prefetch_event.set()

    def get_native_tiles(self, n: int, deck, rotation: int) -> list[bytes]:
        if self._closed:
            return []
        n = min(n, self.n_frames - 1)
        if n < 0:
            return []

        cached = self.native_cache.get(n)
        if cached is not None:
            self.native_cache.move_to_end(n)
            self.prefetch_native_frames(n)
            return cached

        if self.pre_render_native_cache and self._native_disk_cache_complete():
            native_tiles = self._load_native_frame_from_disk(n)
            if native_tiles is not None:
                self._store_native_cache_frame(n, native_tiles)
                self.prefetch_native_frames(n)
                return native_tiles
            elif not self._native_disk_cache_miss_logged:
                log.warning("Native disk cache manifest is complete but one or more frame records are unreadable")
                self._native_disk_cache_miss_logged = True

        tiles = self.get_tiles(n)
        if not tiles:
            return []

        native_tiles = []
        for tile in tiles:
            rgb_image = tile.convert("RGB").rotate(rotation)
            native_tiles.append(PILHelper.to_native_key_format(deck, rgb_image))
            rgb_image.close()

        self._store_native_cache_frame(n, native_tiles)
        return native_tiles

    def close(self) -> None:
        import gc
        self._closed = True
        self._native_prefetch_stop = True
        self._native_prefetch_event.set()
        if self._native_prefetch_thread is not None and self._native_prefetch_thread.is_alive():
            self._native_prefetch_thread.join(timeout=0.5)
        with self.lock:
            if self.cap is not None:
                self.cap.release()

        if hasattr(self, 'cache') and self.cache is not None:
            for n in list(self.cache.keys()):
                for f in self.cache[n]:
                    if f is not None:
                        f.close()

            self.cache.clear()
        if hasattr(self, "last_tiles") and self.last_tiles is not None:
            for tile in self.last_tiles:
                if tile is not None:
                    tile.close()
            self.last_tiles = []
        if hasattr(self, "native_cache") and self.native_cache is not None:
            self.native_cache.clear()
        self.cache = None
        gc.collect()

    def _load_native_manifest(self) -> dict | None:
        if not os.path.isfile(self.native_manifest_path):
            return None
        try:
            with open(self.native_manifest_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log.warning(f"Failed to read native manifest: {e}")
            return None

    def _load_native_frame_index(self) -> bool:
        if self._native_frame_index_loaded:
            return True
        if not os.path.isfile(self.native_index_path):
            return False
        try:
            with open(self.native_index_path, "rb") as f:
                data = f.read()
            record_size = struct.calcsize("<QII")
            if len(data) % record_size != 0:
                raise ValueError("invalid native frame index length")
            self._native_frame_index = [
                struct.unpack_from("<QII", data, offset)
                for offset in range(0, len(data), record_size)
            ]
            self._native_frame_index_loaded = True
            return True
        except Exception as e:
            log.warning(f"Failed to load native frame index: {e}")
            self._native_frame_index = []
            self._native_frame_index_loaded = False
            return False

    def _start_native_prefetch_thread_if_needed(self) -> None:
        if not self.pre_render_native_cache:
            return
        if self._native_prefetch_depth <= 0:
            return
        if self._native_prefetch_thread is not None and self._native_prefetch_thread.is_alive():
            return
        if not self._native_disk_cache_complete():
            return
        self._native_prefetch_thread = threading.Thread(
            target=self._native_prefetch_worker,
            name="native_bg_prefetch",
            daemon=True,
        )
        self._native_prefetch_thread.start()

    def _native_prefetch_worker(self) -> None:
        while not self._native_prefetch_stop and not self._closed:
            self._native_prefetch_event.wait(0.5)
            self._native_prefetch_event.clear()
            if self._native_prefetch_stop or self._closed:
                return
            with self._native_prefetch_lock:
                start_frame = self._native_prefetch_target
            if start_frame < 0 or self.n_frames <= 0:
                continue

            for step in range(1, self._native_prefetch_depth + 1):
                if self._native_prefetch_stop or self._closed:
                    return
                if self.n_frames <= 0:
                    break
                frame_index = start_frame + step
                if getattr(self, "loop", True):
                    frame_index %= self.n_frames
                elif frame_index >= self.n_frames:
                    break

                if self.native_cache.get(frame_index) is not None:
                    self.native_cache.move_to_end(frame_index)
                    continue

                native_tiles = self._load_native_frame_from_disk(frame_index)
                if native_tiles is None:
                    break
                self._store_native_cache_frame(frame_index, native_tiles)

    def _native_disk_cache_complete(self) -> bool:
        manifest = self._load_native_manifest()
        if not manifest:
            return False
        if manifest.get("version") != self.native_disk_cache_version:
            return False
        manifest_n_frames = int(manifest.get("n_frames", -1))
        if manifest_n_frames <= 0:
            return False
        if int(manifest.get("key_count", -1)) != int(self.key_count):
            return False
        if int(manifest.get("rotation", -9999)) != int(self.deck_controller.deck.get_rotation()):
            return False
        if not bool(manifest.get("complete", False)):
            return False
        if not os.path.isfile(self.native_data_path) or not os.path.isfile(self.native_index_path):
            return False
        if manifest_n_frames != int(self.n_frames):
            log.info(f"Using native disk cache frame count {manifest_n_frames} (metadata reported {self.n_frames})")
            self.n_frames = manifest_n_frames
        return True

    def _ensure_native_disk_cache(self) -> None:
        if not self.pre_render_native_cache:
            return
        if self._closed:
            return
        if self.n_frames <= 0:
            return
        if self._native_cache_building:
            return
        if self._native_disk_cache_complete():
            log.info("Native background disk cache is complete; playback will stream compressed pre-rendered frames")
            self._start_native_prefetch_thread_if_needed()
            return
        self._native_cache_building = True
        try:
            self._build_native_disk_cache()
        finally:
            self._native_cache_building = False
        self._start_native_prefetch_thread_if_needed()

    def _write_native_manifest(self, complete: bool) -> None:
        os.makedirs(self.native_disk_cache_dir, exist_ok=True)
        manifest = {
            "version": self.native_disk_cache_version,
            "video_md5": self.video_md5,
            "n_frames": int(self.n_frames),
            "key_count": int(self.key_count),
            "rotation": int(self.deck_controller.deck.get_rotation()),
            "compression": "zlib",
            "payload_format": "u32_lengths+concat",
            "complete": bool(complete),
        }
        with open(self.native_manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)

    def _build_native_disk_cache(self) -> None:
        os.makedirs(self.native_disk_cache_dir, exist_ok=True)
        for entry in os.listdir(self.native_disk_cache_dir):
            if entry.endswith(".bin.bz2") or entry in {"frames.zbin", "frames.idx", "frames.zbin.tmp", "frames.idx.tmp"}:
                try:
                    os.remove(os.path.join(self.native_disk_cache_dir, entry))
                except OSError:
                    pass
        self._native_frame_index = []
        self._native_frame_index_loaded = False
        self._write_native_manifest(complete=False)

        cap, backend_name = open_video_capture(self.video_path, target_fps=None)
        if cap is None or not cap.isOpened():
            log.warning("Native background pre-render skipped: failed to open capture")
            return

        rotation = int(self.deck_controller.deck.get_rotation())
        target = int(self.n_frames)
        log.info(f"Building native background disk cache before playback: frames={target}, backend={backend_name}")

        frames_written = 0
        index_records: list[tuple[int, int, int]] = []
        data_tmp_path = f"{self.native_data_path}.tmp"
        idx_tmp_path = f"{self.native_index_path}.tmp"
        data_file = open(data_tmp_path, "wb")
        for frame_index in range(target):
            if self._closed:
                cap.release()
                data_file.close()
                return

            success, frame = cap.read()
            if not success:
                log.warning(f"Native pre-render stopped early at frame {frame_index}/{target}")
                break

            frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            pil_image = Image.fromarray(frame_rgb)
            full_sized = self.create_full_deck_sized_image(pil_image)
            pil_image.close()

            native_tiles = []
            for key in range(self.key_count):
                tile = self.crop_key_image_from_deck_sized_image(full_sized, key)
                rgb_image = tile.convert("RGB").rotate(rotation)
                native_tiles.append(PILHelper.to_native_key_format(self.deck_controller.deck, rgb_image))
                rgb_image.close()
                tile.close()
            full_sized.close()
            lengths = [len(tile) for tile in native_tiles]
            raw_payload = struct.pack(f"<{self.key_count}I", *lengths) + b"".join(native_tiles)
            compressed_payload = zlib.compress(raw_payload, level=1)
            offset = data_file.tell()
            data_file.write(compressed_payload)
            index_records.append((offset, len(compressed_payload), len(raw_payload)))

            frames_written += 1
            if frame_index > 0 and frame_index % 300 == 0:
                log.info(f"Native pre-render progress: {frame_index}/{target}")

        cap.release()
        data_file.close()
        with open(idx_tmp_path, "wb") as idx_file:
            for offset, compressed_len, raw_len in index_records:
                idx_file.write(struct.pack("<QII", offset, compressed_len, raw_len))
        os.replace(data_tmp_path, self.native_data_path)
        os.replace(idx_tmp_path, self.native_index_path)
        self._native_frame_index = index_records
        self._native_frame_index_loaded = True
        complete = frames_written >= target
        if frames_written > 0:
            self.n_frames = frames_written
        self._write_native_manifest(complete=complete)
        if complete:
            log.info(f"Finished native background disk cache: {frames_written} frame(s)")
        else:
            log.warning(f"Native background disk cache incomplete: {frames_written}/{target} frame(s)")

    def release(self) -> None:
        with self.lock:
            if self.cap is not None:
                self.cap.release()
