"""Mouse and keyboard control for Atlas: click what you describe, press keys, scroll.

How "click the video with a man in the thumbnail" works:
  0. try the accessibility tree first (atspi.py) -- instant, no screenshot, exact element, but
     only works for apps that expose one (see atspi.py for what that takes)
  1. otherwise: take a fresh screenshot of the focused monitor (screen.py)
  2. a Gemini vision model finds that element and returns its box on the image
  3. Hyprland moves the cursor to the middle of the box, ydotool clicks
  4. Atlas gets a new screenshot so he can check the result and continue

Needs: grim, hyprctl, ydotool (+ its user service), wtype. install.sh sets them up.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from pathlib import Path

from google.genai import types

import atspi
import hypr
import local_vision
import permissions
import screen
import tools

# Models that find things on screenshots, best first. Each has its own (free-tier) quota; when one
# runs out, Atlas moves on to the next. ATLAS_VISION_MODELS in .env overrides the list.
VISION_MODELS = [m.strip() for m in os.getenv(
    "ATLAS_VISION_MODELS",
    os.getenv("ATLAS_VISION_MODEL", "") or
    "gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-2.5-flash,gemini-2.5-flash-lite",
).split(",") if m.strip()]
VISION_MODEL = VISION_MODELS[0]          # kept for doctor.py / messages
RISKS = {"none", "payment", "send", "delete", "install", "security"}

BUTTONS = {"click": "0xC0", "right_click": "0xC1", "middle_click": "0xC2", "double_click": "0xC0"}

LOCATE_PROMPT = """This is a screenshot of a computer screen. Find the ONE element the user wants: "{target}"

Rules:
- Pick exactly one element. If several match, take the most prominent one, or the first in reading
  order (top to bottom, left to right), unless the description says which ("the second video",
  "the one on the right", "the bigger button").
- box_2d is [ymin, xmin, ymax, xmax] as integers normalized to 0-1000 relative to this image.
- risk says what clicking it would probably do:
  "payment"  = buy, pay, subscribe, confirm an order or donation, spend money or in-app currency
  "send"     = send a message / email / comment, post or publish something
  "delete"   = delete or remove something, uninstall, empty trash
  "install"  = install or download and run software, add a browser extension
  "security" = change passwords or account / security settings, accept a permission or security prompt
  "none"     = anything else (open, play, navigate, search, switch tab, like, scroll...)
- If nothing on the screen matches, set found to false.

