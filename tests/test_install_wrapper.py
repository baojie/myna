"""没装 myna 命令就 install、以及 doctor 的后端检查。

真实故障：从源码目录直接 `./run.sh install`，单元里写的是 `python -m myna`，
而 PYTHONPATH 只在 run.sh 进程里有效，服务和快捷键全都报找不到模块。
"""

import os
import subprocess

import pytest

from myna import install
from myna.config import Config


def test_wrapper_runs_without_pythonpath(monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda p: None)
    monkeypatch.setattr(install, "_importable_without_pythonpath", lambda: False)
    exe = install._myna_exe()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    r = subprocess.run([exe, "--help"], cwd="/", env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "asr-server" in r.stdout


def test_installed_package_uses_python_m(monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda p: None)
    monkeypatch.setattr(install, "_importable_without_pythonpath", lambda: True)
    assert install._myna_exe().endswith(" -m myna")
    assert not install.wrapper_path().exists()


def _checks(monkeypatch, versions, **asr):
    monkeypatch.setattr(install, "_version", versions.get)
    cfg = Config()
    for k, v in asr.items():
        setattr(cfg.asr, k, v)
    return {item: (ok, detail) for ok, item, detail in install.backend_checks(cfg)}


QWEN = {"onnxruntime": "1.32.0", "librosa": "1.1.0", "huggingface_hub": "2.8.0",
        "tokenizers": "0.23.3"}


def test_qwen3_does_not_need_faster_whisper(monkeypatch):
    c = _checks(monkeypatch, QWEN)
    assert "faster-whisper" not in c and all(ok for ok, _ in c.values())


def test_tokenizers_1x_is_flagged(monkeypatch):
    c = _checks(monkeypatch, {**QWEN, "tokenizers": "1.0.0"})
    assert not c["tokenizers"][0]


def test_whisper_preset_still_needs_faster_whisper(monkeypatch):
    assert not _checks(monkeypatch, QWEN, model="medium")["faster-whisper"][0]


def test_remote_client_needs_no_backend(monkeypatch):
    c = _checks(monkeypatch, {}, servers=["http://gpu-box.lan:8131"])
    assert all(ok for ok, _ in c.values())


def test_version_sees_packages_in_env_file_pythonpath(monkeypatch, tmp_path):
    d = tmp_path / "libs" / "onnxruntime_gpu-1.26.0.dist-info"
    d.mkdir(parents=True)
    (d / "METADATA").write_text("Metadata-Version: 2.1\nName: onnxruntime-gpu\nVersion: 1.26.0\n")
    (tmp_path / "env").write_text(f"PYTHONPATH={tmp_path / 'libs'}\n")
    monkeypatch.setattr(install, "CONFIG_PATH", tmp_path / "config.toml")
    assert install._version("onnxruntime-gpu") == "1.26.0"


def test_model_cache_check_follows_hf_home(monkeypatch, tmp_path):
    """HF_HOME 指到别处时，doctor 曾一直说「尚未下载模型」。"""
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    assert not install._model_cache_check()[0]
    (tmp_path / "hf" / "hub").mkdir(parents=True)
    ok, _, detail = install._model_cache_check()
    assert ok and str(tmp_path / "hf" / "hub") in detail
