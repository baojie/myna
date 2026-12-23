"""语音活动检测：Silero VAD（ONNX），缺模型时退化为能量门限。

为什么不用 faster-whisper 自带的 `vad_filter`：那个在**整段音频转写时**滤静音，
而这里要的是「实时判断这 32 毫秒有没有人在说话」，好据此切段。两回事。

刻意钉死在 CPU：模型只有 2MB，单帧推理不到 1ms，而 GPU 上正跑着 qwen3——
为了这点算力去抢显存和 CUDA 流，是拿主功能的延迟换零收益。
"""

from __future__ import annotations

import logging
from pathlib import Path

from .stream import FRAME_SAMPLES, SAMPLE_RATE

log = logging.getLogger("myna")

MODEL_REPO = "onnx-community/silero-vad"
MODEL_FILE = "onnx/model.onnx"


def model_path(*, allow_download: bool = True) -> Path | None:
    """VAD 模型在本地缓存里的路径；没有且不许下载时返回 None。

    先只查本地缓存再考虑联网，和 asr.py 的加载顺序一致——「全程本地」这句话
    要成立，就不能为了校验版本每次启动都去连 HuggingFace。
    """
    from huggingface_hub import hf_hub_download

    from .models import cache_root

    for local_only in (True, False):
        if local_only is False and not allow_download:
            return None
        try:
            return Path(hf_hub_download(MODEL_REPO, MODEL_FILE,
                                        cache_dir=str(cache_root()),
                                        local_files_only=local_only))
        except Exception:
            continue
    return None


class SileroVad:
    """Silero VAD v5。只吃 16kHz、512 采样的帧，多一个少一个都会报错。"""

    def __init__(self, path: Path) -> None:
        import numpy as np
        import onnxruntime as ort

        opts = ort.SessionOptions()
        # 单线程足够（单帧 <1ms），多开只会和转写抢 CPU
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        self._np = np
        self._sess = ort.InferenceSession(str(path), opts,
                                          providers=["CPUExecutionProvider"])
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self.reset()

    def reset(self) -> None:
        """清空 RNN 隐状态。闸门关闭、模式切换后必须调用，否则会带着上一段的
        记忆去判断新的一段。"""
        self._state = self._np.zeros((2, 1, 128), dtype=self._np.float32)

    def score(self, frame: bytes) -> float:
        np = self._np
        if len(frame) != FRAME_SAMPLES * 2:
            raise ValueError(f"Silero VAD 只接受 {FRAME_SAMPLES} 采样的帧")
        x = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768.0
        out, self._state = self._sess.run(
            None, {"input": x.reshape(1, -1), "state": self._state, "sr": self._sr})
        return float(out[0][0])


class EnergyVad:
    """兜底：自适应噪声门限。

    比 Silero 差得多——空调声、键盘声都可能算「语音」——但它保证在没有模型、
    没有 onnxruntime 的机器上功能仍然可用，只是切得糙一点。
    """

    NOISE_DECAY = 0.995   # 噪声底噪跟得慢，免得被一句长话带跑
    NOISE_RISE = 0.02
    RATIO = 3.0           # 高出底噪这么多倍算语音

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._floor = 200.0

    def score(self, frame: bytes) -> float:
        import array
        import math

        a = array.array("h")
        a.frombytes(frame)
        rms = math.sqrt(sum(v * v for v in a) / len(a)) if a else 0.0
        if rms < self._floor:
            self._floor = self._floor * self.NOISE_DECAY + rms * (1 - self.NOISE_DECAY)
        else:
            self._floor += (rms - self._floor) * self.NOISE_RISE
        return 1.0 if rms > max(self._floor * self.RATIO, 120.0) else 0.0


def load(*, allow_download: bool = True):
    """按可用性挑一个 VAD 回来。永远不抛异常——常开模式不该因为缺个 2MB 的
    模型就整个起不来。"""
    path = model_path(allow_download=allow_download)
    if path is not None:
        try:
            v = SileroVad(path)
            log.info("VAD：Silero（%s）", path.name)
            return v
        except Exception as e:
            log.warning("Silero VAD 加载失败，退回能量门限：%s", e)
    else:
        log.warning("没找到 Silero VAD 模型，退回能量门限（切句会糙一些）")
    return EnergyVad()
