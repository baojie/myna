"""切段：把 VAD 逐帧得分变成一句一句的语音段。

**纯逻辑，不碰音频设备、不碰模型**，喂进去的是 (得分, 帧字节)，吐出来的是
段落。整条常开链路里最容易写错、也最值得单测的就是它——参数差一点，手感
就从「跟得上」变成「老是把话切断」。

状态机（**两侧都要迟滞**，只有一个阈值会在临界点疯狂抖动）：

    静音 ──越过 on 后累计 speech_start_ms（掉到 off 以下三帧才归零）──▶ 说话中
    说话中 ──得分<off 连续 segment_silence_ms──▶ 出段，回到静音
    说话中 ──累计 max_segment_sec──▶ 强制出段，**继续留在说话中**

进入侧那条「掉三帧才归零」不是保险起见：实测 Silero 在一句话内部就会掉到
0.46，硬性的连续计数会被这种抖动打穿，把起判拖后半秒，句首照样被削掉。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass


@dataclass
class Params:
    threshold: float = 0.5
    speech_start_ms: float = 200
    segment_silence_ms: float = 600
    min_segment_ms: float = 400
    max_segment_sec: float = 20
    pre_pad_ms: float = 400

    @property
    def off_threshold(self) -> float:
        """退出语音的门限比进入的低，即迟滞。Silero 官方建议低 0.15，
        照抄——没有它，一句话中间的气口会被判成静音，切得稀碎。"""
        return max(0.05, self.threshold - 0.15)


@dataclass
class Segment:
    pcm: bytes
    duration: float
    reason: str  # silence（说完了）| maxlen（说太久强切）| flush（停止时收尾）


class Segmenter:
    def __init__(self, params: Params, frame_ms: float) -> None:
        self.p = params
        self.frame_ms = frame_ms
        # 前缓冲要装下 pre_pad **加上** speech_start_ms：判定「开始说话」本身就
        # 要花掉 speech_start_ms，那段音频已经在缓冲里了。只按 pre_pad 开缓冲，
        # 真正回补到的只有 pre_pad - speech_start_ms。实测就是这个差额稳定吃掉
        # 每句话的头一个词（「今天天气很好」听成「天气很好」）
        # 上限也有讲究：回补窗口不该超过 segment_silence_ms，否则连着说两句时，
        # 新段的前缓冲会伸回上一段的**语音**里，同一个音被转写两遍
        self._pre = deque(maxlen=max(
            1, int(min(params.pre_pad_ms + params.speech_start_ms,
                       params.segment_silence_ms) / frame_ms)))
        self.reset()

    # ---------- 状态 ----------

    def reset(self) -> None:
        """丢掉当前累积的一切。回声闸门关闭时必须调用——被播报从中间劈开的
        半句话上屏，比干脆丢掉它更糟。"""
        self._buf: list[bytes] = []
        self._speaking = False
        self._speech_run = 0.0   # 累计语音时长，用于判定「开始说话」
        self._dip = 0.0          # 起判过程中连续低于退出门限的时长
        self._silence_run = 0.0  # 连续静音时长，用于判定「说完了」
        # 本段累计的**有效语音**时长。min_segment_ms 判的必须是它而不是缓冲
        # 总长：缓冲里还含着 pre-pad 和尾部静音，128ms 的咳嗽加上 300ms 静音尾
        # 就能凑过门限，误触保护等于形同虚设
        self._voiced = 0.0
        self._pre.clear()

    @property
    def speaking(self) -> bool:
        return self._speaking

    @property
    def buffered_ms(self) -> float:
        return len(self._buf) * self.frame_ms

    @property
    def silence_ms(self) -> float:
        """当前已静音多久。唤醒词模式据此判断该不该退出听写。"""
        return self._silence_run

    # ---------- 主循环 ----------

    def feed(self, score: float, frame: bytes) -> Segment | None:
        p = self.p
        if not self._speaking:
            self._pre.append(frame)
            # 起判也要迟滞。实测 Silero 在一句话内部会掉到 0.46/0.48，若按
            # 「连续 N 帧都 ≥ 阈值」计数，一掉分就归零，起判会被拖后半秒——
            # 症状是每句话开头被削掉，而回补窗口再大也补不回来（它有上限）
            started = score >= p.threshold
            sustained = score >= p.off_threshold and self._speech_run > 0
            if started or sustained:
                self._dip = 0.0
                self._speech_run += self.frame_ms
                if self._speech_run >= p.speech_start_ms:
                    # 从环形前缓冲起步：说话的头 200ms 早已流过去了，
                    # 不回补就会稳定地吞掉每句话的第一个字
                    self._buf = list(self._pre)
                    self._pre.clear()
                    self._speaking = True
                    self._silence_run = 0.0
                    self._voiced = p.speech_start_ms  # 触发进入的那段本身就是语音
            else:
                # 单帧掉到门限以下不算数（气口、清音），连续掉才判定「没在说」
                self._dip += self.frame_ms
                if self._dip >= 3 * self.frame_ms:
                    self._speech_run = 0.0
            return None

        self._buf.append(frame)
        if score >= p.off_threshold:
            self._silence_run = 0.0
            self._voiced += self.frame_ms
        else:
            self._silence_run += self.frame_ms
            if self._silence_run >= p.segment_silence_ms:
                return self._emit("silence")

        if self.buffered_ms >= p.max_segment_sec * 1000:
            # 强切之后**不回到静音态**：人还在说，下一帧就该继续攒
            seg = self._emit("maxlen")
            self._speaking = True
            self._silence_run = 0.0
            return seg
        return None

    def flush(self) -> Segment | None:
        """停止常开模式时收尾，把攒着的半句交出去，不白扔。"""
        return self._emit("flush") if self._speaking else None

    # ---------- 内部 ----------

    def _emit(self, reason: str) -> Segment | None:
        pcm = b"".join(self._buf)
        ms = len(self._buf) * self.frame_ms
        voiced = self._voiced
        self.reset()
        if voiced < self.p.min_segment_ms:
            return None  # 太短判为误触（咳嗽、关门声），静默丢弃
        return Segment(pcm=pcm, duration=ms / 1000.0, reason=reason)
