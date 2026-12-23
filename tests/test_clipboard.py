"""剪贴板写入的回归测试。

真实事故：wl-copy 和 xclip 都**不会退出**（Wayland/X11 的剪贴板要求源进程存活
提供内容），原实现却用 subprocess.run(timeout=3) 等它结束。结果每次都超时、
判定「写剪贴板失败」并直接 return——粘贴那一步压根没执行。用户说完话，文本
静静躺在剪贴板里，屏幕上什么也没出现。
"""

import subprocess

import pytest

from myna import inject


class FakeProc:
    """模拟一个写完就常驻、不退出的 wl-copy。"""

    def __init__(self, *a, **k):
        self.stdin = _FakeStdin()
        self._alive = True

    def poll(self):
        return None if self._alive else 0


class DeadProc(FakeProc):
    """模拟一个立刻退出的持有进程——那才是真的写失败。"""

    def poll(self):
        return 1


class _FakeStdin:
    def __init__(self):
        self.written = b""

    def write(self, b):
        self.written += b

    def close(self):
        pass


@pytest.fixture(autouse=True)
def clean_holders():
    inject._holders.clear()
    yield
    inject._holders.clear()


def test_does_not_wait_for_clipboard_process(monkeypatch):
    """绝不能等 wl-copy 退出——它永远不退。"""
    monkeypatch.setattr(inject.shutil, "which", lambda p: f"/usr/bin/{p}")
    monkeypatch.setattr(inject.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(inject.time, "sleep", lambda s: None)
    monkeypatch.setattr(inject, "clipboard_get", lambda primary=False: "你好")

    def forbidden(*a, **k):
        raise AssertionError("不该用 subprocess.run 等剪贴板进程结束")

    monkeypatch.setattr(inject.subprocess, "run", forbidden)

    assert inject.clipboard_set("你好") is True


def test_must_read_back_not_just_check_the_process(monkeypatch):
    """写入成功与否只能靠**读回**判断，不能用「进程还活着」代替。

    真实事故：为了省掉 wl-paste（窗口闪的元凶），改成「进程还在跑就算成功」。
    进程活着只证明 wl-copy 启动了，**不证明合成器已经把 selection 交给它**——
    于是 50ms 后就去按粘贴键，剪贴板里还是上一句话。用户看到的是同一句重复
    三遍，而日志里每一步都显示成功。

    这里要的不是「写操作有没有出错」，而是「现在去粘，粘到的是不是新内容」。
    只有真的读一次才能回答后者。
    """
    reads = []

    def _get(primary=False):
        reads.append(primary)
        return "你好"

    monkeypatch.setattr(inject.shutil, "which", lambda p: f"/usr/bin/{p}")
    monkeypatch.setattr(inject.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(inject.time, "sleep", lambda s: None)
    monkeypatch.setattr(inject, "clipboard_get", _get)

    assert inject.clipboard_set("你好") is True
    assert reads, "进程活着不能代替读回校验"


def test_dead_holder_with_wrong_content_is_a_failure(monkeypatch):
    """进程退了才是真失败，这时读回说了算：读出来不是我们写的，就得报失败。
    剪贴板是「识别结果绝不丢失」的最后一道防线，这条罕见路径值得慢一点。"""
    monkeypatch.setattr(inject.shutil, "which", lambda p: f"/usr/bin/{p}")
    monkeypatch.setattr(inject.subprocess, "Popen", DeadProc)
    monkeypatch.setattr(inject.time, "sleep", lambda s: None)
    monkeypatch.setattr(inject, "clipboard_get", lambda primary=False: "别的东西")

    assert inject.clipboard_set("你好") is False


def test_readback_tolerates_trailing_whitespace(monkeypatch):
    """走读回那条慢路时，尾部空白不算差异。"""
    monkeypatch.setattr(inject.shutil, "which", lambda p: f"/usr/bin/{p}")
    monkeypatch.setattr(inject.subprocess, "Popen", DeadProc)
    monkeypatch.setattr(inject.time, "sleep", lambda s: None)
    monkeypatch.setattr(inject, "clipboard_get", lambda primary=False: "你好\n")

    assert inject.clipboard_set("你好") is True


def test_reaps_exited_holders(monkeypatch):
    """回收退出的持有进程，避免僵尸堆积。"""
    p = FakeProc()
    p._alive = False
    inject._holders.append(p)
    inject._reap()
    assert inject._holders == []


def test_keeps_live_holders():
    p = FakeProc()
    inject._holders.append(p)
    inject._reap()
    assert inject._holders == [p]  # 还活着的（正持有剪贴板）不能动


def test_no_clipboard_tool_available(monkeypatch):
    monkeypatch.setattr(inject.shutil, "which", lambda p: None)
    assert inject.clipboard_set("你好") is False
