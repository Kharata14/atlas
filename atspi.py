"""Instant, no-screenshot clicking via the Linux accessibility tree (AT-SPI2), tried before the
screenshot+vision pipeline in control.py. When it works it's ~100x faster (milliseconds, no model
call) and exact (the app's own element, not a guessed box) -- but far from every app exposes a
rich enough tree, so this is a first-choice shortcut, not a replacement: control.py falls back to
the normal vision-based click whenever this finds nothing.

Two things have to be true for an app's UI to show up here at all -- both non-obvious, found by
testing directly against a real GTK app (pavucontrol, works out of the box) and a real Electron
app (Discord, needed both):
  1. System-wide accessibility must be switched on: org.a11y.Status.IsEnabled and
     ScreenReaderEnabled (D-Bus properties on the session bus) -- off by default on this system.
     ensure_enabled() sets both; assistant.py calls it once at start-up. This has to happen BEFORE
     an app starts, so apps already running when Atlas (re)starts won't pick it up until they're
     relaunched.
  2. Chromium/Electron apps (Discord, VS Code, Slack...) additionally need to be launched with
     --force-renderer-accessibility -- being registered on the bus alone isn't enough, their frame
     reports zero real children (just the AT-SPI "null" placeholder) without it. tools.open_app
     adds this flag automatically for a known list of Electron apps. GTK/Qt apps don't need it.

Even with both, an app's *tree* can still be deep (Discord nests ~20 levels) but real elements do
carry their actual on-screen name once you're deep enough -- so the search here is depth- and
node-budget-bounded, not shallow.

Command line:
  python atspi.py --enable            turn on system accessibility now (normally automatic)
  python atspi.py --tree [app name]   dump one registered app's tree, for debugging
"""

from __future__ import annotations

import asyncio
import re
import sys
import time

try:
    from dbus_next import BusType, Message, MessageType
    from dbus_next.aio import MessageBus
except ImportError:
    MessageBus = None  # type: ignore[assignment,misc]

ACCESSIBLE = "org.a11y.atspi.Accessible"
ACTION = "org.a11y.atspi.Action"
COMPONENT = "org.a11y.atspi.Component"
REGISTRY_DEST = "org.a11y.atspi.Registry"
ROOT_PATH = "/org/a11y/atspi/accessible/root"

MAX_DEPTH = 24
NODE_BUDGET = 1200
SEARCH_SECONDS = 1.0   # give up (-> vision) rather than make every click wait on a huge tree
BATCH = 16             # elements asked about at once (x3 requests each)
# elements worth matching against; plain 'section'/'panel'/'static' wrappers are skipped unless
# nothing better is found, since Electron apps wrap everything in generic divs
# role names actually seen in practice differ by toolkit: GTK/ATK reports "push button", but
# Chromium/Electron (confirmed directly against Discord) reports plain "button" -- both are kept
# so a plain click target isn't silently missing its interactive-role bonus on one or the other.
INTERACTIVE_ROLES = {"push button", "button", "toggle button", "link", "menu item", "tree item",
                     "entry", "combo box", "check box", "radio button", "list item", "tab"}

_a11y_addr: str | None = None
_bus = None  # cached MessageBus to the a11y bus, once connected


def enabled() -> bool:
    return MessageBus is not None


async def _session_bus():
    return await MessageBus(bus_type=BusType.SESSION).connect()


async def ensure_enabled() -> bool:
    """Switch on system-wide accessibility (org.a11y.Status), so apps start building their
    accessibility tree. Safe to call every time Atlas starts; a no-op if already on. Apps already
    running won't pick this up -- only ones started afterward."""
    if not enabled():
        return False
    try:
        bus = await _session_bus()
        intro = await bus.introspect("org.a11y.Bus", "/org/a11y/bus")
        obj = bus.get_proxy_object("org.a11y.Bus", "/org/a11y/bus", intro)
        status = obj.get_interface("org.a11y.Status")
        already = await status.get_is_enabled()
        if not already:
            await status.set_is_enabled(True)
        # at-spi2-core 2.62 (Nov 2026 update) removed ScreenReaderEnabled; only IsEnabled is left.
        # Calling the missing setter made this whole function fail on every start since then.
        if hasattr(status, "set_screen_reader_enabled"):
            await status.set_screen_reader_enabled(True)
        bus.disconnect()
        return True
    except Exception as exc:
        print(f"   (atspi: couldn't enable system accessibility: {exc})", flush=True)
        return False


