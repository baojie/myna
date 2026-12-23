"""命令词解析测试。说「回车」要按键而不是打字，说「停止听写」要退出听写。

这里的边界比看上去讲究：误按回车在聊天框里会直接把半句话发出去，不可撤销，
所以宁可漏判也不能错判。
"""

from myna.commands import DEFAULT_KEYS, Action, merge_keys, parse


def test_whole_segment_is_the_command():
    a = parse("回车")
    assert a.key == "enter" and a.text == "" and not a.stop


def test_trailing_punctuation_is_stripped():
    """模型常给「回车。」而不是「回车」。"""
    assert parse("回车。").key == "enter"
    assert parse("换行！").key == "enter"


def test_command_at_the_tail_keeps_the_text_before_it():
    """「……然后回车」：先把前面的话打出去，再按回车。"""
    a = parse("把这段话发出去，然后回车")
    assert a.key == "enter"
    assert a.text == "把这段话发出去，然后"


def test_command_in_the_middle_is_left_alone():
    """段中不匹配。无法与「回车这个词本身」区分，而误按回车不可撤销。"""
    a = parse("回车这个词是怎么来的")
    assert a.key == "" and a.text == "回车这个词是怎么来的"


def test_plain_sentence_passes_through_unchanged():
    """绝大多数情况走这条路，命令词不能有机会吞掉正常句子。"""
    a = parse("今天天气很好，我们一起去公园散步吧。")
    assert a.key == "" and not a.stop
    assert a.text == "今天天气很好，我们一起去公园散步吧。"


def test_stop_words_end_dictation():
    for w in ("停止听写", "听写结束。", "结束听写"):
        a = parse(w)
        assert a.stop and a.key == "" and a.text == ""


def test_stop_word_wins_over_key_word():
    """说「停止听写」时不该先按个什么键再停。"""
    a = parse("停止听写")
    assert a.stop and a.key == ""


def test_longer_command_wins():
    """「停止听写」不能被「停止」先吃掉——虽然默认表里没有裸「停止」，
    这条规则要挡住用户自己加了短词的情况。"""
    a = parse("停止听写", stops=("停止", "停止听写"))
    assert a.stop and a.text == ""


def test_text_before_stop_word_is_still_injected():
    """说到一半决定停：前面的话不能白说。命令词前的那个逗号是分隔符，
    连同命令词一起去掉。"""
    a = parse("这句话要留下，听写结束")
    assert a.stop and a.text == "这句话要留下"


def test_empty_input():
    assert parse("").empty
    assert parse("。").empty


def test_merge_keys_can_add_and_remove():
    t = merge_keys({"确认": "enter"})
    assert t["确认"] == "enter" and t["回车"] == "enter"
    t = merge_keys({"换行": ""})       # 值留空 = 删掉这个默认词
    assert "换行" not in t and "回车" in t
    assert DEFAULT_KEYS["换行"] == "enter"   # 默认表本身不被改坏


def test_action_empty_property():
    assert Action().empty
    assert not Action(text="x").empty
    assert not Action(key="enter").empty
