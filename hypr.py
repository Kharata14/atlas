"""Small Hyprland helper: query windows and run dispatchers on any Hyprland version.

Hyprland 0.55+ (Lua config) replaced `hyprctl dispatch <name> <args>` with Lua expressions like
`hyprctl dispatch 'hl.dsp.focus({ workspace = 3 })'`. Every action here lists the new form(s)
first and the classic one last; the first form Hyprland answers "ok" to wins.
"""

from __future__ import annotations

import json
import re
import shutil

import tools


class HyprError(Exception):
    pass


def _lua_str(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


async def dispatch(*candidates: list[str] | str) -> str:
    """Try each candidate (a Lua expression string, or a classic [dispatcher, args...] list)."""
    if not shutil.which("hyprctl"):
        raise HyprError("hyprctl not found (window control needs Hyprland)")
    last = ""
    for cand in candidates:
        argv = ["hyprctl", "dispatch", cand] if isinstance(cand, str) else ["hyprctl", "dispatch", *cand]
        rc, out = await tools._run_exec(argv)
        if rc == 0 and out.strip().lower() == "ok":
            return "ok"
        last = out.strip()
    raise HyprError(f"Hyprland refused the action: {last[:160]}")


async def query(what: str):
    rc, out = await tools._run_exec(["hyprctl", what, "-j"])
    if rc != 0:
        raise HyprError(f"hyprctl {what} failed: {out[:160]}")
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise HyprError(f"hyprctl {what} gave unexpected output: {out[:120]}") from exc


async def clients() -> list[dict]:
    return [c for c in await query("clients") if c.get("mapped", True) and c.get("address")]


async def active_window() -> dict | None:
    try:
        win = await query("activewindow")
    except HyprError:
        return None
    return win if isinstance(win, dict) and win.get("address") else None


def describe(c: dict) -> str:
    return f"{c.get('class') or '?'}: {(c.get('title') or '')[:60]}"


def matches(c: dict, name: str) -> bool:
    name = name.lower().strip()
    fields = [c.get("class"), c.get("initialClass"), c.get("title"), c.get("initialTitle")]
    return any(name in str(f or "").lower() for f in fields)


async def find_windows(name: str) -> list[dict]:
    """Windows whose class or title contains `name`, most recently used first."""
    found = [c for c in await clients() if matches(c, name)]
    return sorted(found, key=lambda c: c.get("focusHistoryID", 999))


async def window_at(x: int, y: int) -> dict | None:
    """The visible window under a screen point (topmost = most recently focused)."""
    try:
        monitors = await query("monitors")
        visible = {m.get("activeWorkspace", {}).get("id") for m in monitors}
        visible |= {m.get("specialWorkspace", {}).get("id") for m in monitors if m.get("specialWorkspace")}
        candidates = []
        for c in await clients():
            (cx, cy), (w, h) = c.get("at", [0, 0]), c.get("size", [0, 0])
            if c.get("workspace", {}).get("id") in visible and cx <= x < cx + w and cy <= y < cy + h:
                candidates.append(c)
    except (HyprError, TypeError, ValueError):
        return await active_window()
    if not candidates:
        return await active_window()
    return min(candidates, key=lambda c: c.get("focusHistoryID", 999))


# ------------------------------------------------------------------ actions

async def cursor_pos() -> tuple[int, int] | None:
    """Where the mouse pointer is, in global layout coordinates."""
    for argv in (["hyprctl", "cursorpos", "-j"], ["hyprctl", "cursorpos"]):
        rc, out = await tools._run_exec(argv)
        if rc != 0:
            continue
        try:
            data = json.loads(out)
            return round(float(data["x"])), round(float(data["y"]))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            nums = re.findall(r"-?\d+(?:\.\d+)?", out)
            if len(nums) >= 2:
                return round(float(nums[0])), round(float(nums[1]))
    return None


_cursor_mode: str | None = None   # "absolute" or "relative", learned on first move


async def _raw_move(x: int, y: int) -> None:
    await dispatch(f"hl.dsp.cursor.move({{ x = {int(x)}, y = {int(y)} }})", ["movecursor", str(int(x)), str(int(y))])


async def move_cursor(x: int, y: int) -> None:
    """Put the pointer exactly at (x, y), and check it really got there.

    Some Hyprland builds treat hl.dsp.cursor.move as an offset rather than a position; if the
    pointer ends up somewhere else, we detect that and correct for it."""
    global _cursor_mode
    x, y = int(x), int(y)
    before = await cursor_pos()
    if _cursor_mode == "relative" and before:
        await _raw_move(x - before[0], y - before[1])
    else:
        await _raw_move(x, y)
    after = await cursor_pos()
    if after is None:
        return                                     # can't verify on this Hyprland; trust it
    if abs(after[0] - x) <= 3 and abs(after[1] - y) <= 3:
        _cursor_mode = _cursor_mode or "absolute"
        return
    # Missed. Did it behave like an offset (before + target)? Then move by the remaining distance.
    if _cursor_mode != "relative":
        await _raw_move(x - after[0], y - after[1])
        again = await cursor_pos()
        if again and abs(again[0] - x) <= 3 and abs(again[1] - y) <= 3:
            _cursor_mode = "relative"
            return
        after = again or after
    raise HyprError(f"pointer ended at {after} instead of {(x, y)}; the monitor layout may have changed")


async def focus_window(address: str) -> None:
    sel = _lua_str(f"address:{address}")
    await dispatch(f"hl.dsp.focus({{ window = {sel} }})", ["focuswindow", f"address:{address}"])


async def close_window(address: str) -> None:
    """Politely close, like clicking the window's X (the app may still ask to save)."""
    sel = _lua_str(f"address:{address}")
    await dispatch(f"hl.dsp.window.close({{ window = {sel} }})", ["closewindow", f"address:{address}"])


async def switch_workspace(n: int) -> None:
    await dispatch(f"hl.dsp.focus({{ workspace = {n} }})", f"hl.dsp.focus({{ workspace = \"{n}\" }})",
                   ["workspace", str(n)])


async def move_to_workspace(n: int) -> None:
    await dispatch(f"hl.dsp.window.move({{ workspace = {n} }})",
                   f"hl.dsp.window.move({{ workspace = \"{n}\" }})", ["movetoworkspace", str(n)])


async def toggle_fullscreen() -> None:
    await dispatch('hl.dsp.window.fullscreen({ action = "toggle" })', "hl.dsp.window.fullscreen({})",
                   ["fullscreen", "0"])


async def toggle_floating() -> None:
    await dispatch('hl.dsp.window.float({ action = "toggle" })', "hl.dsp.window.float({})",
                   ["togglefloating"])
