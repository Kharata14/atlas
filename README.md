# Atlas — Georgian voice assistant for your laptop (Gemini Live)

You talk to Atlas in Georgian. He answers out loud and uses tools that actually do things on
your machine: open apps, change volume, switch workspaces, run commands, read and write
files, and look at your screen.

```
"Atlas" ──► local wake-word detector (offline) ──► wakes up
mic ──► Gemini Live API ──► tool call ──► tools.py / screen.py run it on your laptop
speakers ◄── Atlas's voice ◄── tool result ◄──┘
```

Made for the [Daimler](https://github.com/Kharata14/daimler) desktop (it shows Atlas on the island and
in the app library), but it also works on plain Hyprland.

## Install (Arch Linux / CachyOS, Hyprland)

```bash
git clone https://github.com/Kharata14/atlas ~/atlas
cd ~/atlas
bash install.sh
```

You need your own Gemini API key (free at https://aistudio.google.com/apikey). What you say to Atlas,
and screenshots he takes to see your screen, are sent to Google's Gemini API.

The installer is safe to re-run. It:

1. installs the system tools it needs with pacman (asks first),
2. sets up the Python environment,
3. downloads the offline wake-word model (~40 MB),
4. asks for your Gemini API key if `.env` doesn't have one,
5. adds **Atlas** to your app launcher and an `atlas` command,
6. adds a hotkey and start-on-login to Hyprland (asks first, makes a backup). On Hyprland 0.55+
   (Lua config) it writes `~/.config/hypr/atlas.lua` and adds one line to `hyprland.lua` that
   loads it; on older versions it adds a block to `hyprland.conf`,
7. turns on PipeWire echo cancellation for Atlas, so he doesn't hear himself through the
   speakers (asks first; sound cuts out for a second while PipeWire restarts),
8. sets up `ydotool` so Atlas can click (asks first; it gets access to the virtual-mouse
   device `/dev/uinput` only, not your keyboard or other input devices),
9. installs Ollama and a local vision model (`qwen3-vl:4b`, ~3 GB) that finds what to click on
   your own GPU, with no daily limit (asks first; see "Local click-finder" below).

It suggests **SUPER + ALT + A** (or **SUPER + A** if it can see that's free) and lets you type
another combo. Re-run `bash install.sh` any time to change it.

If `atlas` isn't found afterwards, run `fish_add_path ~/.local/bin` once.

## Using Atlas

| You want to... | Do this |
|---|---|
| Wake him | Say **"Atlas"**, press the hotkey, or click Atlas in the app launcher |
| Wake him and ask right away | "Atlas, გახსენი YouTube" in one breath works |
| Put him to sleep | Say goodbye ("ნახვამდის", "მადლობა, ეგ არის"), press the hotkey, or just stop talking for a minute |
| See what he hears and does | Hotkey + SHIFT (opens his live log) |
| Free the GPU memory now | Hotkey + CTRL, say "Atlas, free the GPU", or `atlas --free-vram` |
| Quit | Right-click Atlas in the launcher → Quit, or `atlas --quit` |

You hear a rising chime when he wakes up and a falling one when he goes to sleep.

**While Atlas is asleep, nothing goes to Google.** The mic only feeds a small speech recognizer
running on your own CPU that listens for "Atlas". When he's awake, your voice (and any
screenshots) go to Gemini.

He runs in the background with no window and starts by himself when you log in (asleep), so
he's always ready for "Atlas". Short desktop notifications tell you when he starts or if
something goes wrong.

### Speakers or headphones

Both work. On speakers, two things stop Atlas from hearing his own voice:

- **Echo cancellation** (step 7 of the installer): PipeWire subtracts whatever your speakers
  play from the mic, like in a video call. Atlas uses this "Echo-cancelled mic (Atlas)"
  automatically; your other apps keep the normal mic. You can talk over him at normal volume.
- **Echo guard** (always on): while he talks, Atlas learns how loud his own echo is and treats
  anything at that level as echo, not you. Without echo cancellation you need to speak up a
  bit to interrupt him.

The log says which one is in use when he starts: `Using echo-cancelled mic` or `Using the default mic`.

### Tips

- He remembers the conversation between naps (for up to ~2 hours).
- When something needs your OK, Atlas **asks out loud** (a notification shows exactly what).
  Say **"გაქვს უფლება"** (or "კი" / "დიახ") and he does it; say "არა" and he drops it.

## Choosing his voice

The default is **Charon** (deep and calm). To hear the other male voices say
"გამარჯობა, მე ვარ ატლასი":

```fish
.venv/bin/python voices.py            # all of them
.venv/bin/python voices.py Orus Fenrir  # just these
```

Then put your pick in `.env`, e.g. `GEMINI_VOICE=Orus`, and restart Atlas (`atlas --quit`, then open him again).

## Letting him see your screen

Ask things like "რა წერია ეკრანზე?", "what's this error?", or "keep watching my screen".

- **One screenshot** (`look_at_screen`): taken only when you ask about your screen.
- **Watch mode** (`screen_watch`): a new screenshot every 2 s until you say stop. It turns
  itself off after 5 minutes, and stops when Atlas goes to sleep.
- Every screenshot prints `📸 screen sent to Gemini` and pops a desktop notification.
  Only the focused monitor is captured.
- Screenshots go to Google like your voice does. Stop watch mode before you open banking,
  password managers, or private chats.

## Letting him use your screen

Atlas can click, type, press keys and scroll, like a person at the keyboard:

- "Atlas, გახსენი YouTube და მოძებნე lo-fi music" → he opens it, searches, and shows the results.
- "ჩართე ის ვიდეო, რომელზეც კაცია" (play the video with the man on it) → he finds it and clicks it.
- "ჩართე Spotify-ზე Believer" → he opens Spotify straight on the search and clicks the song.
- "გამოტოვე რეკლამა" (skip the ad), "fullscreen", "scroll down", "go back", "close that popup"...

How it works: for every click he takes a fresh screenshot and a vision model finds the thing
you described (the local one on your GPU first, Gemini as backup). If it's small (like Discord's call button), he takes a second, zoomed-in, full-detail
screenshot of that area to pin it down exactly. Hyprland moves the cursor there (and Atlas checks it
really got there), a tiny real mouse movement lets the app notice the pointer, and `ydotool` clicks.
Then he gets another screenshot to check it worked, and carries on with the next step.

