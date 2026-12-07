import json
import threading
from types import SimpleNamespace

import pytest
from audio import wav

from meetnotes import cli
from meetnotes import recorder as rec
from meetnotes.recorder import (
    RATE,
    IngestError,
    Recorder,
    Spool,
    Uploader,
    is_silent,
    new_session_info,
)

LOUD = (3000).to_bytes(2, "little", signed=True)


def pcm(seconds, sample=LOUD):
    return sample * int(seconds * RATE)


class FakeSource:
    """Delivers `audio` in 0.25 s blocks, then nothing."""

    def __init__(self, audio: bytes):
        self.blocks = [audio[i:i + RATE // 2] for i in range(0, len(audio), RATE // 2)]
        self.started = self.closed = False

    def start(self):
        self.started = True

    def read(self):
        return self.blocks.pop(0) if self.blocks else b""

    def close(self):
        self.closed = True

    @property
    def done(self):
        return not self.blocks


class FakeClient:
    def __init__(self, down=0, fatal=False):
        self.down = down  # calls that fail before it answers
        self.fatal = fatal
        self.sessions = {}
        self.chunks = {}
        self.finished = {}

    def _maybe_fail(self):
        if self.fatal:
            raise IngestError("bad token", 401)
        if self.down:
            self.down -= 1
            raise IngestError("meetnotes is not answering", None)

    def ping(self):
        self._maybe_fail()

    def create_session(self, info):
        self._maybe_fail()
        self.sessions.setdefault(info["id"], info)
        return {"local_id": 7}

    def put_chunk(self, uuid, track, idx, offset, silent, audio):
        self._maybe_fail()
        self.chunks[(uuid, track, idx)] = (offset, silent, len(audio))
        return {"local_id": 7}

    def finish(self, uuid, ended_at):
        self._maybe_fail()
        self.finished[uuid] = ended_at
        return {"local_id": 7}


def record(tmp_path, client, sources, **kw):
    spool = Spool(tmp_path / "spool")
    info = new_session_info(kw.pop("title", None), None, "Carlos")
    r = Recorder(client, sources, spool, info, chunk_seconds=2, upload_every=0,
                 finish_timeout=0, out=kw.pop("out", lambda m: None), **kw)
    status = r.run(should_stop=lambda: all(s.done for s in sources.values()))
    return status, spool, info


def test_records_two_tracks_in_chunks(tmp_path):
    mic, system = FakeSource(pcm(3.5)), FakeSource(pcm(4.2, b"\0\0"))
    client = FakeClient()
    status, spool, info = record(tmp_path, client, {"mic": mic, "system": system})
    uid = info["id"]
    assert client.sessions[uid]["speakers"] == {"mic": "Carlos", "system": "Others"}
    assert client.chunks == {
        (uid, "mic", 0): (0.0, False, 44 + 2 * RATE * 2),
        (uid, "mic", 1): (2.0, False, 44 + int(1.5 * RATE) * 2),  # the last partial chunk
        (uid, "system", 0): (0.0, True, 44 + 2 * RATE * 2),       # silence is marked
        (uid, "system", 1): (2.0, True, 44 + 2 * RATE * 2),
    }  # the last 0.2 s of system audio is under a second and dropped
    assert uid in client.finished and status.finished == ["local:7"]
    assert spool.sessions() == []  # everything sent: nothing kept
    assert mic.started and mic.closed and system.closed


def test_nothing_is_lost_while_meetnotes_is_down(tmp_path):
    client = FakeClient(down=10_000)
    status, spool, info = record(tmp_path, client, {"mic": FakeSource(pcm(4))})
    assert client.chunks == {} and status.waiting == 2 and status.error
    folder = spool.sessions()[0]
    assert sorted(p.name for p in folder.glob("*.wav")) == ["mic-00000.wav", "mic-00001.wav"]
    assert (folder / "finish.json").is_file()
    # later, with meetnotes up: `meetnotes record --flush`
    client.down = 0
    status = Uploader(client, spool, out=lambda m: None).drain(0)
    assert len(client.chunks) == 2 and info["id"] in client.finished
    assert status.finished == ["local:7"] and spool.sessions() == []


def test_uploads_resume_after_an_outage(tmp_path):
    client = FakeClient(down=1)
    messages = []
    status, spool, info = record(tmp_path, client, {"mic": FakeSource(pcm(6))},
                                 out=messages.append)
    assert len(client.chunks) == 3 and info["id"] in client.finished
    assert any("kept on disk" in m for m in messages)


def test_resending_is_harmless(tmp_path):
    spool = Spool(tmp_path)
    info = new_session_info(None, None, "Me")
    folder = spool.new_session(info)
    spool.add_chunk(folder, "mic", 0, 0.0, pcm(1))
    client = FakeClient()
    up = Uploader(client, spool, out=lambda m: None)
    up.send_all(finish=False)
    up.send_all(finish=False)
    assert len(client.chunks) == 1 and spool.chunks(folder) == []


def test_fatal_errors_stop_the_upload(tmp_path):
    spool = Spool(tmp_path)
    spool.add_chunk(spool.new_session(new_session_info(None, None, "Me")), "mic", 0, 0, pcm(1))
    with pytest.raises(IngestError):
        Uploader(FakeClient(fatal=True), spool, out=lambda m: None).send_all()
    assert len(spool.sessions()) == 1  # the audio is still there


def test_title_and_language_go_with_the_session():
    info = new_session_info("Weekly 1:1", "es", "Carlos")
    assert info["title"] == "Weekly 1:1" and info["language"] == "es"
    assert "title" not in new_session_info(None, None, "Me")  # Claude suggests one


def test_track_pads_silence_when_a_source_stalls():
    chunks = []
    now = [0.0]

    class Stalled:
        def start(self):
            pass

        def read(self):
            now[0] += 1.5  # 1.5 s pass on every read and nothing arrives
            if now[0] > 6:
                stop.set()
            return b""

        def close(self):
            pass

    stop = threading.Event()
    track = rec._Track("system", Stalled(), lambda *c: chunks.append(c), stop, 2,
                       clock=lambda: now[0])
    track.run()
    assert [(c[1], c[2]) for c in chunks][:2] == [(0, 0.0), (1, 2.0)]
    assert all(is_silent(c[3]) for c in chunks)


def test_silence_detection():
    assert is_silent(pcm(1, b"\0\0"))
    assert is_silent(pcm(1, (40).to_bytes(2, "little", signed=True)))  # noise floor
    assert not is_silent(pcm(1, b"\0\0") + pcm(0.5))


def test_stop_from_another_terminal(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETNOTES_STATE_DIR", str(tmp_path))
    assert rec.request_stop() is False  # nothing recording
    assert cli.main(["stop"]) == 1
    rec.running_file().write_text("id")
    assert cli.main(["stop"]) == 0
    assert rec.stop_file().is_file()


def test_record_needs_only_the_ingest_token(clean_env, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("MEETNOTES_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MEETNOTES_MODE", "record")
    assert cli.main(["record", "--env-file", str(tmp_path / "none.env")]) == 2
    assert "MEETNOTES_INGEST_TOKEN" in capsys.readouterr().err
    monkeypatch.setenv("MEETNOTES_MODE", "bot")
    monkeypatch.setenv("MEETNOTES_INGEST_TOKEN", "x" * 32)
    assert cli.main(["record", "--env-file", str(tmp_path / "none.env")]) == 2
    assert "Recording is off" in capsys.readouterr().err


def test_record_flush_sends_leftovers(clean_env, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("MEETNOTES_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MEETNOTES_INGEST_TOKEN", "x" * 32)
    spool = Spool(tmp_path / "spool")
    folder = spool.new_session(new_session_info(None, None, "Me"))
    spool.add_chunk(folder, "mic", 0, 0, pcm(1))
    spool.mark_finished(folder, rec.utcnow())
    client = FakeClient()
    monkeypatch.setattr(rec, "IngestClient", lambda url, token: client)
    assert cli.main(["record", "--flush", "--env-file", str(tmp_path / "none.env")]) == 0
    assert len(client.chunks) == 1 and "local:7" in capsys.readouterr().out


def test_record_end_to_end_with_fake_devices(clean_env, tmp_path, capsys, monkeypatch):
    from meetnotes import audio_devices

    monkeypatch.setenv("MEETNOTES_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MEETNOTES_INGEST_TOKEN", "x" * 32)
    monkeypatch.setenv("MEETNOTES_SPEAKER_NAME", "Carlos")
    client = FakeClient()
    monkeypatch.setattr(rec, "IngestClient", lambda url, token: client)
    mic = FakeSource(pcm(2.5))
    mic.device = SimpleNamespace(name="Built-in Mic")
    system = FakeSource(pcm(2.5))
    system.device = SimpleNamespace(name="Monitor of Speakers")
    monkeypatch.setattr(audio_devices, "open_sources",
                        lambda mic_name, system_name: {"mic": mic, "system": system})
    real_run = Recorder.run

    def run(self, should_stop):  # stop once the fake audio is used up, as Ctrl+C would
        self.chunk_seconds = 1
        self.finish_timeout = 0
        return real_run(self, should_stop=lambda: mic.done and system.done or should_stop())

    monkeypatch.setattr(Recorder, "run", run)
    assert cli.main(["record", "--title", "Demo",
                     "--env-file", str(tmp_path / "none.env")]) == 0
    out = capsys.readouterr().out
    assert "tell the other participants" in out and "local:7" in out
    (info,) = client.sessions.values()
    assert info["title"] == "Demo" and info["speakers"]["mic"] == "Carlos"
    # 2 tracks x 2 full chunks; the last 0.5 s of each is under a second and dropped
    assert sorted((k[1], k[2]) for k in client.chunks) == [("mic", 0), ("mic", 1),
                                                           ("system", 0), ("system", 1)]
    assert not rec.running_file().exists()


def test_spool_files_are_readable(tmp_path):
    spool = Spool(tmp_path)
    folder = spool.new_session({"id": "abc-12345"})
    spool.add_chunk(folder, "system", 3, 90.0, pcm(1))
    meta = json.loads((folder / "system-00003.json").read_text())
    assert meta == {"track": "system", "idx": 3, "offset": 90.0, "silent": False}
    assert (folder / "system-00003.wav").read_bytes()[:4] == b"RIFF"
    assert wav(1)[:4] == b"RIFF"
