"""Offline wake-word detection ("Atlas") with Vosk.

While Atlas sleeps, microphone audio goes ONLY here: a small speech recognizer running on
your own CPU. Nothing is sent to Google until it hears the wake word.

The recognizer is restricted to a tiny vocabulary: the wake word plus a few similar-sounding
"decoy" words. Anything that sounds like one of the decoys is matched to the decoy instead of
to "atlas", which cuts down on false wake-ups.
"""

from __future__ import annotations

import collections
import json
import math
from array import array
import os
import queue
import threading
from pathlib import Path
from typing import Callable

import speaker

RATE = 16_000
WAKE_WORDS = {"atlas"}
DECOYS = ["at", "last", "at last", "outlast", "alice", "alex", "atlantic", "attack",
          "at least", "address", "actress", "hello", "hey", "yes", "okay"]
GRAMMAR = ["atlas", "hey atlas", "okay atlas"] + DECOYS + ["[unk]"]
PREROLL_SECONDS = 0.3   # audio kept before the wake word so it isn't clipped
RING_SECONDS = 10       # longest "Atlas, <command>" we keep and forward
# Energy gate (saves most of the CPU while Atlas sleeps): the recognizer only hears audio once
# something clearly louder than the room's own background noise is going on, plus the half second
# before it, and keeps hearing it until a moment after it goes quiet again. Silence costs a cheap
# loudness check instead of a speech decoder run 16 times a second. ATLAS_WAKE_GATE=0 turns it off.
GATE = os.getenv("ATLAS_WAKE_GATE", "1") != "0"
GATE_PREROLL = 0.5      # seconds of audio before the sound started, fed first (so "Atlas" isn't clipped)
GATE_HANG = 0.8         # seconds it keeps listening after the sound stops (ends the phrase cleanly)
GATE_START = 2          # loud chunks in a row (~64 ms each) before it starts: a key click is shorter than a word
GATE_RATIO = 2.0        # "loud" = this many times the background level...
GATE_MIN = 60           # ...and at least this (int16 RMS); speech is hundreds+, a quiet room ~10

DEFAULT_MODEL = Path(__file__).resolve().parent / "models" / "vosk-model-small-en-us-0.15"


class WakeWordUnavailable(Exception):
    pass