- "აქ დააჭირე" (click here) clicks wherever your mouse pointer is.
- Describing *where* and *what it looks like* helps: "the green phone icon at the top right of the
  Discord chat" beats "the call button".

- Tabs: "დახურე YouTube-ის ტაბი" (close the YouTube tab), "გადადი მესამე ტაბზე" (go to tab 3),
  "გახსენი ახალი ტაბი", "დააბრუნე დახურული ტაბი", back / forward / reload.
- Apps: "დახურე Discord", "გამორთე Steam" (quits it fully, even from the tray), "გადამიყვანე Discord-ზე".
- Each click takes 1-3 seconds (screenshot + finding the element); the first click after the local
  model unloaded takes a few seconds more while it loads. Big targets like
  thumbnails and buttons work best; tiny icons sometimes need a second try.
- Keep an eye on him the first few times, especially in apps with your accounts logged in.

## Local click-finder (no quota)

Finding what to click runs first on your own graphics card: a small vision model (Qwen3-VL 4B)
through Ollama. Gemini is only the backup, used when:

- the local model doesn't find what you described (hard, vague things are where Gemini is better),
- a game is running or the GPU memory is full (see below),
- Ollama isn't installed or running.

The log shows which one was used and how long it took, e.g. `(local qwen3-vl:4b: 1.3s)`.

**GPU memory.** The model loads into VRAM (~3-4 GB) on the first click, which takes a few extra
seconds, and **unloads by itself 5 minutes after the last click**. Idle = 0 GPU used. To free it
immediately, press **hotkey + CTRL** (e.g. SUPER + CTRL + F12), say "Atlas, free the GPU", or run
`atlas --free-vram`. `atlas --gpu-status` shows what's loaded and where.

**Games and GPU safety.** Atlas never puts the model on the GPU while:

- a game is open: Steam/Proton (`steam_app_…`), gamescope, Wine/Lutris/Heroic (`….exe`), or any
  other app in fullscreen that isn't a browser or video player,
- the GPU is at 80 °C or more,
- the GPU is over 50 % busy with something else, or less than 3 GB of its memory is free.

Clicks then use Gemini. If the model is already loaded when a game starts or the GPU gets hot, a
guard notices within 10 seconds and unloads it (you get a small "Atlas freed your GPU" notification).
The guard only checks while the model is loaded, so it costs nothing otherwise.

This can't damage the GPU: the worst a program can do is compete for its memory (the game stutters
or drops FPS), and the card protects itself from heat by slowing down. The guard is there so your
games never share the GPU with Atlas at all.

**Accuracy.** Every pick by the local model is double-checked: Atlas takes a close-up with the
element outlined in red and asks the model "is this really <target>?". If not, Gemini finds it
instead. This adds about half a second per click; `CLICK_VERIFY=0` turns it off.

