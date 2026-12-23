# 安装依赖、GPU 配置与排障

README 讲怎么用，这里讲依赖怎么装、模型怎么下、GPU 没用上怎么查。

## 1. 系统依赖

Ubuntu / Debian：

```bash
sudo apt install ffmpeg ydotool wl-clipboard libnotify-bin pulseaudio-utils \
                 python3-venv python3-gi gir1.2-ayatanaappindicator3-0.1
```

- `ydotool` 需要 1.0 以上，0.1.x 的按键参数写法不同，粘贴键会失灵。
- `ydotoold` 必须在跑，否则模拟不了粘贴键。`myna doctor` 会检查它的 socket
  （`/run/user/<uid>/.ydotool_socket`）。
- `python3-gi` 与 `gir1.2-ayatanaappindicator3-0.1` 只影响顶栏图标，缺了主功能照常。
- 只用 `myna asr-server`（给别的机器做识别）时，以上都不需要，只要 Python。

## 2. Python 依赖

需要 Python 3.11 以上。

```bash
git clone https://github.com/baojie/myna.git && cd myna
python3 -m venv --system-site-packages ~/.local/share/myna-venv
. ~/.local/share/myna-venv/bin/activate
pip install -e '.[qwen3]'        # 无 GPU
pip install -e '.[qwen3-gpu]'    # NVIDIA GPU，二选一
```

`--system-site-packages` 是为了让 venv 看得见系统装的 `python3-gi`；只跑
`asr-server` 时去掉它。

| 可选依赖组 | 装什么 | 用途 |
|---|---|---|
| `qwen3` | onnxruntime、librosa、tokenizers | 默认档位，CPU |
| `qwen3-gpu` | onnxruntime-gpu 及 CUDA/cuDNN 轮子、librosa、tokenizers | 默认档位，GPU |
| `whisper` | faster-whisper | `large-v3`、`turbo`、`medium` 等档位 |
| `opencc` | opencc-python-reimplemented | 繁转简兜底 |
| `test` | pytest | 跑测试 |

装完在同一个 venv 里执行 `myna doctor` 和 `myna install`，服务与快捷键会记住这个
venv 里 `myna` 的绝对路径。

### 版本坑

- **tokenizers 要低于 1.0**。1.0 去掉了本项目用到的接口，症状是模型能加载，
  一转写就报错 `object has no attribute 'encode'`。上面的依赖组
  已经限定版本，自己手动装时要留意。
- **不要同时装 `onnxruntime` 和 `onnxruntime-gpu`**。两者共用同一个模块目录，
  互相覆盖后可能只剩 CPU 版。
- **onnxruntime-gpu 与 CUDA 主版本要对上**。用系统自带的 CUDA 时，
  onnxruntime-gpu 1.26 对应 CUDA 12，1.27 起需要 CUDA 13（缺 `libcudart.so.13`）。
  用 `qwen3-gpu` 依赖组则自带匹配的 CUDA 轮子，只要求显卡驱动够新。
- **librosa 较新的版本对 Python 版本有要求**，装不上时让 pip 自己选旧版即可。
- **用 `pip install --target` 装到单独目录时**，它会顺带装一份 numpy，可能盖住
  主环境的版本，影响 faster-whisper 和 librosa。装完删掉那个目录里的 `numpy*`。

## 3. GPU：最常见的问题是静默回落 CPU

onnxruntime 找不到 `libcudnn.so.9` 或 CUDA 库时**不会报错**，只会改用 CPU，症状是
识别变慢约十倍（RTF 0.067 → 0.64 以上）。myna 会按模型实际用的
设备来报，装完先确认：

```bash
myna status      # 「设备」应为 cuda，「已降级」应为 False
```

用 `qwen3-gpu` 依赖组装的 CUDA/cuDNN 库会自动加载，不用配路径。库装在别处、
自动加载找不到时，在 `~/.config/myna/env` 里写明位置：

```bash
mkdir -p ~/.config/myna
echo "LD_LIBRARY_PATH=/你的/cudnn/lib" >> ~/.config/myna/env
systemctl --user restart myna
```

这个文件每行一条 `KEY=VALUE`，systemd 服务和 `run.sh` 都会读，没有它就用默认环境。
依赖装在单独目录时，也在这里写 `PYTHONPATH=/你的/目录`。旧版本生成的服务单元不读
这个文件，重跑一次 `myna install` 即可更新。

