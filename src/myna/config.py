"""配置加载。全部字段可选，缺省即默认值。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

CONFIG_PATH = Path(
    os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
) / "myna" / "config.toml"


def runtime_dir() -> Path:
    """运行时目录，优先 tmpfs，录音不落盘。"""
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    d = Path(base) / "myna"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        d = Path("/tmp") / f"myna-{os.getuid()}"
        d.mkdir(parents=True, exist_ok=True)
    return d


def socket_path() -> Path:
    return runtime_dir() / "control.sock"


@dataclass
class AsrConfig:
    model: str = "qwen3"
    fallback_model: str = "small"
    device: str = "auto"  # auto | cuda | cpu
    language: str = "zh"
    # 实测：这句 prompt 同时解决了繁体输出和 small 档的误识，是必需参数而非优化
    initial_prompt: str = "以下是简体中文的句子。"
    beam_size: int = 5
    vad_filter: bool = True
    # 远程识别服务器（`myna asr-server` 起的），按顺序试，如
    # ["http://gpu-box.lan:8131", "http://100.64.0.10:8131"]。
    # 非空时本机不加载模型，上面的 model/device 只对服务端有意义
    servers: list[str] = field(default_factory=list)
    remote_connect_timeout: float = 2.0
    remote_timeout: float = 60.0


@dataclass
class AudioConfig:
    max_seconds: float = 120.0
    min_seconds: float = 0.3


@dataclass
class InjectConfig:
    method: str = "clipboard"  # clipboard | type
    # 默认用 shift+insert：终端和普通输入框都认它，省掉「进终端前先切一下」。
    # 代价是终端那边粘的是 PRIMARY，所以 inject() 会把两份 selection 都写上
    paste_key: str = "shift+insert"
    restore_clipboard: bool = True
    # 按窗口类覆盖粘贴键，例如 { "org.gnome.Console" = "ctrl+shift+v" }
    paste_key_by_app: dict[str, str] = field(default_factory=dict)


@dataclass
class PostprocessConfig:
    to_simplified: bool = True
    strip: bool = True


@dataclass
class HistoryConfig:
    """识别历史存档。默认开着——攒下来的记录是日后批量纠错唯一的原料。"""

    enabled: bool = True
    # 音频默认不存：存了才能重跑新模型做 A/B，但也最占盘。要做 batch 纠错
    # 建议打开，并把 dir 指到空间富裕的盘
    save_audio: bool = False
    max_audio_mb: float = 200.0  # 音频总量上限，超了删最旧的
    dir: str = ""  # 留空即 ~/.local/share/myna


@dataclass
class ModelsConfig:
    """模型权重存放位置。

    默认跟随 HuggingFace 自己的规矩（HF_HUB_CACHE / HF_HOME / ~/.cache），
    但本机常常是「主盘放不下、得挪到别的盘」，而 HF 的环境变量对 systemd
    服务和终端是两套，很容易只改了一边——所以这里给一个配置项，daemon 和
    CLI 都从同一个地方读。
    """

    # HF 缓存目录，即里面直接放 models--<org>--<repo>/ 的那一层。
    # 留空 = 不干预，走 HF 默认。
    cache_dir: str = ""


@dataclass
class GateConfig:
    """回声闸门：机器在放声音时不识别。

    myna 自己没有 TTS，播的人是外部程序，所以只能从系统侧看有没有正在出声的
    播放流（`sink`），另留一条手动通道（`manual`）给肯配合的程序把播放括起来。
    两条是**或**关系，任一要求闭麦就闭麦；手动那条最准，不依赖任何猜测。
    """

    enabled: bool = True
    source: str = "both"        # sink（看播放流）| manual（只认手动）| both
    # 播放流消失后再等这么久才开闸：扬声器尾音和房间混响还拖在后面，
    # 立刻开闸等于把自己的回声当成用户说话
    hangover_ms: float = 400
    # 只认这几个程序的播放（对 application.name / 进程名做子串匹配）。
    # 留空 = 任何播放流都闭麦，代价是放音乐、看视频时麦克风也哑着
    only_apps: list[str] = field(default_factory=list)


@dataclass
class ListenConfig:
    """麦克风常开的两种模式。默认关着——「一直在听」必须是用户显式打开的。"""

    # off | wake（唤醒词）| talk（对话模式），daemon 启动时的默认模式
    mode: str = "off"
    # 唤醒词引擎。asr = 把切出来的每段转写一遍在文本里找唤醒词，零新依赖、
    # 任意中文词可用；openwakeword 是常驻声学模型，但内置词只有英文，尚未接入
    engine: str = "asr"            # asr | openwakeword
    wake_words: list[str] = field(default_factory=list)  # 留空即用 wake.DEFAULT_WORDS
    threshold: float = 0.5         # 唤醒词得分阈值
    # 终止词。留空即用 commands.DEFAULT_STOPS（停止听写 / 听写结束 / …）
    stop_words: list[str] = field(default_factory=list)
    # 听写中静这么久就收尾，回到等唤醒词。
    # 3 秒是不够的：人组织语言的停顿轻易超过三秒。实测就栽在这里——喊完唤醒词
    # 停下想了想，它自己收尾了，等想好开口说正文时已经不在听写状态，那句话被
    # 当成「没命中唤醒词」直接吞掉。收尾有降调提示音，就算等久一点也听得出来
    silence_ms: float = 8000
    # 提示音。留空即用内置的「叮」（开始）和「咔哒」（收尾）。
    # 换的时候记住两条：音色要不同（光是高低变化听不出来），且都别超过一秒
    cue_wake: str = ""
    cue_done: str = ""

    # ---- 切段参数，对话模式的手感全在这几个数上 ----
    # Silero 判为语音的分数线。定在 0.35 而不是官方常用的 0.5：这是一个明确的
    # 取舍——阈值低了会多收进一些噪声，但轻声说的字、句尾拖下去的音也一并收
    # 得住。错收噪声顶多多出几个废字，错过语音则是用户说的话永远没了
    vad_threshold: float = 0.35
    speech_start_ms: float = 128   # 连续这么久是语音才算开始说话，滤掉键盘声
    # 静音这么久算一句说完。实测本机说话时句中会出现 300ms 量级的气口，
    # 600ms 只有一倍余量，气口稍长就把一句话拦腰切断，故给到 900ms
    segment_silence_ms: float = 900
    min_segment_ms: float = 150     # 有效语音短于此不单独成段（但绝不直接丢，见下）
    # 短片段的处置窗口，一个数管两件事：距上一段这么近的短片段算「续尾」直接
    # 留下；其余短片段先攒着，这么久之内有后续语音就并进去，等不到才丢
    orphan_gap_ms: float = 3000
    max_segment_sec: float = 20    # 一直不停顿也强制切，免得延迟无上限
    pre_pad_ms: float = 600        # 段首回补的音频，防止吞掉第一个字（VAD 起判本身有延迟）

    gate: GateConfig = field(default_factory=GateConfig)


@dataclass
class TrayConfig:
    # 顶栏状态图标。缺 GTK/AppIndicator 时自动跳过，不影响 daemon 本身
    enabled: bool = True


@dataclass
class Config:
    asr: AsrConfig = field(default_factory=AsrConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    inject: InjectConfig = field(default_factory=InjectConfig)
    postprocess: PostprocessConfig = field(default_factory=PostprocessConfig)
    tray: TrayConfig = field(default_factory=TrayConfig)
    listen: ListenConfig = field(default_factory=ListenConfig)
    history: HistoryConfig = field(default_factory=HistoryConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    hotwords: dict[str, str] = field(default_factory=dict)
    # 命令词：说这个词就按那个键。值留空可删掉一个默认词，见 commands.py
    commands: dict[str, str] = field(default_factory=dict)


def _listen(data: dict) -> "ListenConfig":
    """[listen] 段。子表 [listen.gate] 要单独建，_build 只会把它当成一个 dict。"""
    cfg = _build(ListenConfig, data)
    cfg.gate = _build(GateConfig, data.get("gate", {}) or {})
    return cfg


def _build(cls, data: dict):
    """只取 dataclass 认识的键，多余键忽略（配置写错不至于起不来）。"""
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in known})


def save_paste_key(key: str, path: Path | None = None) -> None:
    """把粘贴键写回配置文件，让托盘里的切换在重启后仍然有效。

    这里是**定点文本替换**而不是重新序列化整个 TOML：用户的注释和排版比
    我们的整洁更值钱，重写一遍会把它们全抹掉。代价是只认得 `[inject]` 段里
    顶格的 `paste_key = ...`，格式古怪时退化为追加一段——够用。
    """
    import re

    path = path or CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    line = f'paste_key = "{key}"'

    # 只在 [inject] 段内替换：paste_key 这个名字在 [inject.paste_key_by_app]
    # 的子表里也会出现，跨段乱改会写坏用户配置
    # 注意 [ \t]* 而不是 \s*：多行模式下 \s 会把行尾换行符一起吃掉，
    # 拼接时就会把 [inject] 和下一行黏成一行，写出语法坏掉的 TOML
    m = re.search(r"^\[inject\][ \t]*$", text, re.M)
    if m:
        start = m.end()  # 停在 [inject] 行尾，换行符之前
        rest = text[start:]
        next_section = re.search(r"^\[", rest, re.M)
        end = start + (next_section.start() if next_section else len(rest))
        section = text[start:end]
        if re.search(r"^[ \t]*paste_key[ \t]*=", section, re.M):
            section = re.sub(r"^[ \t]*paste_key[ \t]*=.*$", line, section,
                             count=1, flags=re.M)
        else:
            section = "\n" + line + section
        text = text[:start] + section + text[end:]
    else:
        text = (text.rstrip() + f"\n\n[inject]\n{line}\n").lstrip("\n")

    path.write_text(text, encoding="utf-8")


def load(path: Path | None = None) -> Config:
    path = path or CONFIG_PATH
    if not path.exists():
        cfg = Config()
        _export_cache_dir(cfg)
        return cfg
    with path.open("rb") as f:
        raw = tomllib.load(f)
    cfg = Config(
        asr=_build(AsrConfig, raw.get("asr", {})),
        audio=_build(AudioConfig, raw.get("audio", {})),
        inject=_build(InjectConfig, raw.get("inject", {})),
        postprocess=_build(PostprocessConfig, raw.get("postprocess", {})),
        tray=_build(TrayConfig, raw.get("tray", {})),
        listen=_listen(raw.get("listen", {})),
        history=_build(HistoryConfig, raw.get("history", {})),
        models=_build(ModelsConfig, raw.get("models", {})),
        hotwords={str(k): str(v) for k, v in raw.get("hotwords", {}).items()},
        commands={str(k): str(v) for k, v in raw.get("commands", {}).items()},
    )
    _export_cache_dir(cfg)
    return cfg


def _export_cache_dir(cfg: Config) -> None:
    """把 models.cache_dir 落到 HF_HUB_CACHE 环境变量上。

    改进程环境是副作用，但这是唯一能一次管住所有下游的地方：模型路径不只
    我们自己算，huggingface_hub 和 faster-whisper 各自也会去读 HF 的环境
    变量。只改我们这边，就会出现「myna 说没下载、HF 却往另一个盘下」的分裂。
    已经显式设了 HF_HUB_CACHE 的（比如 systemd 里写死的）不覆盖——命令行/
    服务定义应当压过配置文件。
    """
    if cfg.models.cache_dir and not os.environ.get("HF_HUB_CACHE"):
        os.environ["HF_HUB_CACHE"] = str(
            Path(cfg.models.cache_dir).expanduser())
