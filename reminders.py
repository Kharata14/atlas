"""Persisted reminders for Atlas, so "remind me in 10 minutes" survives not just going back to
sleep but a full restart or reboot. Stored locally as plain JSON with an absolute due time (not
just a delay), so a reminder due at 14:30 still means 14:30 even if the laptop was off for part of
that wait.

On start-up, assistant.py calls split_at_boot(): anything still due in the future gets
rescheduled normally; anything that was already due while nobody was running comes back as
"missed" so Atlas can mention it in the boot brief instead of it just silently never firing.

Command line:
  python reminders.py --show     list all pending reminders
  python reminders.py --clear    delete all of them
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PATH = Path(os.getenv("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "atlas" / "reminders.json"


def _load() -> list[dict]:
    try:
        return json.loads(PATH.read_text())
    except OSError:
        return []
    except json.JSONDecodeError:   # keep it, don't let the next save overwrite every reminder
        PATH.replace(PATH.with_name(f"{PATH.stem}.corrupt-{int(time.time())}.json"))
        return []


def _save(entries: list[dict]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_name(PATH.name + ".tmp")   # write-then-rename: never half-written
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2))
    tmp.replace(PATH)


def add(message: str, due_at: float) -> dict:
    entries = _load()
    entry = {"id": f"{time.time_ns():x}"[-8:], "message": message, "due_at": due_at, "created": time.time()}
    entries.append(entry)
    _save(entries)
    return entry


def remove(id_: str) -> None:
    entries = _load()
    kept = [e for e in entries if e["id"] != id_]
    if len(kept) != len(entries):
        _save(kept)


def all_reminders() -> list[dict]:
    return _load()


def split_at_boot() -> tuple[list[dict], list[dict]]:
    """Call once at start-up. Returns (upcoming, missed): upcoming is still due in the future and
    stays in storage (the caller reschedules a timer for each); missed was already due while the
    process wasn't running, and is removed from storage here so it's only reported once."""
    entries = _load()
    now = time.time()
    missed = [e for e in entries if e["due_at"] <= now]
    upcoming = [e for e in entries if e["due_at"] > now]
    if missed:
        _save(upcoming)
    return upcoming, missed


def _cli(arg: str) -> int:
    if arg == "--show":
        entries = _load()
        if not entries:
            print("No reminders pending.")
        for e in entries:
            when = time.strftime("%a %d %b, %H:%M", time.localtime(e["due_at"]))
            print(f"[{e['id']}] {when}: {e['message']}")
        return 0
    if arg == "--clear":
        n = len(_load())
        _save([])
        print(f"Cleared {n} reminder(s).")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1] if len(sys.argv) > 1 else ""))


# "remind me when I'm back": the desktop (Daimler) shows these when the user returns to the laptop
BACK_PATH = PATH.with_name("back-reminders.json")


def add_back(message: str) -> dict:
    try:
        entries = json.loads(BACK_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        entries = []
    entry = {"id": str(int(time.time() * 1000)), "message": message, "at": time.time()}
    entries.append(entry)
    BACK_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = BACK_PATH.with_name(BACK_PATH.name + ".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False))
    tmp.replace(BACK_PATH)
    return entry
