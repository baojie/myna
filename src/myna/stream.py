"""常开采集：ffmpeg 从 PulseAudio 抓 PCM 到 stdout，逐帧扇出给订阅者。

和 `audio.py` 的 Recorder 是两条路，不是一条：Recorder 录到 wav **文件**、靠
SIGTERM 写文件头收尾，天生是「一次一段」的；常开模式要的是永不停止的字节流，
还要能回头取「刚才那一秒」（唤醒词命中时人往往已经开口了）。

两者共用一个麦克风源，所以**互斥**——不赌 pulse 允许两个 ffmpeg 同时抓。
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections import deque
from typing import Callable

from .audio import _session_env

log = logging.getLogger("myna")

SAMPLE_RATE = 16000
# 512 采样 = 32ms，是 Silero VAD 在 16kHz 下**唯一**接受的输入长度，
# 所以整条链路的帧长由它定死，不另选一个再去凑
FRAME_SAMPLES = 512
FRAME_BYTES = FRAME_SAMPLES * 2  # s16le 单声道
FRAME_MS = FRAME_SAMPLES * 1000 / SAMPLE_RATE  # 32.0

Callback = Callable[[bytes], None]


class AudioStream:
    """一路常开采集，多个消费者。start/stop 幂等。"""

    def __init__(self, ring_seconds: float = 10.0) -> None:
        self._ring = deque(maxlen=max(1, int(ring_seconds * 1000 / FRAME_MS)))
        self._subs: list[Callback] = []
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._on_fatal: Callable[[str], None] | None = None

    # ---------- 订阅 ----------

    def subscribe(self, cb: Callback) -> None:
        """订阅每一帧。回调在采集线程里跑，必须立刻返回——重活自己开线程。

        和 daemon 的 on_state_change 同一条纪律：一个卡住的订阅者会把整条
        音频流堵死，而症状是「说话没反应」，极难联想到是谁干的。
        """
        with self._lock:
            self._subs.append(cb)

    def unsubscribe(self, cb: Callback) -> None:
        with self._lock:
            if cb in self._subs:
                self._subs.remove(cb)

    # ---------- 环形缓冲 ----------

    def tail(self, seconds: float) -> bytes:
        """取最近 N 秒音频。唤醒词命中后回溯、段首 pre-pad 都靠它。"""
        n = int(seconds * 1000 / FRAME_MS)
        with self._lock:
            frames = list(self._ring)[-n:] if n > 0 else []
        return b"".join(frames)

    # ---------- 生命周期 ----------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, on_fatal: Callable[[str], None] | None = None) -> None:
        if self.running:
            return
        self._on_fatal = on_fatal
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        t = self._thread
        self._thread = None
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3)
        with self._lock:
            self._ring.clear()

    # ---------- 采集线程 ----------

    def _spawn(self) -> subprocess.Popen:
        return subprocess.Popen(
            ["ffmpeg", "-loglevel", "error", "-f", "pulse", "-i", "default",
             "-ar", str(SAMPLE_RATE), "-ac", "1", "-f", "s16le", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            bufsize=FRAME_BYTES * 4,
            env=_session_env(),
        )

    def _run(self) -> None:
        """采集循环。ffmpeg 死了就重开——常开模式一旦断流，症状只是「不再有反应」，
        没有任何报错，用户会以为是识别不准。所以宁可自愈也不能静默躺平。"""
        fails = 0
        while not self._stop.is_set():
            try:
                self._proc = self._spawn()
            except Exception as e:
                self._fatal(f"启动录音失败：{e}")
                return
            started = time.monotonic()
            try:
                self._pump()
            except Exception as e:
                log.debug("采集循环异常：%s", e, exc_info=True)
            if self._stop.is_set():
                return
            # 跑够 10 秒才断的，算偶发（拔插耳机之类），重试计数清零
            fails = 1 if time.monotonic() - started > 10 else fails + 1
            if fails >= 5:
                self._fatal("麦克风采集反复中断，已停止常开模式")
                return
            log.warning("音频采集中断，%d 秒后重开（第 %d 次）", fails, fails)
            if self._stop.wait(fails):
                return

    def _pump(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        # 卡顿检测。转写和注入跑在别的线程里，但 Python 有 GIL——如果它们把
        # 采集线程饿住，我们就来不及读 ffmpeg 的管道，内核缓冲写满后 ffmpeg
        # 会丢采样。这种丢音是**完全无声**的：切段器根本没见过那段音频，
        # 日志里连「丢弃」都不会有，症状就是「说的话有漏掉的」而查无对证
        # 首帧不参与判断：ffmpeg 起来、连上 pulse、吐出第一帧本来就要两三百毫秒，
        # 拿它当卡顿报警是误报，而一个会误报的诊断比没有诊断更坏
        last = 0.0
        while not self._stop.is_set():
            frame = proc.stdout.read(FRAME_BYTES)
            if not frame or len(frame) < FRAME_BYTES:
                return  # EOF / ffmpeg 退出，交给外层重开
            now = time.monotonic()
            gap = (now - last) * 1000 if last else 0.0
            last = now
            # 一帧 32ms，正常读回来的间隔就在这个量级。超过 4 帧说明这条线程
            # 被饿住过，那段时间的音频很可能已经被内核/ffmpeg 丢了
            if gap > 4 * FRAME_MS:
                log.warning("音频采集卡顿 %.0fms（约 %.0f 帧），这段时间的声音"
                            "可能已经丢失", gap, gap / FRAME_MS)
            with self._lock:
                self._ring.append(frame)
                subs = list(self._subs)
            for cb in subs:
                try:
                    cb(frame)
                except Exception:
                    log.debug("音频订阅者出错", exc_info=True)

    def _fatal(self, msg: str) -> None:
        log.error("%s", msg)
        self._stop.set()
        if self._on_fatal is not None:
            try:
                self._on_fatal(msg)
            except Exception:
                log.debug("fatal 回调出错", exc_info=True)
