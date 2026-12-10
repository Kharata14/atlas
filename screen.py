"""Screen capture for the assistant (Hyprland / any wlroots Wayland compositor).

Screenshots are taken with `grim` and sent to Gemini as JPEG frames. Nothing is captured
unless Gemini calls one of the two tools below, and every capture is printed in the
terminal and shown as a desktop notification, so you always know when your screen left
the laptop.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil

import tools

MAX_WIDTH = int(os.getenv("SCREEN_MAX_WIDTH", "1600"))         # px sent to Gemini
CLICK_MAX_WIDTH = int(os.getenv("CLICK_MAX_WIDTH", "1600"))     # px for finding click targets
JPEG_QUALITY = int(os.getenv("SCREEN_JPEG_QUALITY", "70"))
WATCH_INTERVAL = float(os.getenv("SCREEN_WATCH_INTERVAL", "2"))  # seconds between frames
WATCH_MAX_MINUTES = float(os.getenv("SCREEN_WATCH_MAX_MINUTES", "5"))


_DIFF_SIZE = (32, 18)   # tiny grayscale thumbnail for a fast, cheap frame-difference check


def frame_diff(a: bytes, b: bytes) -> float:
    """How different two JPEG screenshots are, 0 (identical) to 1 (completely different).
    Decodes both to a tiny grayscale thumbnail and averages the pixel difference: a few
    milliseconds, no GPU. Used to decide whether a frame is worth sending anywhere at all,
    before it ever leaves the laptop."""
    from io import BytesIO

    from PIL import Image

    def _thumb(data: bytes) -> bytes:
        return Image.open(BytesIO(data)).convert("L").resize(_DIFF_SIZE).tobytes()

    try:
        ta, tb = _thumb(a), _thumb(b)
    except Exception:
        return 1.0   # can't compare: treat as changed, safer than silently going stale
    return sum(abs(x - y) for x, y in zip(ta, tb)) / (255 * len(ta))


class ScreenError(Exception):
    pass


def _focused_monitor(monitors_json: str, max_width: int = MAX_WIDTH) -> tuple[str | None, float | None]:
    """Return (output name, grim scale) for the focused monitor, or (None, None)."""
    try:
        monitors = json.loads(monitors_json)
    except json.JSONDecodeError:
        return None, None
    mon = next((m for m in monitors if m.get("focused")), monitors[0] if monitors else None)
    if not mon:
        return None, None
    name = mon.get("name")
    hypr_scale = float(mon.get("scale") or 1.0)
    width = float(mon.get("width") or 0)          # physical pixels
    if width <= 0:
        return name, None
    logical_width = width / hypr_scale
    # grim's -s is relative to the logical size; never go above the monitor's native detail.
    grim_scale = min(hypr_scale, max_width / logical_width)
    return name, round(grim_scale, 3)


def grim_command(monitors_json: str | None, max_width: int = MAX_WIDTH) -> list[str]:
    argv = ["grim", "-t", "jpeg", "-q", str(JPEG_QUALITY)]
    if monitors_json:
        name, scale = _focused_monitor(monitors_json, max_width)
        if name:
            argv += ["-o", name]
        if scale:
            argv += ["-s", str(scale)]
    return argv + ["-"]


def focused_geometry(monitors_json: str | None) -> dict | None:
    """Where the focused monitor sits in Hyprland's global (logical) coordinates:
    {"x", "y", "w", "h"}, i.e. what a screenshot of that monitor covers."""
    if not monitors_json:
        return None
    try:
        monitors = json.loads(monitors_json)
    except json.JSONDecodeError:
        return None
    mon = next((m for m in monitors if m.get("focused")), monitors[0] if monitors else None)
    if not mon or not mon.get("width") or not mon.get("height"):
        return None
    scale = float(mon.get("scale") or 1.0)
    w, h = float(mon["width"]) / scale, float(mon["height"]) / scale
    if int(mon.get("transform") or 0) % 2 == 1:     # rotated 90/270 degrees
        w, h = h, w
    return {"x": float(mon.get("x") or 0), "y": float(mon.get("y") or 0), "w": w, "h": h, "scale": scale}


async def capture() -> bytes:
    """Screenshot of the focused monitor as JPEG bytes."""
    jpeg, _ = await capture_with_geometry()
    return jpeg


async def capture_with_geometry(max_width: int = MAX_WIDTH) -> tuple[bytes, dict | None]:
    """Screenshot of the focused monitor, plus where that monitor is (see focused_geometry)."""
    if not shutil.which("grim"):
        raise ScreenError("grim is not installed (sudo pacman -S grim)")
    monitors_json = None
    if shutil.which("hyprctl"):
        rc, out = await tools._run_exec(["hyprctl", "monitors", "-j"])
        if rc == 0:
            monitors_json = out
    proc = await asyncio.create_subprocess_exec(
        *grim_command(monitors_json, max_width),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 10)
    except asyncio.TimeoutError:
        proc.kill()
        raise ScreenError("grim timed out")
    if proc.returncode != 0 or not out:
        raise ScreenError(f"grim failed: {err.decode(errors='replace').strip()[:200]}")
    return out, focused_geometry(monitors_json)


async def capture_region(x: float, y: float, w: float, h: float, scale: float | None = None,
                         quality: int = 90) -> bytes:
    """Full-detail screenshot of one area (global layout coordinates), for zooming in on small things."""
    if not shutil.which("grim"):
        raise ScreenError("grim is not installed (sudo pacman -S grim)")
    argv = ["grim", "-t", "jpeg", "-q", str(quality), "-g", f"{int(x)},{int(y)} {max(1, int(w))}x{max(1, int(h))}"]
    if scale:
        argv += ["-s", f"{scale:g}"]
    proc = await asyncio.create_subprocess_exec(
        *argv, "-", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 10)
    except asyncio.TimeoutError:
        proc.kill()
        raise ScreenError("grim timed out")
    if proc.returncode != 0 or not out:
        raise ScreenError(f"grim (region) failed: {err.decode(errors='replace').strip()[:200]}")
    return out


def declarations() -> list[dict]:
    return [
        {
            "name": "look_at_screen",
            "description": "Take ONE screenshot of the user's current screen and look at it. Use when "
                           "the user asks what is on the screen, asks about something they are looking "
                           "at, or a task clearly needs to see the screen. After calling it, the image "
                           "arrives as your latest video frame.",
            "behavior": "BLOCKING",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "screen_watch",
            "description": "Start or stop continuously watching the user's screen (a new screenshot "
                           f"every {WATCH_INTERVAL:g}s, auto-stops after {WATCH_MAX_MINUTES:g} min). Only "
                           "start it when the user explicitly asks you to keep watching.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {"action": {"type": "STRING", "enum": ["start", "stop"],
                                          "description": "start or stop watching"}},
                "required": ["action"],
            },
        },
    ]


NAMES = {d["name"] for d in declarations()}
