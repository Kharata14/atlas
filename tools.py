"""Tools that Gemini can call to control your Linux laptop.

Everything here is designed for CachyOS / Hyprland / PipeWire, but the shell,
file and app tools work on any Linux desktop.

Safety model
------------
* Read-only shell commands run immediately.
* Everything else (writes, installs, deletes, sudo, pipes, redirects...) needs your
  approval (a notification with Allow / Deny, or "y" when run in a terminal).
* Apps with a window are handled by permissions.py (browsers, Steam, Discord... are trusted).
* A short deny-list of disk-destroying commands is blocked outright.
* Sensitive locations (SSH keys, browser profiles, .env files...) can't be read by
  the file tool, and touching them from the shell always asks first.

Edit the lists below to fit your taste.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import urllib.parse
from pathlib import Path
from typing import Awaitable, Callable

import approval

HOME = Path.home()
MAX_OUTPUT = 4000          # characters of command output sent back to Gemini
SHELL_TIMEOUT = 30         # seconds

Confirm = Callable[[str], Awaitable[bool]]


def auto_approve() -> bool:
    """AUTO_APPROVE=1 skips terminal confirmations. Not recommended."""
    return os.getenv("AUTO_APPROVE", "0") == "1"


# --------------------------------------------------------------------------- #
# Safety policy
# --------------------------------------------------------------------------- #

# Commands that are blocked no matter what.
DENY_PATTERNS = [
    r"\brm\s+(-\w*\s+)*-\w*[rR]\w*\s+(-\w+\s+)*(/|~|\$HOME|/\*|~/\*|\.)(\s|$)",  # rm -rf / ~ .
    r"\bmkfs(\.\w+)?\b",
    r"\bwipefs\b",
    r"\b(fdisk|sfdisk|cfdisk|sgdisk|gdisk|parted)\b",
    r"\bdd\b[^|;&]*\bof=/dev/",
    r">\s*/dev/(sd|nvme|mmcblk|vd)",
    r":\(\)\s*\{",                                   # fork bomb
    r"\bcryptsetup\s+(luksFormat|erase|luksErase)",
    r"\bchmod\s+-R\s+\S+\s+/(\s|$)",
    r"\bchown\s+-R\s+\S+\s+/(\s|$)",
    r"\befibootmgr\b.*\s-B\b",
]
_DENY = [re.compile(p) for p in DENY_PATTERNS]

# Paths / names that should never be read silently or sent to a cloud model.
SENSITIVE_MARKERS = [
    ".ssh", ".gnupg", ".aws", ".kube", ".docker/config", ".config/gcloud", ".config/gh",
    ".mozilla", ".config/google-chrome", ".config/chromium", ".config/bravesoftware",
    ".password-store", ".netrc", ".local/share/keyrings", "id_rsa", "id_ed25519",
    ".env", "/etc/shadow", "/etc/sudoers", "keepass", "wallet",
]

# Read-only commands that may run without asking (only when there is no pipe,
# redirect, chaining or substitution in the command line).
READONLY_ANY = {
    "ls", "pwd", "date", "uptime", "free", "df", "whoami", "hostname", "uname",
    "lsblk", "lscpu", "nproc", "id", "which", "ps", "sensors", "nvidia-smi",
}
READONLY_SUB = {
    "hyprctl": {"monitors", "clients", "workspaces", "activewindow", "activeworkspace",
                "version", "devices", "layers"},
    "wpctl": {"status", "get-volume"},
    "playerctl": {"status", "metadata", "position", "volume"},
    "brightnessctl": {"get", "info", "-m"},
}
_SHELL_META = re.compile(r"[;&|<>`]|\$\(|\$\{|\n")


def is_sensitive(text: str) -> bool:
    t = text.lower()
    return any(marker in t for marker in SENSITIVE_MARKERS)


def classify(command: str) -> str:
    """Return 'deny', 'auto' (run now) or 'confirm' (ask the user first)."""
    cmd = command.strip()
    if not cmd:
        return "deny"
    if any(rx.search(cmd) for rx in _DENY):
        return "deny"
    if _SHELL_META.search(cmd) or is_sensitive(cmd):
        return "confirm"
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return "confirm"
    if not parts:
        return "deny"
    exe = os.path.basename(parts[0])
    sub = parts[1] if len(parts) > 1 else ""
    if exe in READONLY_ANY:
        return "auto"
    if exe in READONLY_SUB and sub in READONLY_SUB[exe]:
        return "auto"
    return "confirm"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _clip(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n...[{len(text) - limit} characters cut]...\n{text[-half:]}"


def _int(value, lo: int, hi: int, name: str = "value") -> int:
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number")
    return max(lo, min(hi, n))


def notify(title: str, body: str, urgency: str = "normal") -> None:
    if shutil.which("notify-send"):
        subprocess.Popen(
            ["notify-send", "-a", "Atlas", "-i", "atlas", "-u", urgency, title, body],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


async def _run_exec(argv: list[str], timeout: float = 10) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        return 127, f"'{argv[0]}' is not installed"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, f"timed out after {timeout:.0f}s"
    except asyncio.CancelledError:
        proc.kill()
        raise
    return proc.returncode or 0, out.decode(errors="replace").strip()


def _launch_detached(argv: list[str]) -> None:
    subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, cwd=str(HOME),
    )


def _resolve_path(raw: str) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = HOME / p
    return p


# --------------------------------------------------------------------------- #
# Tool implementations. Each returns a JSON-serialisable dict.
# --------------------------------------------------------------------------- #

async def run_shell_command(args: dict, confirm: Confirm) -> dict:
    command = str(args.get("command", "")).strip()
    reason = str(args.get("reason", "")).strip()
    verdict = classify(command)

    if verdict == "deny":
        return {"ok": False, "error": "Blocked by the safety policy. Do not retry; tell the user."}
    if verdict == "confirm" and not auto_approve():
        prompt = f"Run shell command:\n    {command}"
        if reason:
            prompt += f"\n  Why: {reason}"
        if not await confirm(prompt):
            return {"ok": False, "error": "The user denied this command. Do not retry it."}

    proc = await asyncio.create_subprocess_shell(
        command,
        executable="/bin/bash",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(HOME),
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), SHELL_TIMEOUT)
    except asyncio.TimeoutError:
        _kill_group(proc)
        return {"ok": False, "error": f"Timed out after {SHELL_TIMEOUT}s and was killed. "
                                       "For GUI apps use open_app instead."}
    except asyncio.CancelledError:
        _kill_group(proc)
        raise
    text = out.decode(errors="replace").strip()
    return {"ok": proc.returncode == 0, "exit_code": proc.returncode, "output": _clip(text)}


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


_NEVER_LAUNCH = {
    "sh", "bash", "zsh", "fish", "dash", "ksh", "python", "python3", "node", "perl", "ruby",
    "env", "sudo", "su", "doas", "pkexec", "xargs", "nohup", "setsid", "eval", "exec",
    "ssh", "nc", "ncat", "curl", "wget", "busybox",
}


# Electron/Chromium apps whose accessibility tree stays empty (just the AT-SPI "null" placeholder)
# unless launched with this flag -- being registered on the bus isn't enough on its own. Confirmed
# directly against Discord: with org.a11y.Status enabled but no flag, the frame had zero real
# children; with both, the full tree (buttons, links, everything) showed up. See atspi.py.
_NEEDS_RENDERER_ACCESSIBILITY = {
    "discord", "vesktop", "webcord", "equibop", "legcord", "code", "codium", "code-insiders",
    "slack", "element-desktop", "signal-desktop", "whatsapp-for-linux", "ferdium", "obsidian",
}


async def open_app(args: dict, confirm: Confirm) -> dict:
    name = str(args.get("app_name", "")).strip()
    if not name or "/" in name or " " in name or name.startswith("-"):
        return {"ok": False, "error": "app_name must be a single executable name like 'firefox'"}
    if name in _NEVER_LAUNCH:
        return {"ok": False, "error": f"'{name}' can't be launched with open_app; use run_shell_command."}
    exe = shutil.which(name)
    if not exe:
        return {"ok": False, "error": f"'{name}' not found in PATH. Try run_shell_command with "
                                       "'ls /usr/share/applications' to find the right name."}
    argv = [exe, "--force-renderer-accessibility"] if name in _NEEDS_RENDERER_ACCESSIBILITY else [exe]
    _launch_detached(argv)
    return {"ok": True, "launched": name}


async def open_url(args: dict, confirm: Confirm) -> dict:
    url = str(args.get("url", "")).strip()
    spotify = re.fullmatch(r"spotify:(search|track|album|artist|playlist):(.+)", url, re.I)
    if spotify:   # opens the Spotify app itself, e.g. straight on a search
        kind, rest = spotify.group(1).lower(), spotify.group(2).strip()
        url = f"spotify:{kind}:" + (urllib.parse.quote(rest) if kind == "search" else rest)
        if not shutil.which("xdg-open"):
            return {"ok": False, "error": "xdg-open is not installed"}
        _launch_detached(["xdg-open", url])
        return {"ok": True, "opened": url, "info": "Spotify opens on it; check the new screenshot."}
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "error": "Only full http(s) URLs (or spotify:search:<words>) are allowed."}
    if not shutil.which("xdg-open"):
        return {"ok": False, "error": "xdg-open is not installed"}
    _launch_detached(["xdg-open", url])
    return {"ok": True, "opened": url}


async def audio_control(args: dict, confirm: Confirm) -> dict:
    action = args.get("action")
    sink = "@DEFAULT_AUDIO_SINK@"
    if action == "get":
        argv = ["wpctl", "get-volume", sink]
    elif action == "set_volume":
        if args.get("percent") is None:
            return {"ok": False, "error": "percent is required for set_volume"}
        argv = ["wpctl", "set-volume", "-l", "1.0", sink, f"{_int(args['percent'], 0, 100)}%"]
    elif action in ("volume_up", "volume_down"):
        step = _int(args.get("percent", 10), 1, 100)
        argv = ["wpctl", "set-volume", "-l", "1.0", sink, f"{step}%{'+' if action == 'volume_up' else '-'}"]
    elif action == "mute":
        argv = ["wpctl", "set-mute", sink, "1"]
    elif action == "unmute":
        argv = ["wpctl", "set-mute", sink, "0"]
    else:
        return {"ok": False, "error": f"unknown action {action!r}"}

    rc, out = await _run_exec(argv)
    if rc != 0:
        return {"ok": False, "error": out}
    if action != "get":
        _, out = await _run_exec(["wpctl", "get-volume", sink])
    return {"ok": True, "volume": out}


async def media_control(args: dict, confirm: Confirm) -> dict:
    mapping = {"play_pause": "play-pause", "play": "play", "pause": "pause",
               "next": "next", "previous": "previous", "stop": "stop"}
    action = mapping.get(args.get("action"))
    if not action:
        return {"ok": False, "error": f"action must be one of {sorted(mapping)}"}
    rc, out = await _run_exec(["playerctl", action])
    return {"ok": rc == 0, "output": out}


async def brightness_control(args: dict, confirm: Confirm) -> dict:
    action = args.get("action")
    if action == "get":
        argv = ["brightnessctl", "-m"]
    elif action == "set":
        if args.get("percent") is None:
            return {"ok": False, "error": "percent is required for set"}
        argv = ["brightnessctl", "set", f"{_int(args['percent'], 5, 100)}%"]
    elif action in ("up", "down"):
        step = _int(args.get("percent", 10), 1, 50)
        argv = ["brightnessctl", "set", f"{step}%{'+' if action == 'up' else '-'}"]
    else:
        return {"ok": False, "error": f"unknown action {action!r}"}
    rc, out = await _run_exec(argv)
    return {"ok": rc == 0, "output": _clip(out, 500)}


async def type_text(args: dict, confirm: Confirm) -> dict:
    text = str(args.get("text", ""))
    if not text:
        return {"ok": False, "error": "text is empty"}
    if len(text) > 500 or any(ord(ch) < 32 for ch in text):
        return {"ok": False, "error": "Text must be under 500 characters with no newlines or control characters."}
    await asyncio.sleep(0.3)  # let the target window keep focus
    if shutil.which("wl-copy") and shutil.which("wl-paste"):
        return await _type_via_clipboard(text)
    rc, out = await _run_exec(["wtype", "-d", "10", "--", text])
    return {"ok": rc == 0, "output": out}


async def _clipboard_read() -> tuple[bytes, str] | None:
    """(content, mime type) currently on the clipboard, or None if it's empty."""
    rc, types_out = await _run_exec(["wl-paste", "--list-types"])
    types = [t for t in types_out.splitlines() if t.strip()]
    if rc != 0 or not types:
        return None
    mime = next((t for t in types if t == "text/plain;charset=utf-8"), types[0])
    try:
        proc = await asyncio.create_subprocess_exec(
            "wl-paste", "--type", mime, "--no-newline",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 3)
    except (OSError, asyncio.TimeoutError):
        return None
    return (out, mime) if proc.returncode == 0 else None


