"""Local click-finder for Atlas: a vision model on your own GPU (Ollama + Qwen3-VL), no quota.

control.locate() asks this first; Gemini is only used when the local model can't find the thing
(or isn't installed / the GPU is busy with a game).

Memory:
  * The model loads into VRAM on the first click and unloads by itself after LOCAL_VISION_KEEP_ALIVE
    (default 5 minutes) without clicks. Idle = 0 GPU memory used.
  * Free it immediately:  atlas --free-vram   (hotkey SUPER + CTRL + <your Atlas key>),
    or tell Atlas "free the GPU".
  * If it doesn't fully fit in VRAM, Ollama puts the rest in normal RAM by itself (slower, still works).
  * While a game is using the GPU, clicks go to Gemini instead (LOCAL_VISION_WHEN_GPU_BUSY=gemini),
    or run the model in RAM on the CPU, leaving the GPU to the game (=ram, much slower).

Settings (.env):
  ATLAS_LOCAL_VISION=auto          auto = local first, Gemini when it misses | only = never Gemini | off
  LOCAL_VISION_MODEL=qwen3-vl:4b   qwen3-vl:8b is more accurate; it's split between VRAM and RAM
  LOCAL_VISION_KEEP_ALIVE=5m       how long it stays loaded after the last click (e.g. 30s, 2m, 0)
  LOCAL_VISION_PRELOAD=1           load it in the background when Atlas wakes up (first click is fast)
  LOCAL_VISION_WHEN_GPU_BUSY=gemini   gemini | ram | local (use the GPU anyway)
  LOCAL_VISION_MIN_FREE_MB=3000    "GPU busy" = less free VRAM than this and the model isn't loaded
  LOCAL_VISION_MAX_TEMP=80         GPU hotter than this (°C): don't use it, and unload the model
  LOCAL_VISION_MAX_UTIL=50         GPU busier than this (%) with something else: don't load the model
  CLICK_VERIFY=1                   double-check each local pick (red box on a close-up); 0 = faster
  OLLAMA_HOST=http://127.0.0.1:11434

GPU protection: while a game runs (Steam/Proton/Wine window, gamescope, or any fullscreen app that
isn't a browser or video player), when the GPU is hot, or when its memory is nearly full, Atlas
doesn't put the model on the GPU. A guard in Atlas checks every 10 s while the model is loaded and
unloads it as soon as a game starts or the GPU gets hot.

Command line:
  python local_vision.py --unload     free the VRAM now
  python local_vision.py --status     what's loaded, and where (VRAM / RAM)
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import struct
import sys
import time

from pathlib import Path

import httpx

try:                       # settings live in .env (already loaded when Atlas imports this)
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().with_name(".env"))
except ImportError:
    pass

MODE = os.getenv("ATLAS_LOCAL_VISION", "auto").strip().lower()          # auto | only | off
MODEL = os.getenv("LOCAL_VISION_MODEL", "qwen3-vl:4b").strip()
if ":" not in MODEL:
    MODEL += ":latest"                  # how Ollama names an untagged model
KEEP_ALIVE = os.getenv("LOCAL_VISION_KEEP_ALIVE", "5m").strip()
PRELOAD = os.getenv("LOCAL_VISION_PRELOAD", "1") == "1"   # load it when Atlas wakes, so the first click is fast
WHEN_BUSY = os.getenv("LOCAL_VISION_WHEN_GPU_BUSY", "gemini").strip().lower()   # gemini | ram | local
MIN_FREE_MB = int(os.getenv("LOCAL_VISION_MIN_FREE_MB", "3000"))
MAX_TEMP = int(os.getenv("LOCAL_VISION_MAX_TEMP", "80"))
MAX_UTIL = int(os.getenv("LOCAL_VISION_MAX_UTIL", "50"))
VERIFY = os.getenv("CLICK_VERIFY", "1") == "1"
# fullscreen apps that are NOT games
FULLSCREEN_OK = {x.strip().lower() for x in os.getenv(
    "LOCAL_VISION_FULLSCREEN_OK",
    "firefox,zen,librewolf,floorp,waterfox,chromium,chrome,google-chrome,brave,brave-browser,vivaldi,opera,"
    "microsoft-edge,mpv,vlc,celluloid,haruna,spotify,discord,vesktop,obs,atlas-log").split(",") if x.strip()}
COORDS = os.getenv("LOCAL_VISION_COORDS", "auto").strip().lower()       # auto | relative | pixels
HOST = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").strip()
if not HOST.startswith("http"):
    HOST = "http://" + HOST
HOST = HOST.rstrip("/")
if re.fullmatch(r"https?://0\.0\.0\.0(:\d+)?", HOST):                   # server bind address, not a client one
    HOST = HOST.replace("0.0.0.0", "127.0.0.1")

GAME_CLASS = re.compile(os.getenv("LOCAL_VISION_GAME_CLASSES", r"^(steam_app_\d+|gamescope|.*\.exe)$"), re.I)

PROMPT = """This is a screenshot of a computer screen. Find the ONE element the user wants: "{target}"

