"""Named routines for Atlas: "Atlas, remember this as a routine called youtube: open YouTube"
saves name -> instruction. Later, whenever you say something matching a saved routine's name -- in
Georgian or English, Atlas matches by meaning, not exact words -- he carries out that instruction
directly with his normal tools, without you repeating the whole thing.

These are NOT recorded clicks/keystrokes. They're a stored instruction that gets reinterpreted
fresh each time, through the normal tool pipeline (screenshots, click-finding, permissions, all of
it). That's a little slower per step than literal action replay would be, but far more robust: it
still works if a window moved, a page redesigned, or an app updated since you saved it. Multi-step
routines ("open Discord, then Spotify, then play Liked Songs") work fine -- Atlas already handles
multi-step requests the same way for anything you ask directly.

Stored locally as plain JSON, human-readable/editable.

Command line:
  python routines.py --show     list all saved routines
  python routines.py --clear    delete all of them
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PATH = Path(os.getenv("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "atlas" / "routines.json"
MAX_ROUTINES = int(os.getenv("ATLAS_ROUTINES_MAX", "100"))


def _load() -> list[dict]:
    try:
        return json.loads(PATH.read_text())
    except OSError:
        return []
    except json.JSONDecodeError:   # keep it, don't let the next save overwrite every routine
        PATH.replace(PATH.with_name(f"{PATH.stem}.corrupt-{int(time.time())}.json"))
        return []


def _save(entries: list[dict]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_name(PATH.name + ".tmp")   # write-then-rename: never half-written
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2))
    tmp.replace(PATH)


def all_routines() -> list[dict]:
    return _load()


def save(name: str, instruction: str) -> dict:
    name = " ".join(name.strip().split())
    instruction = " ".join(instruction.strip().split())
    if not name or not instruction:
        raise ValueError("name and instruction are both required")
    entries = _load()
    for e in entries:
        if e["name"].lower() == name.lower():   # same name: replace, don't duplicate
            e["instruction"], e["added"] = instruction, time.time()
            _save(entries)
            return e
    entry = {"name": name, "instruction": instruction, "added": time.time()}
    entries.append(entry)
    if len(entries) > MAX_ROUTINES:
        entries = entries[-MAX_ROUTINES:]
    _save(entries)
    return entry


def delete(name: str) -> bool:
    entries = _load()
    kept = [e for e in entries if e["name"].lower() != name.strip().lower()]
    if len(kept) == len(entries):
        return False
    _save(kept)
    return True


def prompt_block() -> str:
    entries = _load()
    if not entries:
        return ""
    lines = "\n".join(f'- "{e["name"]}": {e["instruction"]}' for e in entries)
    return ("\n\nYOUR SAVED ROUTINES (if the user says something matching one of these names, in "
            f"Georgian or English -- match by meaning, not exact words -- carry out its instruction "
            f"directly with your normal tools, don't ask them to repeat it)\n{lines}\n")


def declarations() -> list[dict]:
    return [
        {
            "name": "save_routine",
            "description": "Save a named shortcut: whenever the user later says something matching "
                           "`name`, you'll carry out `instruction` directly. Call this when the user "
                           "says something like \"remember this as a routine called X\" or \"save "
                           "this as a routine\". `instruction` must be a clear, complete, "
                           "self-contained English description of what to do (can be multi-step), "
                           "written the way you'd plan the steps yourself. Saving a name that "
                           "already exists replaces its old instruction.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING",
                             "description": "Short trigger name, e.g. 'youtube', 'stream setup'."},
                    "instruction": {"type": "STRING", "description": "What to do, in clear English."},
                },
                "required": ["name", "instruction"],
            },
        },
        {
            "name": "delete_routine",
            "description": "Permanently delete a saved routine by its exact name, e.g. when the user "
                           "asks to remove or forget a routine.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {"name": {"type": "STRING"}},
                "required": ["name"],
            },
        },
    ]


NAMES = {d["name"] for d in declarations()}


async def handle(name: str, args: dict) -> dict:
    if name == "save_routine":
        rname = str(args.get("name", "")).strip()
        instruction = str(args.get("instruction", "")).strip()
        if not rname or not instruction:
            return {"ok": False, "error": "name and instruction are both required"}
        entry = save(rname, instruction)
        return {"ok": True, "saved": entry["name"], "instruction": entry["instruction"]}
    rname = str(args.get("name", "")).strip()
    if not rname:
        return {"ok": False, "error": "name is required"}
    if delete(rname):
        return {"ok": True, "deleted": rname}
    return {"ok": False, "error": f"no routine named '{rname}'"}


def _cli(arg: str) -> int:
    if arg == "--show":
        entries = _load()
        if not entries:
            print("No routines saved.")
        for e in entries:
            print(f"{e['name']}: {e['instruction']}")
        return 0
    if arg == "--clear":
        n = len(_load())
        _save([])
        print(f"Deleted {n} routine(s).")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1] if len(sys.argv) > 1 else ""))