async def _clipboard_write(content: bytes, mime: str = "text/plain;charset=utf-8") -> bool:
    try:
        proc = await asyncio.create_subprocess_exec(
            "wl-copy", "--type", mime,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.communicate(content), 3)
    except (OSError, asyncio.TimeoutError):
        return False
    return proc.returncode == 0


async def _type_via_clipboard(text: str) -> dict:
    """Paste instead of synthesizing keystrokes. wtype sends one synthetic key event per
    character with no gap by default, and for non-Latin scripts (confirmed for Georgian, worst in
    Electron apps like Discord) that drops and corrupts characters -- a delay between keystrokes
    only partially fixes it. Pasting inserts the whole string atomically, so it can't drop
    anything. The user's previous clipboard content is saved and restored afterward, so this
    doesn't clobber whatever they had copied."""
    saved = await _clipboard_read()
    if not await _clipboard_write(text.encode()):
        return {"ok": False, "error": "wl-copy failed"}
    await asyncio.sleep(0.05)
    rc, out = await _run_exec(["wtype", "-M", "ctrl", "-k", "v", "-m", "ctrl"])
    # The app reads the clipboard asynchronously after Ctrl+V (through XWayland for apps like
    # Discord). Restoring too early would make it paste your OLD clipboard -- possibly a copied
    # password -- into the chat instead of this text, so leave it plenty of time.
    await asyncio.sleep(0.4)
    if saved is not None:
        await _clipboard_write(*saved)
    else:
        await _run_exec(["wl-copy", "--clear"])
    return {"ok": rc == 0, "output": out}


