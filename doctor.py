#!/usr/bin/env python3
"""Check that Atlas can see, point and click on this machine. It never clicks anything.

    .venv/bin/python doctor.py                         # check everything
    .venv/bin/python doctor.py "discord call button"   # also: find it and point the mouse at it

Paste the output to whoever is helping you debug.
"""

import asyncio
import os
import platform
import shutil
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().with_name(".env"))

from google import genai  # noqa: E402

import control  # noqa: E402
import hypr  # noqa: E402
import local_vision  # noqa: E402
import screen  # noqa: E402
import tools  # noqa: E402

OUT = Path(os.getenv("XDG_STATE_HOME", Path.home() / ".local/state")) / "atlas"
problems = 0


def ok(msg):
    print(f"  ✅ {msg}")


def bad(msg):
    global problems
    problems += 1
    print(f"  ❌ {msg}")


async def main(target: str | None) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print(f"Atlas doctor  (Python {platform.python_version()})")

    print("\n1. Tools")
    rc, out = await tools._run_exec(["hyprctl", "version"])
    print(f"  Hyprland: {out.splitlines()[0][:90] if rc == 0 and out else 'not found'}")
    for t in ("hyprctl", "grim", "ydotool", "wtype", "notify-send"):
        (ok if shutil.which(t) else bad)(f"{t} {'found' if shutil.which(t) else 'MISSING'}")

    print("\n2. Screen")
    try:
        jpeg, geo = await screen.capture_with_geometry()
        (OUT / "doctor-screen.jpg").write_bytes(jpeg)
        ok(f"screenshot {len(jpeg) // 1024} KB saved to {OUT / 'doctor-screen.jpg'}")
        if geo:
            ok(f"focused monitor at x={geo['x']:g} y={geo['y']:g}, {geo['w']:g}x{geo['h']:g} logical px, "
               f"scale {geo['scale']:g}")
        else:
            bad("couldn't read the monitor layout (hyprctl monitors -j)")
    except Exception as exc:
        bad(f"screenshot failed: {exc}")
        return

    print("\n3. Mouse pointer")
    start = await hypr.cursor_pos()
    if start is None:
        bad("hyprctl cursorpos doesn't report the pointer position (moves can't be verified)")
    else:
        ok(f"pointer is at {start}")
    if geo:
        cx, cy = round(geo["x"] + geo["w"] / 2), round(geo["y"] + geo["h"] / 2)
        try:
            await hypr.move_cursor(cx, cy)
            now = await hypr.cursor_pos()
            ok(f"moved pointer to the screen centre {(cx, cy)} -> now at {now} "
               f"(Hyprland treats moves as: {hypr._cursor_mode or 'unverified'})")
        except Exception as exc:
            bad(f"moving the pointer failed: {exc}")
        if start:
            try:
                await hypr.move_cursor(*start)
            except Exception:
                pass

    print("\n4. Clicking (ydotool; this test doesn't click)")
    env = control._ydotool_env()
    print(f"  socket: {env.get('YDOTOOL_SOCKET', '(default)')}")
    if shutil.which("ydotool"):
        proc = await asyncio.create_subprocess_exec(
            "ydotool", "mousemove", "-x", "0", "-y", "0", env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out = (await asyncio.wait_for(proc.communicate(), 5))[0].decode(errors="replace").strip()
        if proc.returncode == 0 and "fail" not in out.lower():
            ok(f"ydotool answers{': ' + out[:100] if out else ''}")
        else:
            bad(f"ydotool problem (exit {proc.returncode}): {out[:200]}\n"
                "     try: systemctl --user restart ydotool   (or log out and back in)")

    what = target or "the most prominent button on the screen"

    print(f"\n5. Local click-finder ({local_vision.MODEL}, mode {local_vision.MODE})")
    local_found = None
    if local_vision.MODE == "off":
        print("  turned off (ATLAS_LOCAL_VISION=off): clicks use Gemini")
    else:
        free = await local_vision.free_vram_mb()
        print(f"  free VRAM now: {f'{free} MB' if free is not None else 'unknown (no nvidia-smi)'}")
        busy = await local_vision.gpu_busy()
        if busy:
            print(f"  GPU busy: {busy} -> Atlas would use "
                  f"{'Gemini' if local_vision.WHEN_BUSY == 'gemini' else local_vision.WHEN_BUSY} for clicks now")
        for attempt in ("first try (includes loading into memory)", "second try (already loaded)"):
            t0 = time.monotonic()
            result = await local_vision.locate(jpeg, what, allow_busy=True)
            took = time.monotonic() - t0
            if result is None:
                bad("local model not available (see the message above). Re-run install.sh step 9.")
                break
            if result["found"]:
                ok(f"{attempt}: found '{result['label']}' in {took:.1f}s, box {result['box_2d']}")
                local_found = result
            else:
                print(f"  {attempt}: didn't find '{what}' ({took:.1f}s)")
        for line in await local_vision.status_lines():
            print(f"  memory: {line}")

    print(f"\n6. Gemini vision models (backup, tried in order): {', '.join(control.VISION_MODELS)}")
    client = genai.Client()
    mode, local_vision.MODE = local_vision.MODE, "off"        # test Gemini on its own
    t0 = time.monotonic()
    found = None
    try:
        found = await control.locate(client, jpeg, what)
        took = time.monotonic() - t0
        if found["found"]:
            ok(f"{found['model']} found '{found['label']}' (risk: {found['risk']}) in {took:.1f}s, "
               f"box {found['box_2d']}")
        else:
            print(f"  didn't find '{what}' ({took:.1f}s)")
    except Exception as exc:
        print(f"  ⚠️  Gemini vision unavailable: {exc}")
    finally:
        local_vision.MODE = mode
    print("  quota: " + ", ".join(f"{m} {st}" for m, st in control.quota_status().items()))

    found = local_found or (found if found and found["found"] else None)
    if not found:
        bad(f"nothing could find '{what}' on the screen")
        print(f"\n{problems} problem(s) found (see ❌ above).")
        return
    print(f"\n7. Pointing (using {found['model']})")
    box = control._box_on_screen(found["box_2d"], geo)
    small = (box[2] - box[0]) * (box[3] - box[1]) < control.ZOOM_IF_SMALLER * geo["w"] * geo["h"]
    if small:
        t0 = time.monotonic()
        try:
            better = await control._refine(client, what, box, geo)   # local first, like Atlas
            if better:
                ok(f"zoomed in for precision ({time.monotonic() - t0:.1f}s): moved the target by "
                   f"{abs((better[0] + better[2] - box[0] - box[2]) / 2):.0f},"
                   f"{abs((better[1] + better[3] - box[1] - box[3]) / 2):.0f} px")
                box = better
            else:
                print("  (zoomed in but didn't find it again; keeping the first answer)")
        except Exception as exc:
            bad(f"zoom-in failed: {exc}")
    x, y = round((box[0] + box[2]) / 2), round((box[1] + box[3]) / 2)
    if target:
        try:
            await hypr.move_cursor(x, y)
            print(f"\n  👉 The mouse now points at {(x, y)}: that's where Atlas would click for "
                  f"\"{target}\". Is it on the right thing?")
        except Exception as exc:
            bad(f"couldn't point the mouse there: {exc}")
    else:
        print(f"  (would click at {(x, y)}; run  doctor.py \"<something on screen>\"  to see it)")

    print(f"\n{'All good.' if not problems else f'{problems} problem(s) found (see ❌ above).'}")


if __name__ == "__main__":
    if not (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")):
        sys.exit("No GEMINI_API_KEY in .env")
    asyncio.run(main(" ".join(sys.argv[1:]).strip() or None))
