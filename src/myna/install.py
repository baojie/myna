"""安装：systemd user unit + GNOME 快捷键；以及依赖自检 doctor。

GNOME 自定义快捷键有一种难查的坏法：name 和 command 都对，binding 却是空字符串，
等于没绑。这里必须真正绑上并回读确认。
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .config import CONFIG_PATH, socket_path

SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM_SCHEMA = f"{SCHEMA}.custom-keybinding"
PREFIX = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
KEY_NAME = "myna 语音输入"
# 不要用 <Super>d：GNOME 自带的「显示桌面」就占着它，绑上去按了只会最小化窗口。
# <Super>z 实测空闲，且左手单手可及。
DEFAULT_BINDING = "<Super>z"

# 扫这些 schema 找冲突。GNOME 的快捷键散落在好几个 schema 里，只看一个会漏。
KEYBINDING_SCHEMAS = (
    "org.gnome.desktop.wm.keybindings",
    "org.gnome.shell.keybindings",
    "org.gnome.settings-daemon.plugins.media-keys",
    "org.gnome.mutter.keybindings",
    "org.gnome.mutter.wayland.keybindings",
)


def find_conflicts(binding: str) -> list[str]:
    """找出还有谁占着这个键，返回 "schema 项名" 的列表。

    绑一个已被占用的键，症状是「按了没反应」或者「按了在干别的事」，
    而配置看起来完全正常——很难查。装之前就该拦住。
    """
    hits = []
    for schema in KEYBINDING_SCHEMAS:
        try:
            r = subprocess.run(["gsettings", "list-recursively", schema],
                               capture_output=True, text=True, timeout=10)
        except Exception:
            continue
        if r.returncode != 0:
            continue
        for line in r.stdout.splitlines():
            parts = line.split(None, 2)
            if len(parts) < 3:
                continue
            sch, key, value = parts
            # 值形如 ['<Super>d', ...]，要精确匹配整个键位而非子串，
            # 否则 <Super>d 会误命中 <Primary><Super>d
            if f"'{binding}'" in value:
                hits.append(f"{sch} {key}")

    # 自定义快捷键各自住在带路径的子 schema 里，list-recursively 扫不到，
    # 得顺着列表逐个查——否则两个自定义键撞在一起完全发现不了
    try:
        for path in _parse_list(_gsettings("get", SCHEMA, "custom-keybindings")):
            target = f"{CUSTOM_SCHEMA}:{path}"
            try:
                if _gsettings("get", target, "binding").strip("'\"") != binding:
                    continue
                name = _gsettings("get", target, "name").strip("'\"")
            except RuntimeError:
                continue
            hits.append(f"{SCHEMA} custom-keybindings（自定义快捷键「{name}」）")
    except RuntimeError:
        pass

    return hits

UNIT_PATH = Path.home() / ".config" / "systemd" / "user" / "myna.service"

UNIT = """[Unit]
Description=myna 八哥语音输入守护进程
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Type=simple
# 可选：依赖装在非默认位置时，在这个文件里写 PYTHONPATH / LD_LIBRARY_PATH
EnvironmentFile=-%E/myna/env
ExecStart={exe} daemon
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
"""


def _gsettings(*args: str) -> str:
    r = subprocess.run(["gsettings", *args], capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError(f"gsettings {' '.join(args)} 失败：{r.stderr.strip()}")
    return r.stdout.strip()


def _parse_list(raw: str) -> list[str]:
    raw = raw.strip()
    if raw in ("@as []", "[]", ""):
        return []
    return [p.strip().strip("'\"") for p in raw.strip("[]").split(",") if p.strip()]


def _myna_exe() -> str:
    """快捷键要在没有 shell 环境的情况下执行，必须用绝对路径。"""
    exe = shutil.which("myna")
    if exe:
        return exe
    if _importable_without_pythonpath():
        return f"{sys.executable} -m myna"
    return str(_write_wrapper())


def _importable_without_pythonpath() -> bool:
    """服务和快捷键的环境里没有 run.sh 设的 PYTHONPATH，要按那个环境来判断。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        return subprocess.run([sys.executable, "-c", "import myna"], cwd="/", env=env,
                              capture_output=True, timeout=30).returncode == 0
    except Exception:
        return False


