"""唤醒词匹配测试。"""

from myna.config import Config
from myna.wake import DEFAULT_WORDS, AsrWake, load


def test_bare_wake_word():
    hit, rest = AsrWake().match("小八")
    assert hit and rest == ""


def test_wake_word_with_following_speech():
    """「小八，帮我写封邮件」——唤醒词后面那半句是正文，不能扔。"""
    hit, rest = AsrWake().match("小八，帮我写封邮件")
    assert hit and rest == "帮我写封邮件"


def test_leading_punctuation_is_trimmed():
    """免得正文以逗号开头。"""
    for t in ("小八，你好", "小八。你好", "小八 你好", "小八：你好"):
        assert AsrWake().match(t)[1] == "你好"


def test_no_wake_word():
    hit, rest = AsrWake().match("今天天气很好")
    assert not hit and rest == ""


def test_last_occurrence_wins():
    """「你说小八的时候小八就醒了」——用户真正想唤醒的是后面那次，
    取最后一次，剩下的正文也更合理。"""
    hit, rest = AsrWake(["小八"]).match("你说小八的时候小八就醒了")
    assert hit and rest == "就醒了"


def test_custom_words_replace_defaults():
    w = AsrWake(["阿福"])
    assert w.words == ["阿福"]
    assert not w.match("小八")[0]
    assert w.match("阿福在吗")[1] == "在吗"


def test_empty_config_falls_back_to_defaults():
    """过滤要在回落之前。配置里写成 [""] 时若先取 words，过滤完剩下空表，
    唤醒词模式就静默失效了——麦克风开着却永远不可能被唤醒，日志里还一切正常。"""
    assert AsrWake([]).words == list(DEFAULT_WORDS)
    assert AsrWake([""]).words == list(DEFAULT_WORDS)
    assert AsrWake(["", "  "]).words == list(DEFAULT_WORDS)
    assert AsrWake([" 阿福 "]).words == ["阿福"]      # 顺带去掉两边空白


def test_load_warns_but_still_works_for_unimplemented_engine(caplog):
    """配置成 openwakeword 时明确退回 asr 并说明，而不是静默换一条路——
    用户以为在用 A、实际跑的是 B，出问题时最难查。"""
    cfg = Config()
    cfg.listen.engine = "openwakeword"
    with caplog.at_level("WARNING", logger="myna"):
        w = load(cfg)
    assert isinstance(w, AsrWake)
    assert "尚未接入" in caplog.text


def test_load_warns_on_unknown_engine(caplog):
    cfg = Config()
    cfg.listen.engine = "porcupine"
    with caplog.at_level("WARNING", logger="myna"):
        load(cfg)
    assert "不认识" in caplog.text


def test_homophones_of_the_default_word_are_accepted():
    """走 asr 引擎必然遇到同音字：实测喊「小八」，模型转出来是「小巴。」，
    于是永远唤不醒而日志里一切正常。单字词没有上下文，模型在同音字里挑哪个
    基本靠运气——多认几个的代价远小于「喊了没反应」。"""
    w = AsrWake()
    for heard in ("小八", "小巴。", "小吧", "小霸", "八哥", "巴哥"):
        assert w.match(heard)[0], heard


def test_homophone_still_splits_the_following_speech():
    assert AsrWake().match("小巴，帮我写封邮件")[1] == "帮我写封邮件"


def test_wake_and_done_cues_are_different_sounds():
    """开始听和不听了必须一耳朵能分开，而且要靠**音色**分——试过升调/降调那对，
    在一声短促的提示里根本听不出区别。"""
    from myna.notify import _SOUNDS

    assert _SOUNDS["wake"] != _SOUNDS["done"]


def test_cues_stay_under_one_second():
    """唤醒音一响人就要开口，等不了；收尾音拖长了也只是噪音。"""
    import shutil
    import subprocess

    from myna.notify import _SOUNDS

    if not shutil.which("ffprobe"):
        return
    for kind, path in _SOUNDS.items():
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "format=duration", "-of", "csv=p=0", path],
                           capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            assert float(r.stdout.strip()) <= 1.0, f"{kind} 提示音超过一秒"


def test_bad_cue_path_falls_back_to_default(caplog):
    """配置写错不该变成「没有提示音」——那种症状查不出原因。"""
    from myna import notify

    before = dict(notify._SOUNDS)
    with caplog.at_level("WARNING", logger="myna"):
        notify.set_cues(wake="/nope/does-not-exist.oga")
    assert notify._SOUNDS == before
    assert "不存在" in caplog.text