class WakeWord:
    """Feed it 16 kHz int16 mono chunks; it calls on_wake(audio_since_wake_word) from its thread."""

    def __init__(self, on_wake: Callable[[bytes], None], model_path: str | os.PathLike | None = None,
                 min_confidence: float = 0.75, debug: bool = False,
                 recognizer_factory: Callable[[], object] | None = None) -> None:
        self.on_wake = on_wake
        self.min_confidence = min_confidence
        self.debug = debug
        self._q: queue.Queue = queue.Queue(maxsize=400)
        if recognizer_factory is None:
            recognizer_factory = self._vosk_factory(model_path or DEFAULT_MODEL)
        self._make_recognizer = recognizer_factory
        self._rec = self._make_recognizer()
        self._ring: collections.deque[tuple[int, bytes]] = collections.deque()
        self._samples = 0
        self._gate_reset()
        self._thread = threading.Thread(target=self._run, name="wake-word", daemon=True)
        self._thread.start()
        threading.Thread(target=speaker.preload, name="speaker-preload", daemon=True).start()

    @staticmethod
    def _vosk_factory(model_path) -> Callable[[], object]:
        try:
            import vosk  # noqa: PLC0415
        except ImportError as exc:
            raise WakeWordUnavailable("the 'vosk' package isn't installed (pip install vosk)") from exc
        path = Path(model_path)
        if not path.is_dir():
            raise WakeWordUnavailable(f"speech model not found at {path} (run install.sh)")
        vosk.SetLogLevel(-1)
        model = vosk.Model(str(path))

        def make():
            rec = vosk.KaldiRecognizer(model, RATE, json.dumps(GRAMMAR))
            rec.SetWords(True)
            return rec
        return make

    # -- called from the audio / event-loop side -----------------------------------------

    def feed(self, chunk: bytes) -> None:
        try:
            self._q.put_nowait(chunk)
        except queue.Full:
            pass  # never block the audio callback

    def reset(self) -> None:
        """Forget everything heard so far (call when Atlas goes back to sleep)."""
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        self._q.put(None)

    # -- worker thread ---------------------------------------------------------------------

    def _gate_reset(self) -> None:
        self._noise = 0.0            # background level (slow average of the quiet chunks)
        self._active_until = -1      # sample index the recognizer keeps listening until (-1 = idle)
        self._fed = 0                # samples given to the recognizer so far (its own clock)
        self._segs: list[tuple[int, int]] = []   # (recognizer clock, real sample index) at each start
        self._next_unfed = 0         # first real sample the recognizer hasn't heard
        self._loud_run = 0           # loud chunks in a row

    @staticmethod
    def _level(chunk: bytes) -> float:
        s = array("h")
        s.frombytes(chunk[: len(chunk) - (len(chunk) % 2)])
        if not s:
            return 0.0
        part = s[::4]                # every 4th sample is plenty for a loudness estimate
        return math.sqrt(sum(x * x for x in part) / len(part))

    def _feed_rec(self, idx: int, chunk: bytes) -> None:
        if not self._segs or self._segs[-1][1] + (self._fed - self._segs[-1][0]) != idx:
            self._segs.append((self._fed, idx))
            del self._segs[:-64]
        self._fed += len(chunk) // 2
        self._next_unfed = idx + len(chunk) // 2
        if self._rec.AcceptWaveform(chunk):
            self._check(json.loads(self._rec.Result()))

    def _real_index(self, rec_sample: int) -> int:
        """Recognizer clock -> real position in the stream (they differ once silence is skipped)."""
        for fed0, idx0 in reversed(self._segs):
            if fed0 <= rec_sample:
                return idx0 + (rec_sample - fed0)
        return rec_sample

    def _run(self) -> None:
        while True:
            chunk = self._q.get()
            if chunk is None:
                self._rec = self._make_recognizer()
                self._ring.clear()
                self._samples = 0
                self._gate_reset()
                continue
            idx = self._samples
            self._ring.append((idx, chunk))
            self._samples += len(chunk) // 2
            while self._ring and self._ring[0][0] < self._samples - RING_SECONDS * RATE:
                self._ring.popleft()
            try:
                if not GATE:
                    self._feed_rec(idx, chunk)
                    continue
                lvl = self._level(chunk)
                if self._noise <= 0:
                    self._noise = lvl
                loud = lvl > max(GATE_MIN, self._noise * GATE_RATIO)
                if not loud and self._active_until < 0:
                    # quiet: learn the room's level (fast down, slow up, so speech doesn't raise it)
                    self._noise += (lvl - self._noise) * (0.2 if lvl < self._noise else 0.02)
                self._loud_run = self._loud_run + 1 if loud else 0
                if loud and (self._active_until >= 0 or self._loud_run >= GATE_START):
                    if self._active_until < 0:   # sound starts: first the half second before it
                        for pidx, pc in self._ring:
                            if idx - int(GATE_PREROLL * RATE) <= pidx < idx and pidx >= self._next_unfed:
                                self._feed_rec(pidx, pc)
                    self._active_until = self._samples + int(GATE_HANG * RATE)
                if self._active_until >= 0:
                    self._feed_rec(idx, chunk)
                    if self._samples >= self._active_until:   # quiet again: finish the phrase
                        self._active_until = -1
                        self._check(json.loads(self._rec.FinalResult()))
            except Exception as exc:   # one bad chunk must not kill this thread (= no wake word ever again)
                print(f"\n⚠️  wake word hiccup: {exc}", flush=True)

    def _check(self, result: dict) -> None:
        words = result.get("result") or []
        if self.debug and result.get("text"):
            heard = ", ".join(f"{w.get('word')}({w.get('conf', 0):.2f})" for w in words)
            print(f"\n👂 wake detector heard: {heard or result.get('text')}", flush=True)
        for w in words:
            if w.get("word") in WAKE_WORDS and float(w.get("conf", 0)) >= self.min_confidence:
                start = self._real_index(int(max(0.0, float(w.get("start", 0)) - PREROLL_SECONDS) * RATE))
                audio = b"".join(c for idx, c in self._ring if idx + len(c) // 2 > start)
                self._ring.clear()
                if not speaker.matches(audio):
                    # always logged (not just in debug mode): if he ever ignores YOUR "Atlas",
                    # the score here is what's needed to tune ATLAS_SPEAKER_THRESHOLD
                    print(f"\n🔒 heard \"atlas\" but not your voice ({speaker.last_result}) -- "
                          f"staying asleep", flush=True)
                    return
                self.on_wake(audio)
                return
