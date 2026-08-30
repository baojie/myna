"""守护进程：常驻预加载模型，监听 Unix socket，跑 IDLE→RECORDING→TRANSCRIBING 状态机。

分成 daemon + 瘦客户端是因为两个约束撞在一起：快捷键必须立刻返回（否则桌面卡），
模型加载要 10~13s（所以不能每次现加载）。只有常驻这一种解法。
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from enum import Enum
from typing import Callable
from pathlib import Path

from . import inject as inject_mod
from . import history, notify, postprocess
from .asr import Transcriber
from .audio import Recorder, wav_duration
from .config import Config, socket_path

log = logging.getLogger("myna")


class State(str, Enum):
    IDLE = "idle"
    RECORDING = "recording"
    TRANSCRIBING = "transcribing"


class Daemon:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = State.IDLE
        self.recorder = Recorder()
        self.transcriber = Transcriber(cfg)
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._server: socket.socket | None = None
        self._last_text = ""
        self._switching = False  # 模型热切换进行中，防重入
        self.listener = None  # 常开模式（唤醒词/对话），延迟创建
        # 手动静音。真值放在 daemon 而不是 Listener：关掉常开模式再打开，
        # 用户不会指望自己刚设的静音被忘掉
        self._manual_mute = False
        # 状态变化钩子，托盘图标用它刷新。回调在持锁时被调用，
        # 实现方必须立刻返回（托盘用 GLib.idle_add 转交主线程）。
        self.on_state_change: "Callable[[State], None] | None" = None

    def _set_state(self, state: State) -> None:
        self.state = state
        if self.on_state_change is not None:
            try:
                self.on_state_change(state)
            except Exception:
                log.debug("状态回调出错", exc_info=True)

    # ---------- 生命周期 ----------

    def preload(self) -> None:
        """启动时就把模型读进显存，用户第一次按键不该等十几秒。"""
        try:
            t = time.monotonic()
            loaded = self.transcriber.load()
            log.info("模型已加载：%s / %s / %s（%.1fs）",
                     loaded.name, loaded.device, loaded.compute_type, time.monotonic() - t)
            if loaded.degraded:
                # 降级必须可见，否则用户会以为精度天生就这样
                notify.notify(
                    f"⚠️ 已降级到 {loaded.name} / {loaded.device}，识别精度会下降")
        except Exception as e:
            log.error("模型加载失败：%s", e)
            notify.error(f"模型加载失败：{e}")

    def serve(self) -> None:
        path = socket_path()
        path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(path))
        os.chmod(path, 0o600)  # 仅本用户
        srv.listen(8)
        srv.settimeout(0.5)
        self._server = srv
        log.info("监听 %s", path)

        threading.Thread(target=self._watchdog, daemon=True).start()

        try:
            while not self._stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle, args=(conn,), daemon=True).start()
        finally:
            srv.close()
            path.unlink(missing_ok=True)
            log.info("已退出")

    def shutdown(self) -> None:
        self._stop.set()
        if self.listener is not None:
            self.listener.shutdown()  # 停采集，攒着的半句仍会转写完
        with self.lock:
            if self.state is State.RECORDING:
                self.recorder.cancel()

    def _watchdog(self) -> None:
        """录太久自动收尾，防止用户忘了关还在录。"""
        while not self._stop.wait(1.0):
            with self.lock:
                over = (self.state is State.RECORDING
                        and self.recorder.elapsed > self.cfg.audio.max_seconds)
            if over:
                log.info("录音超过 %.0fs，自动停止", self.cfg.audio.max_seconds)
                notify.notify("⏱ 录音超时，自动结束")
                self.stop()

    # ---------- 协议 ----------

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5)
            data = conn.recv(65536).decode("utf-8", "replace").strip()
            try:
                req = json.loads(data) if data else {}
            except json.JSONDecodeError:
                req = {}
            resp = self.dispatch(req)
            conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode())
        except Exception as e:
            log.debug("连接处理出错：%s", e)
        finally:
            conn.close()

    def dispatch(self, req: dict) -> dict:
        cmd = req.get("cmd", "")
        if cmd == "toggle":
            return self.toggle()
        if cmd == "start":
            return self.start()
        if cmd == "stop":
            return self.stop()
        if cmd == "cancel":
            return self.cancel()
        if cmd == "status":
            return self.status()
        if cmd == "switch":
            return self.switch_model(req.get("model", ""),
                                     allow_download=req.get("allow_download", True))
        if cmd == "listen":
            return self.set_listen_mode(req.get("mode", ""))
        if cmd == "mute":
            return self.set_mute(bool(req.get("on", True)))
        if cmd == "models":
            return self.models_info()
        if cmd == "paste_key":
            return self.set_paste_key(req.get("key", ""))
        if cmd == "ping":
            return {"ok": True, "state": self.state.value}
        return {"ok": False, "error": f"未知命令：{cmd}"}

    # ---------- 动作 ----------

    def status(self) -> dict:
        loaded = self.transcriber.loaded
        return {
            "ok": True,
            "state": self.state.value,
            "model": loaded.name if loaded else None,
            "device": loaded.device if loaded else None,
            "compute_type": loaded.compute_type if loaded else None,
            "degraded": loaded.degraded if loaded else None,
            "switching": self._switching,
            "mode": self.listen_mode,
            "queue_depth": self.listener.queue_depth if self.listener else 0,
            "muted": self.muted,
            "dictating": bool(self.listener and self.listener.dictating),
            "paste_key": self.cfg.inject.paste_key,
            "elapsed": round(self.recorder.elapsed, 1),
            "last_text": self._last_text,
            "socket": str(socket_path()),
        }

    def toggle(self) -> dict:
        # 常开模式下这个键改当熄火开关。它是人在慌乱时唯一会按的键——
        # 说错话、识别乱跳的时候，「让它立刻停下」比「再录一段」有用得多
        if self.listener is not None and self.listener.active:
            return self.set_listen_mode("off")
        with self.lock:
            state = self.state
        if state is State.RECORDING:
            return self.stop()
        if state is State.TRANSCRIBING:
            # 不排队：正在识别时按键直接忽略，免得状态机变复杂而用户也没得到什么
            notify.notify("⏳ 还在识别上一段，请稍候")
            return {"ok": False, "state": state.value, "error": "正在识别"}
        return self.start()

    def start(self) -> dict:
        if self.listener is not None and self.listener.active:
            return {"ok": False, "state": self.state.value,
                    "error": "常开模式运行中，先 myna listen off"}
        with self.lock:
            if self.state is not State.IDLE:
                return {"ok": False, "state": self.state.value, "error": "非空闲状态"}
            try:
                self.recorder.start()
            except Exception as e:
                notify.error(f"启动录音失败：{e}")
                return {"ok": False, "state": self.state.value, "error": str(e)}
            self._set_state(State.RECORDING)
        notify.recording()
        return {"ok": True, "state": State.RECORDING.value}

    def stop(self) -> dict:
        with self.lock:
            if self.state is not State.RECORDING:
                return {"ok": False, "state": self.state.value, "error": "当前没有在录音"}
            wav = self.recorder.stop()
            self._set_state(State.TRANSCRIBING)
        # 转写放到后台线程，客户端（快捷键）立刻返回
        threading.Thread(target=self._finish, args=(wav,), daemon=True).start()
        return {"ok": True, "state": State.TRANSCRIBING.value}

    def cancel(self) -> dict:
        with self.lock:
            if self.state is not State.RECORDING:
                return {"ok": False, "state": self.state.value, "error": "当前没有在录音"}
            self.recorder.cancel()
            self._set_state(State.IDLE)
        notify.notify("🚫 已放弃本次录音")
        return {"ok": True, "state": State.IDLE.value}

    @property
    def muted(self) -> bool:
        return self.listener.muted if self.listener is not None else self._manual_mute

    def set_mute(self, on: bool) -> dict:
        """手动闭麦/开麦。给肯配合的播报程序把播放括起来用——那比从系统侧猜
        谁在出声准得多，所以它压过自动判断（两条是或关系）。"""
        self._manual_mute = bool(on)
        if self.listener is not None:
            self.listener.set_manual_mute(self._manual_mute)
        log.info("手动静音：%s", "开" if self._manual_mute else "关")
        return {"ok": True, "muted": self.muted, "manual": self._manual_mute}

    @property
    def listen_mode(self) -> str:
        return self.listener.mode.value if self.listener is not None else "off"

    def set_listen_mode(self, name: str) -> dict:
        """切换常开模式（off / wake / talk）。

        只在空闲时切：录音/识别中途改采集方式，等于让两路 ffmpeg 抢同一个
        麦克风源，和 switch_model 同一个道理。
        """
        from .listen import Listener, Mode, parse_mode

        try:
            mode = parse_mode(name)
        except ValueError as e:
            return {"ok": False, "error": str(e)}

        with self.lock:
            if self.state is not State.IDLE:
                return {"ok": False, "state": self.state.value,
                        "error": "正在录音/识别，稍后再切换模式"}

        if self.listener is None:
            if mode is Mode.OFF:
                return {"ok": True, "mode": "off"}
            self.listener = Listener(
                self.cfg, self.transcriber, self.deliver_text,
                on_change=lambda m: self._set_state(self.state))
            self.listener.set_manual_mute(self._manual_mute)

        try:
            self.listener.set_mode(mode)
        except Exception as e:
            log.exception("切换常开模式失败")
            notify.error(f"常开模式启动失败：{e}")
            return {"ok": False, "mode": self.listen_mode, "error": str(e)}

        log.info("常开模式：%s", self.listen_mode)
        notify.notify({"off": "🎤 已停止常开监听",
                       "wake": "👂 等唤醒词中……",
                       "talk": "👂 对话模式：我一直听着，说「回车」可以换行"}[self.listen_mode])
        self._set_state(self.state)  # 让托盘刷新
        # 带上 state：快捷键熄火走的也是这条路，客户端的通用打印要有东西可打
        return {"ok": True, "mode": self.listen_mode, "state": self.state.value}

    def models_info(self) -> dict:
        """所有档位的下载状态、体积、仓库名与本地路径，给托盘对话框和 CLI 用。"""
        from . import models as models_mod

        cur = self.transcriber.loaded.name if self.transcriber.loaded else None
        return {
            "ok": True,
            "cache_root": str(models_mod.cache_root()),
            "current": cur,
            "models": [
                {**models_mod.describe(n), "active": models_mod.resolve_model(n) == cur}
                for n in models_mod.PRESETS
            ],
        }

    def switch_model(self, name: str, *, allow_download: bool = True) -> dict:
        """热切换识别模型。加载要 10s 级，放后台线程，快捷键绝不因此卡顿。

        旧模型在加载期间保持可用：加载成功后只替换一次 self.loaded（见
        Transcriber.switch），失败则回滚，识别能力不中断。

        `allow_download=False` 时，未下载的档位直接拒绝而不会静默联网拉几个 G
        ——托盘据此先弹确认框，让用户知道要下什么、多大、存哪。
        """
        from . import models as models_mod

        if not allow_download and not models_mod.is_downloaded(name):
            d = models_mod.describe(name)
            return {"ok": False, "error": "模型尚未下载", "needs_download": True, **d}

        with self.lock:
            if self.state is not State.IDLE:
                notify.notify("⏳ 正在录音/识别，稍后再切换模型")
                return {"ok": False, "state": self.state.value,
                        "error": "仅在空闲时可切换模型"}
            if self._switching:
                return {"ok": False, "state": self.state.value,
                        "error": "正在切换模型，请稍候"}
            self._switching = True

        def _do() -> None:
            try:
                loaded = self.transcriber.switch(name)
                log.info("模型已切换：%s / %s / %s",
                         loaded.name, loaded.device, loaded.compute_type)
                notify.notify(f"✅ 识别模型已切换：{loaded.name} / {loaded.device}")
            except Exception as e:
                log.error("切换模型失败：%s", e)
                notify.error(f"模型切换失败：{e}")
            finally:
                with self.lock:
                    self._switching = False
                # 不改变状态，但让托盘刷新模型勾选（回调可能来自任意线程）
                self._set_state(self.state)

        threading.Thread(target=_do, daemon=True).start()
        return {"ok": True, "state": self.state.value, "switching": True}

    def set_paste_key(self, key: str) -> dict:
        """改粘贴键。

        终端的粘贴是 Ctrl+Shift+V，普通输入框是 Ctrl+V，而 Wayland 下**无法**
        探测当前焦点窗口是谁（GNOME Introspect 拒绝访问，xdotool 也拿不到原生
        Wayland 窗口）。既然分辨不了，就让用户自己一键切——这是明确的选择，
        好过假装能自动判断然后时灵时不灵。
        """
        from . import config as config_mod
        from .inject import parse_key

        try:
            parse_key(key)  # 先校验，别把非法键写进配置文件
        except ValueError as e:
            return {"ok": False, "error": str(e)}

        self.cfg.inject.paste_key = key
        try:
            config_mod.save_paste_key(key)  # 持久化，重启后仍然有效
        except Exception as e:
            log.warning("粘贴键已生效但写入配置失败：%s", e)
            notify.notify(f"✅ 粘贴方式：{key}（本次有效，写入配置失败）")
            return {"ok": True, "paste_key": key, "persisted": False}

        log.info("粘贴键已改为 %s", key)
        notify.notify(f"✅ 粘贴方式已改为 {key}")
        self._set_state(self.state)  # 让托盘刷新勾选
        return {"ok": True, "paste_key": key, "persisted": True}

    # ---------- 转写流水线 ----------

    def _finish(self, wav: Path | None) -> None:
        try:
            self._pipeline(wav)
        except Exception as e:
            log.exception("转写流程出错")
            notify.error(str(e))
        finally:
            if wav:
                wav.unlink(missing_ok=True)
            with self.lock:
                self._set_state(State.IDLE)

    def _pipeline(self, wav: Path | None) -> None:
        if wav is None or not wav.exists():
            notify.error("没有录到音频")
            return

        duration = wav_duration(wav)
        # 太短判为误触，静默丢弃（不打扰用户）
        if duration < self.cfg.audio.min_seconds or wav.stat().st_size < 1024:
            log.info("音频过短（%.2fs），按误触丢弃", duration)
            notify.notify("🚫 太短，已忽略")
            return

        notify.transcribing()
        t = time.monotonic()
        raw = self.transcriber.transcribe(wav)
        latency = time.monotonic() - t
        log.info("识别 %.1fs 音频用时 %.1fs", duration, latency)
        self.deliver_text(raw, wav=wav, duration=duration, latency=latency)

    def deliver_text(self, raw: str, *, wav: Path | None = None,
                     duration: float = 0.0, latency: float = 0.0,
                     mode: str = "key", trigger: str = "") -> str:
        """后处理 → 注入 → 存档 → 通知。按键模式和常开模式共用这一条尾巴。

        共用不是为了少写几行，是为了让两条路径的历史存档格式、失败兜底、
        剪贴板保底行为**不可能**走偏——它们分开写迟早会分叉。
        """
        text = postprocess.process(raw, self.cfg)
        loaded = self.transcriber.loaded

        # 命令词只在常开模式下生效。按键模式是「按下才录」，用户说什么就是想
        # 打什么；常开模式没有那道人为闸门，才需要用词来控制。在按键模式下也
        # 认命令词，等于让「回车」这两个字永远打不出来
        action = None
        if mode != "key":
            from . import commands as commands_mod

            action = commands_mod.parse(
                text,
                keys=commands_mod.merge_keys(self.cfg.commands),
                stops=(tuple(self.cfg.listen.stop_words)
                       or commands_mod.DEFAULT_STOPS))
            text = action.text

        def _archive(injected: str) -> None:
            # raw 和 text 都要存：只有对照着看，才分得清一处错是模型听错的
            # 还是后处理（繁转简/热词）改坏的。
            # record 自己已经吞异常，这里再兜一层：这行代码夹在 inject 和
            # notify 之间，一旦漏出异常，字已经粘出去了而用户什么提示都收不到
            try:
                history.record(
                    self.cfg, raw=raw, text=text, wav=wav,
                    duration=duration, latency=latency,
                    model=loaded.name if loaded else None,
                    device=loaded.device if loaded else None,
                    injected=injected, mode=mode, trigger=trigger,
                )
            except Exception:
                log.debug("写历史失败", exc_info=True)

        if not text:
            # 「回车」「停止听写」这类整段就是命令词的情况：没有文字要注入，
            # 但绝不是空结果，动作还得照做
            if action is not None and not action.empty:
                self._run_action(action, raw=raw, wav=wav, duration=duration,
                                 latency=latency, mode=mode, trigger=trigger)
                return ""
            _archive("empty")  # 空结果也是样本：能看出 VAD 或阈值是不是太狠
            if mode == "key":
                # 常开模式下这事经常发生（一声咳嗽切出一段），弹通知只会变噪音
                notify.error("未识别到语音")
            return ""

        self._last_text = text
        result = inject_mod.inject(text, self.cfg.inject)
        _archive("ok" if result.ok else ("clipboard" if result.on_clipboard else "fail"))
        if result.ok:
            # 常开模式一句一条通知会刷屏，成功就不吵了；失败仍然必须说
            if mode == "key":
                notify.result(text)
        elif result.on_clipboard:
            notify.notify(f"📋 {text[:30]}…… 已复制，请手动粘贴")
        else:
            notify.error(result.detail)
        log.info("注入：%s", result.detail)

        # 文字已经落地，再执行按键/停止。顺序不能反：「……然后回车」若先按
        # 回车，前面那句话就被留在了下一行
        if action is not None and (action.key or action.stop):
            self._apply_action(action)
        return text

    def _run_action(self, action, *, raw: str, wav: Path | None,
                    duration: float, latency: float, mode: str,
                    trigger: str) -> None:
        """整段就是命令词时走这条：没有文字要注入，只有动作。"""
        try:
            history.record(
                self.cfg, raw=raw, text="", wav=wav,
                duration=duration, latency=latency,
                model=self.transcriber.loaded.name if self.transcriber.loaded else None,
                device=self.transcriber.loaded.device if self.transcriber.loaded else None,
                injected="command", mode=mode, trigger=trigger,
            )
        except Exception:
            log.debug("写历史失败", exc_info=True)
        self._apply_action(action)

    def _apply_action(self, action) -> None:
        """执行命令词的动作：按键、或退出听写。"""
        if action.key:
            ok = inject_mod.press(action.key)
            log.info("命令词：按键 %s（%s）", action.key, "成功" if ok else "失败")
            if not ok:
                # 按键失败必须说。用户以为按下去了，实际什么也没发生，
                # 而屏幕上又没有任何痕迹可查
                notify.error(f"按键 {action.key} 失败（ydotoold 在跑吗？）")
        if action.stop:
            # 唤醒词模式下「停」的意思是回到等唤醒词，不是把麦克风关掉——
            # 那是这个模式的常态，喊一声就能再回来。对话模式没有这个中间态，
            # 「停」只能理解成彻底停下
            if self.listener is not None and self.listener.mode_is_wake:
                log.info("命令词：结束本次听写，回到等唤醒词")
                notify.notify("👂 已收尾，等唤醒词")
                self.listener.end_dictation()
                return
            log.info("命令词：退出听写")
            notify.notify("🎤 已按终止词停止监听")
            # 不能在这里直接 set_listen_mode：本函数跑在 listen 的 worker 线程上，
            # 而关闭常开模式要 join 这个 worker，自己等自己就死锁了
            threading.Thread(target=self.set_listen_mode, args=("off",),
                             daemon=True).start()


def run(cfg: Config) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    lock_path = socket_path()
    if lock_path.exists():
        # 可能是上次没清干净的残留，探一下活
        from .client import ping

        if ping():
            log.error("已经有一个 myna daemon 在运行")
            return 1
        lock_path.unlink(missing_ok=True)

    d = Daemon(cfg)
    d.preload()

    # 常开模式默认关着（见 ListenConfig）。配置里显式打开的才自动进入——
    # 「一直在听」不能是装完就悄悄生效的事
    if cfg.listen.mode != "off":
        r = d.set_listen_mode(cfg.listen.mode)
        if not r.get("ok"):
            log.warning("配置里的常开模式启动失败：%s", r.get("error"))

    tray = None
    if cfg.tray.enabled:
        from . import tray as tray_mod

        if tray_mod.available():
            try:
                tray = tray_mod.Tray(d)
            except Exception as e:
                # 光写日志不够：托盘挂了的症状只是「图标没了」，用户根本
                # 联想不到去翻 journalctl，只会以为服务没起来
                log.warning("托盘图标初始化失败，继续无图标运行：%s", e, exc_info=True)
                notify.notify(f"⚠️ 托盘图标加载失败（语音输入仍可用）：{e}")
        else:
            log.info("没有 GTK/AppIndicator，无托盘图标运行"
                     "（装 python3-gi 与 gir1.2-ayatanaappindicator3-0.1 可启用）")

    import signal as _signal

    def _bye(_sig, _frm):
        d.shutdown()
        if tray is not None:
            tray.quit()

    _signal.signal(_signal.SIGTERM, _bye)
    _signal.signal(_signal.SIGINT, _bye)

    if tray is None:
        d.serve()
        return 0

    # GTK 要独占主线程，socket 循环让给后台线程
    t = threading.Thread(target=d.serve, daemon=True)
    t.start()
    try:
        tray.run()
    except Exception as e:
        log.warning("托盘主循环异常退出：%s", e, exc_info=True)

    # 托盘是配角，语音输入才是主功能。GTK 主循环还会因为别的原因返回——
    # GTK 内部致命错误、AppIndicator 出问题——而原先这里无条件 shutdown，
    # 于是「点了下托盘，整个服务没了」，还因为退出码是 0，systemd 的
    # Restart=on-failure 也不来救，服务就一直躺着。
    if not tray.user_quit and not d._stop.is_set():
        log.warning("托盘图标没了，转为无图标继续运行（语音输入不受影响）")
        notify.notify("⚠️ myna 托盘图标已消失，语音输入仍然可用")
        t.join()  # 交回 socket 线程，daemon 照常服务直到收到 SIGTERM
        return 0

    d.shutdown()
    t.join(timeout=3)
    return 0
