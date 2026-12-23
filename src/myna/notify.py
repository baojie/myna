"""桌面通知。录音/识别用同一个通知位更新，不在屏幕上堆一摞。"""

from __future__ import annotations

import os
import shutil
import subprocess

APP = "myna 八哥"
_last_id: str | None = None


def notify(message: str, *, replace: bool = True, urgency: str = "normal") -> None:
    """发一条通知。通知失败绝不影响主流程。"""
    global _last_id
    if not shutil.which("notify-send"):
        return

    cmd = ["notify-send", "-a", APP, "-u", urgency, "-t", "4000", "-p"]
    if replace and _last_id:
        cmd += ["-r", _last_id]
    cmd += [APP, message]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=3, text=True)
        out = r.stdout.strip()
        if out.isdigit():
            _last_id = out
    except Exception:
        pass


def recording() -> None:
    notify("🎙 录音中…… 再按一次快捷键结束")


def transcribing() -> None:
    notify("⏳ 识别中……")


def result(text: str) -> None:
    shown = text if len(text) <= 40 else text[:40] + "……"
    notify(f"✅ {shown}")


def error(message: str) -> None:
    notify(f"❌ {message}", urgency="critical")


# 提示音。唤醒/收尾要立刻有反馈，而通知气泡在这个场景太慢也太吵——
# 人刚喊完唤醒词就要开口，等不了气泡弹出来。
# 开始与收尾的提示音。
#
# 这两声必须**音色不同**，不能只是同一种音色的高低变化——试过 device-added /
# device-removed 那对升调降调，在一声短促的提示里根本听不出区别。现在是
# 「叮」对「咔哒」，质地完全不同。
#
# 都控制在 1 秒以内：唤醒音一响人就要开口，等不了；收尾音拖长了也只是噪音。
_SOUNDS = {
    "wake": "/usr/share/sounds/freedesktop/stereo/message.oga",       # 叮，0.31s
    "done": "/usr/share/sounds/freedesktop/stereo/power-unplug.oga",  # 咔哒，0.22s
}


def set_cues(wake: str = "", done: str = "") -> None:
    """用配置里的音效覆盖默认。留空的保持默认，路径不存在的也忽略——
    配置写错不该变成「没有提示音」这种查不出原因的症状。"""
    for key, path in (("wake", wake), ("done", done)):
        if not path:
            continue
        if os.path.exists(os.path.expanduser(path)):
            _SOUNDS[key] = os.path.expanduser(path)
        else:
            import logging
            logging.getLogger("myna").warning("提示音文件不存在，仍用默认：%s", path)


SELF_TAG = "myna-cue"


def cue(kind: str) -> None:
    """放一声提示音。失败绝不影响主流程，和通知同样对待。"""
    path = _SOUNDS.get(kind)
    if not path or not shutil.which("paplay") or not os.path.exists(path):
        return
    try:
        # 用 paplay 自己的参数打标记，不用 PULSE_PROP 环境变量——实测 PipeWire
        # 的 pulse 兼容层不认它，application.name 仍旧是 "paplay"，闸门就认不出
        # 这是自己放的，会把唤醒后的第一个字闭掉
        subprocess.Popen(
            ["paplay", f"--property=application.name={SELF_TAG}",
             "--client-name", SELF_TAG, path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
