# TiRTC Python 设备模拟器

不用开发板，在电脑上就能模拟一台 TiRTC 音视频设备，用来验证：

- 远程查看设备实时音视频
- AI 语音对讲
- 设备与设备音视频对讲
- 设备呼微信小程序 VoIP

直接启动会尝试打开设备窗口。Ubuntu 和 WSL 默认使用仓库自带的模拟音视频文件。WSLg 或其他图形显示环境可用时可使用设备窗口，无法打开窗口时会自动在终端运行。Windows 和 macOS 默认使用本机摄像头、麦克风和扬声器，也可以通过 `--file-media` 使用模拟音视频文件。

## 快速开始

### 1. 准备运行环境

- Windows 10/11 x64、Ubuntu x64 或 macOS Apple 芯片
- CPython **3.10–3.14**
- 仓库已包含模拟器所需的 TiRTC SDK **2.6.3** 和默认音视频素材

克隆仓库后无需另外下载模拟器 SDK。以 Windows 为例，仓库中应能看到：

```text
sdk/windows-x86_64/2.6.3/lib/libTiRTC.dll
```

Ubuntu 和 macOS 对应目录分别为 `linux-x86_64` 和 `macos-arm64`。

### 2. 安装依赖并启动

先克隆仓库，后续命令都从仓库根目录 `xiaotai-sim` 开始：

```bash
git clone https://github.com/tangeai/xiaotai-sim.git
cd xiaotai-sim
```

#### Windows（PowerShell）

```powershell
winget install -e --id Python.Python.3.14
# 首次安装 Python 后，请重新打开 PowerShell

cd device-sim-py
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe device_sim_main.py

```

#### Ubuntu

```bash
cd device-sim-py
sudo apt install -y python3 python3-venv python3-tk
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python device_sim_main.py
```

#### macOS

```bash
cd device-sim-py
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python device_sim_main.py
```

Windows 和 macOS 首次使用请允许 Python 或启动它的终端访问相机、麦克风。可用 `python -m tkinter` 检查图形组件；若缺少 Tk，请安装与当前 Python 版本匹配的 Tk 支持。

### 3. 首次绑定

首次启动不需要填写 `device_id` 或 `device_key`。设备屏幕会显示六位验证码。电脑外设模式通过所选扬声器自动播报，点「重播验证码」可再次收听。文件模式只显示数字。

1. 在模拟器窗口点「打开设备页」并登录。
2. 输入六位验证码绑定模拟设备。
3. 绑定成功后，模拟器自动上线并开始发送默认音视频。