async def _get_bus():
    global _a11y_addr, _bus
    if _bus is not None:
        return _bus
    if _a11y_addr is None:
        session = await _session_bus()
        intro = await session.introspect("org.a11y.Bus", "/org/a11y/bus")
        obj = session.get_proxy_object("org.a11y.Bus", "/org/a11y/bus", intro)
        _a11y_addr = await obj.get_interface("org.a11y.Bus").call_get_address()
        session.disconnect()
    _bus = await MessageBus(bus_address=_a11y_addr, bus_type=BusType.SESSION).connect()
    return _bus


async def _reset_bus() -> None:
    global _bus
    if _bus is not None:
        try:
            _bus.disconnect()       # don't leak a socket per failed search
        except Exception:
            pass
    _bus = None


async def _iface(bus, dest: str, path: str, name: str):
    intro = await bus.introspect(dest, path)
    obj = bus.get_proxy_object(dest, path, intro)
    return obj.get_interface(name), [i.name for i in intro.interfaces]


async def _name_role(bus, dest: str, path: str) -> tuple[str, str, list[str]]:
    acc, ifaces = await _iface(bus, dest, path, ACCESSIBLE)
    name = await acc.get_name()
    role = await acc.call_get_role_name()
    return name, role, ifaces


async def _registered_apps(bus) -> list[tuple[str, str]]:
    acc, _ = await _iface(bus, REGISTRY_DEST, ROOT_PATH, ACCESSIBLE)
    return await acc.call_get_children()


async def _find_app_for_window(bus, window: dict) -> tuple[str, str] | None:
    """Among currently registered apps, the one whose AT-SPI name matches the focused window's
    class (case-insensitive substring, either direction -- e.g. window class "discord" vs AT-SPI
    app name "Discord")."""
    cls = f"{window.get('class') or ''} {window.get('initialClass') or ''}".strip().lower()
    if not cls:
        return None
    try:
        children = (await _call(bus, REGISTRY_DEST, ROOT_PATH, ACCESSIBLE, "GetChildren"))[0]
    except Exception:
        return None
    names = await asyncio.gather(
        *(_call(bus, d, p, "org.freedesktop.DBus.Properties", "Get", "ss", [ACCESSIBLE, "Name"])
          for d, p in children), return_exceptions=True)
    for (dest, path), name in zip(children, names):
        if isinstance(name, BaseException):
            continue
        low = str(name[0].value).strip().lower()
        if low and (low in cls or cls in low):
            return dest, path
    return None


# containers that can carry a name matching what's inside them (a dialog titled "Inbox" wrapping
# the actual "Inbox" toggle button) -- only worth matching if nothing interactive matches at all
CONTAINER_ROLES = {"dialog", "frame", "panel", "section", "application", "document web",
                   "landmark", "list", "tree", "heading"}


_STOPWORDS = {"the", "a", "an", "in", "on", "at", "of", "to", "for", "and", "or", "with", "is",
             "this", "that", "icon", "button", "corner", "left", "right", "top", "bottom",
             "under", "category", "sidebar", "section"}


def _words(s: str) -> set[str]:
    # NOT [a-z0-9']+ : an apostrophe next to a quote mark (as in the 'Default Staff' quoting the
    # model writes) would otherwise stay glued to the word, turning "staff" into "staff'" and
    # silently breaking every match against a real element's clean name.
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in _STOPWORDS and len(w) > 1}


def _has_phrase(hay: str, needle: str) -> bool:
    """needle appears in hay as whole words: "tear" is in "tear, 3:35 pm" but NOT in
    "timeout tear0467_21585" -- plain substring matching made exactly that mistake in the log
    (asked for the user "Tear", clicked Discord's "Timeout tear0467_21585" moderation button)."""
    return re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", hay) is not None


