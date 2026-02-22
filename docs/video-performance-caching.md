# Video Performance and Caching Notes

This document summarizes the video rendering and caching changes introduced on the `feat/daemon-only-mode` branch to improve daemon-only background video performance and page switching.

## Goals

- Fix incorrect video playback pacing (slow/fast playback artifacts).
- Reduce daemon CPU usage for background video pages.
- Support GPU-backed decoding through GStreamer where available.
- Avoid repeated per-frame PIL/compositing work at runtime by caching.
- Preserve correct behavior for dynamic/plugin-driven cells.

## Video Backend Selection

New backend selection path (`src/backend/DeckManagement/Subclasses/video_backend.py`):

- `auto`
- `opencv`
- `gstreamer` (native GStreamer via `gi.repository.Gst`)

Behavior:

- Try native GStreamer first (multiple pipeline variants).
- Retry GStreamer without GPU preference if GPU path fails.
- Fall back to OpenCV if GStreamer cannot decode.
- Logs now clearly indicate backend selection and fallback reasons.

Settings added (Performance):

- Video render backend
- Prefer GPU decode
- Pre-render native background frames

## GStreamer Backend

Native GStreamer capture (`src/backend/DeckManagement/Subclasses/gst_capture.py`) includes:

- appsink-based frame delivery
- multiple pipeline variants and runtime failover handling
- FPS capping support via `videorate`
- periodic read FPS debug metrics (`[gst-capture] ... read_fps=...`)

Important:

- GStreamer availability depends on system plugins (`gst-plugins-good`, `gst-libav`, etc.).
- If unavailable/unsupported, StreamController falls back to OpenCV.

## Background Native Disk Cache (Per-Video)

Background video cache (`src/backend/DeckManagement/Subclasses/background_video_cache.py`) now supports:

- one-time pre-render before playback (when enabled)
- native key payload cache on disk
- indexed streaming reads during playback
- prefetch/ring-buffer behavior for native frames

Current native background disk cache format:

- `manifest.json`
- `frames.zbin`
- `frames.idx`

Playback can use a "native-only" path (daemon-only, hidden UI, all keys fast-path eligible), which skips per-frame PIL tile decode entirely.

## Mixed Native Background Path

When some keys cannot use the background fast path:

- fast-path keys use native background cache
- only blocking keys decode/crop background tiles
- blocker diagnostics are logged (one-time) with reasons

This reduces runtime decode/compositing work on partially dynamic pages.

## Full-Layout Native Cache (Composited)

For overlay-heavy pages, a full-layout composited cache was added in `DeckController.BackgroundVideo`:

- caches final native bytes for static keys (after PIL compositing)
- leaves dynamic keys live-rendered
- daemon-only playback streams cached static keys directly

Current full-layout native disk cache format (raw, no compression for minimal CPU overhead):

- `manifest.json`
- `frames.raw`
- `frames.idx`

Dynamic key classification currently excludes these from full-layout composited caching:

- key video
- scrolling labels
- actions overriding `ActionCore.on_tick` (plugin-ticking cells, e.g. graphs)

Runtime-only transient dynamics (not cache-shaping):

- pressed state
- overlay visibility

## Dynamic Background Tile Cache (For Dynamic Cells)

To avoid runtime video re-decode for dynamic/plugin cells on full-layout pages:

- per-frame background tiles for dynamic keys are cached separately
- those tiles are persisted to disk and loaded on page revisit/restart
- dynamic cells composite live on top of cached background tiles

Current dynamic background tile disk cache format (raw RGBA tiles):

- `dynamic_bg_manifest.json`
- `dynamic_bg_frames.raw`
- `dynamic_bg_frames.idx`

## Shared Video Frame Continuity Across Pages

If multiple pages use the same background video:

- frame position is shared by `video_md5` on the `DeckController`
- switching between pages preserves playback continuity (same video continues near same frame)

Note:

- cache-building operations restore/persist the shared frame position when complete to avoid resetting playback progress.

## Warmup Worker (Safe Background Warmup)

Daemon-only warmup worker in `DeckController`:

- scans all page JSONs and deck-global background config
- collects unique background video paths
- prebuilds native background disk caches in the background

Limitations:

- This warmup only prebuilds background-native caches.
- It does not yet build full-layout composited caches for inactive pages in a headless render context.

## Known Tradeoffs / Current Limitations

- First visit to a page may still build full-layout cache and/or dynamic background tile cache if missing.
- Full-layout and dynamic background caches are page-specific (by page path + video hash + rotation).
- Inactive-page full-layout warmup is not implemented yet (would require an isolated render context).
- Raw cache formats optimize runtime CPU, but use more disk space.

## Useful Log Lines

Background cache:

- `Native background disk cache is complete; playback will stream compressed pre-rendered frames`
- `Streaming background frames from native disk cache`

Playback mode selection:

- `Using native disk cache only path for background playback ...`
- `Using mixed native background path; decoding only blocking keys: ...`
- `Using full-layout native cache path for background playback ...`

Full-layout cache:

- `Loaded full-layout native cache from disk: page=...`
- `Saved full-layout native cache to disk: page=...`
- `Full-layout disk cache miss for page '...': ...`

Dynamic background tile cache:

- `Loaded dynamic background tile cache from disk: page=...`
- `Saved dynamic background tile cache to disk: page=...`