其他要点：

- qwen3 能在 GPU 上跑，前提是模型用 fp16 导出。int8 量化算子在 CUDA 上没有实现，
  会被逐个拷回 CPU 计算，详见 [spec 第 15 节](spec/spec.md)。
- 显存需求约 4～6G。测速或跑别的 GPU 任务前先 `systemctl --user stop myna`，
  显存不够时 whisper 各档会自动降级，测出来的是降级档的数字。

## 4. 模型下载

默认档位 `qwen3` 首次启动时自动下载，约 2.9G，存进 HuggingFace 缓存。系统盘放不下就
改位置：

```toml
# ~/.config/myna/config.toml
[models]
cache_dir = "/mnt/big/huggingface/hub"
```

各档位体积用 `myna models` 查看。下载时会遇到的几件事：

- **xet 传输可能卡死**：小文件下完，大文件停在 0 字节，进程不退出也不报错。myna 已
  默认设 `HF_HUB_DISABLE_XET=1`；自己用 `hf download` 时也要带上。
- **中途断开**：大文件下到一半可能报 `peer closed connection`。myna 会断点续传并
  重试，仍失败就再执行一次 `myna model <档位>`，不会从头下。
- **下载函数返回成功不等于下完了**，以 `myna models` 显示的状态为准。
- **turbo 用的是社区转换版** `deepdml/faster-whisper-large-v3-turbo-ct2`，Systran
  没有发布 turbo 的 CTranslate2 版本。

连不上 huggingface.co 时可以走镜像，先把模型下好：

```bash
HF_ENDPOINT=https://hf-mirror.com HF_HUB_DISABLE_XET=1 \
  hf download cvxhull/qwen3-asr-0.6b-onnx-fp16
```

下完后给服务加 `HF_HUB_OFFLINE=1`（写进 `~/.config/myna/env`），之后不再联网。

## 5. 识别服务器

一台 GPU 机器常驻模型、其他机器只录音时，服务端这样装：

```bash
python3 -m venv ~/.local/share/myna-asr
~/.local/share/myna-asr/bin/pip install -e '.[qwen3-gpu]'
~/.local/share/myna-asr/bin/myna asr-server --host <内网地址> --port 8131
```

服务启动时会先试转一段合成音，通不过就报错退出，所以 `GET /health` 有应答说明
推理链路可用。识别得对不对还要用真人录音验收：

```bash
curl --data-binary @test.wav -H 'Content-Type: audio/wav' http://<内网地址>:8131/transcribe
```

服务端不做鉴权，只绑内网或 Tailscale 这类私有地址。

## 6. 功能没反应时按这个顺序查

1. `myna doctor`，逐项看依赖、socket 和快捷键。
2. `myna status`，看模型、设备、是否「已降级」。
3. `./run.sh log` 或 `journalctl --user -u myna -f`。
4. 文字没落到输入框：先看剪贴板里有没有。有就是粘贴键的问题，用
   `myna paste-key` 换一个。
5. 常开模式说了话没出字：`myna listen off` 后跑 `myna listen-debug`，它会打出
   语音检测的分数和切句过程。

## 7. 遥测

onnxruntime 的官方包在 Linux 上默认向微软（`mobile.events.data.microsoft.com`）上报
遥测，约从 1.29 开始。我们截过 1.32.0 的上报内容：有固定的设备标识、系统版本、CPU 型号、
Python 的完整路径（通常含用户名）和加载报错；没有音频，也没有识别文字。

- myna v0.1.2 起在加载 onnxruntime 之前设 `ORT_DISABLE_TELEMETRY=1`，转写时没有任何外连。
- v0.1.0 和 v0.1.1 没有关。请升级，或在 `~/.config/myna/env` 里加一行
  `ORT_DISABLE_TELEMETRY=1` 后重启服务；`asr-server` 要加在它自己的服务单元里。
- 之前留下的设备标识在 `~/.cache/Microsoft/DeveloperTools/.onnxruntime/`，临时目录里还有
  一个 `.ses` 文件。没有别的程序在用 onnxruntime 时可以删掉。
- 同一台机器上其他用 onnxruntime 的程序不受 myna 影响，要各自设这个变量。
