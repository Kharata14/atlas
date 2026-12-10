"""Long-term memory for Atlas: facts, preferences and standing instructions worth keeping across
conversations. Stored locally as plain JSON, nothing fancy -- readable and editable by hand any
time you want to check or correct what he remembers (voice can be misheard, so this file is the
ground truth, not what Atlas claims he remembers).

remember(text) adds one fact, written by Atlas as a short self-contained English sentence.
forget(id) removes exactly one entry by the short id shown in Atlas's own memory list (never a
fuzzy guess, so it can't delete the wrong thing). forget("everything") wipes all of it.

The whole list is injected into Atlas's system prompt on every new session (see
build_system_prompt() in assistant.py), so it's available from the moment he wakes up. It is NOT
retroactively applied to a conversation already in progress except through the tool call itself
(the fact is in the conversation from that point on either way).

Command line:
  python memory.py --show     print everything remembered
  python memory.py --clear    forget everything
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PATH = Path(os.getenv("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "atlas" / "memory.json"
MAX_ENTRIES = int(os.getenv("ATLAS_MEMORY_MAX", "300"))   # oldest drop off past this: can't grow forever


def _load() -> list[dict]:
    try:
        return json.loads(PATH.read_text())
    except OSError:
        return []
    except json.JSONDecodeError:
        # keep the damaged file instead of letting the next save silently overwrite everything
        # remembered with a one-entry list
        PATH.replace(PATH.with_name(f"{PATH.stem}.corrupt-{int(time.time())}.json"))
        return []


def _save(entries: list[dict]) -> None:
    # write-then-rename: a crash or full disk mid-write can't leave a half-written (unreadable) file
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_name(PATH.name + ".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2))
    tmp.replace(PATH)


def all_entries() -> list[dict]:
    return _load()


def _new_id(existing: set[str]) -> str:
    """A short id guaranteed not to collide with any current entry (nanosecond-resolution base,
    plus an explicit retry if two calls somehow land in the same instant)."""
    while True:
        candidate = f"{time.time_ns():x}"[-6:]
        if candidate not in existing:
            return candidate


def remember(text: str) -> dict:
    """Add one fact as a new entry. Doesn't try to detect and merge "corrections" of an existing
    memory by text similarity -- that risks one real memory silently overwriting a different one
    that just happens to share some words. Atlas is told instead to forget the old [id] first when
    a new fact replaces one he can already see in his own memory list."""
    text = " ".join(text.strip().split())
    if not text:
        raise ValueError("empty fact")
    entries = _load()
    entry = {"id": _new_id({e["id"] for e in entries}), "text": text, "added": time.time()}
    entries.append(entry)
    if len(entries) > MAX_ENTRIES:
        entries = entries[-MAX_ENTRIES:]
    _save(entries)
    return entry


def forget(target: str) -> list[dict]:
    """Remove the entry with this exact id, or everything if target is "everything"
    (case-insensitive). Returns the removed entries. No fuzzy matching: an id that doesn't exist
    removes nothing, so a mistaken tool call can't delete the wrong memory."""
    entries = _load()
    if target.strip().lower() in ("everything", "all"):
        _save([])
        return entries
    target = target.strip().lstrip("[").rstrip("]")
    removed = [e for e in entries if e["id"] == target]
    if removed:
        _save([e for e in entries if e["id"] != target])
    return removed


def clear() -> int:
    n = len(_load())
    _save([])
    return n


def prompt_block() -> str:
    entries = _load()
    if not entries:
        return ""
    lines = "\n".join(f"- [{e['id']}] {e['text']}" for e in entries)
    return ("\n\nWHAT YOU REMEMBER ABOUT THE USER (from earlier conversations; call forget with the "
            f"exact [id] shown to remove one, or \"everything\" to wipe all of it)\n{lines}\n")


def declarations() -> list[dict]:
    return [
        {
            "name": "remember",
            "description": "Save one fact, preference or standing instruction about the user so you "
                           "still know it in future conversations, e.g. \"the user's dog is named "
                           "Rex\", \"the user prefers dark mode\", \"the user is allergic to "
                           "shellfish\", \"always answer questions about code in English\". Call it "
                           "whenever the user tells you something about themselves worth keeping, "
                           "states a lasting preference or instruction, or explicitly asks you to "
                           "remember something. Write it as one short, self-contained English "
                           "sentence (not a Georgian quote) so it still makes sense out of context "
                           "later. Don't save one-off task requests (\"open YouTube\") or things "
                           "already obvious from context.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {"fact": {"type": "STRING", "description": "One self-contained English sentence."}},
                "required": ["fact"],
            },
        },
        {
            "name": "forget",
            "description": "Permanently remove something from what you remember about the user. "
                           "`target` must be the exact [id] shown in your own WHAT YOU REMEMBER list "
                           "(e.g. \"a3f9c1\"), or the word \"everything\" to wipe all of it. Never "
                           "guess an id -- only use one you can actually see in your current list.",
            "behavior": "BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {"target": {"type": "STRING"}},
                "required": ["target"],
            },
        },
    ]


NAMES = {d["name"] for d in declarations()}


async def handle(name: str, args: dict) -> dict:
    if name == "remember":
        fact = str(args.get("fact", "")).strip()
        if not fact:
            return {"ok": False, "error": "fact is required"}
        entry = remember(fact)
        return {"ok": True, "remembered": entry["text"], "id": entry["id"]}
    target = str(args.get("target", "")).strip()
    if not target:
        return {"ok": False, "error": "target is required: an exact [id] from your memory list, or 'everything'"}
    removed = forget(target)
    if not removed:
        return {"ok": False, "error": f"no memory with id '{target}' -- check the WHAT YOU REMEMBER "
                                      "list in your own instructions for the real id"}
    if len(removed) > 1:
        return {"ok": True, "forgot_everything": True, "count": len(removed)}
    return {"ok": True, "forgot": removed[0]["text"]}


def _cli(arg: str) -> int:
    if arg == "--show":
        entries = _load()
        if not entries:
            print("Nothing remembered.")
        for e in entries:
            print(f"[{e['id']}] {e['text']}")
        return 0
    if arg == "--clear":
        n = clear()
        print(f"Forgot {n} thing(s).")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1] if len(sys.argv) > 1 else ""))
