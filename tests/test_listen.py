"""常开模式测试：模式流转、与按键模式的互斥、段落走完整条转写尾巴。

音频设备和模型全部打桩——这里验的是接线对不对，不是识别准不准。
"""

import time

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


def test_wake_mode_starts_in_waiting_state(d, monkeypatch):
    """唤醒词模式进去时是「在等唤醒词」，不是「在听写」——否则喊一声才开始听
    这个前提就没了。"""
    monkeypatch.setattr("myna.gate.Gate", lambda cfg: FakeGate())
    r = d.set_listen_mode("wake")
    assert r["ok"] and d.listen_mode == "wake"
    assert d.listener.dictating is False
    assert d.status()["dictating"] is False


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


# ---------- 命令词（M2） ----------


@pytest.fixture
def dd(monkeypatch):
    """带打桩注入的 daemon，用来验命令词走完整条投递路径。"""
    for name in ("notify", "recording", "transcribing", "error", "result"):
        monkeypatch.setattr(daemon_mod.notify, name, lambda *a, **k: None)
    dae = Daemon(Config())
    calls = {"inject": [], "press": []}
    monkeypatch.setattr(daemon_mod.inject_mod, "inject",
                        lambda text, cfg: (calls["inject"].append(text),
                                           type("R", (), {"ok": True,
                                                          "on_clipboard": True,
                                                          "detail": "ok"})())[1])
    monkeypatch.setattr(daemon_mod.inject_mod, "press",
                        lambda key: (calls["press"].append(key), True)[1])
    dae.calls = calls
    return dae


def test_enter_command_presses_key_instead_of_typing(dd):
    """说「回车」要按回车键，不是把「回车」两个字打出去。"""
    dd.deliver_text("回车。", mode="talk")
    assert dd.calls["press"] == ["enter"]
    assert dd.calls["inject"] == []


def test_text_is_injected_before_the_key(dd):
    """「……然后回车」：先把话打出去再按回车。顺序反了，前面那句就被留在上一行。"""
    dd.deliver_text("这句话发出去，然后回车", mode="talk")
    assert dd.calls["inject"] == ["这句话发出去，然后"]
    assert dd.calls["press"] == ["enter"]


def test_key_press_failure_is_reported(dd, monkeypatch):
    """按键失败必须说：用户以为按下去了，屏幕上却没有任何痕迹可查。"""
    monkeypatch.setattr(daemon_mod.inject_mod, "press", lambda key: False)
    errs = []
    monkeypatch.setattr(daemon_mod.notify, "error", lambda m: errs.append(m))
    dd.deliver_text("回车", mode="talk")
    assert errs and "enter" in errs[0]


def test_commands_do_not_apply_in_key_mode(dd):
    """按键模式是「按下才录」，说什么就是想打什么——否则「回车」这两个字
    永远打不出来。"""
    dd.deliver_text("回车", mode="key")
    assert dd.calls["inject"] == ["回车"]
    assert dd.calls["press"] == []


def test_stop_word_stops_listening_without_deadlocking(dd, monkeypatch):
    """终止词跑在 listen 的 worker 线程上，而关闭常开模式要 join 这个 worker。
    直接调用就是自己等自己，必须转交别的线程。"""
    monkeypatch.setattr("myna.vad.load", lambda **kw: FakeVad([]))
    monkeypatch.setattr(listen_mod, "AudioStream", FakeStream)
    dd.set_listen_mode("talk")
    assert dd.listen_mode == "talk"

    done = []
    orig = dd.set_listen_mode
    monkeypatch.setattr(dd, "set_listen_mode",
                        lambda m: (done.append(m), orig(m))[1])
    dd.deliver_text("听写结束。", mode="talk")
    for _ in range(200):          # 动作转交了线程，等它落地
        if done:
            break
        time.sleep(0.01)
    assert done == ["off"]
    assert dd.calls["press"] == []      # 终止词不该顺手按个键


def test_plain_sentence_in_talk_mode_is_untouched(dd):
    dd.deliver_text("今天天气很好，我们一起去公园散步吧。", mode="talk")
    assert dd.calls["inject"] == ["今天天气很好，我们一起去公园散步吧。"]
    assert dd.calls["press"] == []


def test_quiet_period_with_high_peak_is_flagged_as_a_bug(listener, caplog):
    """久久不出段时要留证：峰值越过门限却没切出段，那是 bug，不是没人说话。
    这两种情况原先在日志里长得一模一样，「漏了一句」永远查不出是哪一种。"""
    listener.QUIET_REPORT_SEC = 0.0        # 立刻触发，不用真等
    listener.cfg.listen.vad_threshold = 0.35
    listener._quiet_since = 1.0            # 装作已经静了一会儿
    with caplog.at_level("INFO", logger="myna"):
        listener._note_quiet(0.9, emitted=False)
    assert "这是 bug" in caplog.text


