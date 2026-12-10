"""Speaker verification for the wake word, using Vosk's small speaker-embedding model -- the
same library already used for the wake word itself, so no new heavy ML dependency and no GPU
(the alternative, resemblyzer, pulls in a full CUDA/torch stack, several GB, just for this).

Once you enroll, Atlas only wakes for a voice that matches your saved profile closely enough --
a roommate, the TV, or a voice in a Discord call saying "Atlas" won't wake him. Not enrolled (the
default) = the check is skipped entirely, current behaviour unchanged.

How it fits into wake.py: the wake-word detector already captures the short clip of audio that
contains "Atlas" before deciding to wake up. Right before that decision, this compares that
clip's voice embedding against your enrolled one. If the clip is too faint to read a voice from
at all, he stays asleep: that's what distant TV/video audio looks like (it used to be let through,
and was the cause of the false wake-ups). Nothing enrolled = no check at all.

Command line:
  python speaker.py --enroll   record a few short "Atlas"s and save your profile
  python speaker.py --test     record once and print how well it matches your profile
  python speaker.py --clear    delete your profile (disables the check)
"""

from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
from pathlib import Path

try:   # so `python speaker.py --test` sees ATLAS_SPEAKER_THRESHOLD from .env too, like Atlas does
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().with_name(".env"))
except ImportError:
    pass