Rules:
- Pick exactly one element. If several match, take the most prominent one, or the first in reading
  order (top to bottom, left to right), unless the description says which ("the second video",
  "the one on the right", "the bigger button").
- First name the element you picked in "label" (what it is and what text/icon it shows), then give
  its box. bbox_2d is [x1, y1, x2, y2]: left, top, right, bottom of the element, as integers in
  relative coordinates from 0 to 1000 of this image.
- Text fields: a search box is the input field itself (often with a magnifier icon or placeholder
  text like "Search" / "What do you want to play?"), not a nearby button, tab or menu item.
- risk says what clicking it would probably do:
  "payment"  = buy, pay, subscribe, confirm an order or donation, spend money or in-app currency
  "send"     = send a message / email / comment, post or publish something
  "delete"   = delete or remove something, uninstall, empty trash
  "install"  = install or download and run software, add a browser extension
  "security" = change passwords or account / security settings, accept a permission or security prompt
  "none"     = anything else (open, play, navigate, search, switch tab, like, scroll...)
- If nothing on the screen matches, answer {{"found": false}}.

Answer with JSON only:
{{"found": true, "label": "what you found, in a few words", "bbox_2d": [x1, y1, x2, y2], "risk": "none"}}"""

VERIFY_PROMPT = """This is a zoomed-in part of a computer screen. A red rectangle marks one element.
The user wants to click: "{target}"

Is the element inside the red rectangle the one the user wants (or clearly part of it, e.g. its
icon or text)? Look carefully at what it actually is, not at what is near it.