def test_quiet_period_with_low_peak_is_reported_as_silence(listener, caplog):
    listener.QUIET_REPORT_SEC = 0.0
    listener.cfg.listen.vad_threshold = 0.35
    listener._quiet_since = 1.0
    with caplog.at_level("INFO", logger="myna"):
        listener._note_quiet(0.05, emitted=False)
    assert "确实没听到说话" in caplog.text


def test_emitting_a_segment_resets_the_quiet_window(listener):
    listener._quiet_since = 1.0
    listener._quiet_peak = 0.9
    listener._note_quiet(0.9, emitted=True)
    assert listener._quiet_peak == 0.0


# ---------- 回声闸门（M3） ----------


class FakeGate:
    def __init__(self):
        self.closed = False
        self.reason = "测试"
        self.manual = False
        self.started = False
        self.stopped = False

    def set_manual(self, on):
        self.manual = on

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


def test_gate_closed_drops_frames_and_discards_the_half_segment(listener,
                                                                monkeypatch):
    """闸门关闭时不能只是丢帧：攒了一半的段必须扔掉。被播报从中间劈开的
    半句话当成完整句子上屏，比干脆丢掉它更糟。"""
    frame = b"\x01\x00" * 512
    monkeypatch.setattr("myna.vad.load", lambda **kw: FakeVad([0.9] * 500))
    monkeypatch.setattr("myna.gate.Gate", lambda cfg: FakeGate())
    listener.set_mode(Mode.TALK)
    for _ in range(40):                 # 说到一半
        listener.fake_stream.push(frame)
    assert listener._seg.speaking

    listener._gate.closed = True        # 机器开始播报
    listener.fake_stream.push(frame)
    assert not listener._seg.speaking   # 半句被扔掉
    assert listener._gated

    listener._gate.closed = False       # 播报结束
    listener.fake_stream.push(frame)
    assert not listener._gated

    listener.set_mode(Mode.OFF)
    assert listener.delivered == []     # 那半句没有变成一段送去识别


def test_gate_is_started_and_stopped_with_the_mode(listener, monkeypatch):
    monkeypatch.setattr("myna.vad.load", lambda **kw: FakeVad([]))
    gates = []
    monkeypatch.setattr("myna.gate.Gate",
                        lambda cfg: (gates.append(FakeGate()), gates[-1])[1])
    listener.set_mode(Mode.TALK)
    assert gates[0].started
    listener.set_mode(Mode.OFF)
    assert gates[0].stopped


def test_manual_mute_survives_turning_listening_off_and_on(d, monkeypatch):
    """手动静音的真值在 daemon 手里：关掉常开模式再打开，用户不会指望
    自己刚设的静音被忘掉。"""
    monkeypatch.setattr("myna.gate.Gate", lambda cfg: FakeGate())
    assert d.set_mute(True)["manual"] is True
    d.set_listen_mode("talk")
    assert d.listener._gate.manual is True
    d.set_listen_mode("off")
    d.set_listen_mode("talk")
    assert d.listener._gate.manual is True


def test_mute_works_before_any_listening_started(d):
    """还没开常开模式时也能设静音，状态查得到。"""
    assert not d.muted
    d.set_mute(True)
    assert d.muted
    d.set_mute(False)
    assert not d.muted


# ---------- 唤醒词模式（M4） ----------


def _wake_listener(listener, monkeypatch, texts):
    """让 listener 进唤醒词模式，转写结果按 texts 依次返回。"""
    monkeypatch.setattr("myna.vad.load", lambda **kw: FakeVad([0.9] * 32 + [0.0] * 40))
    monkeypatch.setattr("myna.gate.Gate", lambda cfg: FakeGate())
    monkeypatch.setattr(listen_mod.notify, "cue", lambda kind: None)
    seq = list(texts)
    listener.transcriber.transcribe = lambda wav: seq.pop(0) if seq else ""
    listener.set_mode(Mode.WAKE)
    return listener


def _say(listener, frames=72):
    frame = b"\x01\x00" * 512
    for _ in range(frames):
        listener.fake_stream.push(frame)


