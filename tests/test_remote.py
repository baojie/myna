"""远程识别：用一个假 Transcriber 起真 HTTP 服务，测客户端的顺序与回退。"""

import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from myna import config as config_mod
from myna.asr import Loaded, Transcriber
from myna.remote import RemoteAsr, RemoteError, _make_handler


class FakeTranscriber:
    def __init__(self, text="你好"):
        self.text = text
        self.loaded = Loaded(model=None, name="fake-model", device="cuda",
                             compute_type="fp16", degraded=False)
        self.calls = []

    def transcribe(self, wav: Path) -> str:
        self.calls.append(wav.read_bytes())
        return self.text


@pytest.fixture
def server():
    started = []

    def start(text="你好"):
        tr = FakeTranscriber(text)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(tr, threading.Lock()))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}", tr

    yield start
    for s in started:
        s.shutdown()
        s.server_close()


def _dead_url():
    # 绑一个端口再关掉，得到一个确定没人听的端口
    s = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = s.server_address[1]
    s.server_close()
    return f"http://127.0.0.1:{port}"


def test_roundtrip(server, tmp_path):
    url, tr = server("散步")
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF" + b"\0" * 2000)
    assert RemoteAsr([url]).transcribe(wav) == "散步"
    assert tr.calls == [wav.read_bytes()]


def test_falls_back_and_promotes_working_server(server, tmp_path):
    url, _ = server("ok")
    dead = _dead_url()
    r = RemoteAsr([dead, url], connect_timeout=1)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x" * 2000)
    assert r.transcribe(wav) == "ok"
    assert r.servers[0] == url  # 成功过的排到最前
    assert r.last_server == url


def test_all_dead_raises(tmp_path):
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x" * 2000)
    with pytest.raises(RemoteError):
        RemoteAsr([_dead_url()], connect_timeout=1).transcribe(wav)


def test_transcriber_uses_remote_without_loading_model(server, tmp_path):
    url, _ = server(" 远程 ")
    cfg = config_mod.Config()
    cfg.asr.servers = [url]
    tr = Transcriber(cfg)
    assert tr.load().device == "remote"
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x" * 2000)
    assert tr.transcribe(wav) == "远程"
    with pytest.raises(RuntimeError):
        tr.switch("small")


def test_config_reads_servers(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[asr]\nservers = ["http://a:1", "http://b:2"]\n', encoding="utf-8")
    assert config_mod.load(p).asr.servers == ["http://a:1", "http://b:2"]


def test_server_refuses_to_start_when_self_test_fails(monkeypatch):
    """模型能加载但一转写就报错时（如依赖版本不对），不能让 /health 报 ok。"""
    from myna import asr as asr_mod
    from myna import remote

    class Broken(FakeTranscriber):
        def __init__(self, cfg):
            super().__init__()

        def load(self):
            return self.loaded

        def transcribe(self, wav):
            raise AttributeError("no attribute 'encode'")

    monkeypatch.setattr(asr_mod, "Transcriber", Broken)
    monkeypatch.setattr(remote, "ThreadingHTTPServer",
                        lambda *a: pytest.fail("试转写没过，不该开口监听"))
    assert remote.serve(config_mod.Config(), "127.0.0.1", 0) == 1


def test_self_test_sends_valid_wav():
    import io
    import wave

    from myna.remote import self_test

    tr = FakeTranscriber()
    self_test(tr)
    with wave.open(io.BytesIO(tr.calls[0])) as w:
        assert w.getframerate() == 16000 and w.getnframes() == 16000