在终端运行时，从启动日志读取验证码，用宿主机的浏览器打开小钛设备页完成绑定。上线后直接在终端输入 `help` 查看命令，按 Ctrl+C 停止模拟器。[小钛设备页](https://xiaotai.chat/devices)

设备凭证会保存到本地，之后执行同一条启动命令即可直接上线。

### 4. 验证是否跑通

窗口显示「在线」后，可以点击设备屏幕或右侧按钮，也可以在「设备命令」中输入下表中的命令。本文后续的终端命令均可在此输入。

| 操作 | 用法 |
|------|------|
| 查看实时音视频 | 在体验平台中打开当前设备 |
| AI 语音对讲 | `ai-start` 开始，`ai-stop` 结束 |
| 呼叫微信小程序 | `wechat-call "联系人名称"`，省略名称时呼叫首位微信联系人 |
| 呼叫另一台设备 | `device-call "联系人名称"` |
| 接听 / 拒接 / 挂断 | `call-answer` / `reject` / `call-hangup` |
| 多人对讲 | `room-join 六位房间号 [四位密码]`；用 `room-talk-start` 和 `room-talk-stop` 控制发言 |
| 查看全部命令 | 输入 `help` |

微信视频接通后，设备屏幕显示手机画面。设备日志中的「微信下行首帧已解码」表示已解出手机视频，「视频帧发送成功 stream=1」表示本地 SDK 已接收上行视频。Web 实时查看使用 11 号视频流，打开或重新进入设备页时可按同一连接的 `hconn` 查找「视频订阅」和「H5 关键帧已发送」。

接收到的音视频保存在 `received/<device_id>/`。先跑通默认配置，再按需阅读下面的详细说明。

## 相关文档

- [示例系统总览](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/README.md)
- [设备接入与 MQTT 规范](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-integration.md)
- [HTTP / MQTT 接口参考](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/api-reference.md)
- [TiRTC C API](https://docs.tange.ai/products/tirtc/api-reference/c.html)

<a id="详细说明环境搭建"></a>

## 环境与依赖

### macOS

```bash
# 首次：安装系统依赖 + Python venv + pip 依赖
chmod +x ../scripts/setup_mac.sh
../scripts/setup_mac.sh

source ../venv/bin/activate

# 启动
python3 device_sim_main.py --device-id DEV000001 --device-key your-key
```

`setup_mac.sh` 检查 Python 3.10–3.14、创建 venv，并安装 Python 与系统依赖。

Python 3.13 起标准库不再包含 `audioop`；`requirements.txt` 会仅在
Python 3.13–3.14 下安装兼容包 `audioop-lts`，无需手工处理。

macOS 默认使用本机外设。要使用文件素材，在启动命令后加 `--file-media`。

可选快捷方式：

```bash
../scripts/run.sh --device-id DEV000001 --device-key your-key
```

### Linux (Ubuntu)

```bash
sudo apt install python3 python3-venv python3-tk
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python device_sim_main.py --device-id DEV000001 --device-key your-key
```

Linux 文件模式使用本地媒体文件模拟设备采集：VoIP/推流/设备间通话从命令行指定的音频、视频文件循环读取，不访问 PC 麦克风或扬声器。音频支持 `pcm/alaw/amr/opus/aac` 的 `8k/16k` 组合；视频支持 `h264/h265/mjpeg`。

### Windows

```bash
# 在 Git Bash 中执行；需预先安装 Python 并加入 PATH
python -m venv .venv
source .venv/Scripts/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
# 文件媒体模式
python device_sim_main.py --file-media --device-id DEV000001 --device-key your-key

# 硬件音频（--with-mic）：安装基础依赖和可选声卡依赖
python -m pip install -r requirements-audio.txt
python device_sim_main.py --device-id DEV000001 --device-key your-key --with-mic

# 摄像头视频（--with-camera）：安装基础依赖和可选摄像头依赖
python -m pip install -r requirements-camera.txt
python device_sim_main.py --device-id DEV000001 --device-key your-key --with-camera
```

`requirements-audio.txt` 和 `requirements-camera.txt` 均包含基础 `requirements.txt`。
只使用一种 PC 硬件时，安装对应的依赖文件即可；同时使用摄像头和麦克风时，两份都要安装。

默认外设模式使用本机音频进行实时查看、网页对讲和通话。通用音频参数在此模式下要求上下行同时为 `alaw_8khz` 或同时为 `alaw_16khz`（G.711 A-law、单声道）。AI 可通过专用参数独立选择 PCM、A-law、AMR 或 Opus，见 [AI 独立音频配置](#ai-独立音频配置)。

使用 `--with-mic` 时，启动时选择 Windows 默认输入和输出设备，并打印麦克风、扬声器的编号、名称与音频接口。USB 麦克风可作为默认输入设备，也可按编号指定：

```powershell
# 在模拟器目录执行：列出设备后退出，无需绑定或联网
.\.venv\Scripts\python.exe device_sim_main.py --list-audio-devices

# 按列表中的实际编号选择，下面的 1、2 仅为示例
.\.venv\Scripts\python.exe device_sim_main.py --with-mic --mic-device 1 --speaker-device 2
```

省略任一设备参数时，该方向使用系统默认设备。指定编号不存在、方向不符或使用不支持的音频接口时，启动会报错，不会改用其他设备。设备编号可能随插拔或重启改变；更换设备或修改系统默认设备后，请重新列出设备并重启模拟器。运行期间不自动切换设备。

使用摄像头时，实时推流、VoIP 和设备间视频通话使用 `--camera-index` 指定的 PC 摄像头，`--up-video-file` 被摄像头替代。摄像头输出 15 fps。H5 实时查看和设备互呼使用 1280×720 的 H.264 Annex-B，编码目标 2 Mbit/s；微信通话上行使用 320×240 的 MJPEG，每帧是一张 JPEG。`--up-video-format` 必须为 `h264`。文件模式下，视频从 `--up-video-file` 循环读取，支持 `h264/h265/mjpeg`。

如果 Windows 环境没有 `python3` 命令，可用 `py -3` 等价执行。

### 生成扩展测试素材

仓库已随附首次启动所需的 `audio.g711a` 与 `video.h264`，脚本不会覆盖它们。需要测试其他音视频编码格式时，再安装 `ffmpeg`、`espeak-ng` 并执行：

```bash
bash ../scripts/gen_assets.sh
```

会在 `device-sim/assets/` 生成常用测试资源，包括：

- 音频：`pcm_s16le_8khz/16khz`、`alaw_8khz/16khz`、`amr_nb/amr_wb`、`opus_8khz/16khz`
- 音频内容循环播报“一到十 + 当前编码格式 + 采样率 + 单声道”。默认优先使用
  Microsoft Edge TTS 的 `zh-CN-XiaoxiaoNeural`；未安装 `edge-tts` 时脚本会提示并
  尝试通过 pip 安装，安装或在线合成失败则自动回退到 `espeak-ng`，不会中断素材生成。
- 视频裸流：H264 仅生成 `1280x720`、15fps、10 秒；MJPEG 仅生成 `240x320`、`320x240`、`640x480`、`480x640`，均为 8fps、10 秒。模拟器会循环读取文件。
- 每份视频裸流同时生成一个 `preview_*.mp4` 预览文件；预览文件只用于查看画面，不作为模拟器输入。
- 视频文件名统一包含编码格式、分辨率、帧率、时长和总帧数，例如 `video_mjpeg_640x480_8fps_10s_80frames.mjpeg`。
- 默认素材：`audio.g711a`、`video.h264` 随仓库提供，可直接给模拟器默认参数使用。
- 组合测试素材：供 VoIP / AI / 推流 / 呼设备几条链路复用

可通过环境变量选择语音引擎：

```bash
# 默认：优先 Microsoft，失败自动回退 espeak-ng
bash ../scripts/gen_assets.sh

# 强制使用离线默认语音，不检查或安装 edge-tts
TTS_ENGINE=espeak bash ../scripts/gen_assets.sh

# 不允许脚本自动安装 edge-tts；未安装时直接回退
EDGE_TTS_AUTO_INSTALL=0 bash ../scripts/gen_assets.sh

# 修改 Microsoft 中文音色和语速
MICROSOFT_TTS_VOICE=zh-CN-YunxiNeural \
MICROSOFT_TTS_RATE=+10% \
bash ../scripts/gen_assets.sh
```

`TTS_ENGINE` 支持 `auto`、`microsoft`、`espeak`。Microsoft Edge TTS 是在线服务；
需要完全离线、可重复生成时使用 `TTS_ENGINE=espeak`。

如果你只想验证纯音频，可以把 `--up-video-file` 传空字符串，或者传 `audio-only`。

### 依赖清单

| 依赖 | pip 包 | 用途 |
|------|--------|------|
| 基础 | `paho-mqtt`, `requests` | MQTT 通信、HTTP 请求 |
| 文件模式 / 素材生成 | `numpy`, `soxr` | PCM 重采样、素材生成 |
| 可选硬件音频 | `requirements-audio.txt`（`sounddevice`） | 本机麦克风/扬声器（`--with-mic`） |
| 可选摄像头视频 | `requirements-camera.txt`（`opencv-python`, `av`） | 电脑摄像头采集和 H.264 编码（`--with-camera`） |

## 启动方式

```bash
# 已绑定设备：启动实时推流，同时监听三类通话
python3 device_sim_main.py --file-media --device-id DEV000001 --device-key your-key \
  --up-audio-file ../assets/audio.g711a

# 首次上线（未绑定）
python3 device_sim_main.py --mac AA:BB:CC:DD:EE:FF

# 文件媒体模式
python3 device_sim_main.py --file-media --device-id DEV000001 --device-key your-key \
  --up-audio-file ../assets/audio.g711a \
  --up-video-file ../assets/video.h264 --down-media-dir ./received

# Windows PC 音视频：麦克风上行 + 扬声器下行 + 默认摄像头上行
python3 device_sim_main.py --device-id DEV000001 --device-key your-key \
  --with-mic --with-camera \
  --up-audio-format alaw_8khz --down-audio-format alaw_8khz
```

`--with-mic` 时声卡仍采集和播放 PCM 16k，但模拟器会在本地完成
`PCM 16k ↔ G.711 A-law 8k` 转码；实时流、VoIP、AI 对讲和设备互呼在线上默认统一使用
`alaw_8khz`。

推荐先从这两个最简单的命令开始：

```bash
# 1. 未绑定设备，先上线拿凭证
python3 device_sim_main.py --mac AA:BB:CC:DD:EE:FF

# 2. 已绑定设备，使用默认素材启动
python3 device_sim_main.py --file-media --device-id DEV000001 --device-key your-key \
  --up-audio-file ../assets/audio.g711a --up-video-file ../assets/video.h264
```

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--device-id` | `$DEVICE_ID` | 已绑定设备 ID |
| `--device-key` | `$DEVICE_KEY` | 设备密钥 |
| `--mac` | `AA:BB:CC:DD:EE:FF` | 设备 MAC（未绑定流程） |
| `--endpoint` | `http://ep-open.tangeopen.com` | 服务发现入口 |
| `--list-audio-devices` | — | 列出设备编号、名称、方向及默认设备后退出 |
| `--mic-device` | 系统默认 | 配合 `--with-mic` 指定输入设备编号 |
| `--speaker-device` | 系统默认 | 配合 `--with-mic` 指定输出设备编号 |
| `--file-media` | Linux 默认开启 | 用文件模拟音视频。可在窗口选择素材并重启，也可传 `--up-audio-file` 和 `--up-video-file` |
| `--with-mic` | — | 使用 PC 麦克风/扬声器；通用参数使用一致的 A-law，AI 可独立覆盖 |
| `--ai-up-audio-format` | 沿用 `--up-audio-format` | AI 上行编码与采样率；环境变量 `AI_UP_AUDIO_FORMAT` |
| `--ai-down-audio-format` | 沿用 `--down-audio-format` | AI 下行编码与采样率；环境变量 `AI_DOWN_AUDIO_FORMAT` |
| `--ai-up-audio-file` | 沿用 `--up-audio-file` | AI 文件模式上行素材；环境变量 `AI_UP_AUDIO_FILE`，麦克风模式忽略 |
| `AI_CODEC_LIBRARY_DIR`（环境变量） | 系统库搜索路径 | AI 硬件编解码原生库目录 |
| `--with-camera` | — | 使用 PC 摄像头替代上行视频文件；输出 15 fps；实时查看和设备互呼为 720p H.264，微信通话为 320×240 MJPEG |
| `--camera-index` | `0` | `--with-camera` 使用的摄像头编号 |
| `--up-audio-format` | `alaw_8khz` | 上行音频格式 |
| `--down-audio-format` | `alaw_8khz` | 下行音频格式 |
| `--up-audio-file` | `../assets/audio.g711a` | 各媒体模式通用的 `alaw` 8 kHz 单声道音频文件 |
| `--up-video-file` | `../assets/video.h264` | 各媒体模式通用的上行视频文件；空值或 `audio-only` 表示纯音频 |
| `--up-video-format` | `h264` | 上行视频格式，支持 `h264/h265/mjpeg` |
| `--down-video-format` | `h264` | 下行视频保存格式后缀，支持 `h264/h265/mjpeg` |
| `VOIP_SCREEN_WIDTH`（环境变量） | `1280` | 设备自身屏幕宽度（像素），与上行视频素材分辨率无关 |
| `VOIP_SCREEN_HEIGHT`（环境变量） | `720` | 设备自身屏幕高度（像素），与上行视频素材分辨率无关 |
| `VOIP_VIDEO_RES_MODE`（环境变量） | `auto` | 微信 VoIP 下行视频分辨率模式：`auto/fit_screen/fill_screen`；后两者要求 `--down-video-format mjpeg` 和有效屏幕宽高 |
| `VOIP_CAMERA_ROTATION`（环境变量） | `180` | 微信端显示设备上行画面的顺时针角度，支持 `0/90/180/270`，随设备能力上报，适用于双方发起的通话 |
| `VOIP_UPLINK_PIXEL_ROTATION`（环境变量） | `0` | 微信上行摄像头在编码前实际顺时针旋转的角度，支持 `0/90/180/270`。使用此项校正时，`VOIP_CAMERA_ROTATION` 应设为 `0`，避免微信端再次旋转 |
| `VOIP_PREVIEW_ROTATION`（环境变量） | `90` | 模拟器窗口显示手机画面的顺时针角度，支持 `0/90/180/270` |
| `VOIP_DOWN_VIDEO_ROTATION`（环境变量） | `0` | 微信下行视频编码方向：`1` 输出正向画面，`2` 保留旋转画面；`0` 时不上传 |
| `VOIP_ASPECT_RATIO`（环境变量） | `1.3333333333` | 微信 VoIP 视频宽高比，必须大于 `0` |
| `VOIP_OBJECT_FIT`（环境变量） | `contain` | 微信端按原比例完整显示设备画面。可设 `fill` 填满显示区域 |
| `VOIP_HOR_MIRROR`（环境变量） | `false` | 是否水平镜像微信 VoIP 视频 |
| `VOIP_VERT_MIRROR`（环境变量） | `false` | 是否垂直镜像微信 VoIP 视频 |
| `STREAM_ASPECT_RATIO`（环境变量） | 空 | 实时查看画布宽高比：正数或 `宽:高`（宽高 1–9999）；为空时不上传，H5 使用 16:9 |
| `STREAM_OBJECT_FIT`（环境变量） | 空 | 实时查看画布缩放方式：`fill/contain/cover`；为空时不上传，H5 使用 contain |
| `STREAM_CAMERA_ROTATION`（环境变量） | 空 | 实时查看画面顺时针旋转角度，仅支持 `0/90/180/270`；为空时不上传 |
| `STREAM_HOR_MIRROR`（环境变量） | 空 | 实时查看画面是否水平镜像：`true/false`；为空时不上传 |
| `STREAM_VERT_MIRROR`（环境变量） | 空 | 实时查看画面是否垂直镜像：`true/false`；为空时不上传 |
| `--down-media-dir` | `device-sim-py/received` | 各媒体模式通用的下行音视频保存目录 |
| `--log-level` | `debug` | `debug` / `info` / `warn` / `error` |

使用 MJPEG 下行并将画面完整缩小到设备屏幕范围：

```bash
VOIP_SCREEN_WIDTH=640 VOIP_SCREEN_HEIGHT=480 VOIP_VIDEO_RES_MODE=fit_screen \
  python3 device_sim_main.py --down-video-format mjpeg
```

`--down-audio-format` 同时用于微信 VoIP profile，因此文件模式只允许云端支持的
`alaw/amr/opus`。使用 `--with-mic` 时，上下行必须同时为 `alaw_8khz` 或同时为
`alaw_16khz`。这些限制属于通用参数；AI 使用 `--ai-up-audio-format` / `--ai-down-audio-format` 独立覆盖。

程序启动后进入实时流监听。每个 H5/App 使用独立连接，模拟器最多同时保留 4 个实时查看连接，共享一份媒体源，并把每帧发送给所有已订阅对应 stream 的连接。连接建立时，模拟器分别为该连接订阅下行音频 14 和下行视频 15，单路订阅失败不终止实时查看；只有收到该连接对上行音频 10 或视频 11 的订阅回调后，才向该连接发送对应媒体。紧随建连到达的订阅会由有界待激活记录保存，并在媒体任务就绪后继续生效；单端取消订阅或断开不影响其他观看端。`--up-video-file` 为空或设为 `audio-only` 时，只提供音频。

通过终端发起或接听 VoIP、AI、设备通话后，实时流自动暂停，通话结束后再恢复。三类通话互斥，不会同时运行。

### 会话冲突与竞态规则

Python 模拟器通过 `SessionArbiter` 仲裁 MQTT、终端和 SDK 回调：

- H5 实时流是空闲基线；来电仅进入待接状态时仍继续推流。
- 全局只有一个待接槽位，VoIP/设备来电 first-wins；后来来电直接 busy 拒绝，不能覆盖先到来电。
- 待接槽位绑定 `room_id` 和票据代次，并有 45 秒 TTL；迟到取消只能作用于同一房间。
- 外呼、AI 对讲和接听来电取得唯一 RTC 所有权后，其他业务不能启动；不做自动抢占。
- 同一房间的重复设备来电不会重新登记或忙线拒接。设备外呼从发起成功起最多等待 30 秒，收到“对方已接听”仍保留超时保护，直到 P2P 建连成功。
- 接听先取得本地 RTC，再请求服务端接听。请求或建连失败时按原房间补偿挂断，最多尝试 3 次；若提示“房间释放未确认”，网络恢复后执行 `room`，按查询结果执行 `hangup`。
- VoIP 回铃和新来电在同一把锁内分类；接听按 `PENDING → STARTING → ACTIVE` 提交，token 请求或启动期间取消不会复活旧来电。
- 失败、拒接、取消、超时及远端挂断都归还所有权并恢复 H5；生命周期结束使用常驻队列，H5 恢复失败会限次重试。
- 每次所有权都有递增代次，迟到的旧结束事件不能终止后来启动的同类会话；设备忙线拒接 HTTP 不在 MQTT 回调线程执行。

需要接入新的独占 RTC 业务时，扩展 `SessionKind` 和生命周期适配器，并统一接入仲裁器。各业务状态机不要互相查询状态来决定竞争结果。

### TiRTC 运行时架构

进程中只有一个 `TiRtcRuntime`，统一持有 SDK 回调表和连接归属表。进程启动时调用一次 `TiRtcInit` / `TiRtcStart`，退出时调用一次 `TiRtcStop` / `TiRtcUninit`。

实时流、VoIP、AI 和设备互呼只注册各自的业务回调。切换业务时停止媒体、断开连接并激活下一业务代次，不重启 SDK。

每个连接都绑定到建立它的业务代次。SDK 回调先经过 runtime 检查，再分发给对应业务。已经取消或切换的连接回调会被丢弃；成功结果迟到时，连接会在回调返回后断开。

每个回调域使用一个随进程常驻的有界控制队列。媒体线程启停、连接断开、命令解析和会话恢复都在 SDK 回调栈之外执行；下行文件写入与声卡播放则使用独立的有界媒体队列。

## 启动后如何使用

程序启动后会做几件事：

1. 先走设备上线流程，拿到 `mqtt_token` 并建立正式 MQTT 长连接。
2. 注册四类业务回调并启动进程级 TiRTC runtime。
3. 激活实时流业务；VoIP、AI、设备互呼按会话仲裁结果临时切换。
4. 在设备窗口接收操作和命令。

终端常用命令：

- `wxcall` 查看微信可呼叫用户，`wxcall N` 呼叫第 N 个用户
- `accept / reject [reason]` 接听或拒接来电
- `aicall` 发起 AI 对话
- `call <device_id> [video|audio]` 呼叫设备
- `accept / reject [reason] / cancel / hangup` 处理当前通话
- `ct list / ct pending / room / help / exit`

`call` 和 `wxcall` 未指定通话类型时，有上行视频素材则使用 `video`，未配置上行视频素材则使用 `audio`。显式指定 `video` 时必须已经配置上行视频素材。

常用首字母缩写：

- `w` = `wxcall`
- `a` = `accept`
- `r` = `reject`
- `h` = `hangup`
- `e` = `exit`

终端持续接收输入。涉及网络访问或会话切换的命令尚未执行完成时，后续命令按输入顺序排队，最多等待 32 条；超出上限的指令会提示未提交。输入 `exit`、`e`，或在 Linux/macOS 交互终端按 Ctrl+D，会结束模拟器。

这些缩写可以直接单独输入后回车。例如来电时输入 `a` 等价于 `accept`，输入 `r` 等价于 `reject`。

启动后的常见验证路径：

1. 验证设备上线：看终端是否拿到 `mqtt_token`，是否进入可交互状态。
2. 验证实时推流：看服务端是否能收到实时音视频；纯音频模式下确认未发送视频。
3. 验证微信 VoIP：小程序触发呼叫，设备收到通知后入房，待 `0x2000` 后开始发音视频。
4. 验证 AI：输入 `aicall`，确认设备能建立会话并收到下行音频。
5. 验证呼设备：输入 `call <device_id>` 或在小程序侧发起，确认双方建连、收发媒体正常。
6. 验证接收文件：检查 `--down-media-dir/<device_id>/` 下的 `received_audio.*`、`received_video.*`。

## 按验证场景使用

下面的场景都先启动设备模拟器，再从终端、H5 或小程序操作。

### 1. 验证设备 H5 出图

目的：验证设备实时视频流能否被 H5 管理端看到。

启动命令：

```bash
python3 device_sim_main.py --file-media --device-id DEV000001 --device-key your-key \
  --up-audio-file ../assets/audio.g711a \
  --up-video-file ../assets/video.h264 \
  --up-video-format h264
```

如需验证电脑摄像头、麦克风和扬声器，直接运行 `python device_sim_main.py`。

操作步骤：

1. 保持设备模拟器运行。
2. 打开 H5 管理端页面，入口见 [xiaotai-server 开发者指南](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/README.md) 里的 `user-server` 章节。
3. 在 H5 里找到对应设备，查看实时画面/预览流。

预期结果：

- H5 能看到设备视频画面。
- H5 每次订阅视频后都能尽快收到关键帧，不需要等待默认素材的下一个自然 GOP。
- H5 未订阅音频或视频时，设备不读取也不发送对应媒体；取消其中一种订阅只停止该媒体。
- 发送繁忙或关键帧恢复导致视频前进到下一个 IDR 时，音频文件同步到相同媒体位置，音画内容保持对应。
- 设备端持续输出实时流相关日志。
- 如果 H5 只订阅视频，设备只发送视频，不发送音频。
- 使用 `--with-mic` 时，H5 按住说话的声音从设备电脑扬声器播放，同时仍保存接收录音。

### 2. 验证纯音频 VoIP 呼叫

目的：验证小程序与设备之间的纯音频 VoIP。

启动命令：

```bash
python3 device_sim_main.py --file-media --device-id DEV000001 --device-key your-key \
  --up-audio-file ../assets/audio.g711a \
  --up-audio-format alaw_8khz \
  --up-video-file audio-only
```

操作步骤：

1. 在小程序侧发起音频 VoIP 呼叫，或在设备终端输入 `wxcall N audio`。
2. 如果是设备收到来电，在终端输入 `accept`。
3. 建连后确认设备等待 `0x2000`，收到后才开始发音频。

预期结果：

- 设备只发音频，不发视频。
- 对讲结束后，`received/` 下只有音频文件或视频文件为空。

### 3. 验证音视频 VoIP 呼叫

目的：验证小程序与设备之间的音视频 VoIP。

启动命令：

```bash
python3 device_sim_main.py --file-media --device-id DEV000001 --device-key your-key \
  --up-audio-file ../assets/audio.g711a \
  --up-audio-format alaw_8khz \
  --up-video-file ../assets/video.h264 \
  --up-video-format h264
```

操作步骤：

1. 在小程序侧发起视频 VoIP 呼叫，或在设备终端输入 `wxcall N video`。
2. 如果是被叫，设备收到通知后输入 `accept`。
3. 设备入房后等待 `0x2000`；收到后再开始启动音频线程和视频线程。

预期结果：

- 小程序侧能收到设备音频和视频。
- 设备侧日志可看到收到 `0x2000` 后订阅对端媒体；本端只接收订阅成功的 stream，并在对端订阅回调后发送对应音频或视频。

### 4. 验证 `mjpeg/h264 + amr/opus` 组合

目的：验证不同上行音视频编码组合。

`h264 + amr_wb` 示例：

```bash
python3 device_sim_main.py --file-media --device-id DEV000001 --device-key your-key \
  --up-audio-file ../assets/number.amr_wb \
  --up-audio-format amr_wb \
  --up-video-file ../assets/video_h264_annexb_1280x720_15fps_10s_150frames.h264 \
  --up-video-format h264
```

`mjpeg + opus_16khz` 示例：

```bash
python3 device_sim_main.py --file-media --device-id DEV000001 --device-key your-key \
  --up-audio-file ../assets/number.opus_16khz \
  --up-audio-format opus_16khz \
  --up-video-file ../assets/video_mjpeg_640x480_8fps_10s_80frames.mjpeg \
  --up-video-format mjpeg \
  --down-video-format mjpeg
```

推荐验证点：

1. 启动后先看实时流是否正常发送。
2. 再分别走一遍 VoIP 或呼设备链路，确认通话时也能正确使用该组合。
3. 通话结束后检查 `received_audio.*`、`received_video.*` 是否被正确保存和转封装。

### 5. 验证 AI 对讲

目的：验证设备与 AI 的双向语音链路。

文件模式启动命令：

```bash
python3 device_sim_main.py --file-media --device-id DEV000001 --device-key your-key \
  --up-audio-file ../assets/audio.g711a \
  --up-audio-format alaw_8khz \
  --down-audio-format alaw_8khz \
  --up-video-file ""
```

操作步骤：

1. 启动后在终端输入 `aicall`。
2. 观察设备是否成功获取 AI `peer_id` 和 `token`。
3. 确认 AI 会话建立后，设备开始发送上行音频并接收下行音频。
4. 结束时输入 `hangup`。

预期结果：

- 设备能建立 AI 会话。
- `--down-media-dir/<device_id>/` 下能看到 AI 下行音频文件。

### 6. 验证设备呼设备

目的：验证设备间点对点呼叫。

设备 A、设备 B 都要启动。建议两端都用同一类素材，便于对比。

启动命令示例：

```bash
python3 device_sim_main.py --file-media --device-id DEV_A --device-key key-a \
  --up-audio-file ../assets/number.opus_16khz \
  --up-audio-format opus_16khz \
  --up-video-file ../assets/video.h264 \
  --up-video-format h264
```

```bash
python3 device_sim_main.py --file-media --device-id DEV_B --device-key key-b \
  --up-audio-file ../assets/number.opus_16khz \
  --up-audio-format opus_16khz \
  --up-video-file ../assets/video.h264 \
  --up-video-format h264
```

操作步骤：

1. 在设备 A 终端输入 `call DEV_B video` 或 `call DEV_B audio`。
2. 在设备 B 终端输入 `accept` 接听。
3. 验证双方是否都开始收发媒体。
4. 任一方输入 `hangup` 挂断。

预期结果：

- 两边都能收到对端媒体。
- 两边的 `received/` 目录都能看到下行音视频文件。

## 凭证持久化

收到绑定凭证后，程序先将 `device_id` 和 `device_key` 原子保存到 `device_creds.json`（与 `device_sim_main.py` 同目录），再发送 ACK 并等待 MQTT QoS 1 确认。保存失败时不确认绑定；空 `auth_grant` 需要完整的本地预存凭证。下次启动无需再传 `--device-id` / `--device-key`，程序自动加载。

**凭证优先级：** CLI 参数 → 环境变量 → `device_creds.json` → 扫码绑定。

```json
{"device_id": "TIRZ88CLF5CN", "device_key": "..."}
```

**保存时机：**
- 扫码绑定成功（`auth_grant` 收到凭证）
- 使用已有凭证启动、换取 token 之前
- 解绑重绑后（6006 恢复流程）

**自动加载**：程序启动时，如果未通过 CLI 或环境变量提供凭证，自动从 `device_creds.json` 读取。加载失败不报错，走未绑定流程。

**C 版同样支持**，见 [device-sim-c/README.md](../device-sim-c/README.md#凭证持久化)。

## 模块速查

```
device-sim-py/
├── device_sim_main.py     # 入口：命令行解析、模式分发
├── device_rtc_runtime.py  # 四类业务的统一运行时组合
├── tirtc_runtime.py       # 进程级 SDK 生命周期、统一回调与连接代次
├── session_arbiter.py     # 竞态策略：待接槽、独占所有权、代次隔离
├── session_coordinator.py # 业务切换与 H5 恢复
├── session_router.py      # MQTT 与终端统一路由
├── device_flow.py         # 设备上线协议（HTTP + MQTT + HMAC 签名）
├── tirtc_sdk.py           # TiRTC SDK ctypes 绑定
├── audio_device.py        # 跨平台音频设备（麦克风/扬声器）
├── camera_video_source.py # 电脑摄像头采集与 H.264 编码
├── rtc_echo_gate.py       # 回声门控（替代 AEC，远端有声时衰减麦克风）
├── alaw.py                # G.711 A-law 编解码
├── media_source.py        # Annex-B H.264 帧级读取
│
├── rtc_voip.py            # VoIP 模块（WHIP、音视频收发、PC 音频）
├── rtc_voip_session.py    # VoIP 来/去电状态机
│
├── rtc_ai.py              # AI 对话（文件模式）
├── rtc_ai_hw.py           # AI 对话（硬件模式，跨平台）
├── rtc_ai_session.py      # AI 会话状态机
│
├── rtc_call.py            # 设备间通话（P2P 信令、TiRtcConnect）
├── rtc_call_media.py      # 通话媒体（文件收发 + 硬件采集/播放 + 格式定义）
├── rtc_call_session.py    # 通话状态机 + 联系人管理
│
└── rtc_stream.py          # 音视频推流
```

主要入口可直接跳转到
[`device_sim_main.py`](device_sim_main.py)、
[`device_rtc_runtime.py`](device_rtc_runtime.py)、
[`tirtc_runtime.py`](tirtc_runtime.py)、
[`session_arbiter.py`](session_arbiter.py)、
[`device_flow.py`](device_flow.py) 和
[`tirtc_sdk.py`](tirtc_sdk.py)。各业务实现分别在
[`rtc_stream.py`](rtc_stream.py)、[`rtc_ai.py`](rtc_ai.py)、
[`rtc_voip.py`](rtc_voip.py) 与 [`rtc_call.py`](rtc_call.py)。

### device_flow — 设备上线协议

```python
from device_flow import fetch_services, report_device, connect_temp_mqtt, get_mqtt_token, connect_mqtt_blocking, DeviceResetError

# 1. 服务发现
svc = fetch_services(base_url="http://ep-open.tangeopen.com")
# svc: { device_server, voip_server, ai_server, call_server,
#        mqtt_host, mqtt_port, mqtt_tls, tirtc_endpoint }

# 2. 未绑定：上报指纹 → 临时 MQTT → 等 auth_grant
result = report_device(svc["device_server"], mac="AA:BB:CC:DD:EE:FF")
credentials = connect_temp_mqtt(
    svc["mqtt_host"], svc["mqtt_port"],
    result["temp_client_id"], result["temp_token"],
    timeout_sec=190, use_tls=svc["mqtt_tls"],
)
device_id, device_key = credentials["device_id"], credentials["device_key"]
# 自定义存储：传 persist_credentials(device_id, device_key)，仅在持久化成功时返回 True。
# 预烧凭证重绑：同时传 existing_credentials=(device_id, device_key)；空通知返回 {}。

# 3. 已绑定：HMAC 签名换取 token
try:
    mqtt_token = get_mqtt_token(svc["device_server"], device_id, device_key)
except DeviceResetError:  # code=6006，设备已解绑
    # 带 device_id 重走绑定流程
    pass

# 4. 正式 MQTT 长连接
connect_mqtt_blocking(svc["mqtt_host"], svc["mqtt_port"],
                       device_id, mqtt_token, handler,
                       use_tls=svc["mqtt_tls"])
```

`mqtt_tls` 由服务发现的 `mqtt-srv` scheme 决定（`mqtts://` → True，`mqtt://` → False）。

### tirtc_sdk — SDK ctypes 绑定

```python
from tirtc_sdk import (
    TIRTC_AUDIO_ALAW, TIRTC_AUDIO_PCM,
    TIRTC_AUDIOSAMPLE_8K16B1C, TIRTC_AUDIOSAMPLE_16K16B1C,
    TIRTC_EVENT_SYS_STARTED, CONN_FATAL_ERRORS,
)

# 发送音频帧
fi = TIRTCFRAMEINFO()
fi.stream_id = 10                    # VoIP:10, AI:1
fi.media = TIRTC_AUDIO_ALAW          # A-law or PCM
fi.flags = TIRTC_AUDIOSAMPLE_8K16B1C
fi.ts = int(pts_ms) & 0xFFFFFFFF
fi.length = len(pkt)
buf = (ctypes.c_uint8 * len(pkt)).from_buffer_copy(pkt)
rc = TiRtcSendAudioStream(hconn, ctypes.byref(fi), buf)
# rc < 0 且 rc in CONN_FATAL_ERRORS → 连接已断开
```

### audio_device — 跨平台音频

```python
from audio_device import (
    select_mic, select_speaker,                  # 自动选择设备
    open_input_stream, open_output_stream,       # 打开流（3 级策略）
    SpeakerPlayback,                             # 扬声器播放封装
)

# 打开麦克风（直开 → MME → 原生率+soxr）
stream, actual_rate = open_input_stream(device=None, target_rate=16000)
```

多级打开策略自动处理 Windows WASAPI/MME 和 macOS CoreAudio。

### rtc_echo_gate — 回声门控

```python
from rtc_echo_gate import EchoGate

gate = EchoGate.create(sample_rate=16000, frame_ms=20, attenuation_db=24)

# 喂入远端参考（对方正在播放的音频）
gate.feed_far_end(rx_pcm, source_rate=8000)

# 处理近端麦克风（远端有声时衰减，远端安静时透传）
tx_pcm = gate.process(mic_pcm)
```

滞回阈值：远端 RMS > 500 → 衰减，< 200 → 透传。`source_rate` 与门控采样率不同时自动重采样。

### 业务模块调用方式

```python
import rtc_ai
import rtc_call
import rtc_stream
import rtc_voip
import threading
from device_rtc_runtime import DeviceRtcRuntime, RuntimeConfig
from device_flow import connect_mqtt_blocking

config = RuntimeConfig(
    device_id=device_id,
    device_key=device_key,
    client_id=device_mac,
    mqtt_token=mqtt_token,
    tirtc_endpoint=svc["tirtc_endpoint"],
    voip_server=svc["voip_server"],
    ai_server=svc["ai_server"],
    call_server=svc["call_server"],
    up_audio_file="assets/audio.g711a",
    up_video_file="assets/video.h264",  # 空字符串表示设备无视频能力
    down_media_dir="./received",
)
runtime = DeviceRtcRuntime(
    config, rtc_stream, rtc_voip, rtc_ai, rtc_call)
runtime.start()  # 进程级 SDK 启动一次，并进入空闲 H5 实时流
stop_event = threading.Event()
command_thread = threading.Thread(
    target=runtime.run_cmd_loop,
    args=(stop_event,),
    name="cmd-loop",
)
command_thread.start()
try:
    connect_mqtt_blocking(
        mqtt_host, mqtt_port, device_id, mqtt_token,
        runtime.message_handler, stop_event=stop_event,
        use_tls=mqtt_tls)
finally:
    stop_event.set()
    command_thread.join()
    runtime.shutdown()  # 停业务和媒体后，进程级 SDK 停止一次
```

VoIP、AI、设备互呼和实时流模块不单独初始化或反初始化 SDK。终端命令和 MQTT 消息通过 `SessionArbiter` / `SessionCoordinator` 切换当前业务；模块只负责本业务的 HTTP、连接状态和媒体。

## SSL/TLS 配置

### MQTT

TLS 开关由服务发现返回的 `mqtt_tls`（bool）自动决定，无需额外配置。CA 根证书使用系统默认信任链。

paho-mqtt 连接参数由 `device_flow.connect_mqtt_blocking` 自动组装：

```python
client.tls_set(ca_certs=None, certfile=None, keyfile=None)  # 使用系统 CA 证书
client.connect(host, port, keepalive=30)
```

自定义 CA 证书或跳过验证（仅调试！）时修改 `tls_set` 参数：

```python
# 跳过证书校验（仅内网调试）
client.tls_set(cert_reqs=ssl.CERT_NONE)
# 指定自签名 CA
client.tls_set(ca_certs="/path/to/ca.pem")
```

### HTTP

`device_flow` 所有 HTTP 请求走 `requests` 库，是否使用 TLS 由服务发现地址的 `http://` / `https://` scheme 决定，并使用系统 CA 信任链。

## HMAC 签名

### 算法

`POST /v1/device/token` 和 Report（解绑重绑时）均需要设备签名：

```python
import hmac, hashlib, base64, time, secrets

ts    = str(int(time.time()))       # Unix 时间戳（秒）
nonce = secrets.token_hex(8)        # 8 字节随机十六进制
raw   = (device_id + ts + nonce).encode()
sig   = base64.b64encode(
    hmac.new(device_key.encode(), raw, hashlib.sha256).digest()
).decode()
```

请求头：

```
X-Device-Id:  TIRZ88CLF5CN
X-Timestamp:  1783583536
X-Nonce:      9e0853dc29c19139
X-Signature:  AUN5tAb0BZf8gW1cPSyn/...
```

### 代码位置

`device_flow.py` 中 `_hmac_headers(device_id, device_key)` 封装了上述逻辑。调用方不需要手动构造签名：

```python
headers = _hmac_headers(device_id, device_key)
resp = requests.post(f"{server}/v1/device/token", headers=headers)
```

### 失败排查

| 错误码 | 含义 | 检查项 |
|--------|------|--------|
| 6008 | 签名校验失败 | `device_key` 是否正确、时间戳偏差是否 > 5 分钟 |
| 6006 | 设备已解绑 | 带 `device_id` 重走 Report 流程 |

## 音频格式

### 文件模式支持的发送格式（`--up-audio-format` 参数）

| 格式 | 编码 | 采样率 | 每包字节 | `--up-audio-format` 值 |
|------|------|--------|---------|----------------------|
| G.711 A-law | A-law | 8kHz | 20ms: 160 / 40ms: 320 | `alaw_8khz` |
| G.711 A-law | A-law | 16kHz | 20ms: 320 / 40ms: 640 | `alaw_16khz` |
| AMR | AMR-NB | 8kHz | 按文件帧长 | `amr_nb` |
| AMR | AMR-WB | 16kHz | 按文件帧长 | `amr_wb` |
| Opus | Ogg/Opus | 8kHz | 按文件 packet | `opus_8khz` |
| Opus | Ogg/Opus | 16kHz | 按文件 packet | `opus_16khz` |
| PCM | s16le | 8kHz | 20ms: 320 / 40ms: 640 | `pcm_s16le_8khz` |
| PCM | s16le | 16kHz | 20ms: 640 / 40ms: 1280 | `pcm_s16le_16khz` |
| AAC | ADTS AAC | 8kHz | 按文件帧长 | `aac_adts_8khz` |
| AAC | ADTS AAC | 16kHz | 按文件帧长 | `aac_adts_16khz` |

### 视频格式

| 类型 | `--up-video-format` / `--down-video-format` |
|------|---------------------------------------------|
| H.264 Annex-B | `h264` |
| H.265 Annex-B | `h265` |
| MJPEG | `mjpeg` |

### 各场景音频参数

| 场景 | 方向 | 格式 | 采样率 | 每包 | stream_id |
|------|------|------|--------|------|-----------|
| VoIP 文件 | 上行 | 可配置 | 8k/16k | 40ms | 10 |
| VoIP 实时麦克风 | 线上双向 | `alaw_8khz`（本地声卡 PCM 16k） | 8kHz | 40ms | 10 |
| AI 文件 | 上行 | 可配置 | 8k/16k | 20ms | 1 |
| AI 硬件 | 线上双向 | `alaw_8khz`（本地声卡 PCM 16k） | 8kHz | 160B/20ms | 1 |
| 通话文件 | 发送 | 可配置 | 见上表 | — | AUDIO_STREAM_ID |
| 通话硬件 | 线上双向 | 默认 `alaw_8khz`（本地声卡 PCM 16k） | 8kHz | 20ms | AUDIO_STREAM_ID |

文件模式下，音频文件必须已经是目标编码格式：`aac` 需 ADTS，`opus` 需 Ogg/Opus，`amr` 需标准 `#!AMR`/`#!AMR-WB` 文件头；视频文件需分别提供 `h264/h265 Annex-B` 或 `mjpeg` 裸流。

Windows `--with-mic` 的通用参数使用上下行一致的 A-law，默认 `alaw_8khz`。
AI 专用参数可独立设置上下行编码和采样率；声卡与回声门控使用 PCM 16k，发送前按
AI 上行配置重采样、编码，下行按协商格式解码后交给扬声器。视频来源由
`--with-camera` 或 `--up-video-file` 决定。

### AI 独立音频配置

上下行分别选择下表中的格式，均为单声道；不传 AI 专用参数时沿用通用参数，默认上下行都是 `alaw_8khz`。
AI 参数只影响 AI 会话，实时流、微信 VoIP、设备通话和多人对讲继续使用通用参数。

| 编码 | 8K 参数 | 16K 参数 | 硬件模式依赖 |
|---|---|---|---|
| A-law | `alaw_8khz` | `alaw_16khz` | 基础 Python 音频依赖 |
| PCM S16LE | `pcm_s16le_8khz` | `pcm_s16le_16khz` | 基础 Python 音频依赖 |
| AMR | `amr_nb` | `amr_wb` | NB 编解码：OpenCORE AMR-NB；WB 编码：VisualOn AMR-WB，解码：OpenCORE AMR-WB |
| Opus | 不支持 | `opus_16khz` | libopus |

AI 对讲按平台约束只接受 Opus 16K；上行、下行、环境变量及从通用参数继承的 Opus 8K 配置都会在启动时被拒绝。A-law、PCM 和 AMR 支持 8K/16K。程序校验 `start_session` 响应的上下行编码、采样率和声道，缺字段或与配置不一致时结束会话。`g711a` 响应与 `alaw` 等价。

Windows 麦克风示例（启动后输入 `aicall`）：

```powershell
python device_sim_main.py --with-mic --ai-up-audio-format opus_16khz --ai-down-audio-format pcm_s16le_8khz
python device_sim_main.py --with-mic --ai-up-audio-format amr_nb --ai-down-audio-format amr_wb
```

文件模式示例：

```bash
python3 device_sim_main.py --file-media --ai-up-audio-format pcm_s16le_16khz --ai-up-audio-file ./speech-16k.pcm --ai-down-audio-format alaw_8khz
```

文件模式不进行实时编码，素材必须匹配指定格式。PCM 为无头 S16LE，A-law 为裸数据，AMR 为带标准文件头的 `.amr`/`.awb`，Opus 为 Ogg/Opus。AI 上行格式与通用格式不同时必须显式提供 `--ai-up-audio-file`，防止将默认 A-law 文件当作其他编码发送。文件模式无需安装本节的原生 codec 库；下行录音转换仍使用 FFmpeg。

硬件模式按需加载原生库，仅 PCM/A-law 不需要额外 codec 库。Windows x64 的 Opus 依赖包含在 `requirements-audio.txt` 中，通过 [opuslib-next-bundled](https://pypi.org/project/opuslib-next-bundled/) 的 wheel 提供 DLL。使用启动模拟器的同一个 Python 安装，程序自动加载包内 DLL，无需安装 MSYS2 或配置库路径：

```powershell
python -m pip install -r requirements-audio.txt
python -c "from ai_audio_codec import validate_live_codecs; validate_live_codecs('opus_16khz', 'opus_16khz')"
python device_sim_main.py --with-mic --ai-up-audio-format opus_16khz --ai-down-audio-format opus_16khz
```

`AI_CODEC_LIBRARY_DIR` 显式设置时优先使用该目录，不回退到包内 DLL；仅使用包内 Opus 时请移除旧的目录设置。缺库提示中的安装命令应在本示例目录执行。

Windows 上使用 AMR 或自行管理原生库时，可在 MSYS2 UCRT64 终端安装以下包（[Opus](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-opus)、[OpenCORE AMR](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-opencore-amr)、[VisualOn AMR-WB](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-vo-amrwbenc)）：

```bash
pacman -S mingw-w64-ucrt-x86_64-opus mingw-w64-ucrt-x86_64-opencore-amr mingw-w64-ucrt-x86_64-vo-amrwbenc
```

然后在运行模拟器的 PowerShell 中设置库目录，路径按 MSYS2 安装位置调整：

```powershell
$env:AI_CODEC_LIBRARY_DIR = "C:\msys64\ucrt64\bin"
python -c "from ai_audio_codec import validate_live_codecs; validate_live_codecs('opus_16khz', 'amr_wb')"
```

自管 DLL 必须与 Python 进程架构一致。目录内的文件名为 `libopus-0.dll`、`libopencore-amrnb-0.dll`、`libopencore-amrwb-0.dll`、`libvo-amrwbenc-0.dll`；按选用的方向安装所需库。模拟器运行期间不会自动下载二进制，缺库或初始化失败会在联网前报错。

Linux 本地编解码测试依赖可用 `apt-get install libopus0 libopencore-amrnb0 libopencore-amrwb0 libvo-amrwbenc0` 安装。验证命令：

```bash
REQUIRE_AI_CODECS=1 python3 -m unittest test_ai_audio_codec test_rtc_ai_hw
```

二次开发时，通过 `ai_audio_codec.AudioCodec` 管理一个方向的 codec 状态；实例仅归属一个媒体线程，并在该线程退出时关闭。上行每包 20ms，AMR 线上包为 TOC 加编码帧（无文件头），Opus 为裸 packet（无 Ogg 封装）。下行支持至多 120ms 的完整包，按解码后的实际样本数播放，不将每包补成固定 40ms。MQTT/SDK 回调不做编解码或声卡 I/O。

### 接收媒体与音频格式检测

AI 文件模式和 `--with-mic` 麦克风模式均将下行音频保存到 `--down-media-dir/<device_id>/`。
麦克风模式在收到首帧有效音频后创建 `ai_<时间戳>_<会话代次>.raw`，同时播放音频。
Opus 下行另存同名 `.opus` 文件；挂断或断开后写入 `.fmt.json`，并在 FFmpeg 可用时生成 `.wav`。
启动日志中的“AI 下行录音”显示实际路径；尚未收到音频时目录可能为空。
录音属于接入排查用途：播放队列过载时丢弃的帧不进入录音，文件不保留网络等待期间的静音间隔。
磁盘写入失败会提示警告并停止本次录音，音频播放继续。录音包含对话内容，请按需清理。

VoIP 收到的媒体写入 `--down-media-dir/<device_id>/`：

```text
received_audio.raw
received_video.h264      # 或 .h265 / .mjpeg，取决于 --down-video-format
```

Call/Stream 模式会根据首帧生成 `received_audio.fmt.json`，用于记录实际接收格式：

```json
{"encoding": "s16le", "sample_rate": 16000}
```

`encoding` 字段映射：

| SDK 格式 | `encoding` 值 | ffmpeg `-f` 参数 |
|----------|--------------|------------------|
| `TIRTC_AUDIO_PCM` | `s16le` | `s16le` |
| `TIRTC_AUDIO_ALAW` | `alaw` | `alaw` |
| `TIRTC_AUDIO_AAC` | `aac` | `aac` |
| `TIRTC_AUDIO_OPUS` | `opus` | `ogg`（使用同名 `.opus` 文件） |

Opus 下行录音同时保存 `.raw` 原始 packet 数据和同名 `.opus`（Ogg/Opus）文件。
播放或转换时使用 `.opus`，它保存了包边界、时长和校验信息；`.raw` 用于协议排查。
安装 ffmpeg 后，录音结束时会生成单声道 WAV，采样率与接收格式一致。
只有 `.raw` 的历史 Opus 录音缺少包边界，不能通过改后缀或指定 `-f opus` 恢复。

```bash
ffmpeg -i received_audio.opus -ar 16000 -ac 1 received_audio.wav
```

自动媒体转换最多等待 60 秒；超时或未安装 ffmpeg 时保留录音文件，可手动转换。

### 媒体文件准备

```bash
# 生成全部测试素材
bash ../scripts/gen_assets.sh

# 按需转换
ffmpeg -i input.mp3 -ar 8000  -ac 1 -f alaw output.alaw_8khz
ffmpeg -i input.mp3 -ar 16000 -ac 1 -f s16le output.pcm_s16le_16khz
ffmpeg -i input.mp3 -ar 16000 -ac 1 -c:a libopus -b:a 32k -f ogg output.opus_16khz
ffmpeg -i input.mp4 -c:v libx264 -r 15 -bf 0 -g 30 -bsf:v h264_mp4toannexb -an output.h264
```

## MQTT 消息

### 主题

| 主题 | 方向 | ACK | 说明 |
|------|------|-----|------|
| `device/{temp_client_id}/cmd` | 下行 | 必须 | 临时连接，下发 `auth_grant` |
| `device/sn_{device_id}/cmd` | 下行 | 必须 | 正式连接，来电/解绑等指令 |
| `device/sn_{device_id}/notify` | 下行 | 不需要 | 通知类消息 |
| `device/sn_{device_id}/up` | 上行 | — | 心跳（30s） |
| `device/sn_{device_id}/ack` | 上行 | — | ACK：`{"ack": true}` |

连接凭证说明：
- 临时连接：`ClientID = Username = temp_client_id`
- 正式连接：`ClientID = sn_{device_id}`，`Username = device_id`

### 关键消息

**auth_grant**（`device/{temp_client_id}/cmd`，临时连接）：
```json
{"type":"auth_grant","payload":{"device_id":"DEV000001","device_key":"..."}}
```
空 payload 表示预烧设备被解绑，用本地凭证继续。

**call_incoming — VoIP**（`device/sn_{id}/cmd`，`channel:"wx"`）：
payload 中的 `wx_user_remark` 是设备联系人备注名；字段缺失时按 `wx_user_openid` 从本地联系人缓存查找。设备收到后回 ACK，然后 `TiRtcWhipConnect(peer_id, token)`；WHIP 建连成功后继续等待平台下发 `0x2000`，收到后才启动本地音视频发送线程。若 10 秒内未收到 `0x2000`，设备会主动断开并恢复空闲态。

**call_incoming — 设备间**（`device/sn_{id}/cmd`，`channel:"device"`）：
```json
{"type":"call_incoming","channel":"device","payload":{"room_id":"...","caller_id":"...","call_type":"video"}}
```
设备执行 `accept` 后调用 `POST /v1/call/device/info` 获取 token，然后 `TiRtcConnect`。

**unbind**（`device/sn_{id}/cmd`）：设备被解绑，清除本地状态，走 Report 重新绑定。

## AI 信令（0x2100，JSON-RPC 2.0）

| method | 方向 | 说明 |
|--------|------|------|
| `start_session` | 设备→平台 | 发起会话（含 `role_id`、`input_audio`、`output_audio`） |
| `start_session` 响应 | 平台→设备 | 含 `session_id` |
| `caption` | 平台→设备 | 字幕/ASR 结果 |
| `round_start` / `round_end` | 平台→设备 | 对话轮次边界 |
| `end_session` | 双向 | 结束会话 |

```json
{"jsonrpc":"2.0","id":"uuid","method":"start_session",
 "params":{"device_id":"...","role_id":"...","input_audio":{"codec":"alaw","sample_rate":8000,"channels":1},"output_audio":{"codec":"alaw","sample_rate":8000,"channels":1}}}
```

WHIP 连接成功后需等 ~300ms KCP 握手再发 `start_session`。

## 错误码

### HTTP 业务码

| 码 | 接口 | 含义 | 动作 |
|----|------|------|------|
| 429 | `POST /v1/device/report` | 请求过频 | 等 `Retry-After` 秒 |
| 40901 | `POST /v1/device/report` | 上一验证码仍有效 | 等 `Retry-After` 秒 |
| 6006 | `POST /v1/device/token` | 设备已解绑 | 带 `device_id` 走 Report，用已有 `device_key` 签名 |
| 6008 | `POST /v1/device/token` | HMAC 签名失败 | 检查 `device_key`、时间同步 |
| 6009 | `POST /v1/device/token` | 设备 ID 被其他 MAC 占用 | 联系运维 |
| 6010 | `POST /v1/device/report` | 指纹全空 | 至少填 `mac` |
| 6014 | `POST /v1/device/report` | 设备 ID 不可信 | 调用 Report 时带上签名 Header（用已有 `device_key`） |

### MQTT 断连

| 原因码 | 含义 | 动作 |
|--------|------|------|
| `152`/`153` | 认证被拒 | 重新调 Token |
| `0x98` | JWT 过期 | 重新调 Token 后重连 |
| `0x99` | ACL 拒绝 | 检查 `device_id` claim |

模拟器中 `0x98`/`0x99`/`152`/`153` 均自动触发重连。正式连接断开后，paho 从每台设备随机选择的 1 到 4 秒起始间隔开始逐次翻倍重连，上限为 60 到 120 秒，避免 Broker 重启后所有设备同一秒重连。

### TiRTC SDK

| 错误码 | 常量 | 说明 |
|--------|------|------|
| `-40002` | `TIRTC_E_INVALID_HANDLE` | 连接未就绪，短暂重试 |
| `-40012` | `TIRTC_E_SERVER_ERROR` | 服务端拒绝，检查 peer_id/token |

`TiRtcSendCommand` 返回正数 = 已发送字节数（成功），负数 = 错误码。

### 音频设备

| PortAudio 错误 | 含义 |
|---------------|------|
| `-9999` | `Unanticipated host error` — 通常 WDM-KS 设备，已自动过滤 |
| `-9997` | `Invalid sample rate` — 已自动切 MME 或原生率兜底 |

## 常见坑

1. **回调对象必须保持存活**：将 ctypes `CFUNCTYPE` 包装器存入 `cbs._cb_refs` 列表，避免被 GC 回收。
2. **不要在回调内阻塞，也不要反向调用断开或反初始化**：SDK 回调在内部线程执行，只复制数据、更新受保护状态或投递事件。每个回调域只有一个常驻的有界控制队列，`Disconnect`、命令解析、线程启停和会话恢复都要等回调返回后再执行。文件与声卡 I/O 使用独立的有界媒体队列。
3. **`TiRtcWhipConnect` 返回 0 不代表连接成功**：连接结果以 `connect_cb` 回调的 `error` 参数为准。
4. **AI WHIP 连接后等 ~300ms**：KCP 握手完成前发送命令会丢失。
5. **AI 文件发完即停止上行**：连接保持到服务端返回 `end_session`，不再额外补静音。
6. **H.264 必须重新编码**：`-c copy` 会造成 SPS/PPS 缺失、B 帧残留。
7. **SDK 生命周期属于进程级 runtime**：只在进程启动时 Init/Start，业务切换不 Stop/Uninit，进程退出时才 Stop/Uninit。
8. **扬声器外放时有回声**：将电脑音量调到 ~15%，程序启动时会提示。
9. **摄像头无法打开**：检查系统相机权限是否允许当前应用访问，并用 `--camera-index 1` 等编号选择其他摄像头。

## 多人对讲

从“我的设备 → 多人对讲”安排此模拟器加入房间，或在终端使用 `room create [四位密码]`、`room join 六位房间号 [四位密码]`、`room leave`。`room status` 查看当前房间和成员；`room ptt down` 开始本机发言，`room ptt up` 停止发言。

默认仅显示房间状态、成员变化、发言操作和异常。排查问题时输入 `room debug on` 开启信令耗时与音频统计，输入 `room debug off` 关闭；诊断日志不包含原始音频或令牌。

本机麦克风对讲上行使用 20ms 音频帧，时间戳按音频时长连续递增。

加入后默认静音收听。`--with-mic` 模式使用本机麦克风、扬声器及现有 A-law 音频配置；文件模式只在 PTT 按下时发送上行文件，下行不保存录音。AI、设备通话和微信通话会暂停对讲，结束后自动同步并恢复期望房间。操作接口使用服务发现得到的 call-server 地址，设备重启和 MQTT 重连均会重新读取服务端关系。协议、容量和部署要求见 [设备多人对讲](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-room.md)。


## 设备信息与媒体能力上报

统一模拟器取得正式 MQTT token 后，向 device-server 调用 [`POST /v1/device/profile`](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/api-reference.md#post-v1deviceprofile)，一次上报实时查看、设备通话和微信 VoIP 三个场景，同时上报模拟器身份。`hardware.chip_model` 使用 `platform.machine()` 返回的运行架构，`hardware.board_model` 为 `thingconnect-device-sim-py`，`firmware_version` 使用模拟器自身的 SemVer（当前为 `1.0.0`）。这些值明确表示 Python 模拟器，不代表真实产品开发板。Web 与微信小程序都从对应场景读取能力；未上报的字段不会从其他场景补值。 `stream` 上报上行音频/视频 `10/11` 和下行音频/视频 `14/15`。未实现的视频能力不因声明 streamid 而启用。

上报在启动控制线程执行，单次请求最多 10 秒。网络或服务端暂时失败时按 1 秒、2 秒退避，最多尝试三次；鉴权、解绑和参数错误不重试。上报失败时，模拟器会提示检查 device-server，修复后重新启动即可再次上报。

设备加入多人对讲房间后，终端显示房间号和房间 ID；成员快照同步完成后显示在线设备列表，成员进出时自动更新。`room status` 可随时查询列表，包含本机标记及成员的收听／发言状态。

输入 `room status` 会显示本地房间状态，并向房间服务请求最新成员快照；收到快照后输出在线成员人数、设备 ID 和发言状态。加入成功时也主动请求一次快照。若持续显示“等待房间同步”，可输入 `room status` 重新查询，并检查房间服务的 `get_room_snapshot` / `room_snapshot` 信令。

## AI 音频识别

使用后台已发布的音频识别类型，并在用户设备列表开启此设备的 AI识别、选择类型后保存。模拟器复用正式设备的 `mqtt_token`，每次上传自动获取最新 `policy.revision`，不需要手工复制 Token 或版本号。

沿用现有 `--endpoint`，模拟器从其 `/services` 响应中的 `recognition-srv` 获取识别地址，不需要额外指定服务端口。使用默认服务发现入口启动：

```bash
python device_sim_main.py
```

自建部署使用 `--endpoint <服务发现根地址>`；其 `/services` 响应需包含 `recognition-srv`，值为设备可访问的识别服务根地址。采用统一代理时，由代理将 `/v1/recognition/` 转发到识别服务，默认内部端口9006。旧服务发现没有此字段时，其他模拟器功能仍可使用；调用识别命令会提示补齐发现配置。`--recognition-server`（或 `RECOGNITION_SERVER`）仅用于临时调试覆盖地址，正常启动无需使用。

进入模拟器命令行后：

```text
recognize config
recognize /tmp/crying.pcm
recognize pcm 8000 1 /tmp/crying_8k.pcm
recognize "D:\audio samples\crying.wav"
recognize status sim_上传时输出的任务号
recognize audio sim_上传时输出的任务号
```

- `config`：查看当前有效开关、选中类型、上传限制和额度。
- 文件路径：`.pcm` 按 PCM S16LE、16kHz、单声道原样上传；WAV 按文件头读取。需要指定参数时使用 `recognize pcm 采样率 声道数 文件路径`。上传返回任务号与受理状态；每次执行生成新任务，会占用额度。
- `status 任务号`：通过 HTTP 查询异步结果，包括文字、声音标签、报警判断和语音状态；按需重复查询。
- `audio 任务号`：下载所有 `speech.status=ready` 的语音，保存到 `--down-media-dir/<device_id>/recognition/`，打开 WAV 文件试听。纯文字类型没有语音文件。

文件路径支持空格、Windows 反斜杠和外层双引号。接受1–60秒、8–48kHz、单/双声道的 PCM S16LE 原始音频和 PCM16 WAV，且必须满足设备配置中更小的时长和大小限制。原始 PCM 在服务端只补44字节文件头，不转码；文件大小限制包括这44字节。默认上行 G.711 文件不能直接用于识别，也不能把 MP3 改名为 `.pcm`。设备已有 PCM 采集数据时直接上传；仅从 MP3 制作测试素材时需要解码：

```bash
ffmpeg -i input.mp3 -t 10 -ac 1 -ar 16000 -c:a pcm_s16le -f s16le crying.pcm
```

上传超时时，先用输出的任务号查询，不要再次执行文件上传以免重复计量。设备 Token 失效时重新启动模拟器。识别结果通过设备现有 MQTT notify topic 自动显示，包含任务号、状态、文字结果及语音状态；Windows 外设模式在语音就绪时自动下载并播放，同时提供手动下载命令；其他平台只提示下载。模拟器按每个任务的 status_revision 忽略重复和旧通知，内存保留最近256个任务的版本。配置变更通知提示查看配置；上传仍读取最新配置。离线期间遗漏的通知可用 `status 任务号` 通过 HTTP 补查；详细字段见[设备音频分析接入](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-recognition.md)。

### Windows 一次录音识别与自动播放

在 Windows 安装可选依赖并启动模拟器，使用现有的设备绑定和服务发现配置：

```powershell
python -m pip install -r requirements-audio.txt
python device_sim_main.py
```

在模拟器终端输入：

```text
recognize record
```

每次指令只采集一次10秒麦克风音频，以16kHz、单声道、16位小端 PCM 原样上传，不循环采集，不在本地转成 A-law 或 MP3。无需为这条指令开启 `--with-mic`，默认使用 Windows 输入设备；若已有 `--with-mic --mic-device N --speaker-device M` 配置，则复用所选设备。声卡打开复用 AI 对话、设备互呼的兼容逻辑：优先16kHz，再尝试同名 MME 设备，最后按声卡原生采样率采集并通过 soxr 归一到16kHz。此适配只处理电脑声卡与PCM采样率，不将上传数据编码成 A-law 或 MP3；麦克风权限不足、采集溢出时拒绝上传，不补静音。当前类型必须允许至少10秒、320044字节音频，否则录音前提示调整限制。

录音期间暂停实时流并独占媒体资源，已有通话、多人对讲或待接来电时不启动录音；录音结束、取消或失败后释放麦克风并恢复实时流。输入 exit 或 Ctrl+C 可取消未完成录音，未完整录制时不上传。上传后等待 MQTT 异步结果；请求超时后只补查原任务，不自动重新采集或重复上传。

Windows 外设模式收到 ready 语音通知后，由后台队列鉴权下载并按 WAV 文件头播放，扬声器复用通话模块的设备打开逻辑，必要时适配声卡原生采样率，不在 MQTT 回调里等待网络或声卡。同一运行周期内保留最近512个已播放子项标识，重复通知不会再次播放；文件保存在 `--down-media-dir/<device_id>/recognition/`。队列最多等待32项，媒体资源忙时等待最多120秒，超时、队列满或下载/播放失败时提示手动下载，不打断已有会话。播放期间暂停实时流，结束后恢复；退出时取消待播放任务并关闭声卡。

仅文字类型不触发播放。Linux/macOS 的 `recognize record` 会提示不支持，PCM/WAV 文件上传和手动下载仍可使用。该指令是 Python 模拟器的终端输入，不是新增物理 UART 驱动；Linux C 示例不受影响。

### 返回方式与测试验收

返回方式由后台识别类型的已发布版本决定，模拟器不通过上传参数覆盖。每种方式均先分析声音，是否调用 TTS 取决于该类型的 output_mode：

| 配置 | 预期结果 | 模拟器操作 |
|---|---|---|
| 文字（text） | result 有文字，speech.status=skipped；不调用 TTS | 查看异步结果即可，不需要下载音频 |
| 语音（audio） | result=null，内部分析文字用于 TTS；成功后 speech.status=ready | Windows 外设模式自动下载播放；其他平台用 `recognize audio 任务号` 下载并手动试听 |
| 文字＋语音（text_audio） | 先返回文字和 pending 语音状态，随后通知 ready；合成失败仍保留文字 | Windows 等待语音就绪后自动下载播放；其他平台手动下载 |

`queued` 上传响应仅表示受理成功。任务开始后，文字完成、等待语音合成时，父任务保持 `processing`，子项分析状态可以为 `succeeded`；应结合 `speech.status` 判断进度，不要重复上传。最终状态及错误处理见 [接口参考](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/api-reference.md#recognition-task)。

验收时分别选择三种返回方式提交音频，核对文字/语音结果与后台调用记录：仅文字任务应只有 analysis 调用，没有 tts 调用及该任务的 TTS 用量；设备月累计 TTS 用量可能包含其他任务，不能用累计值是否为0判断。每个已受理的测试任务会占用额度。

| 现象 | 检查与操作 |
|---|---|
| 文件不存在 | 示例路径必须替换为实际文件路径；不要把文件扩展名修改当作转码 |
| 上传受理后无结果通知 | 先 `recognize status 任务号`；任务已完成时检查设备 notify 订阅及识别服务发布 ACL |
| Broker 显示发布确认，设备仍无消息 | 检查 Broker 授权拒绝日志，并用独立订阅验证实际转发；连接成功不代表有发布权限 |
| 仅文字类型没有音频 | speech.status=skipped 是正常行为，不是合成失败 |
| 语音 failed/unknown | 查看 speech.error；unknown 时补查原任务，不重新上传触发重复调用 |
| 重连后没有历史结果 | 模拟器不自动补查；使用已记录的 request_id 查询原任务 |

模拟器自动展示 MQTT 结果；Windows 外设模式自动下载、播放就绪语音。单元测试不包含真实 SDK、硬件扬声器、Broker 或千问网络调用；实际消息收发和播放应单独验收。

识别任务输出中的 `name` 保留发布版本名称，`overall_status` 表示该类型整体进度；`status` 仍只表示分析阶段。模拟器显示 HTTP/MQTT 返回的完整任务，按任务版本过滤重复与迟到通知，并只在 `speech.status=ready` 时安排语音处理。旧服务缺少扩展字段时仍可接收结果和下载就绪语音。
