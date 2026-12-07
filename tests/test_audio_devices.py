from types import SimpleNamespace

import pytest
from fakes import FakeSession

from meetnotes import audio_devices, cli
from meetnotes.audio_devices import DeviceError, find_microphone, find_system_audio
from meetnotes.config import Settings


def dev(name, id=None, loop=False):
    return SimpleNamespace(name=name, id=id or name, isloopback=loop)


class FakeSoundcard:
    def __init__(self, mics, loopbacks=(), speaker=None, default_mic="first"):
        self.mics = list(mics)
        self.loopbacks = list(loopbacks)
        self.speaker = speaker
        self._default = self.mics[0] if default_mic == "first" and self.mics else None

    def default_microphone(self):
        return self._default

    def default_speaker(self):
        return self.speaker

    def all_microphones(self, include_loopback=False):
        return self.mics + (self.loopbacks if include_loopback else [])


HEADSET = dev("USB Headset", id="usb-headset")


def test_windows_uses_the_loopback_of_the_default_output_not_a_same_named_mic():
    sc = FakeSoundcard([HEADSET], [dev("USB Headset", id="{out-1}", loop=True),
                                   dev("Speakers", id="{out-2}", loop=True)],
                       speaker=dev("USB Headset", id="{out-1}"))
    found = find_system_audio(sc=sc, platform="win32")
    assert found.isloopback and found.id == "{out-1}"


def test_linux_uses_the_monitor_of_the_default_output():
    sink = "alsa_output.pci-0000_00_1f.3.analog-stereo"
    sc = FakeSoundcard([dev("Built-in Audio")],
                       [dev("Monitor of HDMI", id="hdmi.monitor", loop=True),
                        dev("Monitor of Built-in Audio", id=f"{sink}.monitor", loop=True)],
                       speaker=dev("Built-in Audio", id=sink))
    assert find_system_audio(sc=sc, platform="linux").id == f"{sink}.monitor"


def test_linux_without_monitor_explains():
    sc = FakeSoundcard([dev("Mic")], [], speaker=dev("Speakers"))
    with pytest.raises(DeviceError, match="PulseAudio or PipeWire"):
        find_system_audio(sc=sc, platform="linux")


def test_macos_needs_blackhole():
    sc = FakeSoundcard([dev("MacBook Pro Microphone")], speaker=dev("MacBook Pro Speakers"))
    with pytest.raises(DeviceError, match="BlackHole") as exc:
        find_system_audio(sc=sc, platform="darwin")
    assert "Multi-Output Device" in str(exc.value) and "#record-from-your-computer" in str(
        exc.value)
    sc.mics.append(dev("BlackHole 2ch"))
    assert find_system_audio(sc=sc, platform="darwin").name == "BlackHole 2ch"


def test_devices_can_be_chosen_by_name():
    sc = FakeSoundcard([dev("Built-in"), HEADSET], [dev("Monitor of X", loop=True)])
    assert find_microphone("headset", sc=sc) is HEADSET
    assert find_system_audio("monitor of x", sc=sc, platform="linux").isloopback
    with pytest.raises(DeviceError, match="Built-in"):
        find_microphone("nope", sc=sc)


def test_no_microphone():
    with pytest.raises(DeviceError, match="No microphone"):
        find_microphone(sc=FakeSoundcard([], default_mic=None))


def test_missing_extra_says_how_to_install(monkeypatch):
    import builtins

    real = builtins.__import__

    def no_soundcard(name, *a, **kw):
        if name == "soundcard":
            raise ImportError("No module named 'soundcard'")
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_soundcard)
    with pytest.raises(DeviceError, match=r"meetnotes\[record\]"):
        audio_devices.describe()


def test_doctor_record_checks_endpoint_and_devices(capsys):
    s = FakeSession().route("GET", "/v1/ping", json={"ok": True})
    settings = Settings(ingest_token="t" * 32)
    lines = []
    code = cli.doctor_record(settings, session=s, out=lines.append,
                             devices=lambda m, d: {"mic": "Mic", "system": "BlackHole 2ch"})
    assert code == 0
    assert lines == ["✓ Recording endpoint answers at http://127.0.0.1:18090",
                     "✓ Microphone: Mic", "✓ System audio: BlackHole 2ch"]
    assert s.calls[0].headers["Authorization"] == "Bearer " + "t" * 32


def test_doctor_record_reports_problems():
    s = FakeSession().route("GET", "/v1/ping", status=401, json={"error": "wrong token"})

    def no_devices(m, d):
        raise DeviceError("No BlackHole device found.")

    lines = []
    code = cli.doctor_record(Settings(ingest_token="t" * 32), session=s, out=lines.append,
                             devices=no_devices)
    assert code == 1
    assert any("refuses the token" in line for line in lines)
    assert any("BlackHole" in line for line in lines)
    lines = []
    cli.doctor_record(Settings(mode="record"), session=s, out=lines.append, devices=no_devices)
    assert "MEETNOTES_INGEST_TOKEN is not set" in lines[0]
    lines = []
    cli.doctor_record(Settings(mode="bot"), session=s, out=lines.append, devices=no_devices)
    assert "Recording is off" in lines[0]


def test_doctor_checks_recording_transcription(clean_env):
    s = FakeSession().route("GET", "/models", status=401, json={"error": "Invalid API Key"})
    lines = []
    cli.doctor(Settings(ingest_token="t" * 32, sinks=[]), session=s, out=lines.append)
    assert any(line.startswith("✗ Transcription for recordings") and "Invalid API Key" in line
               for line in lines)
    # not running here (doctor outside the container): reported, not counted as a failure
    assert any(line.startswith("· Recording endpoint not reachable") for line in lines)
    lines = []
    cli.doctor(Settings(sinks=[]), session=s, out=lines.append)
    assert "· Recording from your computer is off" in lines[-1]