def _score(target: str, name: str, role: str) -> float:
    """target is often a full visual description ("the 'Default Staff' voice channel under the
    'Voice Channels' category..."), not just the label. Two things matter, found by testing
    against real ambiguous cases in Discord's own sidebar:
    - Only the FIRST quoted phrase is trusted as "the actual thing" -- later ones are usually
      where it lives ("... under the 'Voice Channels' category"), not the target itself.
    - Among word-overlap matches, a short name isn't automatically better just because it covers
      100% of itself: "Voice Channels" (2 words) can look "perfect" while explaining only a
      sliver of a longer target, and lose to "Default Staff (voice channel)" which explains most
      of it. Scored by how many distinct target words a candidate actually accounts for, not
      just its own ratio."""
    t_raw, n = target.strip(), name.strip().lower()
    if not n:
        return 0.0
    t = t_raw.lower()
    quoted = re.findall(r"['\"]([^'\"]{2,60})['\"]", t_raw)
    primary = quoted[0].strip().lower() if quoted else None
    if primary == n or t == n:
        base = 1.0
    elif primary:
        # Atlas named the thing in quotes: ONLY an element actually called that counts. Falling
        # back to "shares a word" here is what clicked 'User Settings' for "'Server Settings' in
        # the dropdown" and 'Online, 7 members' for "'Members' in the sidebar" (from the log) --
        # each wrong click then cost a whole extra look-and-retry round. No match -> vision.
        bare = re.sub(r"^\W+", "", n)          # "🎤voice channels🎤" -> "voice channels🎤"
        if (bare.startswith(primary) and _has_phrase(bare, primary)     # "default staff (voice channel)"
                or len(primary) >= 0.5 * len(n) and _has_phrase(n, primary)
                # the name inside the quote only if it's most of it: "Members" is NOT "Search for members"
                or len(n) >= 0.6 * len(primary) and _words(n) and _has_phrase(primary, n)):
            # a bit less than exact (an exact name elsewhere still wins); closer length = better
            base = 0.85 + 0.1 * min(len(primary), len(n)) / max(len(primary), len(n))
            if role not in INTERACTIVE_ROLES:
                # only partly the name AND not even a control ("Members list for #welcome", a
                # plain text label): not what was meant -- let vision look instead
                return 0.0
        else:
            return 0.0
    elif (len(n) >= 3 and _words(n)      # a name of only filler words ("The") would prefix anything
          and (_has_phrase(t, n) and t.startswith(n) or _has_phrase(n, t) and n.startswith(t))):
        base = 0.8
    else:
        tw, nw = _words(t), _words(n)
        if not nw or not tw:
            return 0.0
        matched = len(nw & tw)
        # most of the element's own name must be in the request: one shared word ("user" in
        # "User Settings") isn't a match
        if matched == 0 or matched / len(nw) < 0.67:
            return 0.0
        base = 0.15 * (matched / len(nw)) + 0.1 * min(matched, 6)
    if role in INTERACTIVE_ROLES:
        base += 0.5   # decisively prefer an actual control over a same-named container
    elif role in CONTAINER_ROLES:
        base *= 0.3   # last resort: only wins if nothing interactive matched at all
    return base


async def _call(bus, dest: str, path: str, iface: str, member: str, signature: str = "", body=None):
    """One raw D-Bus call. No introspection first: the proxy-object route did a full XML
    introspection (twice) per element, which is most of what made a search take ~3 s."""
    # bounded: a frozen app must never hang a click (dbus-next has no timeout of its own)
    reply = await asyncio.wait_for(bus.call(Message(destination=dest, path=path, interface=iface,
                                                    member=member, signature=signature, body=body or [])), 1.0)
    if reply.message_type == MessageType.ERROR:
        raise RuntimeError(reply.error_name)
    return reply.body


async def _node(bus, dest: str, path: str) -> tuple[str, str, list]:
    name, role, children = await asyncio.gather(
        _call(bus, dest, path, "org.freedesktop.DBus.Properties", "Get", "ss", [ACCESSIBLE, "Name"]),
        _call(bus, dest, path, ACCESSIBLE, "GetRoleName"),
        _call(bus, dest, path, ACCESSIBLE, "GetChildren"))
    return name[0].value, role[0], children[0]


async def _search(bus, dest: str, path: str, target: str) -> dict | None:
    """Breadth-first over the app's tree, one whole level at a time with all of that level's
    questions in flight at once (instead of one element after another), keeping the best match.
    Bounded by depth, element count and time."""
    best: dict | None = None
    best_score = 0.0
    level = [(dest, path)]
    seen = 0
    deadline = time.monotonic() + SEARCH_SECONDS
    for _depth in range(MAX_DEPTH + 1):
        if not level or seen >= NODE_BUDGET:
            break
        level = level[:NODE_BUDGET - seen]
        seen += len(level)
        results = []
        # in batches: firing hundreds of requests at once overflowed dbus-next's socket writes
        # (BlockingIOError) and broke the connection for good -- measured, not guessed
        for i in range(0, len(level), BATCH):
            results += await asyncio.gather(*(_node(bus, d, p) for d, p in level[i:i + BATCH]),
                                            return_exceptions=True)
        if any(isinstance(r, BlockingIOError) for r in results):
            raise ConnectionError("a11y bus write overflow")   # locate() resets the bus
        nxt = []
        for (d, p), r in zip(level, results):
            if isinstance(r, BaseException):
                continue
            name, role, children = r
            score = _score(target, name, role)
            if score > best_score:
                best_score, best = score, {"dest": d, "path": p, "label": name, "role": role}
            nxt += [(cd, cp) for cd, cp in children if cp != "/org/a11y/atspi/null"]
        if best_score >= 1.35 or time.monotonic() > deadline:
            break   # a named interactive match (shallowest wins), or out of time: vision takes it
        level = nxt
    return best if best_score >= 0.6 else None


