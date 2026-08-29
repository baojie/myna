"""命令词：识别文本里的「回车」「停止」不是要打出来的字，是要执行的动作。

匹配发生在**识别文本**上，不在音频上——除唤醒词外没有第二个词值得单独训一个
声学模型，而模型对「按回车」这类词听得相当准（实测）。

纯逻辑，可单测。它只回答「这段文本要做什么」，不负责去做。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 结尾的标点要先剥掉：模型常给「回车。」而不是「回车」
_TRAILING = "。．.！!？?，,、；;：: \t　"

# 说「回车」按回车。左边是听到的词，右边是 inject.press 认识的键名。
DEFAULT_KEYS: dict[str, str] = {
    "回车": "enter",
    "换行": "enter",
    "回车键": "enter",
    "退格": "backspace",
    "制表符": "tab",
}

# 退出听写的词。对话模式和唤醒词模式共用这一张表。
DEFAULT_STOPS: tuple[str, ...] = (
    "停止听写", "结束听写", "听写结束", "停止录音", "退出听写",
)


@dataclass
class Action:
    """一段识别文本要产生的动作。text 先注入，然后按 key，最后决定是否停。"""

    text: str = ""          # 要注入的文字（命令词本身已剔除）
    key: str = ""           # 要按的键，空表示不按
    stop: bool = False      # 是否退出听写

    @property
    def empty(self) -> bool:
        return not self.text and not self.key and not self.stop


def normalize(word: str) -> str:
    """归一化以便比较：去空白、去尾部标点。不做繁简转换——上游 postprocess
    已经转过了，这里再转一遍只会掩盖它没生效这件事。"""
    return word.strip().rstrip(_TRAILING).strip()


def _split_tail(text: str, words) -> tuple[str, str] | None:
    """若 text 的**结尾**是 words 里的某个词，返回 (前面的部分, 命中的词)。

    只认整段和段尾，不认段中——段中匹配无法与「回车这个词本身」区分，而误按
    回车在聊天框里会直接把半句话发出去，不可撤销。整段/段尾的误伤面小得多。
    """
    body = normalize(text)
    # 长词优先，免得「停止听写」先被「停止」吃掉
    for w in sorted(words, key=len, reverse=True):
        if not w:
            continue
        if body == w:
            return "", w
        if body.endswith(w):
            head = normalize(body[: -len(w)])
            # 「……然后回车」：前面得真有内容，否则「车」这种残片会误命中
            if head:
                return head, w
    return None


def parse(text: str, *, keys: dict[str, str] | None = None,
          stops=None) -> Action:
    """把一段识别文本解析成动作。

    识别不出命令词时原样返回文本，这是绝大多数情况——命令词是例外路径，
    不能让它有机会吞掉正常的句子。
    """
    keys = DEFAULT_KEYS if keys is None else keys
    stops = DEFAULT_STOPS if stops is None else stops

    body = normalize(text)
    if not body:
        return Action()

    # 终止词优先于按键词：说「停止听写」时不该先按个什么键再停
    hit = _split_tail(body, stops)
    if hit is not None:
        return Action(text=hit[0], stop=True)

    hit = _split_tail(body, keys)
    if hit is not None:
        return Action(text=hit[0], key=keys[hit[1]])

    return Action(text=text)


def merge_keys(extra: dict[str, str] | None) -> dict[str, str]:
    """用户配置的 [commands] 覆盖默认表。留空值可以删掉一个默认词。"""
    table = dict(DEFAULT_KEYS)
    for k, v in (extra or {}).items():
        k = normalize(str(k))
        if not k:
            continue
        if v:
            table[k] = str(v)
        else:
            table.pop(k, None)   # 值留空 = 我不想要这个默认命令词
    return table