def wrapper_path() -> Path:
    from .history import data_dir

    return data_dir() / "bin" / "myna"


def _write_wrapper() -> Path:
    """没 pip install、直接从源码目录跑时，写一个自带 src 路径的启动脚本。

    不能写 `python -m myna`：那要靠 run.sh 设的 PYTHONPATH，服务里没有，装完起不来。
    """
    src = Path(__file__).resolve().parent.parent
    path = wrapper_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        "# 由 myna install 生成；源码目录搬走后请重跑一次 install\n"
        f"PYTHONPATH={shlex.quote(str(src))}${{PYTHONPATH:+:$PYTHONPATH}}\n"
        "export PYTHONPATH\n"
        f'exec {shlex.quote(sys.executable)} -m myna "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def install_shortcut(binding: str = DEFAULT_BINDING, *, force: bool = False) -> str:
    """写入 GNOME 自定义快捷键，幂等：已有同名条目就地更新，不重复追加。

    绑之前先查冲突：绑一个已被占用的键，写入和回读都会成功，但按下去是别人
    响应——这种「配置看着全对，功能就是不工作」最难查。宁可在这里拦住。
    """
    conflicts = [c for c in find_conflicts(binding)
                 if not c.startswith(f"{SCHEMA} custom-keybindings")]
    if conflicts and not force:
        raise RuntimeError(
            f"{binding} 已经被占用：\n  " + "\n  ".join(conflicts)
            + "\n\n换一个键（myna install --key '<Super>z'），"
              "或先在「设置 → 键盘」里解绑；确实要覆盖用 --force。")

    existing = _parse_list(_gsettings("get", SCHEMA, "custom-keybindings"))

    slot = None
    for path in existing:
        try:
            name = _gsettings("get", f"{CUSTOM_SCHEMA}:{path}", "name").strip("'\"")
        except RuntimeError:
            continue
        if name == KEY_NAME:
            slot = path
            break

    if slot is None:
        used = {p for p in existing}
        i = 0
        while f"{PREFIX}custom{i}/" in used:
            i += 1
        slot = f"{PREFIX}custom{i}/"
        existing.append(slot)
        value = "[" + ", ".join(f"'{p}'" for p in existing) + "]"
        _gsettings("set", SCHEMA, "custom-keybindings", value)

    target = f"{CUSTOM_SCHEMA}:{slot}"
    _gsettings("set", target, "name", KEY_NAME)
    _gsettings("set", target, "command", f"{_myna_exe()} toggle")
    _gsettings("set", target, "binding", binding)

    # 回读确认——空 binding 是真实出现过的故障，必须验证真的写进去了
    got = _gsettings("get", target, "binding").strip("'\"")
    if got != binding:
        raise RuntimeError(f"快捷键写入后回读不符：期望 {binding}，实际 {got!r}")
    return slot


def remove_shortcut() -> bool:
    existing = _parse_list(_gsettings("get", SCHEMA, "custom-keybindings"))
    kept = []
    removed = False
    for path in existing:
        try:
            name = _gsettings("get", f"{CUSTOM_SCHEMA}:{path}", "name").strip("'\"")
        except RuntimeError:
            kept.append(path)
            continue
        if name == KEY_NAME:
            removed = True
        else:
            kept.append(path)
    value = "[" + ", ".join(f"'{p}'" for p in kept) + "]" if kept else "@as []"
    _gsettings("set", SCHEMA, "custom-keybindings", value)
    return removed