**Your RAM.** Ollama uses normal RAM automatically when a model doesn't fully fit in VRAM, so with
24 GB you have two options in `.env`:

- `LOCAL_VISION_MODEL=qwen3-vl:8b`: a bigger, more accurate model, split between VRAM and RAM.
  Slower (roughly 2x per click). Download it first: `ollama pull qwen3-vl:8b`.
- `LOCAL_VISION_WHEN_GPU_BUSY=ram`: during games, run the model on the CPU from RAM instead of
  using Gemini, leaving the whole GPU to the game. Free, but slow (10+ seconds per click).

**Never use Gemini for clicks:** `ATLAS_LOCAL_VISION=only`. **Turn the local model off:**
`ATLAS_LOCAL_VISION=off`.

## Permissions: what Atlas does on his own

| Where | He just does it | He asks first (you answer "გაქვს უფლება" / "არა") |
|---|---|---|
| **Browsers** (Firefox, Zen, Chromium, Chrome, Brave...) | Clicks, typing, shortcuts, closing / switching / reopening tabs, closing or quitting the browser | Payments (buy, pay, subscribe) |
| **Trusted apps** (Steam, Discord, Spotify, Telegram, VLC, mpv, OBS...) | Everything inside them, closing and quitting them | Payments |
| **Other apps** | Normal clicks and keys, closing their window | Clicks that send, delete, install or change security settings; close shortcuts like `ctrl+w` |
| **Terminals and editors** (kitty, VS Code, Rider...) | Clicks and typing | Closing them or close shortcuts (could kill running work) |
| **The system** | Read-only commands (`ls`, `df`...) | Every change: shell commands, installs, settings, files; SUPER shortcuts |

