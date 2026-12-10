"""What Atlas may do on his own and what needs your approval.

  TRUSTED apps (browsers, Steam, Discord...): he just does what you say: clicks, shortcuts,
      closing / switching tabs, closing or quitting the app. Only payments still ask
      (ASK_PAYMENTS=0 turns that off too).
  PROTECTED apps (terminals, code editors): closing them, or close shortcuts inside them, asks,
      because that can kill running work.
  Other apps: normal clicks and keys are fine; closing their windows is fine; clicks that
      buy / send / delete / install / change security ask.
  The system (shell commands, installing, settings, system services): always asks, see tools.py.
      Atlas can only close things that have a window, never background system processes.

Change the lists in .env, comma-separated, matched against the window's class:
  TRUSTED_APPS=firefox,zen,chromium,steam,discord,...
  PROTECTED_APPS=kitty,alacritty,code,...
"""

from __future__ import annotations

import os


def _list(env: str, default: str) -> list[str]:
    return [x.strip().lower() for x in os.getenv(env, default).split(",") if x.strip()]


BROWSERS = _list("BROWSER_APPS",
                 "firefox,zen,librewolf,floorp,waterfox,chromium,chrome,brave,vivaldi,opera,"
                 "microsoft-edge,thorium,helium")
TRUSTED = _list("TRUSTED_APPS",
                ",".join(BROWSERS) + ",steam,discord,vesktop,webcord,equibop,legcord,spotify,telegram,"
                "vlc,mpv,obs,youtube-music,heroic,lutris")
PROTECTED = _list("PROTECTED_APPS",
                  "kitty,alacritty,foot,wezterm,ghostty,konsole,gnome-terminal,xterm,terminal,"
                  "code,codium,jetbrains,rider,zed,nvim,obsidian,libreoffice,gimp,blender,atlas-log")
ASK_PAYMENTS = os.getenv("ASK_PAYMENTS", "1") == "1"
CLICK_CONFIRM = os.getenv("CLICK_CONFIRM", "risky").lower()   # risky | always | never


def _class_of(window: dict | None) -> str:
    if not window:
        return ""
    return f"{window.get('class') or ''} {window.get('initialClass') or ''}".lower()


def _in(window: dict | None, names: list[str]) -> bool:
    cls = _class_of(window)
    return bool(cls.strip()) and any(n in cls for n in names)


def is_browser(window: dict | None) -> bool:
    return _in(window, BROWSERS)


def is_trusted(window: dict | None) -> bool:
    return _in(window, TRUSTED)


def is_protected(window: dict | None) -> bool:
    return _in(window, PROTECTED) and not is_trusted(window)


def click_needs_approval(risk: str, window: dict | None, action: str) -> bool:
    """risk comes from the vision model: none | payment | send | delete | install | security."""
    if action == "hover" or CLICK_CONFIRM == "never":
        return False
    if CLICK_CONFIRM == "always":
        return True
    if risk in ("", "none"):
        return False
    if is_trusted(window):
        return risk == "payment" and ASK_PAYMENTS
    return True


def close_needs_approval(window: dict | None) -> bool:
    """Closing / quitting an app's window."""
    return is_protected(window)


# Shortcuts that close things. Fine inside trusted apps, asked elsewhere.
CLOSING_KEYS = {"alt+f4", "ctrl+q", "ctrl+shift+q", "ctrl+w", "ctrl+shift+w", "ctrl+f4",
                "shift+delete", "ctrl+shift+delete"}


def keys_need_approval(combos: list[str], window: dict | None) -> bool:
    """combos are normalized like 'ctrl+w', 'super+q'."""
    for combo in combos:
        if "super" in combo.split("+"):
            return True        # SUPER shortcuts talk to Hyprland itself (system level)
        if combo in CLOSING_KEYS and not is_trusted(window):
            return True
    return False
