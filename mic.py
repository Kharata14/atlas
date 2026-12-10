"""Microphone input for Atlas.

If PipeWire's echo-cancelled source exists (install.sh sets it up), Atlas records from it
with `pw-record`. That source has the speakers' output subtracted, so Atlas doesn't hear his
own voice (or music, YouTube...) and you can talk over him without headphones.
Otherwise it falls back to the normal default microphone via PortAudio.

ATLAS_MIC in .env:   auto (default) | default (always the plain mic) | <PipeWire node name>
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from typing import Callable

EC_SOURCE = "atlas_ec_source"   # node.name used in install.sh's PipeWire config

Callback = Callable[[bytes, int, object, object], None]


def _pipewire_sources() -> set[str]:
    """node.name of every audio source PipeWire knows about (empty if pw-dump isn't usable)."""
    if not shutil.which("pw-dump"):
        return set()
    try:
        out = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout
        objects = json.loads(out or "[]")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return set()
    names = set()
    for obj in objects:
        props = ((obj.get("info") or {}).get("props") or {})
        if str(props.get("media.class", "")).startswith("Audio/Source") and props.get("node.name"):
            names.add(props["node.name"])
    return names


def pick_source(choice: str | None = None) -> str | None:
    """PipeWire node to record from, or None for the plain default mic."""
    choice = (choice or os.getenv("ATLAS_MIC", "auto")).strip()
    if choice == "default" or not shutil.which("pw-record"):
        return None
    if choice == "auto":
        return EC_SOURCE if EC_SOURCE in _pipewire_sources() else None
    return choice  # explicit node name


class PwRecordMic:
    """Streams 16-bit mono PCM from a PipeWire node via pw-record, in fixed-size blocks."""

    def __init__(self, target: str, callback: Callback, rate: int, block: int) -> None:
        self.target, self.callback, self.rate, self.block = target, callback, rate, block
        self.proc: subprocess.Popen | None = None
        self._stopping = False

    def _spawn(self) -> None:
        self.proc = subprocess.Popen(
            ["pw-record", "--raw", "--target", self.target, "--rate", str(self.rate),
             "--channels", "1", "--format", "s16", "--latency", "64ms", "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )

    def __enter__(self) -> "PwRecordMic":
        self._spawn()
        threading.Thread(target=self._pump, name="pw-record", daemon=True).start()
        return self

    def _pump(self) -> None:
        # pw-record dies whenever PipeWire restarts (a package update, a Bluetooth headset
        # reconnecting...). It used to just print "Restart Atlas" and leave him deaf; the log shows
        # that happening 3 times. Now it starts recording again by itself.
        size = self.block * 2
        failures = 0
        outage = False
        while not self._stopping:
            got_audio = False
            proc = self.proc
            while True:
                data = proc.stdout.read(size)
                if len(data) < size:
                    break
                if outage:
                    print(f"\n🎙️  microphone is back ({self.target})", flush=True)
                    outage = False
                got_audio = True
                self.callback(data, self.block, None, None)
            if self._stopping:
                return
            outage = True
            failures = 0 if got_audio else failures + 1
            if failures <= 1:
                print(f"\n⚠️  microphone stream from {self.target} stopped (pw-record exit "
                      f"{proc.poll()}); reconnecting...", flush=True)
            time.sleep(min(2 * max(failures, 1), 10))
            if self._stopping:
                return
            try:
                self._spawn()
                if self._stopping:          # closed while we were restarting: don't leave it running
                    self.proc.terminate()
                    return
            except OSError as exc:
                print(f"\n⚠️  couldn't restart the microphone: {exc}", flush=True)
                failures += 1

    def __exit__(self, *exc) -> None:
        self._stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def open_mic(callback: Callback, rate: int, block: int, target: str | None):
    """Context manager that calls callback(bytes, frames, None, None) for every block."""
    if target:
        return PwRecordMic(target, callback, rate, block)
    import sounddevice as sd  # noqa: PLC0415
    return sd.RawInputStream(samplerate=rate, channels=1, dtype="int16", blocksize=block,
                             latency="low", callback=callback)
