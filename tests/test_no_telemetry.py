"""「全程本地」的保证：onnxruntime 默认向微软上报遥测，必须在它加载前关掉。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parent.parent / "src")


def _run(code, **env):
    base = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       env={**base, "PYTHONPATH": SRC, **env})
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


SHOW = "import myna, os; print(os.environ['ORT_DISABLE_TELEMETRY'])"


def test_disabled_as_soon_as_package_is_imported():
    assert _run(SHOW) == "1"


def test_user_setting_wins():
    assert _run(SHOW, ORT_DISABLE_TELEMETRY="0") == "0"


@pytest.mark.parametrize("module", ["myna.cli", "myna.asr", "myna.qwen3_asr", "myna.vad"])
def test_onnxruntime_is_not_loaded_before_the_switch(module):
    code = (f"import sys, os, {module}; "
            "print('onnxruntime' in sys.modules, os.environ['ORT_DISABLE_TELEMETRY'])")
    assert _run(code) == "False 1"