_WINDOW_ARG = re.compile(r"^[\w .\-]{1,60}$")


async def window_control(args: dict, confirm: Confirm) -> dict:
    """Workspaces and the focused window. Works on classic and Lua (0.55+) Hyprland."""
    import hypr          # local import: hypr imports this module
    import permissions
    action = args.get("action")
    arg = str(args.get("argument", "")).strip()
    try:
        if action == "list_windows":
            return {"ok": True, "windows": [
                {"app": c.get("class"), "title": (c.get("title") or "")[:80],
                 "workspace": (c.get("workspace") or {}).get("id")} for c in await hypr.clients()]}
        if action in ("switch_workspace", "move_to_workspace"):
            if not arg.isdigit() or not 1 <= int(arg) <= 99:
                return {"ok": False, "error": "argument must be a workspace number"}
            if action == "switch_workspace":
                await hypr.switch_workspace(int(arg))
            else:
                await hypr.move_to_workspace(int(arg))
        elif action == "focus_window":
            if not _WINDOW_ARG.match(arg):
                return {"ok": False, "error": "argument must be an app name like 'firefox'"}
            wins = [c for c in await hypr.clients()
                    if arg.lower() in f"{c.get('class') or ''} {c.get('initialClass') or ''}".lower()]
            if not wins:
                return {"ok": False, "error": f"no open app matches '{arg}'"}
            await hypr.focus_window(min(wins, key=lambda c: c.get("focusHistoryID", 999))["address"])
        elif action == "fullscreen":
            await hypr.toggle_fullscreen()
        elif action == "toggle_floating":
            await hypr.toggle_floating()
        elif action == "close_active":
            win = await hypr.active_window()
            if not win:
                return {"ok": False, "error": "no window is focused"}
            if permissions.close_needs_approval(win) and not auto_approve():
                if not await confirm(f"Close {hypr.describe(win)} (unsaved work may be lost)"):
                    return {"ok": False, "error": "The user denied closing the window."}
            await hypr.close_window(win["address"])
        else:
            return {"ok": False, "error": f"unknown action {action!r}"}
    except hypr.HyprError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "did": action}


