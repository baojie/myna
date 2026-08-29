"""常开模式测试：模式流转、与按键模式的互斥、段落走完整条转写尾巴。

音频设备和模型全部打桩——这里验的是接线对不对，不是识别准不准。
"""

import pytest

from myna import daemon as daemon_mod
from myna import listen as listen_mod
from myna.config import Config
from myna.daemon import Daemon, State
from myna.listen import Listener, Mode
from myna.segmenter import Segment


class FakeStream:
    """假采集：不起 ffmpeg，测试自己决定什么时候「有一帧进来」。"""

    def __init__(self):
        self.subs = []
        self.started = False

    def subscribe(self, cb):
        self.subs.append(cb)

    def unsubscribe(self, cb):
        if cb in self.subs:
            self.subs.remove(cb)

    def start(self, on_fatal=None):
        self.started = True

    def stop(self):
        self.started = False

    def push(self, frame):
        for cb in list(self.subs):
            cb(frame)


class FakeVad:
    def __init__(self, scores):
        self.scores = list(scores)

    def reset(self):
        pass

    def score(self, frame):
        return self.scores.pop(0) if self.scores else 0.0


class FakeTranscriber:
    loaded = None

    def __init__(self, text="你好"):
        self.text = text
        self.calls = []

    def transcribe(self, wav):
        self.calls.append(str(wav))
        return self.text


@pytest.fixture
def listener(monkeypatch):
    monkeypatch.setattr(listen_mod.notify, "error", lambda *a, **k: None)
    monkeypatch.setattr(listen_mod.notify, "notify", lambda *a, **k: None)
    stream = FakeStream()
    delivered = []
    lis = Listener(Config(), FakeTranscriber(),
                   lambda raw, **kw: delivered.append((raw, kw)),
                   stream=stream)
    lis.delivered = delivered
    lis.fake_stream = stream
    return lis


def test_talk_mode_starts_and_stops_stream(listener, monkeypatch):
    monkeypatch.setattr(listen_mod, "__name__", listen_mod.__name__)  # no-op
    monkeypatch.setattr("myna.vad.load", lambda **kw: FakeVad([]))
    listener.set_mode(Mode.TALK)
    assert listener.active and listener.fake_stream.started
    listener.set_mode(Mode.OFF)
    assert not listener.active and not listener.fake_stream.started


def test_segment_goes_through_transcribe_and_deliver(listener, monkeypatch):
    """一段语音切出来后：写 wav → 转写 → 交给 deliver，且临时文件被删掉。"""
    frame = b"\x01\x00" * 512
    # 说话 1s（约 32 帧）后静音 1s，足够触发一次 silence 切段
    monkeypatch.setattr("myna.vad.load", lambda **kw: FakeVad([0.9] * 32 + [0.0] * 40))
    listener.set_mode(Mode.TALK)
    for _ in range(72):
        listener.fake_stream.push(frame)
    listener.set_mode(Mode.OFF)  # teardown 会等 worker 把队列跑完

    assert len(listener.delivered) == 1
    raw, kw = listener.delivered[0]
    assert raw == "你好"
    assert kw["mode"] == "talk" and kw["trigger"] == "silence"
    assert not kw["wav"].exists()  # 转写完必须删，tmpfs 不是垃圾场


def test_flush_on_stop_keeps_the_half_sentence(listener, monkeypatch):
    """停止时攒着的半句不白扔。"""
    frame = b"\x01\x00" * 512
    monkeypatch.setattr("myna.vad.load", lambda **kw: FakeVad([0.9] * 200))
    listener.set_mode(Mode.TALK)
    for _ in range(40):
        listener.fake_stream.push(frame)
    listener.set_mode(Mode.OFF)
    assert [kw["trigger"] for _, kw in listener.delivered] == ["flush"]


# ---------- daemon 层 ----------


@pytest.fixture
def d(monkeypatch):
    for name in ("notify", "recording", "transcribing", "error", "result"):
        monkeypatch.setattr(daemon_mod.notify, name, lambda *a, **k: None)
    dae = Daemon(Config())
    monkeypatch.setattr("myna.vad.load", lambda **kw: FakeVad([]))
    monkeypatch.setattr(listen_mod, "AudioStream", FakeStream)
    return dae


def test_listen_mode_round_trip(d):
    assert d.listen_mode == "off"
    assert d.set_listen_mode("talk")["mode"] == "talk"
    assert d.status()["mode"] == "talk"
    assert d.set_listen_mode("off")["mode"] == "off"


def test_unknown_mode_rejected(d):
    r = d.set_listen_mode("聊天")
    assert not r["ok"] and "不认识" in r["error"]


def test_toggle_becomes_kill_switch_while_listening(d):
    """常开模式下按快捷键 = 熄火，不是开始录音。慌乱时唯一会按的键得管用。"""
    d.set_listen_mode("talk")
    r = d.toggle()
    assert r["ok"] and r["mode"] == "off"
    assert d.state is State.IDLE


def test_push_to_talk_refused_while_listening(d):
    """两路 ffmpeg 抢同一个麦克风源，不赌 pulse 允许。"""
    d.set_listen_mode("talk")
    r = d.start()
    assert not r["ok"] and "常开模式" in r["error"]


def test_mode_switch_refused_while_recording(d):
    d._set_state(State.RECORDING)
    r = d.set_listen_mode("talk")
    assert not r["ok"] and "稍后" in r["error"]


def test_wake_mode_refused_until_implemented(d):
    """唤醒词引擎还没有。放行等于麦克风开着却什么也不做——最不该有的状态。"""
    r = d.set_listen_mode("wake")
    assert not r["ok"] and "尚未实现" in r["error"]
    assert d.listen_mode == "off"


def test_restart_after_stop_still_works(listener, monkeypatch):
    """开→关→再开。上一轮残留的毒丸会让新 worker 一上来就退出，
    症状是「开了对话模式但永远不出字」，日志里却一切正常。"""
    frame = b"\x01\x00" * 512
    monkeypatch.setattr("myna.vad.load",
                        lambda **kw: FakeVad(([0.9] * 32 + [0.0] * 40) * 2))
    for _ in range(2):
        listener.set_mode(Mode.TALK)
        for _ in range(72):
            listener.fake_stream.push(frame)
        listener.set_mode(Mode.OFF)
    assert len(listener.delivered) == 2   # 两轮都出了段
