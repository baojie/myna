"""切段逻辑测试。喂人造的 VAD 得分序列，验边界、padding 与各种超时。

这是常开模式里最容易写错的一块：参数差一点，手感就从「跟得上」变成
「老把话切断」。所以不测音频设备，只测这台状态机。
"""

from myna.segmenter import Params, Segmenter

FRAME_MS = 32.0
FRAME = b"\x01\x00" * 512  # 内容无所谓，只当可数的载荷


def feed(seg, score, ms):
    """按毫秒喂固定得分，返回这期间吐出的所有段。"""
    out = []
    for _ in range(int(ms / FRAME_MS)):
        s = seg.feed(score, FRAME)
        if s is not None:
            out.append(s)
    return out


def make(**kw):
    defaults = dict(speech_start_ms=100, segment_silence_ms=300,
                    min_segment_ms=200, max_segment_sec=2, pre_pad_ms=96)
    defaults.update(kw)          # 让用例能覆盖任何一个默认值，而不只是追加
    return Segmenter(Params(**defaults), FRAME_MS)


def test_speech_then_silence_emits_one_segment():
    seg = make()
    assert feed(seg, 0.0, 500) == []          # 一直静音，什么都不出
    assert feed(seg, 0.9, 1000) == []         # 说话中，还没切
    assert seg.speaking
    out = feed(seg, 0.0, 400)                 # 静音够久 → 出段
    assert len(out) == 1
    assert out[0].reason == "silence"
    assert not seg.speaking


def test_pre_pad_is_prepended():
    """段首必须带上说话前那几帧，否则每句话的第一个字会被稳定吞掉。"""
    seg = make()
    feed(seg, 0.9, 1000)
    out = feed(seg, 0.0, 400)
    frames = len(out[0].pcm) // len(FRAME)
    # 1000ms 语音 + 300ms 静音尾 ≈ 40 帧，pre_pad 3 帧另计
    assert frames > int(1000 / FRAME_MS)


def test_short_blip_is_dropped():
    """咳嗽、关门声：够长到触发「开始说话」，但整段短于 min_segment_ms。"""
    seg = make()
    assert feed(seg, 0.9, 128) == []
    assert feed(seg, 0.0, 400) == []
    assert not seg.speaking


def test_brief_pause_does_not_split():
    """句中气口（短于 segment_silence_ms）不该把一句话劈成两半。"""
    seg = make()
    feed(seg, 0.9, 500)
    assert feed(seg, 0.0, 200) == []   # 200ms < 300ms 阈值
    assert seg.speaking
    feed(seg, 0.9, 500)
    out = feed(seg, 0.0, 400)
    assert len(out) == 1


def test_hysteresis_keeps_speech_alive():
    """得分掉到进入阈值以下、但还在退出阈值之上时，仍算在说话。"""
    seg = make(threshold=0.5)
    feed(seg, 0.9, 300)
    feed(seg, 0.4, 500)               # 0.4 < 0.5 但 > off_threshold(0.35)
    assert seg.speaking
    assert seg.silence_ms == 0.0


def test_max_length_forces_cut_and_keeps_listening():
    """说太久强切，但**不能**因此回到静音态——人还在说，下一帧就该接着攒。"""
    seg = make()
    out = feed(seg, 0.9, 3000)
    assert len(out) == 1
    assert out[0].reason == "maxlen"
    assert seg.speaking                # 关键：强切后继续听
    assert feed(seg, 0.0, 400)[0].reason == "silence"


def test_reset_discards_partial_segment():
    """回声闸门关闭时用的：半句话丢掉，好过让它当完整句子上屏。"""
    seg = make()
    feed(seg, 0.9, 1000)
    seg.reset()
    assert not seg.speaking
    assert feed(seg, 0.0, 400) == []


def test_flush_returns_tail():
    seg = make()
    feed(seg, 0.9, 1000)
    tail = seg.flush()
    assert tail is not None and tail.reason == "flush"
    assert seg.flush() is None


def test_pre_roll_never_reaches_into_previous_speech():
    """回补窗口不能超过切段静音阈值，否则连说两句时同一个音会被转两遍。"""
    p = Params(speech_start_ms=200, segment_silence_ms=300, pre_pad_ms=1000)
    seg = Segmenter(p, FRAME_MS)
    assert seg._pre.maxlen <= int(p.segment_silence_ms / FRAME_MS)