async def read_file(args: dict, confirm: Confirm) -> dict:
    raw = str(args.get("path", "")).strip()
    if not raw:
        return {"ok": False, "error": "path is required"}
    path = _resolve_path(raw)
    if is_sensitive(raw) or is_sensitive(str(path)) or is_sensitive(str(path.resolve())):
        return {"ok": False, "error": "That location is marked sensitive and can't be read by the assistant."}
    if not path.is_file():
        return {"ok": False, "error": f"{path} is not a file"}
    limit = _int(args.get("max_chars", 8000), 200, 20000, "max_chars")
    with open(path, "rb") as fh:
        data = fh.read(limit * 4)
    if b"\x00" in data:
        return {"ok": False, "error": "Binary file; can't show as text."}
    text = data.decode("utf-8", errors="replace")
    return {"ok": True, "path": str(path), "content": text[:limit], "truncated": len(text) > limit}


async def write_file(args: dict, confirm: Confirm) -> dict:
    raw = str(args.get("path", "")).strip()
    content = str(args.get("content", ""))
    append = bool(args.get("append", False))
    if not raw:
        return {"ok": False, "error": "path is required"}
    path = _resolve_path(raw)
    if is_sensitive(raw) or is_sensitive(str(path)) or is_sensitive(str(path.resolve())):
        return {"ok": False, "error": "That location is marked sensitive and can't be written by the assistant."}
    preview = content if len(content) <= 300 else content[:300] + f"... (+{len(content) - 300} chars)"
    verb = "Append to" if append else ("Overwrite" if path.exists() else "Create")
    if not auto_approve() and not await confirm(f"{verb} file {path} with:\n{preview}"):
        return {"ok": False, "error": "The user denied writing this file. Do not retry."}
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a" if append else "w", encoding="utf-8") as fh:
        fh.write(content)
    return {"ok": True, "path": str(path), "bytes_written": len(content.encode())}