def install_service() -> Path:
    UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    UNIT_PATH.write_text(UNIT.format(exe=_myna_exe()), encoding="utf-8")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, timeout=30)
    subprocess.run(["systemctl", "--user", "enable", "--now", "myna.service"],
                   check=False, timeout=30)
    return UNIT_PATH


def remove_service() -> None:
    subprocess.run(["systemctl", "--user", "disable", "--now", "myna.service"],
                   check=False, timeout=30)
    UNIT_PATH.unlink(missing_ok=True)
    wrapper_path().unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, timeout=30)


DESKTOP_ID = "myna.desktop"
DESKTOP_PATH = Path.home() / ".local" / "share" / "applications" / DESKTOP_ID
ICON_DIR = Path.home() / ".local" / "share" / "icons" / "hicolor"
ICON_PATH = ICON_DIR / "256x256" / "apps" / "myna.png"
SHELL_SCHEMA = "org.gnome.shell"

# 各家终端把「执行这条命令」写成不同的开关，kitty 直接跟命令不用开关。
# 用来在 dock 右键菜单里开一个窗口看状态和日志——没有终端就不装这几项。
TERMINALS = (
    ("kitty", []),
    ("ghostty", ["-e"]),
    ("alacritty", ["-e"]),
    ("wezterm", ["-e"]),
    ("gnome-terminal", ["--"]),
    ("konsole", ["-e"]),
    ("xfce4-terminal", ["-x"]),
    ("terminator", ["-x"]),
    ("x-terminal-emulator", ["-e"]),
)


def _find_terminal() -> str | None:
    """返回 "终端 开关" 前缀，后面直接跟命令；找不到返回 None。"""
    for prog, flags in TERMINALS:
        exe = shutil.which(prog)
        if exe:
            return " ".join([exe, *flags])
    return None


def render_desktop(exe: str, icon: str, term: str | None) -> str:
    """把模板填成最终的 .desktop 内容。

    状态/重启用 `bash -c "...; read"` 把窗口留住——Desktop Action 分组里不能写
    Terminal= 键，只能自己撑住窗口，否则命令跑完窗口瞬间关掉，什么都看不见。

    重启后要轮询等模型进显存（十几秒）再报状态，否则看到的是「还没起来」的假象。
    循环次数写成字面量而不是 $(seq 40)：`$` 在 .desktop 的 Exec 里是保留字符，
    得转义，写字面量省掉一层容易出错的引号嵌套。
    """
    wait = " ".join(str(i) for i in range(1, 41))
    tmpl = (Path(__file__).parent / "assets" / "myna.desktop.in").read_text(encoding="utf-8")
    if term:
        actions = "Status;Restart;Log;"
        sections = f"""
[Desktop Action Status]
Name=查看状态
Exec={term} bash -c "{exe} status; read -n1 -r -p 按任意键关闭"

[Desktop Action Restart]
Name=重启守护进程
Exec={term} bash -c "systemctl --user restart myna.service; for i in {wait}; do {exe} status > /dev/null 2>&1 && break; sleep 1; done; {exe} status; read -n1 -r -p 按任意键关闭"

[Desktop Action Log]
Name=跟踪日志
Exec={term} journalctl --user -u myna.service -f -n 50
"""
    else:
        actions = ""
        sections = ""
    return (tmpl.replace("@EXEC@", exe)
                .replace("@ICON@", icon)
                .replace("@TERM_ACTIONS@", actions)
                .replace("@TERM_SECTIONS@", sections).rstrip() + "\n")


def _favorites(add: bool) -> bool:
    """把 myna 加进 / 移出 GNOME dock 的收藏。不是 GNOME 就静默跳过。"""
    try:
        favs = _parse_list(_gsettings("get", SHELL_SCHEMA, "favorite-apps"))
    except Exception:
        return False
    if add:
        if DESKTOP_ID in favs:
            return False
        favs = [DESKTOP_ID, *favs]
    else:
        if DESKTOP_ID not in favs:
            return False
        favs = [f for f in favs if f != DESKTOP_ID]
    value = "[" + ", ".join(f"'{f}'" for f in favs) + "]" if favs else "@as []"
    try:
        _gsettings("set", SHELL_SCHEMA, "favorite-apps", value)
    except Exception:
        return False
    return True


