"""回声闸门：机器在放声音的时候不识别。

不然扬声器里放出来的话会被麦克风收回去，当成用户说的重新识别一遍——轻则
乱出字，重则和播报方互相激发。

播的人是**外部程序**（比如 Claude Code 的语音播报），myna 自己没有 TTS，所以
只能从系统侧看：PulseAudio/PipeWire 里有没有正在出声的播放流。这条路的代价是
分不清「播报」和「音乐」，所以另留一条手动通道，让肯配合的程序把播放括起来
——那条最准，不依赖任何猜测。两条是**或**关系：任一要求闭麦就闭麦。
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
import time

from .audio import _session_env
from .config import GateConfig

log = logging.getLogger("myna")


def _pactl_env() -> dict[str, str]:
    """跑 pactl 用的环境：在会话环境基础上**把 locale 摁成 C**。

    pactl 的输出是本地化的——中文环境下 `pactl subscribe` 打的是
    「事件“新”于 信宿-输入 #4000」，`sink-input` 这个词根本不出现，按英文
    子串匹配的代码会永远静默失灵（实测就是这么栽的）。

    本项目栽过同一族的坑：spec §10 记的「GTK 的 locale 副作用打死了转写」。
    凡是**解析外部命令输出**的地方，都要自己把 locale 钉死，不能指望用户
    的环境是英文的。
    """
    env = _session_env()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


def playing_streams(payload: str, only_apps=()) -> list[str]:
    """从 `pactl -f json list sink-inputs` 的输出里挑出**正在出声**的流。

    判据是 corked 为假——暂停中的播放器也是一条 sink-input，但它不出声，
    据此闭麦会让麦克风莫名其妙地一直哑着。

    only_apps 非空时只认这几个程序（对 application.name 和进程名做大小写不敏感
    的子串匹配）。这是给「别让音乐和视频误触发」用的。
    """
    try:
        items = json.loads(payload or "[]")
    except Exception:
        return []
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or it.get("corked"):
            continue
        props = it.get("properties") or {}
        name = str(props.get("application.name")
                   or props.get("application.process.binary") or "?")
        if only_apps:
            hay = " ".join(str(props.get(k, "")) for k in (
                "application.name", "application.process.binary",
                "media.name")).lower()
            if not any(a.lower() in hay for a in only_apps if a):
                continue
        out.append(name)
    return out


class Gate:
    """闭麦闸门。`closed` 每帧都会被问到，所以它只做算术，不做 IO。"""

    POLL_SEC = 2.0  # 兜底轮询：subscribe 万一漏了事件，不至于一直哑着

    def __init__(self, cfg: GateConfig) -> None:
        self.cfg = cfg
        self._manual = False
        self._playing: list[str] = []
        self._quiet_since = 0.0     # 播放流消失的时刻，用于 hangover
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None

    # ---------- 状态 ----------

    @property
    def watches_sink(self) -> bool:
        return self.cfg.enabled and self.cfg.source in ("sink", "both")

    @property
    def watches_manual(self) -> bool:
        return self.cfg.enabled and self.cfg.source in ("manual", "both")

    @property
    def closed(self) -> bool:
        if self._manual and self.watches_manual:
            return True
        if not self.watches_sink:
            return False
        if self._playing:
            return True
        # 播放流刚消失时不能立刻开闸：扬声器的尾音和房间混响还拖在后面，
        # 那会儿开闸等于把自己的回声当成用户在说话
        if self._quiet_since and (time.monotonic() - self._quiet_since) * 1000 \
                < self.cfg.hangover_ms:
            return True
        return False

    @property
    def reason(self) -> str:
        if self._manual and self.watches_manual:
            return "手动静音"
        if self._playing:
            return "正在播放：" + "、".join(self._playing[:3])
        return "播放刚结束（余音未消）"

    def set_manual(self, on: bool) -> None:
        self._manual = bool(on)

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if not self.watches_sink or self._thread is not None:
            return
        if not shutil.which("pactl"):
            # 降级为手动闸门。和缺 GTK 时无托盘运行同样处理：主功能不受影响，
            # 但退化必须说出来，否则用户以为闭麦在生效
            log.warning("没有 pactl，回声闸门只能手动用（myna mute on/off）")
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        t, self._thread = self._thread, None
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3)
        self._playing = []
        self._quiet_since = 0.0

    # ---------- 监听线程 ----------

    def _refresh(self) -> None:
        try:
            r = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"],
                               capture_output=True, timeout=3, env=_pactl_env())
            names = playing_streams(r.stdout.decode("utf-8", "replace"),
                                    self.cfg.only_apps)
        except Exception as e:
            log.debug("查播放流失败：%s", e)
            return
        was = bool(self._playing)
        self._playing = names
        if was and not names:
            self._quiet_since = time.monotonic()
        elif names:
            self._quiet_since = 0.0

    def _run(self) -> None:
        self._refresh()  # 先取一次当前状态，别等第一个事件
        try:
            self._proc = subprocess.Popen(
                ["pactl", "subscribe"], stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=_pactl_env(), text=True,
                bufsize=1)
        except Exception as e:
            log.warning("pactl subscribe 起不来，回声闸门退化为轮询：%s", e)
            self._proc = None

        last_poll = time.monotonic()
        while not self._stop.is_set():
            line = ""
            if self._proc is not None and self._proc.stdout is not None:
                line = self._proc.stdout.readline()
                if not line:          # subscribe 挂了，退化为纯轮询
                    self._proc = None
            if "sink-input" in line:
                self._refresh()
            now = time.monotonic()
            if now - last_poll >= self.POLL_SEC:
                last_poll = now
                self._refresh()
            if self._proc is None and not self._stop.wait(0.3):
                continue
