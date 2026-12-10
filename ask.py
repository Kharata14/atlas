"""Send Atlas a typed request (what the desktop's search bar does) and print his answer.

  python ask.py "set a 10 minute timer"      # or: atlas --ask "..."

Atlas has to be running (the `atlas` launcher starts him first if he isn't). Nothing is spoken:
he does it with his tools and answers in text (also shown on the island).
"""
from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path

SOCK = Path(os.getenv("XDG_RUNTIME_DIR", "/tmp")) / "atlas.sock"


def ask(text: str, timeout: float = 150) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(SOCK))
        s.sendall((json.dumps({"text": text}, ensure_ascii=False) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.decode() or "{}")


def main() -> int:
    text = " ".join(sys.argv[1:]).strip()
    if not text:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        reply = ask(text)
    except (OSError, ValueError) as exc:
        print(f"atlas: couldn't reach Atlas ({exc})", file=sys.stderr)
        return 1
    print(reply.get("reply", ""))
    return 0 if reply.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
