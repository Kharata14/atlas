#!/usr/bin/env bash
# Atlas installer — run once from the project folder:   bash install.sh
# Safe to re-run: it only adds what's missing and updates its own files.
#   --yes   answer yes to every question (non-interactive)
set -uo pipefail

ATLAS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
BIN="$HOME/.local/bin"
APPS="$DATA/applications"
ICONS="$DATA/icons/hicolor/scalable/apps"
HYPR_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/hypr"
MODEL_NAME="vosk-model-small-en-us-0.15"
MODEL_URL="https://alphacephei.com/vosk/models/$MODEL_NAME.zip"
SPK_MODEL_NAME="vosk-model-spk-0.4"
SPK_MODEL_URL="https://alphacephei.com/vosk/models/$SPK_MODEL_NAME.zip"
YES=0; [[ "${1:-}" == "--yes" ]] && YES=1

bold() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  ✅ %s\n' "$*"; }
warn() { printf '  ⚠️  %s\n' "$*"; }
ask()  { [[ $YES == 1 ]] && return 0; local a; read -rp "  $1 [Y/n] " a; [[ -z "$a" || "$a" =~ ^[Yy] ]]; }

cd "$ATLAS_DIR" || exit 1

# ---------------------------------------------------------------- 1. system packages
bold "1/10  System packages"
if command -v pacman >/dev/null; then
    wanted=(portaudio wtype playerctl brightnessctl libnotify grim ydotool)
    missing=()
    for p in "${wanted[@]}"; do pacman -Qq "$p" >/dev/null 2>&1 || missing+=("$p"); done
    if ((${#missing[@]})); then
        echo "  Missing: ${missing[*]}"
        if ask "Install them with pacman now (asks for your password)?"; then
            sudo pacman -S --needed "${missing[@]}" && ok "installed" || warn "pacman failed; install them later"
        fi
    else
        ok "all present"
    fi
else
    warn "not an Arch-based system: install portaudio, wtype, playerctl, brightnessctl, libnotify, grim, ydotool yourself"
fi

# ---------------------------------------------------------------- 2. python environment
bold "2/10  Python environment"
if [[ ! -x .venv/bin/python ]]; then
    python3 -m venv .venv || { warn "couldn't create .venv"; exit 1; }
fi
.venv/bin/python -m pip install -q --upgrade pip >/dev/null 2>&1
if .venv/bin/python -m pip install -q -r requirements.txt; then
    ok "packages installed ($(.venv/bin/python --version))"
else
    warn "pip install failed; fix the error above and re-run"; exit 1
fi

# ---------------------------------------------------------------- 3. wake word model
bold "3/10  Wake word model (offline, ~40 MB)"
if [[ -d "models/$MODEL_NAME" ]]; then
    ok "already downloaded"
else
    mkdir -p models
    tmp="$(mktemp --suffix=.zip)"
    if curl -fL --progress-bar -o "$tmp" "$MODEL_URL" && .venv/bin/python -m zipfile -e "$tmp" models/; then
        ok "downloaded to models/$MODEL_NAME"
    else
        warn "download failed; Atlas still works with the hotkey. Retry later by re-running install.sh"
    fi
    rm -f "$tmp"
fi

# ---------------------------------------------------------------- 4. speaker model
bold "4/10  Speaker model (offline, ~13 MB) -- lets Atlas only wake for your voice"
if [[ -d "models/$SPK_MODEL_NAME" ]]; then
    ok "already downloaded"
else
    mkdir -p models
    tmp="$(mktemp --suffix=.zip)"
    if curl -fL --progress-bar -o "$tmp" "$SPK_MODEL_URL" && .venv/bin/python -m zipfile -e "$tmp" models/; then
        ok "downloaded to models/$SPK_MODEL_NAME"
        echo "     optional: enroll your voice any time with  .venv/bin/python speaker.py --enroll"
    else
        warn "download failed; the wake word still works, just without speaker checking. Retry later by re-running install.sh"
    fi
    rm -f "$tmp"
fi

# ---------------------------------------------------------------- 5. API key
bold "5/10  Gemini API key"
if [[ -f .env ]] && grep -q '^GEMINI_API_KEY=.\+' .env; then
    ok ".env already has a key"
elif [[ $YES == 1 ]]; then
    warn "no key in .env: add GEMINI_API_KEY=... before starting Atlas"
else
    read -rsp "  Paste your key from https://aistudio.google.com/apikey (hidden): " key; echo
    if [[ -n "$key" ]]; then
        printf 'GEMINI_API_KEY=%s\n' "$key" >> .env && chmod 600 .env && ok "saved to .env"
    else
        warn "skipped: add GEMINI_API_KEY=... to .env later"
    fi
fi

# ---------------------------------------------------------------- 6. launcher + app menu
bold "6/10  App launcher"
mkdir -p "$BIN" "$APPS" "$ICONS"
sed "s|__ATLAS_DIR__|$ATLAS_DIR|" atlas > "$BIN/atlas" && chmod +x "$BIN/atlas"
install -m644 atlas.svg "$ICONS/atlas.svg"
cat > "$APPS/atlas.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Atlas
GenericName=Voice Assistant
Comment=Talk to Atlas in Georgian — he controls your laptop
Exec=$BIN/atlas
Icon=atlas
Terminal=false
Categories=Utility;Accessibility;
Keywords=assistant;voice;gemini;atlas;ატლასი;
Actions=toggle;show;freevram;quit;

[Desktop Action toggle]
Name=Wake / Sleep
Exec=$BIN/atlas --toggle

[Desktop Action show]
Name=Show / hide window
Exec=$BIN/atlas --show

[Desktop Action freevram]
Name=Free GPU memory
Exec=$BIN/atlas --free-vram

[Desktop Action quit]
Name=Quit Atlas
Exec=$BIN/atlas --quit
EOF
command -v update-desktop-database >/dev/null && update-desktop-database "$APPS" >/dev/null 2>&1
ok "\"Atlas\" is now in your app launcher, and the \`atlas\` command is in $BIN"
case ":$PATH:" in
    *":$BIN:"*) ;;
    *) warn "$BIN isn't on your PATH. In fish run:  fish_add_path ~/.local/bin" ;;
esac

# ---------------------------------------------------------------- 7. hyprland hotkeys + autostart
bold "7/10  Hotkey and start on login (Hyprland)"

# Pick a hotkey that isn't taken (if hyprctl can tell us); you can type another one.
mods="SUPER ALT"; key="A"
if command -v hyprctl >/dev/null && [[ -n "${HYPRLAND_INSTANCE_SIGNATURE:-}" ]]; then
    picked="$(hyprctl binds -j 2>/dev/null | .venv/bin/python -c '
import json, sys
try:
    binds = json.load(sys.stdin)
except Exception:
    sys.exit()
taken = {(b.get("modmask"), str(b.get("key", "")).upper()) for b in binds if not b.get("submap")}
for mods, mask, key in [("SUPER", 64, "A"), ("SUPER ALT", 72, "A"), ("SUPER ALT", 72, "SPACE"), ("SUPER", 64, "F12")]:
    if (mask, key) not in taken and (mask + 1, key) not in taken:
        print(f"{mods}|{key.capitalize() if len(key) > 1 else key}"); break
' 2>/dev/null)"
    [[ -n "$picked" ]] && { mods="${picked%%|*}"; key="${picked##*|}"; }
fi
if [[ $YES != 1 ]]; then
    read -rp "  Hotkey to wake / sleep Atlas: ${mods// / + } + $key. Enter to accept, or type another (e.g. SUPER + F12): " custom
    if [[ -n "$custom" ]]; then
        custom="${custom^^}"; custom="${custom// /}"
        key="${custom##*+}"; mods="${custom%+*}"; mods="${mods//+/ }"
        [[ "$mods" == "$custom" ]] && mods=""
    fi
fi
HOTKEY="${mods:+${mods// / + } + }$key"
SHOWKEY="${mods:+${mods// / + } + }SHIFT + $key"
FREEKEY="${mods:+${mods// / + } + }CTRL + $key"

if [[ -f "$HYPR_DIR/hyprland.lua" ]]; then
    # --- Hyprland 0.55+ Lua config: our own file + one line in hyprland.lua that loads it
    lua_mods="${mods:+${mods// / + } + }"
    cat > "$HYPR_DIR/atlas.lua" <<EOF
-- Atlas voice assistant: hotkeys and start on login.
-- Written by $ATLAS_DIR/install.sh; re-run it to change the hotkey.
local atlas = "$BIN/atlas"

hl.bind("${lua_mods}$key", hl.dsp.exec_cmd(atlas .. " --toggle"))          -- wake / sleep
hl.bind("${lua_mods}SHIFT + $key", hl.dsp.exec_cmd(atlas .. " --show"))    -- show his log
hl.bind("${lua_mods}CTRL + $key", hl.dsp.exec_cmd(atlas .. " --free-vram")) -- unload the local model from the GPU

hl.on("hyprland.start", function()
    hl.exec_cmd(atlas .. " --background")                                   -- start asleep
end)
EOF
    block='-- >>> atlas >>>  (added by Atlas install.sh; loads ~/.config/hypr/atlas.lua)
do
    local ok, err = pcall(require, "atlas")
    if not ok and tostring(err):find("not found") then
        ok, err = pcall(dofile, (os.getenv("XDG_CONFIG_HOME") or (os.getenv("HOME") .. "/.config")) .. "/hypr/atlas.lua")
    end
    if not ok then
        hl.exec_cmd("notify-send -a Atlas \"Atlas hotkey config failed to load\" \"Check ~/.config/hypr/atlas.lua\"")
    end
end
-- <<< atlas <<<'
    target="$HYPR_DIR/hyprland.lua"; marker_open='-- >>> atlas >>>'; marker_close='-- <<< atlas <<<'
    ok "wrote $HYPR_DIR/atlas.lua (hotkey $HOTKEY, show log $SHOWKEY, free GPU memory $FREEKEY, start on login)"
elif [[ -f "$HYPR_DIR/hyprland.conf" ]]; then
    # --- classic hyprlang config
    block="# >>> atlas >>>  (added by Atlas install.sh; re-run it to update)
exec-once = $BIN/atlas --background
bind = ${mods:+${mods}, }$key, exec, $BIN/atlas --toggle
bind = ${mods:+${mods} }SHIFT, $key, exec, $BIN/atlas --show
bind = ${mods:+${mods} }CTRL, $key, exec, $BIN/atlas --free-vram
# <<< atlas <<<"
    target="$HYPR_DIR/hyprland.conf"; marker_open='# >>> atlas >>>'; marker_close='# <<< atlas <<<'
else
    warn "no hyprland.lua or hyprland.conf in $HYPR_DIR; skipping (see README to add the hotkey by hand)"
    target=""
fi

if [[ -n "$target" && -f "$HYPR_DIR/hyprland.lua" ]] && { grep -qF "$marker_open" "$target" || grep -qF '"/hypr/atlas.lua"' "$target"; }; then
    # (the Daimler desktop's hyprland.lua loads atlas.lua by itself)
    # hyprland.lua already loads atlas.lua: the new hotkeys only need a reload
    command -v hyprctl >/dev/null && hyprctl reload >/dev/null 2>&1
    ok "hyprland.lua already loads atlas.lua; reloaded Hyprland so the new hotkeys work now"
    HOTKEY_SET=1
    target=""
fi

if [[ -n "$target" ]]; then
    echo "  This adds to $target:"
    sed 's/^/     /' <<<"$block"
    if ask "Add it?"; then
        cp "$target" "$target.atlas-backup"
        BLOCK="$block" OPEN="$marker_open" CLOSE="$marker_close" .venv/bin/python - "$target" <<'PY'
import os, re, sys
path, block = sys.argv[1], os.environ["BLOCK"]
text = open(path, encoding="utf-8").read()
pattern = re.compile(re.escape(os.environ["OPEN"]) + r".*?" + re.escape(os.environ["CLOSE"]) + r"\n?", re.S)
if pattern.search(text):
    text = pattern.sub(lambda _m: block + "\n", text)
else:
    text = text.rstrip("\n") + "\n\n" + block + "\n"
open(path, "w", encoding="utf-8").write(text)
PY
        ok "added (backup: $(basename "$target").atlas-backup). Hyprland reloads it automatically."
        command -v hyprctl >/dev/null && hyprctl reload >/dev/null 2>&1
        HOTKEY_SET=1
    fi
fi

# ---------------------------------------------------------------- 8. echo cancellation
bold "8/10  Echo cancellation (so Atlas doesn't hear himself without headphones)"
PW_CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/pipewire/pipewire.conf.d"
PW_CONF="$PW_CONF_DIR/60-atlas-echo-cancel.conf"
ec_active() { .venv/bin/python -c 'import sys, mic; sys.exit(0 if mic.EC_SOURCE in mic._pipewire_sources() else 1)' 2>/dev/null; }
aec_lib="${ATLAS_AEC_LIB:-$(ls /usr/lib/spa-0.2/aec/libspa-aec-webrtc.so /usr/lib64/spa-0.2/aec/libspa-aec-webrtc.so 2>/dev/null | head -1)}"
if ! command -v pw-record >/dev/null || ! command -v pw-dump >/dev/null; then
    warn "PipeWire tools not found; skipping (Atlas's built-in echo guard still helps)"
elif [[ -z "$aec_lib" ]]; then
    warn "PipeWire's echo-cancel plugin isn't installed; skipping (Atlas's built-in echo guard still helps)"
elif ec_active; then
    ok "already active"
else
    echo "  Adds a PipeWire echo canceller (the same kind video calls use). It removes whatever your"
    echo "  speakers play from the mic signal, for Atlas only; your other apps keep the normal mic."
    echo "  Needs a quick PipeWire restart: sound cuts out for a second."
    if ask "Set it up?"; then
        mkdir -p "$PW_CONF_DIR"
        cat > "$PW_CONF" <<'EOF'
# Echo cancellation for Atlas (written by Atlas install.sh).
# Remove this file and restart PipeWire to undo:
#   systemctl --user restart pipewire pipewire-pulse wireplumber
context.modules = [
    {   name = libpipewire-module-echo-cancel
        args = {
            library.name = aec/libspa-aec-webrtc
            # use whatever the speakers play (Atlas, music, videos...) as the echo to remove
            monitor.mode = true
            capture.props = {
                node.name = "atlas_ec_capture"
            }
            source.props = {
                node.name = "atlas_ec_source"
                node.description = "Echo-cancelled mic (Atlas)"
            }
            sink.props = {
                node.name = "atlas_ec_reference"
            }
        }
    }
]
EOF
        "$BIN/atlas" --quit >/dev/null 2>&1; sleep 1
        systemctl --user restart pipewire pipewire-pulse wireplumber 2>/dev/null
        found=0
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            sleep 1
            ec_active && { found=1; break; }
        done
        if [[ $found == 1 ]]; then
            ok "active: Atlas will use \"Echo-cancelled mic (Atlas)\" and you can talk over him"
        else
            warn "PipeWire didn't create the echo-cancelled mic; removing the config again"
            rm -f "$PW_CONF"
            systemctl --user restart pipewire pipewire-pulse wireplumber 2>/dev/null
        fi
    fi
fi

# ---------------------------------------------------------------- 9. mouse control
bold "9/10  Mouse control (so Atlas can click things on screen)"
UINPUT_RULE="/etc/udev/rules.d/60-atlas-uinput.rules"
ydotool_works() { timeout 5 ydotool mousemove -x 0 -y 0 >/dev/null 2>&1; }
if ! command -v ydotool >/dev/null; then
    warn "ydotool isn't installed (step 1); Atlas can see the screen and press keys but not click"
elif ydotool_works; then
    ok "ready"
else
    echo "  ydotool clicks through a virtual mouse. It needs access to /dev/uinput (only that"
    echo "  device, not your keyboard or other input devices) and a small background service."
    if ask "Set it up (asks for your password)?"; then
        if [[ ! -f "$UINPUT_RULE" ]]; then
            echo 'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"' \
                | sudo tee "$UINPUT_RULE" >/dev/null
            echo uinput | sudo tee /etc/modules-load.d/atlas-uinput.conf >/dev/null
        fi
        sudo modprobe uinput 2>/dev/null
        sudo udevadm control --reload-rules 2>/dev/null
        sudo udevadm trigger --name-match=uinput --action=add 2>/dev/null
        sleep 1
        systemctl --user enable ydotool >/dev/null 2>&1
        systemctl --user restart ydotool 2>/dev/null
        sleep 1
        if ydotool_works; then
            ok "ready: Atlas can click"
        else
            warn "ydotool still can't reach /dev/uinput. Log out and back in (or reboot) and it"
            warn "should work; re-run install.sh afterwards to check."
        fi
    fi
fi

# ---------------------------------------------------------------- 10. local click-finder
bold "10/10  Local click-finder (runs on your own GPU: free, no daily limit)"
LV_MODEL="$(sed -n 's/^LOCAL_VISION_MODEL=//p' .env 2>/dev/null | tail -1)"; LV_MODEL="${LV_MODEL:-qwen3-vl:4b}"
LV_MODE="$(sed -n 's/^ATLAS_LOCAL_VISION=//p' .env 2>/dev/null | tail -1)"
ollama_up() { curl -fsS -m 2 http://127.0.0.1:11434/api/version >/dev/null 2>&1; }
ollama_new_enough() {  # Qwen3-VL needs Ollama 0.12.7 or newer
    local v; v="$(ollama --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | tail -1)"
    [[ -z "$v" ]] && return 0
    printf '%s\n0.12.7\n' "$v" | sort -V -C -r
}
if [[ "$LV_MODE" == "off" ]]; then
    ok "turned off in .env (ATLAS_LOCAL_VISION=off); clicks use Gemini"
else
    if ! command -v ollama >/dev/null; then
        echo "  Atlas can find what to click with a vision model on your own graphics card ($LV_MODEL,"
        echo "  about 3 GB download) instead of Gemini: no daily limit. It uses the GPU only while"
        echo "  clicking and unloads 5 minutes after the last click. Gemini stays as the backup."
        if ask "Install Ollama (the program that runs it) and download the model?"; then
            if command -v pacman >/dev/null; then
                pkg=ollama
                if command -v nvidia-smi >/dev/null || lspci 2>/dev/null | grep -qi 'vga.*nvidia\|3d.*nvidia'; then
                    pkg=ollama-cuda     # NVIDIA version; pacman shows the download size and asks first
                fi
                sudo pacman -S --needed "$pkg" && ok "installed $pkg" || warn "pacman failed"
            else
                warn "not Arch-based: install Ollama from https://ollama.com/download, then re-run install.sh"
            fi
        fi
    fi
    if command -v ollama >/dev/null; then
        if ! ollama_up; then
            echo "  Starting the Ollama service (and on every boot; it uses no GPU while idle)..."
            sudo systemctl enable --now ollama >/dev/null 2>&1
            for _ in $(seq 1 15); do ollama_up && break; sleep 1; done
        fi
        if ! ollama_up; then
            warn "Ollama isn't answering. Check:  systemctl status ollama   Atlas uses Gemini until then."
        elif ! ollama_new_enough; then
            warn "your Ollama ($(ollama --version 2>/dev/null | tail -1)) is too old for $LV_MODEL; update it:"
            warn "  sudo pacman -Syu ollama-cuda     then re-run install.sh"
        elif ollama list 2>/dev/null | awk 'NR>1 {print $1}' | grep -qx "$LV_MODEL"; then
            ok "ready: $LV_MODEL finds what to click, Gemini only when it can't"
        elif ask "Download $LV_MODEL now (about 3 GB)?"; then
            if ollama pull "$LV_MODEL"; then
                ok "ready: $LV_MODEL finds what to click, Gemini only when it can't"
            else
                warn "download failed; retry with:  ollama pull $LV_MODEL"
            fi
        fi
    else
        ok "skipped: clicks keep using Gemini (re-run install.sh any time to add it)"
    fi
fi

bold "Done!"
echo "  • Start Atlas: open \"Atlas\" from your app launcher (or run: atlas)"
[[ -n "${HOTKEY_SET:-}" ]] && echo "  • $HOTKEY wakes him / puts him to sleep;  $SHOWKEY shows what he hears and does"
[[ -n "${HOTKEY_SET:-}" ]] && echo "  • $FREEKEY frees the GPU memory right away (or say: \"Atlas, გაათავისუფლე ვიდეო მეხსიერება\")"
echo "  • When Atlas needs permission he asks; answer \"გაქვს უფლება\" to allow or \"არა\" to refuse."
echo "  • Check that seeing / clicking works:  .venv/bin/python doctor.py"
echo "  • Say \"Atlas\" to wake him once he's running. He starts by himself when you log in."
echo "  • Approvals pop up as notifications with Allow / Deny buttons."
echo "  • Hear the other male voices:  .venv/bin/python voices.py"
if "$BIN/atlas" --status >/dev/null 2>&1; then
    if ask "Atlas is running an older version. Restart him with the new one?"; then
        "$BIN/atlas" --quit >/dev/null 2>&1; sleep 1
        "$BIN/atlas" --background && ok "restarted — say \"Atlas\""
    fi
elif ask "Start Atlas now (in the background, asleep)?"; then
    "$BIN/atlas" --background && ok "running — say \"Atlas\""
fi
