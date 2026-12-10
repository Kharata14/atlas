"""Permission by voice: Atlas asks, you answer "გაქვს უფლება" (or "კი" / "დიახ"), he does it.

How it stays safe:
  * Only YOUR words count. The system reads your answer from the transcript of your microphone;
    Gemini can't approve anything itself (saying "yes" in a tool call does nothing).
  * Your answer only counts after Atlas has finished asking, so his own voice can't approve.
  * The permission is for that one action (same tool, and for commands / files the exact same
    command or path), is used once, and expires after 90 seconds.
  * "არა" / "არ" / "no" in your answer cancels it.

ATLAS_APPROVAL=notification switches back to Allow / Deny notifications.
"""

from __future__ import annotations

import json
import re
import time

GRANT = re.compile(
    r"უფლება|ufleba|upleba|\b(კი|კაი|დიახ|ki|kai|diax|diakh|yes|yeah|ok|okay|ოკ|ოკეი|"
    r"გააკეთე|gaakete|ქენი|qeni|ნებას\s+გაძლევ|ნებართვა)\b", re.I)
DENY = re.compile(r"\b(არა|არ|ara|ar|no|nope|don'?t|stop|გაჩერდი|მოიცა)\b", re.I)

# for these the approval must match the exact arguments (the command / path you agreed to)
STRICT_TOOLS = {"run_shell_command", "write_file", "read_file"}
ASK_TIMEOUT = 120      # s: a question nobody answered is forgotten
GRANT_TIMEOUT = 90     # s: an approval that isn't used in time expires


class NeedsPermission(Exception):
    """Raised by confirm(): the tool call ends, Atlas asks out loud, you answer, he calls it again."""

    def __init__(self, description: str):
        super().__init__(description)
        self.description = description


def call_key(name: str, args: dict) -> tuple[str, str]:
    return name, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


class VoiceApproval:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.pending: dict | None = None

    # ---- called by confirm()
    def check(self, key: tuple[str, str], description: str) -> bool:
        """True if you already said yes to this action. Otherwise remember the question and raise
        NeedsPermission so Atlas asks you."""
        now = self.clock()
        p = self.pending
        if p and p["granted_at"] is not None and now - p["granted_at"] < GRANT_TIMEOUT:
            same = p["key"] == key or (p["key"][0] == key[0] and key[0] not in STRICT_TOOLS)
            if same:
                self.pending = None       # one approval = one action
                return True
        self.pending = {"key": key, "description": description, "asked_at": now,
                        "sent_at": None, "listening": False, "heard": "", "granted_at": None}
        raise NeedsPermission(description)

    # ---- called by the conversation loop
    def question_sent(self) -> None:
        """The needs_permission answer went to Gemini: he's about to ask you."""
        if self.pending and self.pending["sent_at"] is None:
            self.pending["sent_at"] = self.clock()

    def atlas_finished(self, interrupted: bool = False) -> None:
        """Atlas finished his turn (asked the question), or you talked over him: listen for your answer."""
        p = self._live()
        if p and p["sent_at"] is not None and not p["listening"]:
            p["listening"] = True
            p["heard"] = ""

    def heard(self, text: str) -> str | None:
        """Your words (transcript). Returns "granted", "denied" or None."""
        p = self._live()
        if not p or not p["listening"] or p["granted_at"] is not None:
            return None
        p["heard"] = (p["heard"] + " " + text).strip()
        if DENY.search(p["heard"]):
            self.pending = None
            return "denied"
        if GRANT.search(p["heard"]):
            p["granted_at"] = self.clock()
            return "granted"
        return None

    def waiting(self) -> bool:
        p = self._live()
        return bool(p and p["granted_at"] is None)

    def _live(self) -> dict | None:
        p = self.pending
        if p and self.clock() - p["asked_at"] > ASK_TIMEOUT and p["granted_at"] is None:
            self.pending = p = None
        return p
