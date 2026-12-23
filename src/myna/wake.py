"""唤醒词：喊一声才开始听写。

两条路，由 `[listen] engine` 选：

- **asr**（默认）：VAD 切出的每一段都转写一遍，在**文本**里找唤醒词。零新依赖、
  任意中文词即刻可用，而且因为有 VAD 把门，没人说话时一次推理都不跑，等待期
  的开销其实接近零。代价是每句话都要过一次识别模型。
- **openwakeword**：常驻的轻量声学模型，CPU 占用极低。但内置词只有英文
  （hey_jarvis 等），中文词得离线自训——所以它不是默认。尚未接入，见 §3.3。

「小八，帮我写封邮件」这种一口气说完的，唤醒词后面那半句要接着用，不能扔。
走 asr 这条路时这件事是白得的：文本已经在手上，切一刀就行。
"""

from __future__ import annotations

import logging
import re

log = logging.getLogger("myna")

# 默认唤醒词。八哥是这个程序的名字，「小八」念着顺口且不容易在正常句子里撞上。
#
# 后面几个是**同音变体，不是凑数**：走 asr 引擎就必然遇到这件事——实测喊
# 「小八」，模型转出来的是「小巴。」，于是永远唤不醒，而日志里一切正常。
# 单字词没有上下文可依，模型只能在同音字里挑一个，挑哪个基本靠运气。
# 与其让每个用户自己去踩这一脚，不如把常见的几个一起收了：多认几个同音词的
# 代价，远小于「喊了没反应」。
DEFAULT_WORDS: tuple[str, ...] = (
    "小八", "小巴", "小吧", "小霸", "小捌",   # xiǎo bā 的常见转写
    "八哥", "巴哥",
)

# 唤醒词后面常跟的语气停顿，切掉它们免得正文以逗号开头
_LEAD = "，,。.、！!？?：: \t　"


class AsrWake:
    """在识别文本里找唤醒词。"""

    def __init__(self, words=()) -> None:
        # 先过滤再回落，顺序不能反：配置里写成 [""] 时，先取 words 会得到一个
        # 只有空串的表，过滤后剩下空表，于是唤醒词模式静默失效——麦克风开着
        # 却永远不可能被唤醒，而日志里一切正常
        cleaned = [str(w).strip() for w in (words or ()) if w and str(w).strip()]
        self.words = cleaned or list(DEFAULT_WORDS)

    def match(self, text: str) -> tuple[bool, str]:
        """返回 (是否命中, 唤醒词之后剩下的话)。

        找的是**最后一次**出现的位置：「你说小八的时候小八就醒了」这种句子里，
        用户真正想唤醒的是后面那次；取最后一次，剩下的正文也更合理。
        """
        best = -1
        best_end = 0
        for w in self.words:
            i = text.rfind(w)
            if i > best:
                best, best_end = i, i + len(w)
        if best < 0:
            return False, ""
        return True, text[best_end:].lstrip(_LEAD).strip()


def load(cfg):
    """按配置挑一个唤醒词引擎。

    openwakeword 尚未接入；配置成它时明确退回 asr 并说明，而不是静默换一条路
    ——用户以为在用 A，实际跑的是 B，这种事出问题时最难查。
    """
    engine = (cfg.listen.engine or "asr").strip().lower()
    if engine not in ("asr", "openwakeword"):
        log.warning("不认识的唤醒词引擎 %r，改用 asr", engine)
    elif engine == "openwakeword":
        log.warning("openwakeword 尚未接入（中文唤醒词需离线自训，见 spec §3.3），"
                    "本次用 asr 引擎")
    w = AsrWake(cfg.listen.wake_words)
    log.info("唤醒词（asr 引擎）：%s", " / ".join(w.words))
    return w