Answer with JSON only:
{{"found": true, "box_2d": [ymin, xmin, ymax, xmax], "label": "what you found, in a few words", "risk": "none"}}"""


class ControlError(Exception):
    pass


# ------------------------------------------------------------------------ locating

def _parse_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ControlError(f"vision model gave no JSON: {text[:120]!r}")
    return json.loads(match.group(0))


_no_thinking: set[str] = set()          # models that reject a thinking level
_cooldown: dict[str, float] = {}         # model -> time.monotonic() when it may be tried again


class QuotaExhausted(ControlError):
    pass


ZOOM_NOTE = ("This image is a zoomed-in part of the screen, cut out around where the element should be. "
             "Give the box relative to THIS image. ")


def _status(exc: Exception) -> int | None:
    code = getattr(exc, "code", None)
    return code if isinstance(code, int) else None


def _quota_wait(exc: Exception) -> float:
    """How long to leave a model alone after a 429: until its per-minute window ends, or an hour
    for a per-day limit (it resets once a day; we just check back hourly)."""
    text = str(exc)
    if "PerDay" in text or "per day" in text.lower():
        return 3600.0
    match = re.search(r"retry in ([\d.]+)s", text) or re.search(r"'retryDelay': '(\d+)s'", text)
    return min(float(match.group(1)) + 1, 120.0) if match else 60.0


def quota_status() -> dict:
    now = time.monotonic()
    return {m: ("resting for %ds" % (_cooldown[m] - now)) if _cooldown.get(m, 0) > now else "available"
            for m in VISION_MODELS}


async def _ask(client, model: str, contents) -> str:
    base = dict(response_mime_type="application/json", temperature=0,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
    if model not in _no_thinking:
        try:
            response = await client.aio.models.generate_content(
                model=model, contents=contents,
                config=types.GenerateContentConfig(**base, thinking_config=types.ThinkingConfig(thinking_level="low")))
            return response.text
        except Exception as exc:
            # only a "bad request" that mentions thinking means the model doesn't support it
            if _status(exc) == 400 and "think" in str(exc).lower():
                _no_thinking.add(model)
            else:
                raise
    response = await client.aio.models.generate_content(
        model=model, contents=contents, config=types.GenerateContentConfig(**base))
    return response.text


async def locate(client, jpeg: bytes, target: str, zoomed: bool = False, use_local: bool = True) -> dict:
    """Ask a vision model where `target` is. Returns {"found", "box_2d", "label", "risk", "model"}.
    The local model (local_vision.py) goes first: free and no quota. Gemini is asked only when it
    can't be used right now or doesn't find the target; then we fall through the VISION_MODELS list
    when a model is out of quota or unavailable."""
    local = await local_vision.locate(jpeg, target, zoomed=zoomed) if use_local else None
    if local and local["found"]:
        return local
    if local_vision.only() and use_local:
        if local is None:
            raise ControlError("the local screen-reading model isn't available (is Ollama running? "
                               "sudo systemctl start ollama). Look at the screen with look_at_screen and "
                               "call click_on again with point=[y, x].")
        return {"found": False, "model": local["model"]}
    if local is not None:
        print(f"   (local model {'gave an unusable answer' if local.get('unusable') else 'did not find it'}; "
              "asking Gemini)", flush=True)
    prompt = LOCATE_PROMPT.format(target=target.replace('"', "'"))
    contents = [types.Part.from_bytes(data=jpeg, mime_type="image/jpeg"),
                (ZOOM_NOTE + prompt) if zoomed else prompt]
    errors = []
    for model in VISION_MODELS:
        if _cooldown.get(model, 0) > time.monotonic():
            continue
        try:
            text = await _ask(client, model, contents)
        except Exception as exc:
            status = _status(exc)
            if status == 429 or "RESOURCE_EXHAUSTED" in str(exc):
                _cooldown[model] = time.monotonic() + _quota_wait(exc)
                print(f"   ({model}: quota used up, trying the next model)", flush=True)
                errors.append(f"{model}: quota used up")
                continue
            if status in (404, 400, 403, 500, 503) or status is None:
                _cooldown[model] = time.monotonic() + (3600 if status in (404, 403) else 30)
                print(f"   ({model} failed: {str(exc)[:120]})", flush=True)
                errors.append(f"{model}: {str(exc)[:80]}")
                continue
            raise ControlError(f"vision model {model} failed: {exc}") from exc
        data = _parse_json(text)
        if not data.get("found"):
            return {"found": False, "model": model}
        box = data.get("box_2d")
        if (not isinstance(box, list) or len(box) != 4
                or not all(isinstance(v, (int, float)) and 0 <= v <= 1000 for v in box)
                or box[0] >= box[2] or box[1] >= box[3]):
            raise ControlError(f"vision model returned a bad box: {box}")
        risk = str(data.get("risk") or "").lower()
        if risk not in RISKS:                        # unknown answer: treat as risky, to be safe
            risk = "security" if data.get("risky", True) else "none"
        return {"found": True, "box_2d": [int(v) for v in box], "model": model,
                "label": str(data.get("label") or target)[:80], "risk": risk}
    if errors and all("quota" in e for e in errors) or not errors:
        raise QuotaExhausted(
            "All screen-reading models are out of free quota for now (" + "; ".join(errors or ["all resting"]) +
            "). Look at the screen with look_at_screen and call click_on again with point=[y, x] "
            "(0-1000 on that screenshot).")
    raise ControlError("no vision model worked: " + "; ".join(errors))


def box_center_on_screen(box: list[int], geometry: dict) -> tuple[int, int]:
    """Centre of a 0-1000 normalized [ymin, xmin, ymax, xmax] box in global screen coordinates."""
    ymin, xmin, ymax, xmax = box
    cx = (xmin + xmax) / 2000
    cy = (ymin + ymax) / 2000
    return round(geometry["x"] + cx * geometry["w"]), round(geometry["y"] + cy * geometry["h"])


# ---------------------------------------------------------------- mouse / keyboard

async def move_cursor(x: int, y: int) -> None:
    try:
        await hypr.move_cursor(x, y)
    except hypr.HyprError as exc:
        raise ControlError(f"couldn't move the cursor: {exc}") from exc


def _ydotool_env() -> dict:
    env = os.environ.copy()
    if "YDOTOOL_SOCKET" not in env:
        for candidate in (Path(os.getenv("XDG_RUNTIME_DIR", "/nonexistent")) / ".ydotool_socket",
                          Path("/tmp/.ydotool_socket")):
            if candidate.exists():
                env["YDOTOOL_SOCKET"] = str(candidate)
                break
    return env


async def click(action: str = "click") -> None:
    if action == "hover":
        return
    if not shutil.which("ydotool"):
        raise ControlError("ydotool isn't installed; re-run install.sh")
    argv = ["ydotool", "click"]
    if action == "double_click":
        argv += ["-r", "2", "-d", "80"]
    argv.append(BUTTONS.get(action, "0xC0"))
    proc = await asyncio.create_subprocess_exec(
        *argv, env=_ydotool_env(), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 5)
    except asyncio.TimeoutError:
        proc.kill()
        raise ControlError("ydotool didn't answer within 5 s (is its service running? "
                           "systemctl --user restart ydotool)")
    text = out.decode(errors="replace").strip()
    if proc.returncode != 0 or "failed to connect" in text.lower() or "not running" in text.lower():
        raise ControlError("ydotool couldn't click (is its service running? "
                           f"systemctl --user enable --now ydotool): {text[:160]}")


KEY_NAMES = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "tab": "Tab",
    "space": "space", "backspace": "BackSpace", "delete": "Delete", "del": "Delete",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right", "home": "Home", "end": "End",
    "pageup": "Page_Up", "page_up": "Page_Up", "pagedown": "Page_Down", "page_down": "Page_Down",
    "insert": "Insert", "menu": "Menu", "plus": "plus", "minus": "minus", "slash": "slash",
    "period": "period", "comma": "comma",
}
MODIFIERS = {"ctrl": "ctrl", "control": "ctrl", "shift": "shift", "alt": "alt",
             "super": "logo", "win": "logo", "meta": "logo", "logo": "logo", "altgr": "altgr"}


def parse_combo(combo: str) -> tuple[list[str], str]:
    parts = [p.strip() for p in combo.strip().split("+") if p.strip()]
    if not parts:
        raise ControlError("empty key combo")
    *mods, key = parts
    mod_names = []
    for m in mods:
        if m.lower() not in MODIFIERS:
            raise ControlError(f"unknown modifier {m!r} (use ctrl, shift, alt, super)")
        mod_names.append(MODIFIERS[m.lower()])
    low = key.lower()
    if low in KEY_NAMES:
        keysym = KEY_NAMES[low]
    elif re.fullmatch(r"f([1-9]|1[0-2])", low):
        keysym = low.upper()
    elif re.fullmatch(r"[a-z0-9]", low):
        keysym = low
    elif re.fullmatch(r"[A-Za-z_]{2,20}", key):
        keysym = key          # already an XKB keysym name, e.g. Page_Down
    else:
        raise ControlError(f"unknown key {key!r}")
    return mod_names, keysym


async def press(combo: str) -> None:
    if not shutil.which("wtype"):
        raise ControlError("wtype isn't installed; re-run install.sh")
    mods, keysym = parse_combo(combo)
    argv = ["wtype"]
    for m in mods:
        argv += ["-M", m]
    argv += ["-k", keysym]
    for m in reversed(mods):
        argv += ["-m", m]
    rc, out = await tools._run_exec(argv)
    if rc != 0:
        raise ControlError(f"wtype failed: {out[:160]}")


def normalize(combo: str) -> str:
    mods, keysym = parse_combo(combo)
    return "+".join([m.replace("logo", "super") for m in mods] + [keysym]).lower()


async def _type(text: str) -> None:
    # same paste-instead-of-keystrokes path as type_text: raw wtype drops and garbles Georgian
    # letters, and this is what types search words into the browser's address bar
    if shutil.which("wl-copy") and shutil.which("wl-paste"):
        result = await tools._type_via_clipboard(text)
        if not result["ok"]:
            raise ControlError(f"pasting failed: {result.get('error') or result.get('output', '')[:160]}")
        return
    rc, out = await tools._run_exec(["wtype", "-d", "10", "--", text])
    if rc != 0:
        raise ControlError(f"wtype failed: {out[:160]}")


# ------------------------------------------------------------------------- tools

HERE_WORDS = {"here", "at the mouse", "the mouse", "mouse", "cursor", "at the cursor", "where the mouse is",
              "under the mouse", "mouse pointer", "pointer"}
# boxes smaller than this share of the screen get a second, zoomed-in look (small icons like Discord's
# call button). Buttons, thumbnails and tabs are bigger and are clicked right away.
ZOOM_IF_SMALLER = float(os.getenv("CLICK_ZOOM_BELOW", "0.004"))


def _box_on_screen(box: list[int], area: dict) -> tuple[float, float, float, float]:
    ymin, xmin, ymax, xmax = box
    return (area["x"] + xmin / 1000 * area["w"], area["y"] + ymin / 1000 * area["h"],
            area["x"] + xmax / 1000 * area["w"], area["y"] + ymax / 1000 * area["h"])


async def _refine(client, target: str, coarse: tuple[float, float, float, float], geometry: dict,
                  use_local: bool = True):
    """Take a full-detail screenshot around a small match and find it again, precisely.
    Returns an improved (x0, y0, x1, y1) in screen coordinates, or None."""
    x0, y0, x1, y1 = coarse
    bw, bh = x1 - x0, y1 - y0
    rw = min(max(bw * 4, 420), geometry["w"])
    rh = min(max(bh * 4, 300), geometry["h"])
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    rx = min(max(cx - rw / 2, geometry["x"]), geometry["x"] + geometry["w"] - rw)
    ry = min(max(cy - rh / 2, geometry["y"]), geometry["y"] + geometry["h"] - rh)
    crop = await screen.capture_region(rx, ry, rw, rh, scale=geometry.get("scale"))
    fine = await locate(client, crop, target, zoomed=True, use_local=use_local)
    if not fine["found"]:
        return None
    return _box_on_screen(fine["box_2d"], {"x": rx, "y": ry, "w": rw, "h": rh})


def _mark(crop: bytes, box: tuple[float, float, float, float], region: tuple[float, float, float, float]) -> bytes | None:
    """Draw a red rectangle around `box` (screen coordinates) on a close-up of `region` (x, y, w, h)."""
    try:
        import io

        from PIL import Image, ImageDraw
    except ImportError:
        return None
    img = Image.open(io.BytesIO(crop)).convert("RGB")
    rx, ry, rw, rh = region
    sx, sy = img.width / rw, img.height / rh
    pad = 3
    rect = [(box[0] - rx) * sx - pad, (box[1] - ry) * sy - pad, (box[2] - rx) * sx + pad, (box[3] - ry) * sy + pad]
    ImageDraw.Draw(img).rectangle(rect, outline=(255, 0, 0), width=max(2, round(2 * sx)))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90)
    return out.getvalue()


async def _verify_pick(target: str, box: tuple[float, float, float, float], geometry: dict) -> dict | None:
    """Ask the local model to double-check its pick on a close-up with the pick outlined in red.
    Returns {"match", "what"} or None (couldn't check)."""
    x0, y0, x1, y1 = box
    rw = min(max((x1 - x0) * 3, 360), geometry["w"])
    rh = min(max((y1 - y0) * 3, 240), geometry["h"])
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    rx = min(max(cx - rw / 2, geometry["x"]), geometry["x"] + geometry["w"] - rw)
    ry = min(max(cy - rh / 2, geometry["y"]), geometry["y"] + geometry["h"] - rh)
    try:
        crop = await screen.capture_region(rx, ry, rw, rh, scale=geometry.get("scale"))
        marked = _mark(crop, box, (rx, ry, rw, rh))
    except Exception as exc:
        print(f"   (couldn't double-check the click: {exc})", flush=True)
        return None
    return await local_vision.verify(marked, target) if marked else None


async def _find_on_screen(client, target: str, jpeg: bytes, geometry: dict, use_local: bool = True):
    """Find `target`: returns (found, box in screen coordinates, zoomed) or (found, None, False)."""
    found = await locate(client, jpeg, target, use_local=use_local)
    if not found["found"]:
        return found, None, False
    box = _box_on_screen(found["box_2d"], geometry)
    if (box[2] - box[0]) * (box[3] - box[1]) < ZOOM_IF_SMALLER * geometry["w"] * geometry["h"]:
        try:
            better = await _refine(client, target, box, geometry, use_local=use_local)
        except (ControlError, screen.ScreenError) as exc:
            print(f"   (zoom-in skipped: {exc})", flush=True)
            better = None
        if better:
            return found, better, True
    return found, box, False


async def _wiggle() -> None:
    """A real 1-pixel mouse movement at the new position. Some apps (Electron ones like Discord,
    browsers) only register a click on a button after they've seen the pointer move over it."""
    if not shutil.which("ydotool"):
        return
    for dx in ("1", "-1"):
        proc = await asyncio.create_subprocess_exec(
            "ydotool", "mousemove", "-x", dx, "-y", "0", env=_ydotool_env(),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.wait_for(proc.wait(), 3)
        except asyncio.TimeoutError:
            proc.kill()
        await asyncio.sleep(0.03)


ATSPI_ACTION_FOR = {"click": "press", "right_click": "showContextMenu"}

# The vision models judge a click's risk from what they see; the accessibility tree only gives us a
# name, so judge it from the words instead (the element's own label, and what Atlas asked for).
# Mostly this is about payments, which ask even in trusted apps (a browser's "Place order").
_RISK_WORDS = [
    ("payment", r"buy|purchase|pay|payment|checkout|check out|place (?:your )?order|order now|"
                r"subscribe|donate|add funds|confirm (?:purchase|payment|order)|"
                r"ყიდვა|შეძენა|გადახდა|შეკვეთა"),
    ("delete", r"delete|remove|uninstall|empty trash|ban|kick|timeout|წაშლა"),
    ("send", r"send|post|publish|გაგზავნა"),
    ("install", r"install|download"),
    ("security", r"password|security|permission|allow|authori[sz]e|log ?out|sign ?out"),
]


def _atspi_risk(label: str, target: str, window: dict) -> str:
    text = f"{label} {target}".lower()
    for risk, words in _RISK_WORDS:
        if re.search(rf"(?<!\w)(?:{words})(?!\w)", text):
            return risk
    # no telltale word: trusted apps click freely (as before); elsewhere ask, since we can't tell
    return "none" if permissions.is_trusted(window) else "security"


def _inside(x: float, y: float, window: dict) -> bool:
    try:
        (wx, wy), (ww, wh) = window["at"], window["size"]
    except (KeyError, TypeError, ValueError):
        return True          # can't tell: don't block it
    return wx <= x < wx + ww and wy <= y < wy + wh


async def _atspi_click(target: str, action: str, confirm) -> dict | None:
    """Try the accessibility tree first: no screenshot, an exact element instead of a guessed box.
    Returns None (never an error) when the focused app doesn't expose one or nothing matched well
    enough -- the caller falls through to the normal vision-based click, so the user never sees
    this as a failure, just a slightly slower click."""
    window = await hypr.active_window()
    if not window:
        return None
    t0 = time.monotonic()
    found = await atspi.locate(window, target)
    if not found:
        return None
    center = None
    if found["extents"]:
        x0, y0, w, h = found["extents"]
        center = (round(x0 + w / 2), round(y0 + h / 2))
        if not _inside(*center, window):
            # in the tree but scrolled out of view / hidden: clicking there would hit something
            # else entirely, and "pressing" it blind isn't what the user is looking at either
            print(f"   (atspi: '{found['label']}' isn't visible on screen; using vision)", flush=True)
            return None
    risk = _atspi_risk(found["label"], target, window)
    if permissions.click_needs_approval(risk, window, action) and not tools.auto_approve():
        if not await confirm(f"{action.replace('_', ' ').capitalize()} on: {found['label']} "
                             f"[{risk}, {found['role']}, via accessibility]\n(you asked for: {target})"):
            return {"ok": False, "error": "The user denied this click. Do not retry it."}
    if center:
        # A real pointer click at the element first. The accessibility "press" action looked
        # tempting, but in the log it took ~2 s in Discord (vs ~0.3 s for this) and its
        # "showContextMenu" reported success 3 times without ever opening Discord's menu.
        await move_cursor(*center)
        await _wiggle()
        await asyncio.sleep(0.04)
        await click(action)
        print(f"   ⏱ click: {time.monotonic() - t0:.2f}s (atspi coordinates for "
              f"'{found['label']}')", flush=True)
        return {"ok": True, "did": action, "on": found["label"], "at": list(center)}
    want = ATSPI_ACTION_FOR.get(action)
    if want and want.lower() in [a.lower() for a in found["actions"]]:
        if await atspi.invoke_action(found["dest"], found["path"], want):
            print(f"   ⏱ click: {time.monotonic() - t0:.2f}s (atspi, direct action on "
                  f"'{found['label']}')", flush=True)
            return {"ok": True, "did": action, "on": found["label"]}
    return None


async def click_on(client, args: dict, confirm) -> dict:
    target = str(args.get("target", "")).strip()
    action = str(args.get("action") or "click")
    point = args.get("point")
    if not target and not point:
        return {"ok": False, "error": "target is required: describe what to click"}
    if action not in BUTTONS and action != "hover":
        return {"ok": False, "error": f"action must be one of {sorted(list(BUTTONS) + ['hover'])}"}

    if target.lower().strip(" .!") in HERE_WORDS:          # "click here" = where the user's mouse is
        pos = await hypr.cursor_pos()
        if not pos:
            return {"ok": False, "error": "couldn't read where the mouse pointer is"}
        await click(action)
        return {"ok": True, "did": action, "on": "the spot under the mouse pointer", "at": list(pos)}

    if point:                                              # Atlas pointed himself (no vision model call)
        try:
            py, px = (float(v) for v in list(point)[:2])
        except (TypeError, ValueError):
            return {"ok": False, "error": "point must be [y, x], each 0-1000 on the latest screenshot"}
        if not (0 <= py <= 1000 and 0 <= px <= 1000):
            return {"ok": False, "error": "point values must be between 0 and 1000"}
        _, geometry = await screen.capture_with_geometry()
        if not geometry:
            return {"ok": False, "error": "couldn't read the monitor layout from hyprctl"}
        x = round(geometry["x"] + px / 1000 * geometry["w"])
        y = round(geometry["y"] + py / 1000 * geometry["h"])
        window = await hypr.window_at(x, y)
        # we can't tell what this click does: trusted apps go ahead, others ask
        if permissions.click_needs_approval("security", window, action) and not tools.auto_approve():
            if not await confirm(f"{action.replace('_', ' ').capitalize()} at {(x, y)} "
                                 f"in {(window or {}).get('class') or 'unknown app'}: {target or 'no description'}"):
                return {"ok": False, "error": "The user denied this click. Do not retry it."}
        await move_cursor(x, y)
        await _wiggle()
        await asyncio.sleep(0.06)
        await click(action)
        return {"ok": True, "did": action, "on": target or "the given point", "at": [x, y],
                "note": "clicked by your own estimate; check the new screenshot"}

    atspi_result = await _atspi_click(target, action, confirm)
    if atspi_result is not None:
        return atspi_result

    t0 = time.monotonic()
    jpeg, geometry = await screen.capture_with_geometry(screen.CLICK_MAX_WIDTH)
    if not geometry:
        return {"ok": False, "error": "couldn't read the monitor layout from hyprctl"}
    t_shot = time.monotonic()
    found, box, zoomed = await _find_on_screen(client, target, jpeg, geometry)
    t_find = time.monotonic()
    checked = ""
    if box and found["model"].startswith("local:"):
        # the small local model sometimes grabs a neighbour (e.g. a tab instead of the search box):
        # let it look again at a close-up with its pick outlined, and ask Gemini if it was wrong
        verdict = await _verify_pick(target, box, geometry)
        if verdict and not verdict["match"]:
            print(f"   (double-check: that's '{verdict['what']}', not '{target}'; asking Gemini)", flush=True)
            local_pick = verdict["what"] or found["label"]
            try:
                found, box, zoomed = await _find_on_screen(client, target, jpeg, geometry, use_local=False)
            except QuotaExhausted as exc:
                raise QuotaExhausted(f"The local model only found '{local_pick}', which isn't it. {exc}") from exc
            checked = ", checked: wrong pick -> Gemini"
        elif verdict:
            checked = ", checked ✓"
    if not box:
        return {"ok": False, "error": f"couldn't find '{target}' on the screen. Look at the screen and "
                                      "describe it differently (what it looks like, where it is), or scroll first."}
    x, y = round((box[0] + box[2]) / 2), round((box[1] + box[3]) / 2)
    t_zoom = time.monotonic()

    window = await hypr.window_at(x, y)
    if permissions.click_needs_approval(found["risk"], window, action) and not tools.auto_approve():
        app = (window or {}).get("class") or "unknown app"
        if not await confirm(f"{action.replace('_', ' ').capitalize()} on: {found['label']}  "
                             f"[{found['risk']}, in {app}]\n(you asked for: {target})"):
            return {"ok": False, "error": "The user denied this click. Do not retry it."}
    await move_cursor(x, y)
    await _wiggle()
    await asyncio.sleep(0.04)
    await click(action)
    print(f"   ⏱ click: screenshot {t_shot - t0:.1f}s, find {t_find - t_shot:.1f}s ({found['model']}"
          f"{', zoomed' if zoomed else ''}), check {t_zoom - t_find:.1f}s{checked}, "
          f"move+click {time.monotonic() - t_zoom:.1f}s", flush=True)
    return {"ok": True, "did": action, "on": found["label"], "at": [x, y], "zoomed_in": zoomed}


async def press_keys(args: dict, confirm) -> dict:
    keys = [k.strip() for k in str(args.get("keys", "")).split(",") if k.strip()]
    if not keys or len(keys) > 10:
        return {"ok": False, "error": "give 1-10 keys or combos separated by commas, e.g. 'ctrl+l' or 'Return'"}
    normalized = [normalize(k) for k in keys]   # validates everything before pressing anything
    window = await hypr.active_window()
    if permissions.keys_need_approval(normalized, window) and not tools.auto_approve():
        if not await confirm(f"Press keys: {', '.join(keys)}"):
            return {"ok": False, "error": "The user denied these keys. Do not retry them."}
    for combo in keys:
        await press(combo)
        await asyncio.sleep(0.08)
    return {"ok": True, "pressed": keys}


async def scroll(args: dict, confirm) -> dict:
    direction = str(args.get("direction", "down")).lower()
    if direction not in ("up", "down"):
        return {"ok": False, "error": "direction must be up or down"}
    amount = tools._int(args.get("amount", 1), 1, 10, "amount")
    for _ in range(amount):
        await press("Page_Down" if direction == "down" else "Page_Up")
        await asyncio.sleep(0.12)
    return {"ok": True, "scrolled": direction, "pages": amount}


async def _focus_browser() -> dict:
    """Make sure a browser window has focus; returns it."""
    active = await hypr.active_window()
    if permissions.is_browser(active):
        return active
    browsers = [c for c in await hypr.clients() if permissions.is_browser(c)]
    if not browsers:
        raise ControlError("No browser window is open. Use open_url to open one first.")
    win = min(browsers, key=lambda c: c.get("focusHistoryID", 999))
    await hypr.focus_window(win["address"])
    await asyncio.sleep(0.3)
    return win


BROWSER_KEYS = {"new_tab": "ctrl+t", "reopen_closed_tab": "ctrl+shift+t", "next_tab": "ctrl+Tab",
                "previous_tab": "ctrl+shift+Tab", "back": "alt+Left", "forward": "alt+Right",
                "reload": "F5", "zoom_in": "ctrl+plus", "zoom_out": "ctrl+minus", "zoom_reset": "ctrl+0"}


async def _select_tab(client, target: str, confirm) -> str:
    t = target.strip().lower()
    if t.isdigit() and 1 <= int(t) <= 8:
        await press(f"ctrl+{t}")
        return f"tab {t}"
    if t in ("last", "last tab", "9"):
        await press("ctrl+9")
        return "last tab"
    result = await click_on(client, {"target": f"the browser tab (in the tab strip at the top) for: {target}"},
                            confirm)
    if not result.get("ok"):
        raise ControlError(result.get("error", f"couldn't find the tab '{target}'"))
    return result["on"]


async def browser(client, args: dict, confirm) -> dict:
    action = str(args.get("action", ""))
    target = str(args.get("target") or "").strip()
    try:
        win = await _focus_browser()
    except hypr.HyprError as exc:
        raise ControlError(str(exc)) from exc
    trusted = permissions.is_trusted(win)

    async def allowed(what: str) -> bool:
        return trusted or tools.auto_approve() or await confirm(f"{what} in {win.get('class')}")

    if action in BROWSER_KEYS:
        await press(BROWSER_KEYS[action])
        return {"ok": True, "did": action}
    if action == "go_to_tab":
        if not target:
            return {"ok": False, "error": "target is required: tab number or what the tab is about"}
        return {"ok": True, "did": "switched to", "tab": await _select_tab(client, target, confirm)}
    if action == "close_tab":
        tab = await _select_tab(client, target, confirm) if target else "current tab"
        await asyncio.sleep(0.25)
        if not await allowed(f"Close tab: {tab}"):
            return {"ok": False, "error": "The user denied closing the tab. Do not retry it."}
        await press("ctrl+w")
        return {"ok": True, "did": "closed tab", "tab": tab}
    if action == "go_to":
        if not target:
            return {"ok": False, "error": "target is required: a URL or words to search for"}
        await press("ctrl+l")
        await asyncio.sleep(0.15)
        await _type(target[:300])
        await asyncio.sleep(0.1)
        await press("Return")
        return {"ok": True, "did": "opened in the current tab", "target": target}
    return {"ok": False, "error": f"unknown browser action {action!r}"}


async def app_control(args: dict, confirm) -> dict:
    action = str(args.get("action", ""))
    app = str(args.get("app") or "").strip()
    try:
        if action == "list":
            wins = await hypr.clients()
            return {"ok": True, "windows": [{"app": w.get("class"), "title": (w.get("title") or "")[:70],
                                             "workspace": (w.get("workspace") or {}).get("id")} for w in wins]}
        if not app:
            return {"ok": False, "error": "app is required, e.g. 'discord' (see action list)"}
        # match by app (window class) only, never by page title: "close youtube" must not close the browser
        wins = [c for c in await hypr.clients()
                if app.lower() in f"{c.get('class') or ''} {c.get('initialClass') or ''}".lower()]
        wins.sort(key=lambda c: c.get("focusHistoryID", 999))
        if not wins:
            return {"ok": False, "error": f"no open app matches '{app}'. Use action list to see what's open."}
        if action == "focus":
            await hypr.focus_window(wins[0]["address"])
            return {"ok": True, "did": "focused", "window": hypr.describe(wins[0])}
        if action not in ("close", "quit"):
            return {"ok": False, "error": "action must be list, focus, close or quit"}
        if any(permissions.close_needs_approval(w) for w in wins) and not tools.auto_approve():
            if not await confirm(f"{action.capitalize()} {wins[0].get('class')} "
                                 f"({len(wins)} window{'s' if len(wins) > 1 else ''}): unsaved work may be lost"):
                return {"ok": False, "error": "The user denied it. Do not retry."}
        if action == "close":
            for w in wins:
                await hypr.close_window(w["address"])
            return {"ok": True, "did": "closed", "windows": [hypr.describe(w) for w in wins]}
        # quit: end the whole app, including what keeps running in the tray after its window closes
        cls = (wins[0].get("class") or "").lower()
        if "steam" in cls and shutil.which("steam"):
            tools._launch_detached(["steam", "-shutdown"])
            return {"ok": True, "did": "asked Steam to shut down"}
        stopped = []
        for pid in {w.get("pid") for w in wins if isinstance(w.get("pid"), int)}:
            if pid <= 1 or pid == os.getpid() or _is_compositor(pid):
                continue
            try:
                os.kill(pid, 15)   # SIGTERM: ask the app to quit normally
                stopped.append(pid)
            except ProcessLookupError:
                pass
        if not stopped:
            return {"ok": False, "error": "couldn't find the app's process"}
        return {"ok": True, "did": "quit", "app": wins[0].get("class")}
    except hypr.HyprError as exc:
        return {"ok": False, "error": str(exc)}


def _is_compositor(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip().lower() in {"hyprland", ".hyprland-wrapped"}
    except OSError:
        return True    # can't check: don't touch it


def declarations() -> list[dict]:
    return [
        {
            "name": "click_on",
            "description": "Click (or double/right-click, or just hover over) something on the user's screen, "
                           "described in plain English by how it looks or what it says, e.g. 'the YouTube "
                           "search box', 'the first video in the results', 'the video whose thumbnail shows "
                           "a man in a suit', 'the Subscribe button', 'the X that closes the popup'. It takes "
                           "its own fresh screenshot to find the element, so you don't need to look first. "
                           "After it, a new screenshot arrives as your latest video frame: check it.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "target": {"type": "STRING", "description": "What to click, described visually and by position, "
                                                             "in English. Use 'here' for the spot under the user's mouse pointer."},
                    "point": {"type": "ARRAY", "items": {"type": "NUMBER"},
                              "description": "Only when the tool said the screen-reading models are out of quota: "
                                             "your own estimate [y, x] of the target's centre, each 0-1000, on the "
                                             "latest screenshot you saw (take one with look_at_screen first)."},
                    "action": {"type": "STRING", "enum": ["click", "double_click", "right_click",
                                                          "middle_click", "hover"],
                               "description": "Default click."},
                },
                "required": ["target"],
            },
        },
        {
            "name": "press_keys",
            "description": "Press keys or shortcuts in the focused window, one after another. Examples: "
                           "'Return', 'Escape', 'space' (pause/play video), 'ctrl+l' (browser address bar), "
                           "'ctrl+t', 'alt+Left' (browser back), 'f' (YouTube fullscreen), 'Tab', 'ctrl+a'. "
                           "Several: 'ctrl+l, ctrl+a'. To type words use type_text instead.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {"keys": {"type": "STRING",
                                        "description": "Key or combo, several separated by commas."}},
                "required": ["keys"],
            },
        },
        {
            "name": "browser",
            "description": "Control the web browser (focuses it first). Tabs: new_tab, close_tab (target = which tab, "
                           "e.g. '3' or 'the YouTube tab'; no target = current tab), go_to_tab (target = number or "
                           "what the tab is about), next_tab, previous_tab, reopen_closed_tab. Navigation: back, "
                           "forward, reload, go_to (target = URL or search words, opens in the current tab). "
                           "zoom_in, zoom_out, zoom_reset. You have the user's permission for all of these: "
                           "just do them.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "enum": ["new_tab", "close_tab", "go_to_tab", "next_tab",
                                                          "previous_tab", "reopen_closed_tab", "back", "forward",
                                                          "reload", "go_to", "zoom_in", "zoom_out", "zoom_reset"]},
                    "target": {"type": "STRING", "description": "Tab (number or description) or URL / search words."},
                },
                "required": ["action"],
            },
        },
        {
            "name": "app_control",
            "description": "Control open applications by name (e.g. discord, steam, firefox, spotify, telegram): "
                           "list (what's open), focus (bring it to the front), close (close its windows, like "
                           "clicking X), quit (end the app completely, including when it hides in the tray, "
                           "e.g. Steam or Discord). Works only on apps with a window, never on system processes. "
                           "For tabs use the browser tool, not this.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "enum": ["list", "focus", "close", "quit"]},
                    "app": {"type": "STRING", "description": "App name as in its window class, e.g. 'discord'."},
                },
                "required": ["action"],
            },
        },
        {
            "name": "scroll",
            "description": "Scroll the focused window up or down by pages. A new screenshot arrives afterwards.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "direction": {"type": "STRING", "enum": ["up", "down"]},
                    "amount": {"type": "INTEGER", "description": "Pages to scroll, 1-10 (default 1)."},
                },
                "required": ["direction"],
            },
        },
        {
            "name": "free_gpu_memory",
            "description": "Unload the local screen-reading model from the graphics card right now, freeing its "
                           "GPU memory (VRAM), e.g. before the user starts a game or when they ask to free the "
                           "GPU / VRAM. It loads again by itself the next time you click something.",
            "behavior": "BLOCKING",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
    ]


NAMES = {d["name"] for d in declarations()}