# --------------------------------------------------------------------------- #
# Registry + declarations sent to Gemini
# --------------------------------------------------------------------------- #

HANDLERS: dict[str, Callable[[dict, Confirm], Awaitable[dict]]] = {
    "run_shell_command": run_shell_command,
    "open_app": open_app,
    "open_url": open_url,
    "audio_control": audio_control,
    "media_control": media_control,
    "brightness_control": brightness_control,
    "type_text": type_text,
    "window_control": window_control,
    "read_file": read_file,
    "write_file": write_file,
}


def _decl(name: str, description: str, properties: dict, required: tuple = ()) -> dict:
    return {
        "name": name,
        "description": description,
        # BLOCKING: the model waits for the result before it speaks. Change to
        # "NON_BLOCKING" if you want it to keep chatting while slow tools run.
        "behavior": "BLOCKING",
        "parameters": {"type": "OBJECT", "properties": properties, "required": list(required)},
    }


def declarations() -> list[dict]:
    s = lambda d, **kw: {"type": "STRING", "description": d, **kw}
    n = lambda d: {"type": "INTEGER", "description": d}
    return [
        _decl(
            "run_shell_command",
            "Run a bash command on the user's laptop and return its output. Use this only when no "
            "dedicated tool fits. Read-only commands run immediately; anything else makes the user "
            "approve in the terminal. Do not use it to launch GUI apps (use open_app).",
            {"command": s("The bash command, in English/Linux syntax."),
             "reason": s("One short sentence on why this command is needed.")},
            ("command",),
        ),
        _decl(
            "open_app",
            "Launch a desktop application by its executable name, e.g. firefox, kitty, code, "
            "discord, spotify, steam, blender, nautilus.",
            {"app_name": s("Executable name with no arguments or spaces.")},
            ("app_name",),
        ),
        _decl(
            "open_url",
            "Open a web page in the default browser, or open the Spotify app straight on a search with "
            "spotify:search:<words> (e.g. spotify:search:Imagine Dragons Believer).",
            {"url": s("Full URL starting with http:// or https://, or spotify:search:<words>")},
            ("url",),
        ),
        _decl(
            "audio_control",
            "Change or read the system speaker volume / mute state.",
            {"action": s("What to do.", enum=["get", "set_volume", "volume_up", "volume_down", "mute", "unmute"]),
             "percent": n("Target volume 0-100 for set_volume, or the step size (default 10) for volume_up/down.")},
            ("action",),
        ),
        _decl(
            "media_control",
            "Control the currently playing media player (Spotify, browser video, etc.).",
            {"action": s("Media key to press.", enum=["play_pause", "play", "pause", "next", "previous", "stop"])},
            ("action",),
        ),
        _decl(
            "brightness_control",
            "Change or read the laptop screen brightness.",
            {"action": s("What to do.", enum=["get", "set", "up", "down"]),
             "percent": n("Target 5-100 for set, or the step size (default 10) for up/down.")},
            ("action",),
        ),
        _decl(
            "type_text",
            "Type text into whichever window currently has keyboard focus (like a keyboard). "
            "No newlines allowed.",
            {"text": s("Text to type, max 500 characters, single line.")},
            ("text",),
        ),
        _decl(
            "window_control",
            "Workspaces and the focused window on the Hyprland desktop: switch or move to a workspace, "
            "fullscreen, floating, close the focused window. For apps by name (focus / close / quit "
            "Discord, Steam...) prefer app_control.",
            {"action": s("What to do.", enum=["list_windows", "switch_workspace", "move_to_workspace",
                                              "focus_window", "fullscreen", "toggle_floating", "close_active"]),
             "argument": s("Workspace number for switch/move, or app class name (like 'firefox') for focus_window.")},
            ("action",),
        ),
        _decl(
            "read_file",
            "Read a text file from the laptop (path relative to the home folder or absolute).",
            {"path": s("File path, ~ allowed."),
             "max_chars": n("Maximum characters to return, default 8000.")},
            ("path",),
        ),
        _decl(
            "write_file",
            "Create, overwrite or append to a text file. The user must approve every write in the terminal.",
            {"path": s("File path, ~ allowed."),
             "content": s("Full text content to write."),
             "append": {"type": "BOOLEAN", "description": "True to append instead of overwrite."}},
            ("path", "content"),
        ),
    ]


async def dispatch(name: str, args: dict, confirm: Confirm) -> dict:
    handler = HANDLERS.get(name)
    if handler is None:
        return {"ok": False, "error": f"Unknown tool {name!r}"}
    try:
        return await handler(args, confirm)
    except (asyncio.CancelledError, approval.NeedsPermission):
        raise
    except Exception as exc:  # never crash the voice loop because of a tool
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
