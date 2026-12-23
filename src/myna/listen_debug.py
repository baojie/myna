"""对话模式调参诊断：把 VAD 的真实分数曲线和切段决策直接打在终端上。

漏字这类问题不能靠猜参数：同一套阈值在不同麦克风、不同音量、不同房间底噪
下表现能差很远。这里让人对着麦克风说话，把每一刻的分数、切段判定、以及
**被丢弃的片段**都打出来，参数该往哪调一眼就看得见。

不连 daemon、不加载识别模型，可以在服务照常运行时单独跑（但两者会抢麦克风，
所以跑之前要先 myna listen off）。
"""

from __future__ import annotations

import sys
import threading
import time

from .config import Config
from .segmenter import Params, Segmenter
from .stream import FRAME_MS, AudioStream


def _bar(score: float, width: int = 24) -> str:
    n = int(score * width)
    return "█" * n + "·" * (width - n)


def run(cfg: Config, seconds: float = 30.0) -> int:
    p = Params(threshold=cfg.listen.vad_threshold,
               speech_start_ms=cfg.listen.speech_start_ms,
               segment_silence_ms=cfg.listen.segment_silence_ms,
               min_segment_ms=cfg.listen.min_segment_ms,
               max_segment_sec=cfg.listen.max_segment_sec,
               pre_pad_ms=cfg.listen.pre_pad_ms,
               orphan_gap_ms=cfg.listen.orphan_gap_ms)

    from . import vad as vad_mod

    v = vad_mod.load()
    seg = Segmenter(p, FRAME_MS)
    print(f"VAD：{type(v).__name__}    进入门限 {p.threshold:.2f} / "
          f"退出门限 {p.off_threshold:.2f} / 切句静音 {p.segment_silence_ms:.0f}ms / "
          f"最短有效语音 {p.min_segment_ms:.0f}ms")
    print(f"对着麦克风说话，{seconds:.0f} 秒后自动结束（Ctrl+C 提前停）。\n")

    stats = {"frames": 0, "above_on": 0, "above_off": 0, "peak": 0.0,
             "segments": 0, "dropped": 0, "voiced_sum": 0.0}
    t0 = time.monotonic()
    done = threading.Event()
    # 每 10 帧（约 0.32s）打一行，够看清一句话的起伏又不刷屏
    state = {"i": 0, "acc": 0.0, "peak": 0.0}

    def on_frame(frame: bytes) -> None:
        try:
            score = v.score(frame)
        except Exception as e:
            print(f"VAD 出错：{e}", file=sys.stderr)
            return
        stats["frames"] += 1
        stats["peak"] = max(stats["peak"], score)
        if score >= p.threshold:
            stats["above_on"] += 1
        if score >= p.off_threshold:
            stats["above_off"] += 1

        before_speaking = seg.speaking
        before_voiced = seg._voiced
        out = seg.feed(score, frame)

        state["i"] += 1
        state["acc"] += score
        state["peak"] = max(state["peak"], score)
        if state["i"] >= 10:
            t = time.monotonic() - t0
            mark = "说话中" if seg.speaking else ("起判中" if seg._speech_run > 0 else "  静  ")
            print(f"  {t:5.1f}s  峰值 {state['peak']:.2f} 均 {state['acc']/state['i']:.2f} "
                  f"{_bar(state['peak'])}  {mark}")
            state.update(i=0, acc=0.0, peak=0.0)

        if out is not None:
            stats["segments"] += 1
            stats["voiced_sum"] += out.duration
            print(f"  ✂  切出一段 {out.duration:.2f}s（{out.reason}）")
        elif before_speaking and not seg.speaking:
            # feed 里出过段但被 min_segment_ms 丢了（续尾规则也没救下）
            stats["dropped"] += 1
            print(f"  ✗  丢弃一段：有效语音只有 {before_voiced:.0f}ms，"
                  f"不到 min_segment_ms={p.min_segment_ms:.0f}ms，"
                  f"且距上一段超过 {p.orphan_gap_ms:.0f}ms（判为噪声而非续尾）")

        if time.monotonic() - t0 >= seconds:
            done.set()

    stream = AudioStream()
    stream.subscribe(on_frame)
    stream.start()
    try:
        done.wait(seconds + 5)
    except KeyboardInterrupt:
        pass
    finally:
        stream.stop()

    tail = seg.flush()
    if tail is not None:
        stats["segments"] += 1
        print(f"  ✂  收尾一段 {tail.duration:.2f}s")

    f = max(1, stats["frames"])
    print(f"\n统计：{stats['frames']} 帧（{stats['frames']*FRAME_MS/1000:.1f}s）"
          f"    峰值分数 {stats['peak']:.2f}")
    print(f"  越过进入门限 {p.threshold:.2f} 的帧：{stats['above_on']*100//f}%"
          f"    越过退出门限 {p.off_threshold:.2f} 的帧：{stats['above_off']*100//f}%")
    print(f"  切出 {stats['segments']} 段，丢弃 {stats['dropped']} 段")

    print("\n怎么读这些数：")
    if stats["peak"] < 0.5:
        print(f"  ⚠ 峰值只有 {stats['peak']:.2f}——说话时 VAD 就没怎么亮过。"
              "多半是麦克风增益太低或选错了输入设备，先调系统音量，"
              "光调 vad_threshold 治标不治本。")
    elif stats["above_on"] * 100 // f < 5:
        print("  ⚠ 越线的帧太少，说话被当成了静音：调低 [listen] vad_threshold（如 0.35）。")
    if stats["dropped"]:
        print(f"  ⚠ 有 {stats['dropped']} 段因为太短被丢：这就是「说了但没出字」。"
              "若那确实是你说的话，调低 min_segment_ms 或调大 orphan_gap_ms。")
    if stats["segments"] and stats["voiced_sum"] / stats["segments"] < 1.0:
        print("  ⚠ 平均段长不到 1 秒，句子多半被拦腰切断："
              "调大 segment_silence_ms，给句中的气口留余地。")
    print(f"  参考：本次切出的段平均 "
          f"{stats['voiced_sum']/max(1, stats['segments']):.1f}s。"
          "句子被拦腰切断的样子是段长明显短于你说的一句话。")
    print("  改完写进 ~/.config/myna/config.toml 的 [listen] 段，再跑一次对比。")
    return 0
