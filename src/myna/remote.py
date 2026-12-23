"""远程识别：模型常驻在 GPU 机器上，本机只录音、把 wav 发过去拿文字。

为什么要有：小内存、无独显的机器上常驻 qwen3 要吃掉 5G 多内存，
整机就没法干别的了；而在 GPU 机器上，同一个模型只占几 G 显存，
转写还快一个数量级。

两半：
  - 服务端 `myna asr-server`：加载模型（复用 Transcriber），开一个 HTTP 口，
    `POST /transcribe` 收 wav、回 JSON，`GET /health` 报当前模型。
  - 客户端 RemoteAsr：按配置里 `[asr] servers` 的顺序逐个试，第一个成功的
    就用；成功过的排到最前，下次先试它（换了网络、可达的服务器变了也能自动适应）。

不做鉴权：服务端只绑内网或 Tailscale 地址，由网络边界兜住。
只用标准库，客户端那台机器不必装任何识别依赖。
"""

from __future__ import annotations

import http.client
import json
import logging
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("myna.remote")

# 两分钟的 16k 单声道 wav 约 3.8MB，留足余量又不至于被灌爆内存
MAX_BYTES = 64 * 1024 * 1024


class RemoteError(RuntimeError):
    pass


class RemoteAsr:
    """按顺序尝试多台识别服务器。线程安全：只有 servers 的重排要加锁。"""

    def __init__(self, servers: list[str], *, connect_timeout: float = 2.0,
                 timeout: float = 60.0) -> None:
        if not servers:
            raise ValueError("没有配置识别服务器（[asr] servers）")
        self.servers = list(servers)
        self.connect_timeout = connect_timeout
        self.timeout = timeout
        self.last_server: str | None = None
        self._lock = threading.Lock()

    def _post(self, url: str, body: bytes) -> dict:
        u = urlsplit(url)
        if u.scheme != "http" or not u.hostname:
            raise RemoteError(f"只支持 http://host:port 形式：{url}")
        # 连接超时单独设短：排在前面的服务器连不上时，不该干等整个读超时
        conn = http.client.HTTPConnection(u.hostname, u.port or 80,
                                          timeout=self.connect_timeout)
        try:
            conn.connect()
            conn.sock.settimeout(self.timeout)
            path = (u.path.rstrip("/") or "") + "/transcribe"
            conn.request("POST", path, body=body,
                         headers={"Content-Type": "audio/wav"})
            resp = conn.getresponse()
            data = resp.read()
            if resp.status != 200:
                raise RemoteError(f"HTTP {resp.status}：{data[:200].decode('utf-8', 'replace')}")
            return json.loads(data)
        finally:
            conn.close()

    def transcribe(self, wav: str | Path) -> str:
        body = Path(wav).read_bytes()
        with self._lock:
            order = list(self.servers)
        errors = []
        for url in order:
            try:
                t = time.monotonic()
                r = self._post(url, body)
            except Exception as e:  # 连不上、超时、服务端报错，一律换下一台
                log.warning("识别服务器 %s 不可用：%s", url, e)
                errors.append(f"{url}：{e}")
                continue
            log.info("由 %s 识别（%s，往返 %.1fs）", url, r.get("model"),
                     time.monotonic() - t)
            with self._lock:
                self.last_server = url
                if self.servers[0] != url:
                    self.servers.remove(url)
                    self.servers.insert(0, url)
            return str(r.get("text", ""))
        raise RemoteError("所有识别服务器都不可用：" + "；".join(errors))


# ---------------- 服务端 ----------------

def _make_handler(transcriber, lock: threading.Lock):
    class Handler(BaseHTTPRequestHandler):
        server_version = "myna-asr/1"

        def _json(self, code: int, obj: dict) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != "/health":
                self._json(404, {"error": "not found"})
                return
            loaded = transcriber.loaded
            self._json(200, {
                "ok": loaded is not None,
                "model": loaded.name if loaded else None,
                "device": loaded.device if loaded else None,
                "compute_type": loaded.compute_type if loaded else None,
            })

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != "/transcribe":
                self._json(404, {"error": "not found"})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0 or n > MAX_BYTES:
                self._json(413 if n > MAX_BYTES else 400, {"error": f"bad length {n}"})
                return
            body = self.rfile.read(n)
            try:
                with tempfile.NamedTemporaryFile(suffix=".wav") as f:
                    f.write(body)
                    f.flush()
                    t = time.monotonic()
                    # 同一个模型串行用：onnxruntime/ctranslate2 的并发收益有限，
                    # 显存却会翻倍，个人用不值得
                    with lock:
                        text = transcriber.transcribe(Path(f.name))
                    secs = time.monotonic() - t
            except Exception as e:
                log.exception("转写失败")
                self._json(500, {"error": str(e)})
                return
            loaded = transcriber.loaded
            log.info("%s 转写 %d 字节用时 %.2fs", self.client_address[0], n, secs)
            self._json(200, {"text": text, "model": loaded.name if loaded else None,
                             "device": loaded.device if loaded else None,
                             "seconds": round(secs, 3)})

        def log_message(self, fmt, *args) -> None:
            log.debug("%s " + fmt, self.client_address[0], *args)

    return Handler


def self_test(transcriber) -> None:
    """转写一秒合成音，走完整条推理链路。只看会不会报错，不看结果。"""
    import math
    import struct
    import wave

    pcm = b"".join(struct.pack("<h", int(3000 * math.sin(i * 0.17))) for i in range(16000))
    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        with wave.open(f, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm)
        f.flush()
        transcriber.transcribe(Path(f.name))


def serve(cfg, host: str, port: int) -> int:
    from .asr import Transcriber

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    # 服务端永远本地加载，不能再转发出去
    cfg.asr.servers = []
    tr = Transcriber(cfg)
    t = time.monotonic()
    loaded = tr.load()
    log.info("模型已加载：%s / %s / %s（%.1fs）", loaded.name, loaded.device,
             loaded.compute_type, time.monotonic() - t)
    if loaded.degraded:
        log.warning("识别已降级到 %s，会明显变慢", loaded.device)
    # 模型加载成功不代表能转写（依赖版本不对时，一转写才报错）。先试一段再开口，
    # 这样 /health 能应答就说明确实可用
    try:
        t = time.monotonic()
        self_test(tr)
        log.info("试转写通过（%.1fs）", time.monotonic() - t)
    except Exception:
        log.exception("试转写失败，服务不启动。多半是依赖版本不对，见 ref/install.md")
        return 1
    srv = ThreadingHTTPServer((host, port), _make_handler(tr, threading.Lock()))
    log.info("识别服务监听 http://%s:%d", host, port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