Atlas can only close things that have a window. Background system processes are out of his
reach (he'd need a shell command, which always asks).

Tune it in `.env` (comma-separated, matched against the app's window class):

```
TRUSTED_APPS=firefox,zen,chromium,steam,discord,spotify,telegram,vlc,mpv,obs
PROTECTED_APPS=kitty,alacritty,code,jetbrains
ASK_PAYMENTS=1        # 0 = don't even ask for payments in trusted apps (not recommended)
```

## Safety (read this once)

Atlas can run commands on your laptop, and speech recognition mishears things.

| Situation | What happens |
|---|---|
| Read-only command (`ls`, `df`, `hyprctl clients`...) | Runs immediately |
| Anything else (installs, deletes, sudo, pipes, redirects, file writes, closing windows) | He asks out loud (the notification shows the exact command); it runs only after you say "გაქვს უფლება" |
| `rm -rf /` or `~`, `mkfs`, `dd of=/dev/...`, partitioning tools, fork bombs | Blocked outright |
| SSH keys, browser profiles, `.env` files, keyrings | File tool refuses; shell commands touching them always ask |

**How voice permission stays safe:** only *your* words count. Atlas's code reads your answer
from the transcript of your microphone, and only after he has finished asking (so his own voice
can't approve). Gemini can't approve anything itself. A "yes" covers that one action (for commands
and files, the exact command or path), is used once, and expires after 90 seconds. Prefer buttons?
`ATLAS_APPROVAL=notification` in `.env` brings back Allow / Deny notifications. Tune the lists at the top of `tools.py`. `AUTO_APPROVE=1` in `.env` turns off the
prompts, which I'd avoid.

sudo commands can't type a password here, so they fail unless you've set up passwordless
rules for specific commands.

## Adding your own tool

1. Write `async def my_tool(args: dict, confirm) -> dict` in `tools.py`.
2. Add it to `HANDLERS`.
3. Add a `_decl(...)` entry in `declarations()` with a clear English description.

Atlas picks it up the next time he starts.

## Config (.env)

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | required | Your key |
| `GEMINI_VOICE` | `Charon` | His voice (see `voices.py`) |
| `GEMINI_LIVE_MODEL` | `gemini-3.1-flash-live-preview` | Live model ID (fastest and most accurate on Georgian in testing) |
| `GEMINI_LIVE_FALLBACK` | `gemini-3.8-live,gemini-2.5-flash-native-audio-latest` | Used in order when the main model keeps failing on Google's side |
| `ATLAS_IDLE_SLEEP` | `60` | Seconds of quiet before he goes back to sleep (`0` = never) |
| `WAKE_WORD` | `1` | `0` = no wake word; wake him with the hotkey / app only |
| `WAKE_CONFIDENCE` | `0.75` | Higher = fewer false wake-ups, lower = wakes more easily |
| `WAKE_DEBUG` | `0` | `1` = print what the wake detector hears (for tuning) |
| `ECHO_GUARD` | `1` | `0` = turn off the echo guard |
| `ECHO_MARGIN` | `1.6` | How much louder than his echo you must be to interrupt him. Higher = he interrupts himself less, lower = easier to interrupt |
| `ATLAS_MIC` | `auto` | `auto` = echo-cancelled mic if available, `default` = plain mic, or a PipeWire source name |
| `HALF_DUPLEX` | `0` | `1` = completely ignore the mic while he speaks (no interrupting at all) |
| `AUTO_APPROVE` | `0` | `1` = skip approval prompts (risky) |
| `MIC_GATE` | `1` | `0` = disable the noise gate |
| `MIC_THRESHOLD` | (auto) | Fixed gate level, skips calibration. Try `100`-`500`; higher = less sensitive |
| `MIC_DEBUG` | `0` | `1` = live mic level meter vs. the gate |
| `TRUSTED_APPS` | browsers, steam, discord, spotify, telegram, vlc, mpv, obs... | Apps where he acts without asking (see Permissions) |
| `PROTECTED_APPS` | terminals, code editors | Apps he must ask before closing |
| `ASK_PAYMENTS` | `1` | Ask before payments even in trusted apps |
| `CLICK_CONFIRM` | `risky` | `risky` = follow the permission table, `always` = ask for every click, `never` |
| `ATLAS_VISION_MODELS` | `gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-2.5-flash,gemini-2.5-flash-lite` | Models that find what to click, best first; when one's quota runs out he uses the next |
| `ATLAS_LOCAL_VISION` | `auto` | `auto` = local model first, Gemini as backup; `only` = never Gemini for clicks; `off` |
| `LOCAL_VISION_MODEL` | `qwen3-vl:4b` | Local model (`ollama pull` it first); `qwen3-vl:8b` = more accurate, uses RAM too, slower |
| `LOCAL_VISION_KEEP_ALIVE` | `5m` | How long it stays in GPU memory after the last click (`30s`, `2m`, `0` = unload at once) |
| `LOCAL_VISION_PRELOAD` | `1` | Load it in the background when Atlas wakes up, so the first click is fast (`0` = only when clicking) |
| `CLICK_MAX_WIDTH` | `1600` | Screenshot width used to find click targets (smaller = faster but less accurate) |
| `CLICK_VERIFY` | `1` | Double-check each local pick on a close-up (`0` = faster, less accurate) |
| `LOCAL_VISION_MAX_TEMP` | `80` | GPU at or above this °C: don't use it, unload the model |
| `LOCAL_VISION_MAX_UTIL` | `50` | GPU busier than this % with something else: don't load the model |
| `CLICK_ZOOM_BELOW` | `0.004` | Targets smaller than this share of the screen get the extra zoomed-in look |
| `ATLAS_THINKING` | `off` | How long Gemini thinks before answering: `minimal`, `low`, `medium`, `high`, `off` |
| `ATLAS_SILENCE_MS` | `450` | How long you must pause before he answers (raise it if he cuts you off) |
| `ATLAS_APPROVAL` | `voice` | `voice` = he asks, you say "გაქვს უფლება"; `notification` = Allow / Deny buttons |
| `LOCAL_VISION_WHEN_GPU_BUSY` | `gemini` | During games / full VRAM: `gemini`, `ram` (CPU, slow, leaves the GPU alone) or `local` (GPU anyway) |
| `LOCAL_VISION_MIN_FREE_MB` | `3000` | Less free VRAM than this counts as "GPU busy" |
| `SCREEN_RESOLUTION` | `medium` | `low` / `medium` / `high` screenshot detail |
| `SCREEN_WATCH_INTERVAL` | `2` | Seconds between frames in watch mode |
| `SCREEN_WATCH_MAX_MINUTES` | `5` | Watch mode auto-off |
| `ATLAS_TERMINAL` | (auto) | Terminal used to show his log, e.g. `kitty`, `alacritty`, `foot` |

After changing `.env`, restart him: `atlas --quit`, then open Atlas again.

## Troubleshooting

- **See what's going on:** hotkey + SHIFT (or `atlas --show`) opens his live log. The file is
  `~/.local/state/atlas/atlas.log`. `atlas --status` tells you if he's running.
- **Hotkey does nothing:** check `~/.config/hypr/atlas.lua` exists and `hyprland.lua` has the
  `>>> atlas >>>` block. If Hyprland shows "Atlas hotkey config failed to load", paste the error.
- **He keeps asking after you said "გაქვს უფლება":** the log shows `🗣️ You:` with what he heard
  and `🔑 permission granted by voice` when it counted. If your words were misheard, say it again
  a bit slower, or answer "კი".
- **He doesn't wake up to "Atlas":** set `WAKE_DEBUG=1`, restart, and watch what the detector
  hears. If "atlas" shows up with a lower number than 0.75, lower `WAKE_CONFIDENCE` (e.g. `0.6`).
  If you see `Wake word off: speech model not found`, re-run `bash install.sh`.
- **He wakes up by himself:** raise `WAKE_CONFIDENCE` (e.g. `0.85`).
- **He doesn't hear you once awake:** set `MIC_DEBUG=1`. If the meter barely moves, pick the
  right mic in `pavucontrol` → Input Devices. If it moves but stays below the gate, set
  `MIC_THRESHOLD` a bit under your speaking level.
- **He still stops mid-sentence on speakers:** check the log says `Using echo-cancelled mic`. If
  not, re-run `bash install.sh`. If he still hears himself, raise `ECHO_MARGIN` (e.g. `2.2`);
  `HALF_DUPLEX=1` is the last resort.
- **You can't interrupt him:** lower `ECHO_MARGIN` (e.g. `1.3`), or turn the speaker volume down.
- **Undo echo cancellation:** delete `~/.config/pipewire/pipewire.conf.d/60-atlas-echo-cancel.conf`
  and run `systemctl --user restart pipewire pipewire-pulse wireplumber`.
- **He reacts to words you never said:** raise `MIC_THRESHOLD`.
- **`atlas: command not found`:** in fish run `fish_add_path ~/.local/bin`.
- **No sound / wrong device:** `.venv/bin/python -m sounddevice` lists devices; set defaults in
  `pavucontrol`.
- **Connection fails immediately:** check the key and network. If the model isn't found, set
  `GEMINI_LIVE_MODEL` to a Live model your account lists in AI Studio.
- **Clicks fail or miss:** run the doctor. It checks screenshots, the pointer, ydotool and the vision
  model, and with a description it points the mouse (without clicking) where Atlas would click:

  ```fish
  .venv/bin/python doctor.py
  .venv/bin/python doctor.py "discord start call button"
  ```

  Paste its output when asking for help. Atlas's log also shows the exact error for every failed tool.
- **He's slow:** every click prints a line like `⏱ click: screenshot 0.1s, find 0.9s
  (local:qwen3-vl:4b), move+click 0.2s` in his log (hotkey + SHIFT). Paste a few of those when
  asking for help. `find` over ~3 s usually means the model was still loading, or it ran from RAM.
- **"Quota used up" / clicks stop working after a while:** on Gemini's free tier each model only
  allows a small number of requests per day (the doctor shows which models are resting). Every click
  uses 1-2 of them. Atlas already moves on to the next model, and if all are used up he clicks by his
  own estimate from the screen (less precise). To stop hitting limits, turn on billing for your key
  in Google AI Studio; vision calls are cheap, and see Google's pricing page for current rates.
- **Local model not used** (log says "asking Gemini instead" / "Ollama isn't running"): check
  `systemctl status ollama` and `ollama list` (it should show `qwen3-vl:4b`), then run the doctor. If
  Ollama says the model needs a newer version: `sudo pacman -Syu ollama-cuda`.
- **Local model clicks slightly off:** it's a small model. Describe the target more clearly, or try
  `LOCAL_VISION_MODEL=qwen3-vl:8b`. When it doesn't find something, Gemini still gets a go.
- **He can't click** ("ydotool couldn't click"): re-run `bash install.sh`. If step 8 says to log
  out and back in, do that. Check with `ydotool mousemove -x 0 -y 0` (no output = working).
- **He clicks the wrong thing:** describe it more specifically ("the second video", "the red
  Subscribe button on the right"), or say "look at the screen" first so he can tell you what
  he sees.
- **He asks for something you want him to just do:** add that app to `TRUSTED_APPS` in `.env`
  (the permission notification shows the app's name in brackets, e.g. `[in thunderbird]`).
- **The cursor doesn't move:** paste the log; your Hyprland version may name the cursor
  command differently.
- **Screen tools fail:** `sudo pacman -S grim`; for tiny text set `SCREEN_RESOLUTION=high`.
- **Running by hand for debugging:** `.venv/bin/python assistant.py` (add `--sleep` to start asleep).

## License

GPL-3.0-or-later. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
