"""myna —— Linux 桌面语音输入法。"""

__version__ = "0.1.2"

import os as _os

# onnxruntime 的官方包（Linux 上约自 1.29 起）默认向微软上报遥测：固定设备标识、
# 系统与 CPU 型号、Python 的完整路径等。这个变量只在 onnxruntime 加载之前设才有效，
# 所以放在包的最开头，覆盖所有入口。用户自己设过就尊重用户的。
_os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