RATE = 16_000
CHECK_SECONDS = 3.0   # only the start of the wake clip is compared: "Atlas" itself, like enrollment
MODEL_DIR = Path(__file__).resolve().parent / "models" / "vosk-model-spk-0.4"
ASR_MODEL_DIR = Path(__file__).resolve().parent / "models" / "vosk-model-small-en-us-0.15"
PROFILE_PATH = Path(os.getenv("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "atlas" / "speaker.json"

# cosine similarity threshold: below this, the voice is treated as not you. Tune with --test.
# Tested: other voices scored -0.08..0.22 against a profile; the owner's 0.77 at normal volume and
# 0.47 with quiet speech + room noise -- 0.40 leaves room on both sides.
THRESHOLD = float(os.getenv("ATLAS_SPEAKER_THRESHOLD", "0.40"))
ENABLED = os.getenv("ATLAS_SPEAKER_CHECK", "1") == "1"
ENROLL_SAMPLES = 6
ENROLL_SECONDS = 2.0   # 1.5 s cut people off: 2 of 5 enrollment recordings came out unusable

_spk_model = None
_asr_model = None
_load_lock = threading.Lock()   # preload() thread vs. the wake-word thread


def _load_models() -> bool:
    global _spk_model, _asr_model
    with _load_lock:
        if _spk_model is not None:
            return True
        if not (MODEL_DIR.is_dir() and ASR_MODEL_DIR.is_dir()):
            return False
        try:
            import vosk  # noqa: PLC0415
        except ImportError:
            return False
        vosk.SetLogLevel(-1)
        _asr_model = vosk.Model(str(ASR_MODEL_DIR))
        _spk_model = vosk.SpkModel(str(MODEL_DIR))   # last: it's what says "ready"
        return True


def preload() -> None:
    """Load the models now (in a background thread at start-up) when a profile exists, instead
    of on the first wake word -- that would add ~0.5 s to it."""
    if ENABLED and enrolled():
        try:
            _load_models()
        except Exception as exc:
            print(f"   (speaker check: couldn't load its model: {exc})", flush=True)


def available() -> bool:
    """Whether the speaker model is installed at all (independent of whether you've enrolled)."""
    return MODEL_DIR.is_dir() and ASR_MODEL_DIR.is_dir()


def embed(audio: bytes) -> list[float] | None:
    """16 kHz mono int16 PCM -> a speaker embedding, or None if the model isn't installed or the
    clip was too short/quiet for Vosk to produce one."""
    if not _load_models():
        return None
    import vosk  # noqa: PLC0415
    rec = vosk.KaldiRecognizer(_asr_model, RATE)
    rec.SetSpkModel(_spk_model)
    rec.AcceptWaveform(audio)
    try:
        result = json.loads(rec.FinalResult())
    except (ValueError, json.JSONDecodeError):
        return None
    spk = result.get("spk")
    return list(spk) if spk else None


def similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


def _load_profile() -> list[float] | None:
    try:
        data = json.loads(PROFILE_PATH.read_text())
        return data.get("embedding")
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _save_profile(embedding: list[float], samples: int) -> None:
    PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROFILE_PATH.write_text(json.dumps(
        {"embedding": embedding, "samples": samples, "enrolled_at": time.time()}, indent=2))


def enrolled() -> bool:
    return PROFILE_PATH.exists()


def clear() -> bool:
    existed = PROFILE_PATH.exists()
    PROFILE_PATH.unlink(missing_ok=True)
    return existed


last_result = ""   # human-readable outcome of the last check, for the log ("voice match 0.71")


def matches(audio: bytes) -> bool:
    """True if this clip matches the enrolled voice (or nothing is enrolled: no check at all).
    With a profile enrolled, a clip whose voice can't be read at all now counts as NOT a match."""
    global last_result
    try:
        return _matches(audio)
    except Exception as exc:   # a bug here must not take the wake word down with it
        last_result = f"check failed ({exc}), let through"
        return True


def _matches(audio: bytes) -> bool:
    global last_result
    last_result = ""
    if not (ENABLED and enrolled()):
        return True
    profile = _load_profile()
    if not profile:
        return True
    # The clip runs from "Atlas" to the end of the whole sentence (up to 10 s). Embedding all of it
    # took ~0.6 s on every wake; the first seconds are enough and match what was enrolled.
    clip = embed(audio[: int(CHECK_SECONDS * RATE) * 2])
    if not clip:
        # Too faint/unclear to tell whose voice it is. This used to let the wake through ("fail
        # open"), and that was the hole: distant video/TV audio is exactly what Vosk still hears
        # "atlas" in but is too quiet to read a voice from (reproduced: 2 of 4 other voices at
        # low volume woke him that way). Every voice tested at normal volume gave a reading, so a
        # real "Atlas" spoken to the laptop shouldn't land here -- the log line shows if it does.
        last_result = "voice too faint to check"
        return False
    sim = similarity(profile, clip)
    last_result = f"voice match {sim:.2f}, need {THRESHOLD:g}"
    return sim >= THRESHOLD


# ------------------------------------------------------------------------------- enrollment CLI

def _record(seconds: float, prompt: str) -> bytes:
    import sounddevice as sd  # noqa: PLC0415
    input(f"  {prompt} Press Enter, then speak (records for {seconds:g}s)... ")
    print("  🔴 recording...", end="", flush=True)
    chunks: list[bytes] = []
    with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16",
                           callback=lambda indata, *_: chunks.append(bytes(indata))):
        sd.sleep(int(seconds * 1000))
    print(" done")
    return b"".join(chunks)


def _cli(arg: str) -> int:
    if not available():
        print(f"The speaker model isn't installed. Run install.sh, or download it yourself:\n"
              f"  https://alphacephei.com/vosk/models/vosk-model-spk-0.4.zip -> {MODEL_DIR}")
        return 1
    if arg == "--enroll":
        print(f"Say \"Atlas\" clearly, {ENROLL_SAMPLES} times, once per prompt.")
        embeddings = []
        for i in range(ENROLL_SAMPLES):
            audio = _record(ENROLL_SECONDS, f"[{i + 1}/{ENROLL_SAMPLES}]")
            e = embed(audio)
            if e:
                embeddings.append(e)
            else:
                print("     (didn't catch that clearly enough, skipping)")
        if len(embeddings) < 3:
            print(f"Only got {len(embeddings)} usable sample(s) -- too few to enroll reliably. "
                  "Try again somewhere quieter, closer to the mic.")
            return 1
        avg = [sum(vals) / len(vals) for vals in zip(*embeddings)]
        _save_profile(avg, len(embeddings))
        print(f"✅ Enrolled from {len(embeddings)} samples. Atlas will now only wake for your voice.\n"
              f"   Test it any time with:  python speaker.py --test\n"
              f"   Remove it with:         python speaker.py --clear")
        return 0
    if arg == "--test":
        profile = _load_profile()
        if not profile:
            print("Not enrolled yet -- run  python speaker.py --enroll  first.")
            return 1
        audio = _record(ENROLL_SECONDS, "Say \"Atlas\" once to test.")
        clip = embed(audio)
        if not clip:
            print("Couldn't get a clear enough reading -- try again, closer to the mic.")
            return 1
        sim = similarity(profile, clip)
        verdict = "✅ MATCH" if sim >= THRESHOLD else "❌ no match"
        print(f"similarity: {sim:.3f}  (threshold {THRESHOLD:g})  ->  {verdict}")
        if sim < THRESHOLD:
            print(f"If that was really you, lower ATLAS_SPEAKER_THRESHOLD in .env a bit "
                  f"(try {max(sim - 0.05, 0.1):.2f}) and test again.")
        return 0
    if arg == "--clear":
        print("Profile removed." if clear() else "Nothing was enrolled.")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1] if len(sys.argv) > 1 else ""))