async def _actions_of(bus, dest: str, path: str) -> list[str]:
    try:   # an element without the Action interface just answers with an error: -> []
        n = (await _call(bus, dest, path, "org.freedesktop.DBus.Properties", "Get", "ss",
                         [ACTION, "NActions"]))[0].value
        names = await asyncio.gather(*(_call(bus, dest, path, ACTION, "GetName", "i", [i]) for i in range(n)))
        return [r[0] for r in names]
    except Exception:
        return []


async def _extents_of(bus, dest: str, path: str) -> tuple[float, float, float, float] | None:
    try:
        # 0 = ATSPI_COORD_TYPE_SCREEN
        x, y, w, h = (await _call(bus, dest, path, COMPONENT, "GetExtents", "u", [0]))[0]
        if w <= 0 or h <= 0:
            return None
        return float(x), float(y), float(w), float(h)
    except Exception:
        return None


async def locate(window: dict, target: str) -> dict | None:
    """Find `target` in the focused app's accessibility tree, if it has one worth searching.
    Returns {"dest", "path", "label", "role", "actions", "extents"} or None -- None means either
    the app isn't on the AT-SPI bus, or nothing matched well enough; the caller should fall back
    to the vision pipeline either way, not treat it as an error."""
    if not enabled():
        return None
    t0 = time.monotonic()
    try:
        bus = await _get_bus()
        app = await _find_app_for_window(bus, window)
        if not app:
            return None
        hit = await _search(bus, app[0], app[1], target)
        if not hit:
            if time.monotonic() - t0 > 0.5:   # a miss isn't free: make its cost visible in the log
                print(f"   (atspi: no match after {time.monotonic() - t0:.1f}s; using vision)", flush=True)
            return None
        actions, extents = await asyncio.gather(_actions_of(bus, hit["dest"], hit["path"]),
                                                _extents_of(bus, hit["dest"], hit["path"]))
        if not actions and not extents:
            return None   # found a name match but can't do anything with it; let vision try
        hit["actions"], hit["extents"] = actions, extents
        return hit
    except Exception as exc:
        print(f"   (atspi search failed: {exc}; falling back to vision)", flush=True)
        await _reset_bus()
        return None


async def invoke_action(dest: str, path: str, action_name: str) -> bool:
    try:
        bus = await _get_bus()
        action, ifaces = await _iface(bus, dest, path, ACTION)
        if ACTION not in ifaces:
            return False
        n = await action.get_n_actions()
        for i in range(n):
            if (await action.call_get_name(i)).lower() == action_name.lower():
                return bool(await action.call_do_action(i))
        return False
    except Exception:
        await _reset_bus()
        return False


# ------------------------------------------------------------------------------- command line

async def _dump(bus, dest: str, path: str, depth: int, max_depth: int, budget: list[int]) -> None:
    if depth > max_depth or budget[0] <= 0:
        return
    budget[0] -= 1
    try:
        name, role, _ = await _name_role(bus, dest, path)
        acc, _ = await _iface(bus, dest, path, ACCESSIBLE)
        children = await acc.call_get_children()
    except Exception:
        return
    if name or role in INTERACTIVE_ROLES:
        print("  " * depth + f"[{role}] {name!r}")
    for cd, cp in children:
        if cp != "/org/a11y/atspi/null":
            await _dump(bus, cd, cp, depth + 1, max_depth, budget)


async def _cli(args: list[str]) -> int:
    if not args or args[0] == "--enable":
        ok = await ensure_enabled()
        print("System accessibility is now on." if ok else "Couldn't enable it (see above).")
        return 0
    if args[0] == "--tree":
        if not enabled():
            print("dbus-next isn't installed.")
            return 1
        bus = await _get_bus()
        apps = await _registered_apps(bus)
        want = (args[1].lower() if len(args) > 1 else None)
        for dest, path in apps:
            name, _, _ = await _name_role(bus, dest, path)
            if want and want not in name.lower():
                continue
            print(f"=== {name} ({dest}) ===")
            await _dump(bus, dest, path, 0, MAX_DEPTH, [NODE_BUDGET])
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(asyncio.run(_cli(sys.argv[1:])))