def install_launcher() -> Path:
    """装 dock/应用列表里的图标。幂等。"""
    ICON_PATH.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).parent / "assets" / "myna.png", ICON_PATH)
    scalable = ICON_DIR / "scalable" / "apps" / "myna.svg"
    scalable.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).parent / "assets" / "myna.svg", scalable)

    DESKTOP_PATH.parent.mkdir(parents=True, exist_ok=True)
    DESKTOP_PATH.write_text(
        render_desktop(_myna_exe(), str(ICON_PATH), _find_terminal()), encoding="utf-8")
    subprocess.run(["update-desktop-database", str(DESKTOP_PATH.parent)],
                   check=False, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _favorites(add=True)
    return DESKTOP_PATH


def remove_launcher() -> bool:
    _favorites(add=False)
    existed = DESKTOP_PATH.exists()
    DESKTOP_PATH.unlink(missing_ok=True)
    ICON_PATH.unlink(missing_ok=True)
    (ICON_DIR / "scalable" / "apps" / "myna.svg").unlink(missing_ok=True)
    subprocess.run(["update-desktop-database", str(DESKTOP_PATH.parent)],
                   check=False, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return existed


def _model_cache_check() -> tuple[bool, str, str]:
    """缓存位置跟程序实际用的一致（HF_HOME / 配置里的 cache_dir），不写死 ~/.cache。"""
    from .models import cache_root

    root = cache_root()
    where = f" -> {os.readlink(root)}" if root.is_symlink() else ""
    if root.exists():
        return True, "模型缓存", f"{root}{where}"
    return False, "模型缓存", "尚未下载模型，首次运行会自动下载"


def _version(dist: str) -> str | None:
    from importlib.metadata import distributions

    # 服务会读 env 文件里的 PYTHONPATH，终端里跑 doctor 却没有它；不一并查，
    # 装在单独目录的依赖就会被误报成没装
    for d in distributions(name=dist, path=[*_env_file_pythonpath(), *sys.path]):
        return d.version
    return None


def _env_file_pythonpath() -> list[str]:
    try:
        text = (CONFIG_PATH.parent / "env").read_text(encoding="utf-8")
    except OSError:
        return []
    for line in text.splitlines():
        key, _, value = line.strip().partition("=")
        if key == "PYTHONPATH":
            return [p for p in value.strip("'\"").split(":") if p]
    return []


def backend_checks(cfg) -> list[tuple[bool, str, str]]:
    """识别后端的依赖。只查当前配置真正用得上的那一套，用不上的不算未通过。"""
    from .models import is_qwen3

    if cfg.asr.servers:
        return [(True, "识别后端", f"远程（{len(cfg.asr.servers)} 台服务器），本机不需要识别依赖")]

    if not is_qwen3(cfg.asr.model):
        from .asr import cuda_available

        ok = _version("faster-whisper") is not None
        return [(ok, "faster-whisper", "已安装" if ok else "pip install faster-whisper"),
                (True, "CUDA", f"可用，将用 {cfg.asr.model} / float16" if cuda_available()
                 else f"不可用，将降级 {cfg.asr.fallback_model} / CPU（精度下降）")]

    out = []
    gpu_build = _version("onnxruntime-gpu")
    ort_ver = gpu_build or _version("onnxruntime")
    out.append((ort_ver is not None, "onnxruntime",
                f"已安装 {ort_ver}" if ort_ver else "pip install onnxruntime（GPU 机器装 onnxruntime-gpu）"))
    for dist in ("librosa", "huggingface_hub"):
        v = _version(dist)
        out.append((v is not None, dist, f"已安装 {v}" if v else f"pip install {dist}"))
    v = _version("tokenizers")
    if v is None:
        out.append((False, "tokenizers", "pip install 'tokenizers<1'"))
    elif v.split(".")[0] != "0":
        out.append((False, "tokenizers", f"{v} 不兼容，会一转写就报错：pip install 'tokenizers<1'"))
    else:
        out.append((True, "tokenizers", f"已安装 {v}"))
    out.append((True, "GPU", "装的是 GPU 版 onnxruntime，实际用没用上看 myna status 的「设备」"
                if gpu_build else "未装 GPU 版 onnxruntime，qwen3 将在 CPU 上跑"))
    return out


def doctor() -> list[tuple[bool, str, str]]:
    """返回 (是否通过, 项目, 说明/修复建议)。"""
    out: list[tuple[bool, str, str]] = []

    for prog, hint in [
        ("ffmpeg", "录音必需：sudo apt install ffmpeg"),
        ("ydotool", "Wayland 下模拟按键必需：sudo apt install ydotool"),
        ("wl-copy", "Wayland 剪贴板：sudo apt install wl-clipboard"),
        ("notify-send", "桌面通知：sudo apt install libnotify-bin"),
    ]:
        ok = shutil.which(prog) is not None
        out.append((ok, prog, "已安装" if ok else hint))

    for prog in ("xdotool", "xclip"):
        ok = shutil.which(prog) is not None
        out.append((True, f"{prog}（可选兜底）", "已安装" if ok else "未安装，仅影响 X11 兜底"))

    sock = Path(f"/run/user/{os.getuid()}/.ydotool_socket")
    out.append((sock.exists(), "ydotoold socket",
                str(sock) if sock.exists()
                else "ydotoold 没在跑：systemctl --user enable --now ydotool"))

    from .config import load as load_config

    cfg = load_config()
    out += backend_checks(cfg)

    # 常开模式（myna listen talk）用的切句 VAD。缺了不影响按键模式，所以
    # 一律报通过，但要说清楚会退化成什么样——退化是静默的，最该被看见
    try:
        from .vad import model_path
        p = model_path(allow_download=False)
        out.append((True, "Silero VAD（对话模式）",
                    f"已就绪：{p}" if p else
                    "未下载，首次 myna listen talk 时自动拉取（2MB）；"
                    "无网时退化为能量门限，切句会糙一些"))
    except Exception as e:
        out.append((True, "Silero VAD（对话模式）",
                    f"不可用（{e}），对话模式将用能量门限切句"))

    try:
        import opencc  # noqa: F401
        out.append((True, "opencc（可选）", "已安装，繁转简可用"))
    except Exception:
        out.append((True, "opencc（可选）", "未安装，繁转简将跳过：pip install opencc-python-reimplemented"))

    if not cfg.asr.servers:  # 远程客户端不在本机放识别模型
        out.append(_model_cache_check())

    out.append((True, "配置文件", str(CONFIG_PATH) if CONFIG_PATH.exists()
                else f"{CONFIG_PATH}（不存在，使用默认值）"))

    from .client import ping

    alive = ping()
    out.append((alive, "守护进程",
                f"运行中，socket {socket_path()}"
                if alive else "未运行：systemctl --user start myna"))

    try:
        existing = _parse_list(_gsettings("get", SCHEMA, "custom-keybindings"))
        found = ""
        for path in existing:
            try:
                if _gsettings("get", f"{CUSTOM_SCHEMA}:{path}", "name").strip("'\"") == KEY_NAME:
                    found = _gsettings("get", f"{CUSTOM_SCHEMA}:{path}", "binding").strip("'\"")
                    break
            except RuntimeError:
                continue
        out.append((bool(found), "快捷键",
                    f"已绑定 {found}" if found else "未绑定（或 binding 为空）：myna install"))
    except Exception as e:
        out.append((False, "快捷键", f"读取失败：{e}"))

    return out