def test_speech_before_the_wake_word_never_reaches_the_screen(listener, monkeypatch):
    """等唤醒词时听到的话只用来比对，绝不上屏。这是「喊一声才开始听」的全部
    意义所在——做不到的话，唤醒词模式和对话模式就没区别了。"""
    _wake_listener(listener, monkeypatch, ["今天天气很好"])
    _say(listener)
    listener.set_mode(Mode.OFF)
    assert listener.delivered == []
    assert not listener.dictating


def test_wake_word_starts_dictation(listener, monkeypatch):
    _wake_listener(listener, monkeypatch, ["小八"])
    _say(listener)
    listener.set_mode(Mode.OFF)
    assert listener.delivered == []      # 光喊唤醒词没有正文，不上屏
    # dictating 在 teardown 时会被清掉，所以这里验的是它确实被唤醒过：
    # 唤醒后紧接着的那段才会上屏，见下一个用例


def test_text_after_the_wake_word_is_dictated(listener, monkeypatch):
    """「小八，帮我写封邮件」——唤醒词后面那半句就是正文，不能扔。"""
    _wake_listener(listener, monkeypatch, ["小八，帮我写封邮件"])
    _say(listener)
    listener.set_mode(Mode.OFF)
    assert [raw for raw, _ in listener.delivered] == ["帮我写封邮件"]
    assert listener.delivered[0][1]["trigger"] == "wake"


def test_speech_right_after_the_wake_word_is_not_swallowed(listener, monkeypatch):
    """喊完唤醒词紧接着就说：第二段入队时 worker 还没转写完唤醒词那段，
    钉住的 dictating 仍是假。若只看钉住的那个，这句话就被当成没唤醒而吞掉。"""
    _wake_listener(listener, monkeypatch, ["小八", "帮我写封邮件"])
    listener._vad.scores = ([0.9] * 32 + [0.0] * 40) * 2
    _say(listener)                      # 第一段：唤醒词
    _say(listener)                      # 第二段：紧跟着的正文
    listener.set_mode(Mode.OFF)
    assert [raw for raw, _ in listener.delivered] == ["帮我写封邮件"]


def test_dictation_times_out_back_to_waiting(listener, monkeypatch):
    """听写中静了太久就收尾，回到等唤醒词——否则「喊一声才开始听」就没意义了。"""
    _wake_listener(listener, monkeypatch, [])
    monkeypatch.setattr(listener, "_notify_change", lambda: None)
    listener._dictating = True
    listener._last_voice = time.monotonic() - 999
    listener._check_dictation_timeout()
    assert not listener.dictating


def test_dictation_does_not_time_out_while_still_talking(listener, monkeypatch):
    _wake_listener(listener, monkeypatch, [])
    listener._dictating = True
    listener._last_voice = time.monotonic()
    listener._check_dictation_timeout()
    assert listener.dictating


def test_dictating_flag_is_pinned_at_enqueue_time(listener, monkeypatch):
    """dictating 要在入队时钉住：转写完成时状态可能已经变了（听写刚好超时
    收尾），那这段话就会被错误地扔掉。"""
    _wake_listener(listener, monkeypatch, ["帮我写封邮件"])
    listener._dictating = True
    listener._last_voice = time.monotonic()
    _say(listener)
    listener._dictating = False          # 转写还没跑完就超时收尾了
    listener.set_mode(Mode.OFF)
    assert [raw for raw, _ in listener.delivered] == ["帮我写封邮件"]


def test_stop_word_in_wake_mode_returns_to_waiting_not_off(dd, monkeypatch):
    """唤醒词模式下「停」的意思是回到等唤醒词，不是把麦克风关掉——那是这个
    模式的常态，喊一声就能再回来。对话模式没有这个中间态，「停」只能是彻底停。"""
    monkeypatch.setattr("myna.vad.load", lambda **kw: FakeVad([]))
    monkeypatch.setattr("myna.gate.Gate", lambda cfg: FakeGate())
    monkeypatch.setattr(listen_mod.notify, "cue", lambda kind: None)
    monkeypatch.setattr(listen_mod, "AudioStream", FakeStream)
    dd.set_listen_mode("wake")
    dd.listener._dictating = True

    dd.deliver_text("听写结束。", mode="wake")
    assert dd.listen_mode == "wake"          # 模式没关
    assert dd.listener.dictating is False    # 但回到了等唤醒词


def test_dictation_silence_default_leaves_room_to_think():
    """3 秒不够：人组织语言的停顿轻易超过三秒，收得太早，用户想好开口时它已经
    不听了，那句话会被当成「没命中唤醒词」直接吞掉——实测栽过。"""
    from myna.config import Config as C

    assert C().listen.silence_ms >= 8000
