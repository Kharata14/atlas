"""Tell the Daimler desktop's island what Atlas is doing, so you can see it live:
    qs -c daimler ipc call atlas state <mode> "<text>"
modes: awake | heard | doing | said | done | sleep  (see ~/.config/quickshell/daimler/services/Atlas.qml)

Fire-and-forget from a background thread: never blocks the audio loop, and does nothing if the
desktop isn't running (or isn't Daimler). Updates are coalesced -- the island only ever needs the
latest state, so a burst of transcription chunks becomes one call every ~120 ms.
"""
import os
import shutil
import subprocess
import threading
import time

_QS = shutil.which("qs")
_ENABLED = bool(_QS) and os.environ.get("ATLAS_ISLAND", "1") != "0"
_lock = threading.Lock()
_wake = threading.Event()
_pending: tuple[str, str] | None = None
_gen = 0          # bumps on every state(); a scheduled "then" only fires if nothing newer came

TOOL_LABELS = {
    "open_app": "Opening {app_name}", "open_url": "Opening {url}", "browser": "Browser: {action}",
    "app_control": "{app}: {action}", "audio_control": "Changing volume",
    "media_control": "Controlling music", "brightness_control": "Changing brightness",
    "type_text": "Typing", "press_keys": "Pressing keys", "click_on": "Clicking {target}",
    "scroll": "Scrolling", "window_control": "Window: {action}", "look_at_screen": "Looking at your screen",
    "screen_watch": "Watching your screen", "set_reminder": "Setting a reminder", "timer": "Timer: {action}", "desktop": "Desktop: {name}",
    "run_shell_command": "Running a command", "read_file": "Reading a file", "write_file": "Writing a file",
    "remember": "Remembering", "forget": "Forgetting", "save_routine": "Saving a routine",
    "delete_routine": "Deleting a routine", "free_gpu_memory": "Freeing GPU memory",
    "go_to_sleep": "Going to sleep",
}


def _label(name: str, args: dict) -> str:
    tpl = TOOL_LABELS.get(name)
    if tpl:
        try:
            return tpl.format(**{k: str(v) for k, v in args.items()})
        except (KeyError, IndexError, ValueError):
            pass
    words = name.replace("_", " ").strip()
    return words[:1].upper() + words[1:] if words else "Working"


def state(mode: str, text: str = "", then: tuple[str, str] | None = None, after: float = 0.0) -> None:
    """Set the island's Atlas state. `then` (mode, text) follows after `after` seconds unless
    another state arrives first (e.g. "Done" for 2 s, then back to "Listening…")."""
    global _pending, _gen
    if not _ENABLED:
        return
    text = " ".join((text or "").split())[-400:]
    with _lock:
        _gen += 1
        gen = _gen
        _pending = (mode, text)
    _wake.set()
    if then:
        def follow() -> None:
            if _gen == gen:
                state(*then)
        t = threading.Timer(after, follow)
        t.daemon = True
        t.start()


def doing(name: str, args: dict) -> None:
    state("doing", _label(name, args))


def timer(action: str, minutes: float = 0.0, label: str = "") -> dict:
    """The island's countdown (Daimler's `timer` IPC). Blocking: run it in a thread."""
    if not _QS:
        return {"ok": False, "error": "the Daimler desktop isn't available"}
    secs = max(0, round(minutes * 60))
    call = {"start": ["start", f"{secs}s", label], "pause": ["pause"], "resume": ["resume"],
            "cancel": ["cancel"], "add": ["add", str(secs)], "status": ["status"]}.get(action)
    if call is None:
        return {"ok": False, "error": f"unknown action {action!r}"}
    if action in ("start", "add") and secs < 1:
        return {"ok": False, "error": "minutes must be more than 0"}
    try:
        out = subprocess.run([_QS, "-c", "daimler", "ipc", "call", "timer", *call], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=4)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if out.returncode != 0:
        return {"ok": False, "error": (out.stderr or out.stdout).strip()[:200] or "the desktop didn't answer"}
    text = out.stdout.strip()
    if action == "status":
        return {"ok": True, "status": text}
    if action == "start" and not text.startswith("started"):
        return {"ok": False, "error": text}
    return {"ok": True, "info": text or "done"}


def desktop(action: str, name: str = "", value: str = "") -> dict:
    """The Daimler desktop's own switches and panels (its `desktop` IPC). Blocking: run in a thread."""
    if not _QS:
        return {"ok": False, "error": "the Daimler desktop isn't available"}
    call = {"status": ["status"], "set": ["set", name, value or "toggle"], "open": ["open", name],
            "run": ["run", name]}.get(action)
    if call is None:
        return {"ok": False, "error": f"unknown action {action!r} (status, set, open, run)"}
    if action != "status" and not name:
        return {"ok": False, "error": "name is required"}
    try:
        out = subprocess.run([_QS, "-c", "daimler", "ipc", "call", "desktop", *call], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=4)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    text = out.stdout.strip()
    if out.returncode != 0:
        return {"ok": False, "error": (out.stderr or text)[:200] or "the desktop didn't answer"}
    if action == "status":
        return {"ok": True, "status": text}
    if text.startswith("unknown"):
        return {"ok": False, "error": text}
    return {"ok": True, "info": text}


def _worker() -> None:
    global _pending
    while True:
        _wake.wait()
        time.sleep(0.12)
        with _lock:
            item, _pending = _pending, None
            _wake.clear()
        if not item:
            continue
        try:
            subprocess.run([_QS, "-c", "daimler", "ipc", "call", "atlas", "state", item[0], item[1]],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3)
        except Exception:
            pass


if _ENABLED:
    threading.Thread(target=_worker, name="island", daemon=True).start()