def test_dip_during_onset_does_not_restart_the_counter():
    """起判也要迟滞：实测 Silero 在一句话内部会掉到 0.46，硬性「连续 N 帧
    ≥ 阈值」会一掉分就归零，把起判拖后半秒，句首被稳定削掉。"""
    seg = make(threshold=0.5)          # speech_start_ms=100，即约 4 帧
    seg.feed(0.9, FRAME)               # 起头
    seg.feed(0.4, FRAME)               # 掉到阈值下但仍在退出门限(0.35)之上
    seg.feed(0.9, FRAME)
    seg.feed(0.9, FRAME)
    assert seg.speaking                 # 没有被那一帧掉分打断


def test_sustained_drop_does_restart_the_counter():
    """连续掉到退出门限之下，说明刚才那下不是语音（关门声之类）。"""
    seg = make(threshold=0.5)
    seg.feed(0.9, FRAME)
    for _ in range(3):
        seg.feed(0.0, FRAME)
    seg.feed(0.9, FRAME)
    seg.feed(0.9, FRAME)
    assert not seg.speaking             # 计数已归零，还没攒够 100ms


def test_short_tail_right_after_a_segment_is_kept():
    """一句话被气口切成两截时，后半截往往很短。它不是噪声，是用户说过的话——
    丢掉它就是「说的话有漏掉的」，而且丢得悄无声息。"""
    seg = make(orphan_gap_ms=2000)
    feed(seg, 0.9, 1000)
    assert len(feed(seg, 0.0, 400)) == 1        # 前半截正常出段
    feed(seg, 0.9, 128)                          # 后半截只有 128ms 有效语音
    out = feed(seg, 0.0, 400)
    assert len(out) == 1                         # 仍然留下


def test_short_blip_long_after_a_segment_is_still_dropped():
    """离上一段很远的短促声响还是噪声——咳嗽不会正好发生在你刚说完的两秒内。"""
    seg = make(orphan_gap_ms=500)
    feed(seg, 0.9, 1000)
    feed(seg, 0.0, 400)
    feed(seg, 0.0, 1000)                         # 静静过了一段时间
    feed(seg, 0.9, 128)
    assert feed(seg, 0.0, 400) == []


def test_first_ever_blip_is_dropped():
    """开机第一声咳嗽没有「上一段」可续，照常丢弃。"""
    seg = make()
    feed(seg, 0.9, 128)
    assert feed(seg, 0.0, 400) == []


def test_short_fragment_is_held_and_merged_into_the_next_segment():
    """短片段不直接扔。判断「这 200ms 是噪声还是一个短词」本来就不可靠，而两种
    误判代价不对等：错留噪声顶多多几个废字，错丢语音则是话永远没了。"""
    seg = make(orphan_gap_ms=3000)
    feed(seg, 0.9, 128)                 # 一小截，短于 min_segment_ms
    assert feed(seg, 0.0, 400) == []    # 不出段
    assert seg._held                    # 但攒着了
    feed(seg, 0.9, 1000)                # 接着说
    out = feed(seg, 0.0, 400)
    assert len(out) == 1
    assert not seg._held                # 已经并进去了
    # 并进去的音频确实在段里：段长比单说这 1000ms 要长
    assert out[0].duration > 1.0


def test_held_fragment_expires_if_no_speech_follows():
    """久久等不到下文，说明它确实只是一声响动，这时才真的丢。"""
    seg = make(orphan_gap_ms=300)
    feed(seg, 0.9, 128)
    feed(seg, 0.0, 400)
    assert seg._held
    feed(seg, 0.0, 500)                 # 静静过了超过 orphan_gap_ms
    assert not seg._held


def test_held_fragment_counts_toward_min_length():
    """攒下的那截也是语音，不能白算作静音——否则两个都不够长的半截凑到一起
    仍然不够长，等于还是丢了。"""
    seg = make(min_segment_ms=300, orphan_gap_ms=3000)
    feed(seg, 0.9, 200)                 # 200ms，不够
    feed(seg, 0.0, 400)
    feed(seg, 0.9, 200)                 # 又 200ms，单看还是不够
    out = feed(seg, 0.0, 400)
    assert len(out) == 1                # 合起来够了，出段


def test_off_threshold_scales_with_threshold():
    """退出门限按比例缩放。阈值降到 0.35 后固定减 0.15 只剩 0.20，贴着底噪走，
    一有空调声就永远退不出语音态。"""
    assert Params(threshold=0.5).off_threshold == 0.3
    assert abs(Params(threshold=0.35).off_threshold - 0.21) < 1e-9
