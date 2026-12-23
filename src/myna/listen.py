"""常开模式管理器：把采集、VAD、切段、转写串起来。

daemon 只跟它打交道，不直接碰 stream/vad/segmenter。

两条纪律：

1. **切段在采集线程里做，转写在 worker 线程里做。** VAD 单帧不到 1ms，放在
   采集线程没问题；转写是几百毫秒级的，放进去会直接把音频流堵死。
2. **转写期间不改 daemon 状态。** 这是和按键模式最大的区别：按键模式转写时
   进 TRANSCRIBING 并拒绝新录音，常开模式必须边转写边继续收音，否则说话人
   稍快一点就丢句子。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import wave
from enum import Enum
from pathlib import Path

from . import notify
from .config import Config, runtime_dir
from .segmenter import Params, Segment, Segmenter
from .stream import FRAME_MS, SAMPLE_RATE, AudioStream

log = logging.getLogger("myna")


class Mode(str, Enum):
    OFF = "off"
    WAKE = "wake"    # 等唤醒词（M4）
    TALK = "talk"    # 对话模式：一直听，按停顿切句


def parse_mode(name: str) -> Mode:
    try:
        return Mode(name.strip().lower())
    except ValueError:
        raise ValueError(f"不认识的模式：{name}（可用：off / wake / talk）") from None


def write_wav(pcm: bytes, path: Path) -> Path:
    """段落落成 wav。

    刻意走文件而不是内存数组：两个 ASR 后端都吃文件路径，改成喂数组要各改
    一遍、还得绕开 qwen3 的 _load_audio，风险远大于收益。写的是 tmpfs
    （runtime_dir），代价是微秒级。
    """
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return path


class Listener:
    """常开模式。deliver 由 daemon 提供，签名见 Daemon.deliver_text。"""

    def __init__(self, cfg: Config, transcriber, deliver,
                 on_change=None, stream: AudioStream | None = None) -> None:
        self.cfg = cfg
        # 手动静音的真值在 daemon 手里（关掉常开模式再打开也该记得），
        # 这里只是把它带给每次新建的 Gate
        self.manual_mute = False
        self.transcriber = transcriber
        self.deliver = deliver
        self.on_change = on_change
        self.mode = Mode.OFF
        self._stream = stream if stream is not None else AudioStream()
        self._vad = None
        self._seg: Segmenter | None = None
        # 队列里存 (模式, 段)：模式必须在**入队时**钉住。转写完成时再去读
        # self.mode 已经晚了——那会儿用户可能已经关掉常开模式，于是 talk
        # 模式录下的段被记成 off，日后翻历史调阈值就查无对证
        self._q: "queue.Queue[tuple[str, bool, Segment] | None]" = queue.Queue()
        self._worker: threading.Thread | None = None
        self._lock = threading.Lock()
        self._counter = 0
        # 静默期取证：「你没说话」和「我没听见」在日志里长得一模一样，
        # 于是「漏掉了一句」永远查不出是哪一种。记下这段时间 VAD 的峰值，
        # 就能把两者分开——峰值贴地是真没声音，峰值很高却没出段才是 bug
        self._quiet_since = 0.0
        self._quiet_peak = 0.0
        self._gate = None
        self._gated = False   # 闸门当前是否关着，用来只在翻转时做动作
        self._wake = None
        # 唤醒词模式下的子状态：等唤醒词（False）还是正在听写（True）。
        # 它不是一个独立的 Mode——麦克风、切段、闸门这些在两种子状态下完全
        # 一样，差别只在「转写出来的话是拿去比对唤醒词，还是直接上屏」
        self._dictating = False
        self._last_voice = 0.0   # 最后一次听到说话的时刻，用于听写超时收尾

    # ---------- 对外 ----------

    @property
    def active(self) -> bool:
        return self.mode is not Mode.OFF

    @property
    def queue_depth(self) -> int:
        return self._q.qsize()

    @property
    def mode_is_wake(self) -> bool:
        return self.mode is Mode.WAKE

    def end_dictation(self) -> None:
        """结束本次听写，回到等唤醒词。终止词命中时用。"""
        if not self._dictating:
            return
        self._dictating = False
        notify.cue("done")
        self._notify_change()

    @property
    def dictating(self) -> bool:
        """唤醒词模式下是否正在听写（相对于「在等唤醒词」）。"""
        return self._dictating

    @property
    def muted(self) -> bool:
        """闸门当前是否关着。没在常开模式时以手动开关为准。"""
        return self._gate.closed if self._gate is not None else self.manual_mute

    def set_manual_mute(self, on: bool) -> None:
        self.manual_mute = bool(on)
        if self._gate is not None:
            self._gate.set_manual(on)

    def set_mode(self, mode: Mode) -> None:
        with self._lock:
            if mode is self.mode:
                return
            if mode is Mode.OFF:
                self._teardown()
            else:
                if self.mode is Mode.OFF:
                    self._setup()
                self.mode = mode
                if self._seg is not None:
                    self._seg.reset()
                if self._vad is not None:
                    self._vad.reset()
        self._notify_change()

    def shutdown(self) -> None:
        with self._lock:
            self._teardown()

    def params(self) -> Params:
        c = self.cfg.listen
        return Params(threshold=c.vad_threshold,
                      speech_start_ms=c.speech_start_ms,
                      segment_silence_ms=c.segment_silence_ms,
                      min_segment_ms=c.min_segment_ms,
                      max_segment_sec=c.max_segment_sec,
                      pre_pad_ms=c.pre_pad_ms,
                      orphan_gap_ms=c.orphan_gap_ms)

    # ---------- 起停 ----------

    def _setup(self) -> None:
        from . import gate as gate_mod
        from . import vad as vad_mod

        from . import wake as wake_mod

        notify.set_cues(self.cfg.listen.cue_wake, self.cfg.listen.cue_done)
        self._wake = wake_mod.load(self.cfg)
        self._dictating = False
        self._gate = gate_mod.Gate(self.cfg.listen.gate)
        self._gate.set_manual(self.manual_mute)
        self._gate.start()
        self._gated = False
        # 清掉上一轮可能残留的毒丸。故障路径会重复调用 _teardown，多出来的
        # None 会让这一轮新起的 worker 一上来就退出——症状是「开了对话模式
        # 但永远不出字」，而日志里一切正常
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break

        self._vad = vad_mod.load()
        self._seg = Segmenter(self.params(), FRAME_MS)
        self._worker = threading.Thread(target=self._run_worker, daemon=True)
        self._worker.start()
        self._stream.subscribe(self._on_frame)
        self._stream.start(on_fatal=self._on_fatal)

    def _teardown(self) -> None:
        if self._worker is None and self._seg is None and self.mode is Mode.OFF:
            return  # 已经拆过了（故障回调和显式关闭可能撞在一起）
        was = self.mode
        self.mode = Mode.OFF
        self._stream.unsubscribe(self._on_frame)
        self._stream.stop()
        if self._seg is not None:
            tail = self._seg.flush()  # 攒着的半句不白扔
            if tail is not None:
                self._q.put((was.value, self._dictating, tail))
        self._q.put(None)  # 毒丸：让 worker 干完手上的活再退
        w = self._worker
        self._worker = None
        if w is not None and w is not threading.current_thread():
            w.join(timeout=30)
        self._seg = None
        self._vad = None
        self._wake = None
        self._dictating = False
        if self._gate is not None:
            self._gate.stop()
            self._gate = None

    def _on_fatal(self, msg: str) -> None:
        notify.error(msg)
        with self._lock:
            self._teardown()
        self._notify_change()

    def _notify_change(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change(self.mode)
            except Exception:
                log.debug("模式回调出错", exc_info=True)

    # ---------- 采集线程 ----------

    def _on_frame(self, frame: bytes) -> None:
        seg, vad = self._seg, self._vad
        if seg is None or vad is None or self.mode is Mode.OFF:
            return

        gate = self._gate
        if gate is not None and gate.closed:
            if not self._gated:
                self._gated = True
                # 不只是丢帧，还要把攒了一半的段扔掉并复位 VAD：被播报从中间
                # 劈开的半句话当成完整句子上屏，比干脆丢掉它更糟
                seg.reset()
                vad.reset()
                log.info("闸门关闭（%s），暂停识别", gate.reason)
            return
        if self._gated:
            self._gated = False
            seg.reset()
            vad.reset()   # 闭麦期间没喂过帧，RNN 隐状态是停在闭麦那一刻的
            log.info("闸门打开，恢复识别")
        try:
            score = vad.score(frame)
        except Exception:
            log.debug("VAD 出错，跳过一帧", exc_info=True)
            return
        out = seg.feed(score, frame)
        self._note_quiet(score, emitted=out is not None)
        if seg.speaking:
            self._last_voice = time.monotonic()
        elif self._dictating:
            self._check_dictation_timeout()
        if out is not None:
            # dictating 要在**入队时**钉住，理由同 mode：转写完成时状态可能
            # 已经变了（听写刚好超时收尾），那这段话就会被错误地扔掉
            self._q.put((self.mode.value, self._dictating, out))

    QUIET_REPORT_SEC = 15.0

    def _note_quiet(self, score: float, *, emitted: bool) -> None:
        """久久不出段时，把这段时间听到的最大动静记一笔。"""
        now = time.monotonic()
        if emitted:
            self._quiet_since = now
            self._quiet_peak = 0.0
            return
        if not self._quiet_since:
            self._quiet_since = now
            return
        self._quiet_peak = max(self._quiet_peak, score)
        elapsed = now - self._quiet_since
        if elapsed < self.QUIET_REPORT_SEC:
            return
        peak = self._quiet_peak
        thr = self.cfg.listen.vad_threshold
        if peak >= thr:
            # 越过了门限却没出段，说明问题在切段这边，不是没听见
            log.warning("已 %.0fs 没有出段，但期间 VAD 峰值到过 %.2f（门限 %.2f）"
                        "——听见了却没切出来，这是 bug", elapsed, peak, thr)
        else:
            log.info("已 %.0fs 没有出段，期间 VAD 峰值仅 %.2f（门限 %.2f）"
                     "——这段时间确实没听到说话", elapsed, peak, thr)
        self._quiet_since = now
        self._quiet_peak = 0.0

    # ---------- 转写 worker ----------

    def _run_worker(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            try:
                self._handle(*item)
            except Exception:
                log.exception("常开模式转写出错")

    def _check_dictation_timeout(self) -> None:
        """听写中静了太久就收尾，回到等唤醒词。

        这是唤醒词模式和对话模式唯一的行为差别：对话模式你开着它就一直听，
        唤醒词模式说完一段就该自己安静下来，否则「喊一声才开始听」这个前提
        就没意义了。
        """
        ms = (time.monotonic() - self._last_voice) * 1000
        if ms < self.cfg.listen.silence_ms:
            return
        self._dictating = False
        log.info("听写超时（静默 %.0fms），回到等唤醒词", ms)
        notify.cue("done")
        notify.notify("👂 已收尾，等唤醒词")
        self._notify_change()

    def wake_hit(self) -> None:
        """命中唤醒词，进入听写。"""
        self._dictating = True
        self._last_voice = time.monotonic()
        log.info("唤醒词命中，开始听写")
        # 提示音而不是通知气泡：人刚喊完唤醒词就要开口，等不了气泡弹出来
        notify.cue("wake")
        notify.notify("🎙 在听……")
        self._notify_change()

    def _handle(self, mode: str, dictating: bool, seg: Segment) -> None:
        """一段音频的完整处置：转写 → 该上屏的上屏，该比对唤醒词的比对。

        wav 的生命周期整个包在这里：转写要它，历史存档（save_audio）也要它，
        所以只能等两件事都做完再删。
        """
        self._counter += 1
        wav = runtime_dir() / f"seg-{self._counter}.wav"
        write_wav(seg.pcm, wav)
        try:
            depth = self._q.qsize()
            if depth >= 3:
                # 模型跟不上说话速度。只告警不自动降档——静默换模型比慢更让人困惑
                log.warning("转写队列积压 %d 段，模型跟不上，考虑换更快的档位", depth)

            t = time.monotonic()
            raw = self.transcriber.transcribe(wav)
            latency = time.monotonic() - t
            state = "听写" if dictating else "等唤醒词"
            log.info("[%s/%s] 段 %.1fs（%s）识别 %.2fs：%r",
                     mode, state, seg.duration, seg.reason, latency, raw)

            # 入队时钉住的 dictating **或**此刻的 dictating，两者取或：
            #   - 钉住的那个挡住「转写期间听写刚好超时收尾」——那段话已经说了，
            #     不能因为收尾就扔掉；
            #   - 此刻的那个挡住「喊完唤醒词紧接着就说」——第二段入队时 worker
            #     还没转写完唤醒词那段，dictating 仍是假，那句就被当成没唤醒
            #     而吞掉了。worker 是串行的，顺序有保证，所以这样取或是安全的。
            if mode != Mode.WAKE.value or dictating or self._dictating:
                self.deliver(raw, wav=wav, duration=seg.duration,
                             latency=latency, mode=mode, trigger=seg.reason)
                return

            # 等唤醒词：这一段转写出来只为了看有没有喊到，不上屏
            if not raw or self._wake is None:
                return
            hit, rest = self._wake.match(raw)
            if not hit:
                # 把听到的原文和在等的词一起打出来，一行就能看出是「没听见」
                # 还是「听成了别的字」——后者只要把变体加进 wake_words 就好
                log.info("没命中唤醒词：听到 %r，在等 %s",
                         raw, " / ".join(self._wake.words))
                return
            self.wake_hit()
            # 「小八，帮我写封邮件」——唤醒词后面那半句不能扔，它就是正文
            if rest:
                self.deliver(rest, wav=wav, duration=seg.duration,
                             latency=latency, mode=mode, trigger="wake")
        finally:
            wav.unlink(missing_ok=True)