Answer with JSON only:
{{"what": "what the marked element is, in a few words", "match": true}}"""

ZOOM_NOTE = ("This image is a zoomed-in part of the screen, cut out around where the element should be. "
             "Give the box relative to THIS image. ")


class LocalVisionError(Exception):
    pass


_down_until = 0.0          # Ollama unreachable / model missing: don't retry before this
_no_think = False          # this Ollama/model rejects the "think" field
last_timing: dict = {}     # for doctor.py: {"total": s, "load": s, "where": "gpu"|"ram"}


def enabled() -> bool:
    return MODE in ("auto", "only", "1", "on", "true") and time.monotonic() >= _down_until


def only() -> bool:
    return MODE == "only"


# ------------------------------------------------------------------------- GPU state

async def _run(argv: list[str], timeout: float = 5) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return proc.returncode or 0, out.decode(errors="replace")
    except (OSError, asyncio.TimeoutError):
        return 1, ""


async def gpu_stats() -> dict:
    """{"free_mb", "util", "temp"} of the NVIDIA GPU; empty when nvidia-smi isn't there.
    (Asking wakes the GPU up for a moment, so it's only done right before using it.)"""
    if not shutil.which("nvidia-smi"):
        return {}
    rc, out = await _run(["nvidia-smi", "--query-gpu=memory.free,utilization.gpu,temperature.gpu",
                          "--format=csv,noheader,nounits"])
    try:
        free, util, temp = (int(float(v)) for v in out.splitlines()[0].split(",")[:3])
        return {"free_mb": free, "util": util, "temp": temp} if rc == 0 else {}
    except (IndexError, ValueError):
        return {}


async def free_vram_mb() -> int | None:
    return (await gpu_stats()).get("free_mb")


async def loaded() -> list[dict]:
    """Models Ollama has in memory now: [{"name", "size", "size_vram", "expires_at"}]."""
    async with httpx.AsyncClient(timeout=5, trust_env=False) as http:
        r = await http.get(f"{HOST}/api/ps")
        r.raise_for_status()
        return r.json().get("models") or []


async def _game_running() -> str | None:
    """A game's window class if one is open: Steam/Proton, gamescope, Wine .exe, or anything
    fullscreen that isn't a browser / video player."""
    try:
        import hypr   # only needed here; keeps `local_vision.py --unload` light
        for c in await hypr.clients():
            cls = c.get("class") or c.get("initialClass") or ""
            if GAME_CLASS.match(cls):
                return cls
            fs = c.get("fullscreen")
            if fs not in (None, 0, False, "0") and cls.lower() not in FULLSCREEN_OK \
                    and not any(ok in cls.lower() for ok in FULLSCREEN_OK):
                return f"{cls or 'an app'} in fullscreen"
    except Exception:
        pass
    return None


async def gpu_busy() -> str | None:
    """Why the GPU shouldn't get the model now (a game is running / VRAM is full), or None."""
    try:
        on_gpu = any(m.get("name") == MODEL and m.get("size_vram") for m in await loaded())
    except Exception:
        on_gpu = False
    reason = await _game_running()
    reason = f"a game is running ({reason})" if reason else None
    stats = await gpu_stats()
    if not reason and stats.get("temp", 0) >= MAX_TEMP:
        reason = f"the GPU is hot ({stats['temp']}°C)"
    if reason:
        if on_gpu and WHEN_BUSY != "local":
            try:
                await unload()        # give the game its VRAM back right away
            except Exception:
                pass
        return reason
    if on_gpu:
        return None                   # already loaded: using it costs nothing extra
    if stats.get("free_mb") is not None and stats["free_mb"] < MIN_FREE_MB:
        return f"only {stats['free_mb']} MB of VRAM free"
    if stats.get("util", 0) >= MAX_UTIL:
        return f"the GPU is {stats['util']}% busy with something else"
    return None


async def guard_check() -> str | None:
    """Called every few seconds by Atlas. If the model is on the GPU while a game runs or the GPU is
    hot, unload it right away. Returns why it was unloaded, or None. Costs nothing while nothing
    is loaded (it doesn't even wake the GPU up)."""
    if WHEN_BUSY == "local":
        return None
    try:
        models = await loaded()
    except Exception:
        return None
    if not any(m.get("size_vram") for m in models):
        return None
    reason = await _game_running()
    reason = f"a game started ({reason})" if reason else None
    if not reason:
        temp = (await gpu_stats()).get("temp", 0)
        if temp >= MAX_TEMP:
            reason = f"the GPU got hot ({temp}°C)"
    if not reason:
        return None
    try:
        await unload()
    except Exception:
        return None
    return reason


# ------------------------------------------------------------------------- locating

def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from a JPEG header."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + length
    return None


def _reply_text(reply: dict) -> str:
    """The model's answer is usually in message.content, but this Ollama build puts it in
    message.thinking instead whenever the model reasons first -- even with think=False sent.
    Use whichever one actually has text, so a real answer never gets treated as empty."""
    message = reply.get("message") or {}
    return message.get("content") or message.get("thinking") or ""


def _parse(text: str) -> dict:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    match = re.search(r"[\[{].*[\]}]", text, re.S)
    if not match:
        raise LocalVisionError(f"no JSON in the answer: {text[:120]!r}")
    data = json.loads(match.group(0))
    if isinstance(data, list):        # Qwen sometimes answers [{"bbox_2d": ...}]
        data = next((d for d in data if isinstance(d, dict)), {"found": False})
    if not isinstance(data, dict):
        raise LocalVisionError(f"unexpected answer: {text[:120]!r}")
    return data


def to_box_2d(data: dict, image: tuple[int, int] | None) -> list[int] | None:
    """The model's [x1, y1, x2, y2] (or point) -> Gemini-style [ymin, xmin, ymax, xmax] 0-1000."""
    raw = data.get("bbox_2d") or data.get("bbox") or data.get("box")
    if raw is None and data.get("point_2d"):
        px, py = data["point_2d"][:2]
        raw = [px - 8, py - 8, px + 8, py + 8]
    if not (isinstance(raw, list) and len(raw) == 4 and all(isinstance(v, (int, float)) for v in raw)):
        return None
    x1, y1, x2, y2 = (float(v) for v in raw)
    pixels = COORDS == "pixels" or (COORDS == "auto" and max(x1, y1, x2, y2) > 1000)
    if pixels:                                         # older Qwen style: pixels of the image
        if not image:
            return None
        w, h = image
        x1, x2, y1, y2 = x1 / w * 1000, x2 / w * 1000, y1 / h * 1000, y2 / h * 1000
    x1, x2 = sorted((max(0.0, min(1000.0, x1)), max(0.0, min(1000.0, x2))))
    y1, y2 = sorted((max(0.0, min(1000.0, y1)), max(0.0, min(1000.0, y2))))
    if x2 - x1 < 1 or y2 - y1 < 1:
        return None
    return [round(y1), round(x1), round(y2), round(x2)]


async def _chat(prompt: str, jpeg: bytes, on_cpu: bool, num_predict: int = 160) -> dict:
    global _no_think
    body = {
        "model": MODEL, "stream": False, "keep_alive": KEEP_ALIVE, "format": "json",
        "messages": [{"role": "user", "content": prompt, "images": [base64.b64encode(jpeg).decode()]}],
        # the answer is one short line of JSON: cap it so a rambling answer can't take seconds
        "options": {"temperature": 0, "num_ctx": 4096, "num_predict": num_predict,
                    **({"num_gpu": 0} if on_cpu else {})},
    }
    if not _no_think:
        body["think"] = False
    async with httpx.AsyncClient(timeout=httpx.Timeout(180 if on_cpu else 90, connect=3), trust_env=False) as http:
        r = await http.post(f"{HOST}/api/chat", json=body)
        if r.status_code == 400 and "think" in r.text.lower() and not _no_think:
            _no_think = True
            body.pop("think", None)
            r = await http.post(f"{HOST}/api/chat", json=body)
        if r.status_code == 404:
            raise LocalVisionError(f"model {MODEL} isn't downloaded: run  ollama pull {MODEL}")
        if r.status_code >= 400:
            raise LocalVisionError(f"Ollama error {r.status_code}: {r.text[:160]}")
        return r.json()


async def locate(jpeg: bytes, target: str, zoomed: bool = False, allow_busy: bool = False) -> dict | None:
    """Find `target` on the screenshot. Returns the same dict as control.locate()
    ({"found", "box_2d", "label", "risk", "model"}), or None when the local model can't be used now
    (not installed, Ollama down, GPU busy with a game) so the caller should ask Gemini."""
    global _down_until
    if not enabled():
        return None
    on_cpu = False
    busy = await gpu_busy()
    if busy:
        if WHEN_BUSY == "ram" or (only() and WHEN_BUSY == "gemini"):
            on_cpu = True
            print(f"   (GPU busy: {busy}; running the local model in RAM, this is slower)", flush=True)
        elif WHEN_BUSY != "local" and not allow_busy:
            print(f"   (GPU busy: {busy}; asking Gemini instead)", flush=True)
            return None
    prompt = PROMPT.format(target=target.replace('"', "'"))
    t0 = time.monotonic()
    try:
        reply = await _chat((ZOOM_NOTE + prompt) if zoomed else prompt, jpeg, on_cpu)
    except httpx.ConnectError:
        _down_until = time.monotonic() + 60
        print("   (local vision: Ollama isn't running; using Gemini. Start it: sudo systemctl start ollama)",
              flush=True)
        return None
    except LocalVisionError as exc:
        _down_until = time.monotonic() + (300 if "isn't downloaded" in str(exc) else 30)
        print(f"   (local vision: {exc}; using Gemini)", flush=True)
        return None
    except httpx.HTTPError as exc:
        _down_until = time.monotonic() + 30
        print(f"   (local vision failed: {type(exc).__name__} {exc}; using Gemini)", flush=True)
        return None
    took = time.monotonic() - t0
    load = (reply.get("load_duration") or 0) / 1e9
    last_timing.update(total=took, load=load, where="ram" if on_cpu else "gpu")
    print(f"   (local {MODEL}: {took:.1f}s{f', of which {load:.1f}s loading' if load > 0.5 else ''})",
          flush=True)
    try:
        data = _parse(_reply_text(reply))
    except (LocalVisionError, ValueError) as exc:
        print(f"   (local vision gave an unusable answer: {exc})", flush=True)
        return {"found": False, "model": f"local:{MODEL}", "unusable": True}
    name = f"local:{MODEL}"
    if data.get("found") is False:
        return {"found": False, "model": name}
    box = to_box_2d(data, jpeg_size(jpeg))
    if not box:
        return {"found": False, "model": name, "unusable": True}
    risk = str(data.get("risk") or "").lower()
    if risk not in {"none", "payment", "send", "delete", "install", "security"}:
        risk = "security"                      # unknown: treat as risky, to be safe
    return {"found": True, "box_2d": box, "model": name,
            "label": str(data.get("label") or target)[:80], "risk": risk}


async def verify(jpeg: bytes, target: str) -> dict | None:
    """Second opinion on a local pick: `jpeg` is a close-up with the picked element outlined in red.
    Returns {"match": bool, "what": str}, or None when it couldn't be checked."""
    if not (VERIFY and enabled()):
        return None
    try:
        reply = await _chat(VERIFY_PROMPT.format(target=target.replace('"', "'")), jpeg,
                            on_cpu=last_timing.get("where") == "ram", num_predict=96)
        data = _parse(_reply_text(reply))
    except Exception as exc:
        print(f"   (couldn't double-check the click: {exc})", flush=True)
        return None
    match = data.get("match")
    if isinstance(match, str):
        match = match.strip().lower() in ("true", "yes")
    return {"match": bool(match), "what": str(data.get("what") or "")[:80]}


_preloading = False


async def preload() -> None:
    """Load the model into memory in the background (Atlas just woke up), so the first click
    doesn't wait for it. Skipped while a game is running or the GPU is short on memory."""
    global _preloading
    if not (PRELOAD and enabled()) or _preloading:
        return
    _preloading = True
    try:
        if await gpu_busy():
            return
        t0 = time.monotonic()
        async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=3), trust_env=False) as http:
            r = await http.post(f"{HOST}/api/generate", json={"model": MODEL, "keep_alive": KEEP_ALIVE})
        if r.status_code == 200 and time.monotonic() - t0 > 0.5:
            print(f"   (local {MODEL} loaded in {time.monotonic() - t0:.1f}s, ready for clicks)", flush=True)
    except Exception:
        pass          # not installed / not running: clicks just use Gemini
    finally:
        _preloading = False


