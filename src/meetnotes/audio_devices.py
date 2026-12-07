"""Microphone and system-audio devices for `meetnotes record`, through `soundcard`.

Installed with the optional extra: pipx install 'meetnotes[record]'. Nothing else in
meetnotes imports this module, so the base package and the Docker image do not need it.

System audio ("loopback") per platform:
  Windows  WASAPI loopback of the default output device
  Linux    the PulseAudio / PipeWire "Monitor of ..." source of the default output
  macOS    BlackHole (a free virtual device) plus a Multi-Output Device; see the README
"""

from __future__ import annotations

import sys
import warnings

from meetnotes.recorder import RATE

DOCS = "https://github.com/cllamasm/meetnotes#record-from-your-computer-no-bot"
BLOCK_FRAMES = RATE // 10


class DeviceError(Exception):
    """No usable device, with a message saying how to fix it."""


def _soundcard():
    try:
        import soundcard
    except ImportError as exc:
        raise DeviceError(
            "Recording needs the optional dependencies: pipx install 'meetnotes[record]' "
            f"(or pip install 'meetnotes[record]'). ({exc})") from exc
    except Exception as exc:  # noqa: BLE001 - e.g. no PulseAudio library on Linux
        raise DeviceError(f"Cannot use the sound system: {exc}") from exc
    return soundcard


def _match(devices, wanted: str):
    wanted = wanted.casefold()
    for d in devices:
        if wanted in str(d.name).casefold() or wanted == str(d.id).casefold():
            return d
    names = ", ".join(repr(d.name) for d in devices) or "none"
    raise DeviceError(f"No audio device matches '{wanted}'. Devices: {names}.")


def find_microphone(name: str | None = None, sc=None):
    sc = sc or _soundcard()
    if name:
        return _match(sc.all_microphones(), name)
    mic = sc.default_microphone()
    if mic is None:
        raise DeviceError("No microphone found. Connect one, or set MEETNOTES_MIC_DEVICE.")
    return mic


def find_system_audio(name: str | None = None, sc=None, platform: str = sys.platform):
    """The device that captures what the computer plays."""
    sc = sc or _soundcard()
    loopbacks = [m for m in sc.all_microphones(include_loopback=True)
                 if getattr(m, "isloopback", False)]
    if name:
        return _match(sc.all_microphones(include_loopback=True), name)
    if platform == "darwin":
        for m in sc.all_microphones(include_loopback=True):
            if "blackhole" in str(m.name).casefold():
                return m
        raise DeviceError(
            "No BlackHole device found. macOS cannot record system audio by itself: install "
            "BlackHole (brew install blackhole-2ch) and create a Multi-Output Device so you "
            f"still hear the call. Step by step: {DOCS}")
    # Only loopback devices: a headset's microphone often has its speaker's name.
    speaker = sc.default_speaker()
    if speaker is not None:
        for m in loopbacks:  # Windows: the same id; Pulse/PipeWire: "<id>.monitor"
            if str(m.id) == str(speaker.id) or str(m.id).startswith(f"{speaker.id}."):
                return m
        for m in loopbacks:  # "Monitor of <speaker name>"
            if str(speaker.name).casefold() in str(m.name).casefold():
                return m
    if loopbacks:
        return loopbacks[0]
    hint = ("is PulseAudio or PipeWire (with pipewire-pulse) running?"
            if platform.startswith("linux") else "is an output device enabled?")
    raise DeviceError(f"No system-audio (loopback) device found; {hint} "
                      f"Or set MEETNOTES_SYSTEM_DEVICE. See {DOCS}")


class SoundcardSource:
    """An AudioSource over a soundcard microphone or loopback device."""

    def __init__(self, device, rate: int = RATE):
        self.device = device
        self.rate = rate
        self._ctx = None
        self._rec = None

    def start(self) -> None:
        self._ctx = self.device.recorder(samplerate=self.rate, channels=1,
                                         blocksize=BLOCK_FRAMES)
        self._rec = self._ctx.__enter__()

    def read(self) -> bytes:
        import numpy as np

        with warnings.catch_warnings():  # "data discontinuity" warnings: gaps are padded
            warnings.simplefilter("ignore")
            data = self._rec.record(numframes=None)
        if data is None or len(data) == 0:
            return b""
        if data.ndim > 1:
            data = data.mean(axis=1)
        return (np.clip(data, -1.0, 1.0) * 32767).astype("<i2").tobytes()

    def close(self) -> None:
        if self._ctx is not None:
            self._ctx.__exit__(None, None, None)
            self._ctx = None


def open_sources(mic_name: str | None = None, system_name: str | None = None) -> dict:
    """{"mic": source, "system": source}, or DeviceError explaining what is missing."""
    sc = _soundcard()
    return {"mic": SoundcardSource(find_microphone(mic_name, sc)),
            "system": SoundcardSource(find_system_audio(system_name, sc))}


def describe(mic_name: str | None = None, system_name: str | None = None) -> dict:
    """Names of the devices `record` would use (for doctor). Raises DeviceError."""
    sc = _soundcard()
    return {"mic": str(find_microphone(mic_name, sc).name),
            "system": str(find_system_audio(system_name, sc).name)}
