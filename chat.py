"""Atlas's conversation history, for the Daimler desktop's chat page (Control Center -> Atlas).

One JSON object per line in ~/.local/state/atlas/chat.jsonl:
    {"t": unix time, "who": "you" | "atlas", "text": "...", "via": "voice" | "typed"}
Only you can read it (0600). Kept to the last MAX_LINES lines.
"""
import json
import os
import threading
import time

PATH = os.path.join(os.path.expanduser("~"), ".local/state/atlas/chat.jsonl")
MAX_LINES = 400
_lock = threading.Lock()


def add(who: str, text: str, via: str) -> None:
    text = " ".join((text or "").split()) if via == "voice" else (text or "").strip()
    if not text:
        return
    line = json.dumps({"t": round(time.time(), 1), "who": who, "text": text, "via": via}, ensure_ascii=False)
    try:
        with _lock:
            os.makedirs(os.path.dirname(PATH), exist_ok=True)
            fd = os.open(PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            if os.path.getsize(PATH) > 400_000:      # trim now and then, not on every line
                with open(PATH, encoding="utf-8") as f:
                    keep = f.readlines()[-MAX_LINES:]
                tmp = PATH + ".tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.writelines(keep)
                os.replace(tmp, PATH)
    except OSError:
        pass


def touch() -> None:
    """Make sure the file exists, so the desktop can watch it."""
    try:
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        os.close(os.open(PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600))
    except OSError:
        pass