# ------------------------------------------------------------------------- freeing memory

async def unload() -> list[str]:
    """Unload every model Ollama has in memory right now. Returns their names."""
    global _down_until
    async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=3), trust_env=False) as http:
        r = await http.get(f"{HOST}/api/ps")
        r.raise_for_status()
        names = [m.get("name") or m.get("model") for m in r.json().get("models") or []]
        for name in names:
            await http.post(f"{HOST}/api/generate", json={"model": name, "keep_alive": 0})
    return [n for n in names if n]


async def unload_tool() -> dict:
    """For Atlas's free_gpu_memory tool."""
    try:
        names = await unload()
    except httpx.HTTPError:
        return {"ok": True, "info": "The local model isn't running, so nothing is using GPU memory."}
    if not names:
        return {"ok": True, "info": "Nothing was loaded; the GPU memory was already free."}
    return {"ok": True, "info": f"Unloaded {', '.join(names)}; the GPU memory is free now. It loads again "
                                "by itself the next time you need to click something."}


def _fmt(n: int) -> str:
    return f"{n / 1024 ** 3:.1f} GB"


async def status_lines() -> list[str]:
    try:
        models = await loaded()
    except httpx.HTTPError:
        return [f"Ollama isn't reachable at {HOST}"]
    if not models:
        return ["Nothing loaded: 0 GPU memory used by Atlas."]
    lines = []
    for m in models:
        size, vram = m.get("size") or 0, m.get("size_vram") or 0
        where = (f"{_fmt(vram)} in VRAM" + (f" + {_fmt(size - vram)} in RAM" if size - vram > 2 ** 27 else "")
                 if vram else f"{_fmt(size)} in RAM (CPU)")
        lines.append(f"{m.get('name')}: {where}, unloads at {str(m.get('expires_at', '?'))[11:19]}")
    return lines


def _notify(body: str) -> None:
    if shutil.which("notify-send"):
        os.spawnlp(os.P_NOWAIT, "notify-send", "notify-send", "-a", "Atlas", "-i", "atlas",
                   "-t", "2500", "Atlas", body)


async def _cli(arg: str) -> int:
    if arg == "--unload":
        try:
            names = await unload()
        except httpx.HTTPError:
            print("Ollama isn't running: nothing to free.")
            _notify("GPU memory is already free")
            return 0
        msg = f"Freed GPU memory ({', '.join(names)})" if names else "GPU memory is already free"
        print(msg)
        _notify(msg)
        return 0
    if arg == "--status":
        print("\n".join(await status_lines()))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(asyncio.run(_cli(sys.argv[1] if len(sys.argv) > 1 else "")))
