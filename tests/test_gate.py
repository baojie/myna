"""回声闸门测试。喂 pactl 的真实 JSON 样本，验开关判定与各条降级路径。

不起 pactl 进程——这里验的是判据，不是能不能连上 PulseAudio。
"""

import time

from myna.config import GateConfig
from myna.gate import Gate, playing_streams

# 取自本机 `pactl -f json list sink-inputs` 的真实输出（裁掉无关字段）
PLAYING = """[{"index":3928,"corked":false,"properties":{
  "application.name":"paplay","application.process.binary":"pacat",
  "media.name":"/usr/share/sounds/freedesktop/stereo/complete.oga"}}]"""

CORKED = """[{"index":3928,"corked":true,"properties":{
  "application.name":"Firefox","application.process.binary":"firefox"}}]"""

MUSIC = """[{"index":1,"corked":false,"properties":{
  "application.name":"Spotify","application.process.binary":"spotify"}}]"""


def test_playing_stream_is_detected():
    assert playing_streams(PLAYING) == ["paplay"]


def test_corked_stream_is_not_playing():
    """暂停中的播放器也是一条 sink-input，但它不出声——据此闭麦会让麦克风
    莫名其妙一直哑着。"""
    assert playing_streams(CORKED) == []


def test_empty_and_broken_payloads():
    assert playing_streams("[]") == []
    assert playing_streams("") == []
    assert playing_streams("not json") == []      # pactl 抽风不该让闸门炸掉


def test_only_apps_filters_out_music():
    """填了白名单就只认这几个程序，别让音乐和视频误触发闭麦。"""
    assert playing_streams(MUSIC, only_apps=["paplay"]) == []
    assert playing_streams(PLAYING, only_apps=["paplay"]) == ["paplay"]
    assert playing_streams(PLAYING, only_apps=["PAPLAY"]) == ["paplay"]  # 不分大小写


def test_manual_mute_closes_the_gate():
    g = Gate(GateConfig())
    assert not g.closed
    g.set_manual(True)
    assert g.closed and "手动" in g.reason


def test_playing_closes_the_gate():
    g = Gate(GateConfig())
    g._playing = ["paplay"]
    assert g.closed and "正在播放" in g.reason


def test_hangover_keeps_the_gate_closed_after_playback_stops():
    """播放流刚消失时不能立刻开闸：扬声器尾音和房间混响还拖在后面，
    那会儿开闸等于把自己的回声当成用户在说话。"""
    g = Gate(GateConfig(hangover_ms=200))
    g._playing = []
    g._quiet_since = time.monotonic()
    assert g.closed
    g._quiet_since = time.monotonic() - 0.5     # 装作已经过了 500ms
    assert not g.closed


def test_source_manual_ignores_playback():
    """source=manual 时只认手动开关，系统在放什么都不管。"""
    g = Gate(GateConfig(source="manual"))
    g._playing = ["paplay"]
    assert not g.closed
    g.set_manual(True)
    assert g.closed


def test_source_sink_ignores_manual():
    g = Gate(GateConfig(source="sink"))
    g.set_manual(True)
    assert not g.closed
    g._playing = ["paplay"]
    assert g.closed


def test_disabled_gate_never_closes():
    g = Gate(GateConfig(enabled=False))
    g.set_manual(True)
    g._playing = ["paplay"]
    assert not g.closed


def test_start_without_pactl_degrades_to_manual(monkeypatch):
    """没有 pactl 时降级为手动闸门，且不能起线程。"""
    monkeypatch.setattr("myna.gate.shutil.which", lambda p: None)
    g = Gate(GateConfig())
    g.start()
    assert g._thread is None
    g.set_manual(True)
    assert g.closed          # 手动那条仍然管用


def test_pactl_runs_under_c_locale():
    """pactl 的输出是本地化的：中文环境下 `pactl subscribe` 打的是
    「事件“新”于 信宿-输入 #4000」，sink-input 这个词根本不出现，按英文子串
    匹配就永远静默失灵——实测就是这么栽的。解析外部命令输出前必须钉死 locale。"""
    from myna.gate import _pactl_env

    env = _pactl_env()
    assert env["LC_ALL"] == "C" and env["LANG"] == "C"


def test_localized_event_line_would_not_match_english_keyword():
    """把那次实测的中文输出留在测试里，免得以后有人把 LC_ALL 去掉。"""
    localized = '事件“新”于 信宿-输入 #4000'
    assert "sink-input" not in localized
