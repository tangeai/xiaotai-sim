# Python 桌面设备模拟器

用桌面窗口操作一台模拟的小钛设备。Windows 和 macOS 可使用电脑摄像头、麦克风和扬声器。Ubuntu 和 WSL 使用测试音视频文件。

模拟器启动时读取系统显示语言。中文系统显示简体中文，其他语言显示英文。更改系统语言后，关闭窗口并重新启动模拟器。

[下载桌面版](../README.md#下载并运行桌面版) · [从源码运行](../README.md#快速开始) · [绑定设备](../README.md#绑定设备并查看实时画面) · [媒体配置](#媒体配置) · [场景操作](#按验证场景使用) · [故障排查](#故障排查)

## 运行 xiaotai Lua 应用

桌面发行包自带预编译的 Lua 宿主运行时与内置鱼缸应用，无需源码仓库或 C 编译器。在桌面窗口右侧打开「应用 → 鱼缸」或「应用 → 打开 Lua 应用…」即可在左侧设备屏幕中运行兼容的 `.lua`、`.xsa` 和 `.luaapp` 应用；未绑定时也可打开鱼缸。退出应用或加载失败后，左侧屏幕自动恢复当前设备状态画面。

从源码运行且未放置预编译运行时时，将 `xiaotai` 与 `xiaotai-sim` 放在同级目录，首次打开应用会自动编译并缓存 `xiaotai` 的 Lua 核心与宿主。Windows 使用 `requirements.txt` 安装的 Zig C 编译器，Linux / macOS 使用系统的 `cc`，可通过 `CC` 指定编译器。

模拟器复用 `xiaotai` 的同一套 C 宿主核心，向 Lua 脚本提供一致的 `host.*` 契约：

- 304×192 逻辑画布绘图（`host.rect` / `host.text` / `host.sprite` 及批量图元）、触摸手势与 4 字存档（源码按路径、应用包按应用 ID 持久化）。
- 在线状态下接入模拟器的设备能力：AI 对讲（`host.ai.state` / `host.request`）、设备联系人（`host.rtc.contacts`）、设备互呼与来访审批/拒绝/取消/退访/静音（`host.rtc.state` / `host.request`），以及通话中的 `XAM1` 业务消息同步（`host.send` / `host.input`）。

鱼缸里点击投喂，点击左上角切换水景。内置鱼缸直接复用 `xiaotai` 的像素风 Scene2D 渲染器与 `SPK1` 贴图包（`aquarium_checkpoint.lua` + `aquarium_sprite_pack.py`），与硬件像素风画面一致。脚本契约与限额见 [xiaotai 鱼缸脚本应用开发](https://github.com/tangeai/xiaotai/blob/main/docs/product/aquarium/18-unified-script-host.md)。

也可从命令行启动独立的双实例预览窗口（适合离线调试本地到访）：

```bash
python device_sim_main.py --lua-script ../../xiaotai/product/lua_apps/blocks.lua
```

## 媒体配置

以下命令在 `device-sim-py/` 目录用已安装依赖的虚拟环境执行。完整参数见 `python device_sim_main.py --help`。

### 电脑外设

Windows x64 和 Apple 芯片 Mac 默认启用摄像头、麦克风和扬声器。请给启动模拟器的应用授予相机和麦克风权限。Windows 使用 OpenCV 采集视频，macOS 通过 FFmpeg 的 AVFoundation 输入采集视频。macOS 桌面包内置 FFmpeg，从源码运行时需确保 `ffmpeg` 在 `PATH` 中。声卡使用 `sounddevice`。

```text
python device_sim_main.py --list-audio-devices
python device_sim_main.py --mic-device 1 --speaker-device 3 --camera-index 0
```

设备编号以本机列表为准，摄像头编号默认是 `0`。`--with-mic` 或 `--with-camera` 可单独开启一类外设，另一类继续使用文件。通用硬件音频的上下行必须采用同一 A-law 格式，支持 `alaw_8khz` 和 `alaw_16khz`。

Windows 和 macOS 的电脑外设会话（AI 对讲、实时流对讲、微信 VoIP、设备互呼、多人对讲）统一使用 WebRTC AEC3。桌面包内置 LiveKit 的音频处理库，从源码运行时随 Python 依赖安装。出现「WebRTC AEC3 已启用」表示音频处理库加载成功。[LiveKit 音频处理接口](https://docs.livekit.io/reference/python/livekit/rtc/apm.html)

| 摄像头使用场景 | 上行视频 |
|---|---|
| H5 实时查看、设备互呼 | H.264 Annex-B，1280×720，30 fps，编码目标 1.2 Mbit/s |
| 微信 VoIP | 默认 H.264 Annex-B Baseline，可切换为 MJPEG，320×240、15 fps，H.264 编码目标 200 kbit/s |

摄像头画面按采集帧的显示比例缩放，居中放入编码画布，空余区域补黑边。微信上行像素旋转为 90° 或 270° 时，编码尺寸为 240×320。

微信视频通话默认用 H.264 上行，与通用上行素材的编码无关。在右侧媒体设置的「微信上行编码」选择 MJPEG 或切回 H.264，再点「保存并重启」。桌面客户端会记住选择。来电、通话或对讲期间，先结束当前会话再保存。H.264 上行采用单切片 Baseline 编码，文件素材从完整画面重新编码。选择 MJPEG 时，其他编码的素材也会实时转码。终端模式可用 `--voip-up-video-format h264` 或 `--voip-up-video-format mjpeg`。

### 文件模式

Linux（Ubuntu / WSL）源码运行当前仅使用模拟音视频文件模式，不支持 `--with-mic`、`--with-camera` 等本机外设采集参数。Windows 和 macOS 加 `--file-media` 切换。窗口中可用「选择音频」「选择视频」更换素材并重启。也可以在启动时指定文件和编码。

```text
python device_sim_main.py --file-media
python device_sim_main.py --file-media --up-audio-file ../assets/audio.g711a --up-video-file ../assets/video.h264
python device_sim_main.py --file-media --up-video-file audio-only
```

默认循环播放 `../assets/audio.g711a`（8 kHz、单声道 A-law）与 `../assets/video.h264`。使用自定义素材时，`--up-audio-format` 和 `--up-video-format` 必须与文件编码匹配。

| 素材 | 格式及文件要求 |
|---|---|
| 音频 | A-law 裸数据、PCM S16LE、带标准文件头的 AMR、Ogg/Opus、带 ADTS 帧头的 AAC |
| 视频 | H.264 或 H.265 Annex-B 裸流、逐帧 JPEG 的 MJPEG 裸流 |

音频格式及采样率的完整参数见 `--help`。通用下行音频还用于微信 VoIP 能力上报，支持 A-law、AMR、Opus。需要额外素材时见[生成测试素材](#生成测试素材)。

### 微信画面方向

| 环境变量 | 默认值 | 用途 |
|---|---:|---|
| `VOIP_CAMERA_ROTATION` | `270` | 微信端呈现设备上行画面时的顺时针角度，随能力上报，适用于双方发起的通话 |
| `VOIP_PREVIEW_ROTATION` | `90` | 模拟器窗口呈现手机画面时的顺时针角度 |
| `VOIP_UPLINK_PIXEL_ROTATION` | `0` | 摄像头画面在编码前的顺时针旋转角度，例如用于校正不同安装方向。使用此项校正时可将上报角度设为 `0`，避免重复旋转 |
| `VOIP_ASPECT_RATIO` | 4:3 | 文件模式的上报画面宽高比，可用大于 0 的数字覆盖。摄像头模式始终上报编码画布的宽高比 |
| `VOIP_OBJECT_FIT` | `contain` | 微信端按原比例完整显示，`fill` 可填满显示区域 |
| `VOIP_DOWN_VIDEO_ROTATION` | `0` | 微信下行编码方向。`0` 省略该字段，`1` 请求正向画面，`2` 保留旋转画面 |

角度项支持 `0/90/180/270`。修改环境变量后重启模拟器，确认能力上报成功，再刷新手机小程序的设备列表并重新拨号。实时查看的显示方向通过独立的 `STREAM_CAMERA_ROTATION` 调整。下行分辨率和屏幕参数见[微信 VoIP 媒体能力](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-voip.md#1-上报媒体能力)。

### AI 对讲音频

AI 对讲下行默认是 16 kHz、单声道 Opus。电脑外设模式下未指定 AI 上行格式且本机 Opus 可用时，上行默认使用 16 kHz Opus；文件模式或 Opus 不可用时沿用通用上行格式（默认 8 kHz G.711 A-law）。用 `--ai-up-audio-format` 和 `--ai-down-audio-format` 分别调整。支持 8/16 kHz 的 A-law、PCM 和 AMR，以及 16 kHz Opus。文件模式更换上行格式时，用 `--ai-up-audio-file` 指定匹配素材。

电脑外设模式使用 AMR 或 Opus 时需要相应的原生库。Windows 和 macOS 桌面包内置 Opus。其他安装方式见[可选媒体依赖](#可选媒体依赖)。

### 可选媒体依赖

从源码运行的基础安装见[快速开始](../README.md#快速开始)。下表中的 pip 命令在 `device-sim-py/` 内使用启动模拟器的虚拟环境执行。

| 场景 | 安装方式 |
|---|---|
| Ubuntu / WSL 用 `--list-audio-devices` 查看音频设备 | `sudo apt install libportaudio2`，然后执行 `python -m pip install -r requirements-audio.txt`（仅用于查看设备列表；Linux 源码运行当前使用模拟音视频文件模式，不支持 `--with-mic` / `--mic-device` 采集）。 |
| AI 外设音频 / AI 录音笔使用 Opus | Ubuntu 执行 `sudo apt install libopus0`（AI 录音笔优先以 Ogg/Opus 压缩上传，缺少时自动回退 WAV），macOS 执行 `brew install opus`，Windows 随 Python 依赖安装。 |
| AI 外设音频使用 AMR-NB / WB | macOS 执行 `brew install opencore-amr vo-amrwbenc`。Windows x64 见下方安装步骤。 |
| SpeexDSP 回声消除 | macOS 执行 `brew install speexdsp`。Windows 可运行 `vcpkg install speexdsp:x64-windows`，并将 `XIAOTAI_SPEEXDSP_LIBRARY` 指向安装的 `libspeexdsp.dll`。 |
| 将收到的媒体转成 WAV 或 MP4 | 将 FFmpeg 加入 `PATH`。Ubuntu 执行 `sudo apt install ffmpeg`，macOS 执行 `brew install ffmpeg`。Windows 可从 [FFmpeg 下载页](https://ffmpeg.org/download.html) 获取可执行文件。 |

Ubuntu 上运行与 CI 一致的原生编解码测试时，先执行 `sudo apt install libopus0 libopencore-amrnb0 libopencore-amrwb0 libvo-amrwbenc0 libspeexdsp1`，再运行 `REQUIRE_AI_CODECS=1 python -m unittest discover -p 'test_*.py'`。

Windows 如需 AMR，在 [MSYS2](https://www.msys2.org/) 的 UCRT64 终端安装动态库。这里一并安装 Opus，以便保留 AI 默认的 Opus 下行。

```bash
pacman -S mingw-w64-ucrt-x86_64-opencore-amr mingw-w64-ucrt-x86_64-vo-amrwbenc mingw-w64-ucrt-x86_64-opus
```

在启动模拟器的 PowerShell 里设置 `$env:AI_CODEC_LIBRARY_DIR = 'C:\msys64\ucrt64\bin'`。如果 MSYS2 装在其他位置，把示例路径换成实际目录。

### 生成测试素材

- Ubuntu / WSL 执行 `sudo apt install ffmpeg espeak-ng fonts-dejavu-core`。Apple 芯片 Mac 执行 `brew install ffmpeg-full espeak-ng`，然后用 `export PATH="$(brew --prefix ffmpeg-full)/bin:$PATH"` 让素材脚本找到完整版。
- 使用[源码运行](../README.md#快速开始)准备的 Python 虚拟环境，其中包含 NumPy、soxr，以及 Python 3.13–3.14 所需的 audioop-lts。从仓库根目录运行 `PYTHON_BIN=/path/to/venv/bin/python bash scripts/gen_assets.sh`，将示例路径换成该环境的 Python。
- 素材生成使用 `ffmpeg`、`ffprobe`、espeak-ng 和 Bash。FFmpeg 需支持 `libx264`、`libopus`、`drawtext` 和 `lavfi`。生成 AMR-NB 或 AMR-WB 还分别需要 `libopencore_amrnb` 或 `libvo_amrwbenc` 编码器。脚本会跳过当前 FFmpeg 缺少的 AMR 编码。默认尝试联网安装和运行 `edge-tts`，也可设 `TTS_ENGINE=espeak` 使用本地语音。
- 只转换已有 MP4 时，运行 `bash 'scripts/mp4ToH264&alaw.sh' input.mp4 output_dir`。需要 Bash、Python 3、`ffprobe` 和支持 `libx264` 的 `ffmpeg`。

## 按验证场景使用

窗口显示「在线」后开始操作。「设备命令」和无图形环境的终端共用同一组命令。输入 `help` 后，在「设备日志」查看完整命令列表。

命令名称以固件串口命令文档为准。可以直接输入应用命令，也可以使用 BK7258 的 `ap_cmd <应用命令>` 写法。输入 `wifi-change` 等仅固件实现的命令时，模拟器会提示不支持。使用 `restart` 或窗口的「重新启动」按钮重启模拟设备。[固件串口命令](https://github.com/tangeai/xiaotai/blob/main/docs/development/SERIAL_COMMANDS.md)

使用 `ep-set <地址>` 保存服务发现地址并重启模拟设备。关闭并重新打开客户端后，仍使用已保存的地址。用 `ep-show` 查询覆盖项，或用 `ep-reset` 清除覆盖项并重启，恢复启动参数 `--endpoint`、环境变量 `SERVICES_BASE_URL` 或内置默认值。桌面窗口离线时也可输入这三个命令。终端模式若因地址错误无法启动，可删除设备数据目录内的 `service_endpoint.txt` 后重新启动。

联调时用 `tirtc-set <device_id> <device_secret> [client_id]` 保存凭证并重启，用 `tirtc-clear` 清除本机凭证并重新进入绑定。模拟设备的 MAC 默认为 `AA:BB:CC:DD:EE:FF`，可通过 `--mac` 或 `DEVICE_MAC` 设置。省略 `client_id` 时，模拟器使用该 MAC 作为 TiRTC 客户端 ID。

使用 `log-level` 查看当前日志级别，或用 `log-level app <0..4>` 和 `log-level tirtc <0..17>` 分别调整业务模块和 TiRTC SDK 的日志级别。调整在本次运行期间有效。

桌面窗口始终显示「设备日志」。点击「打开完整日志」可查看本次打开客户端以来的日志，包括后台进程多次重启前后的输出。日志保存在设备数据目录的 `logs/` 下。

| 场景 | 操作 |
|---|---|
| H5 实时查看 | [在浏览器中打开已绑定的设备](../README.md#绑定设备并查看实时画面)。播放页展开按键后通过 TiRTC P2P 发送 `0x00018004` 硬件控制指令，模拟器在终端和桌面「设备日志」中打印解析字段、状态与原始 JSON，并按 `0x00018005` 回送回执，协议见[硬件控制](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-h5-live.md#硬件控制) |
| AI 语音对讲 | 点击设备屏幕或「AI 对话」。左侧屏幕底部显示当前的用户或 AI 字幕，最多两行。也可用 `ai-start` 和 `ai-stop` |
| 微信 VoIP | 打开「呼叫微信」，选择已授权联系人，再点「语音呼叫」或「视频呼叫」。列表为空时，用微信扫码登录小程序，选择这台设备并授权呼叫。也可用 `wechat-call "联系人名称"` |
| 设备互呼 | 在「呼叫设备」选择联系人，或输入 `device-call "联系人名称"` |
| 呼入和呼出 | 左侧屏幕显示待接听画面，并通过本机扬声器播放 xiaotai 对应铃声。来电可点「接听」或「拒接」，呼出等待时可点「取消呼叫」。接通后可用 `call-hangup` |
| 多人对讲 | 在「多人对讲」创建房间，记下页面显示的六位房间号供其他设备加入。设备已有房间时，先点「退出房间」。加入后按住「按住说话」发言，或用 `room-status` 查询状态 |

AI、微信 VoIP、设备互呼和多人对讲占用同一套会话资源。前台业务开始后会暂停实时查看，恢复空闲后可从浏览器继续查看。

### AI 音频识别与 AI 录音笔

先在设备页为该设备开启 AI 识别并选择已发布的音频类型（声音检测 `audio_direct` 或 AI 会议纪要 `audio_asr_llm`）：

- **AI 音频识别页（统一入口）**：点击桌面窗口右侧「AI 音频识别」（或设备菜单中的「AI 音频识别」），查看当前设备全部音频方案的生效状态、格式/大小/时长上限与月额度，可切换「本地音频文件」或「麦克风录音」（Windows / macOS 外设模式支持麦克风；Linux 与 `--file-media` 请选本地文件）后点击「开始识别」。本地文件若不符合目标流水线的采样率/封装要求，会自动调用本机 WAV 重采样、PyAV 或 `ffmpeg` 转码后上传，受理后自动显示任务号并通过 MQTT 与轮询等待并展示文字摘要、异常提醒、语音状态及会议纪要转写/总结进度。
- **AI 录音笔页**：点击「AI 录音笔」使用「开始」「暂停 / 继续」「停止」进行长录音，停止后自动上报识别（单次上传上限 5 MiB）。

也可直接运行以下设备命令：

```text
recognize config
recognize audio state
recognize audio submit --file "sample.wav"
recognize audio submit --scheme meeting_01 --file "meeting.ogg"
recognize task <任务号>
recognize start
recognize pause
recognize resume
recognize stop
recognize cancel
recognize "sample.wav"
recognize pcm 16000 1 "sample.pcm"
recognize audio <任务号>
```

WAV 按文件头识别，裸 PCM 默认按 S16LE、16 kHz、单声道上传，具体时长和大小以设备配置为准。Windows 外设模式可用 `recognize record` 录制约十秒。重复上传会创建新任务。下载的识别语音保存在 `received/<device_id>/recognition/`，可用 `--down-media-dir` 更改接收目录。[设备音频识别](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-recognition.md)

### AI 识图

先在管理后台配置 AI 识图的视觉模型 Key 与私有对象存储并启用识图方案，再在设备页开启 AI 识别并选择至少一个 AI 识图方案（默认预置「通用看图（默认）」）。

- **桌面窗口**：点击右侧「AI 识图」（或设备菜单中的「AI 识图」），可选择识图方案并输入可选提问，点击「拍照识图」从当前摄像头或测试视频文件采集一帧压缩为合规 JPEG 后提交；也可点击「选图识图」上传本地图片。受理后自动显示任务号并等待/轮询异步结果，展示摘要（`summary`）、口语播报（`speech_text`）、标签与安全警告（`alarm`）。
- **设备命令 / 终端模式**：

```text
recognize image-state
recognize image
recognize image --scheme image-general --question "画面里有什么？" --trigger manual
recognize image --file "photo.jpg" --question "这是什么物品？"
recognize snap "帮我看看桌面上有什么"
recognize task <任务号>
```

`--trigger` 支持 `manual`（默认）、`voice`、`scheduled`、`motion`。上传前通过 `POST /v1/recognition/device/negotiate` 获取方案清单与图片上传限制，自动按单图字节和像素边界缩放压缩并剥离 EXIF，提交后同时监听 MQTT `recognition_result` 与轮询 `GET /v1/recognition/requests/<任务号>`（默认等待 200 秒，超时后可用 `recognize task <任务号>` 补查）。

- **临时预览图**：桌面预览缩略图仅保存在进程临时目录中，退出模拟器时自动删除，不会长期留存在 `received/` 目录。
- **摄像头占用**：硬件摄像头拍照时短暂占用识别会话并在上传前立即释放；通话、来电或 AI 录音进行中请结束后再拍照识图。
- **安全边界**：AI 识图与安全警告仅供参考，不能替代烟雾报警器等专业安防设备。当前仅 Python 模拟器实现 AI 识别，`device-sim-c` 暂不包含识别能力。完整协议见 [AI 识图接入](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-recognition.md#场景三ai-识图image_batch_llm)。

## 故障排查

| 现象 | 检查 |
|---|---|
| Windows 或 macOS 阻止打开桌面包 | 见[系统阻止打开时怎么办](../README.md#系统阻止打开时怎么办) |
| Qt 界面组件缺失 | 在启动模拟器的虚拟环境执行 `python -m pip install -r requirements.txt` |
| `No module named pip3` | 使用目标虚拟环境的 Python 执行 `python -m pip install -r requirements.txt` |
| macOS 无法打开摄像头 | 检查相机权限、`--camera-index` 和 `ffmpeg -version`。退出其他正在使用相机的应用后再启动 |
| Ubuntu 或 WSL 提示无法初始化 Qt 图形界面或加载 `xcb` | 模拟器会自动回退到命令行模式继续运行。如需打开桌面窗口，安装[快速开始](../README.md#ubuntu-x64--wsl)中的桌面 Qt 系统库；仅使用终端时可直接加 `--headless` |
| WSL 没有窗口 | 图形显示不可用时从终端操作。启用 WSLg 或配置图形显示后重启可打开窗口 |
| 设备离线或浏览器未出画面 | 确认模拟器显示「在线」且未占用其他会话。打开「设备日志」，按同一连接的 `hconn` 查看视频订阅和首个关键帧发送记录 |
| 微信端画面方向与配置不符 | 核对启动日志里的 `voip.camera_rotation`，刷新手机小程序的设备列表，再发起新通话 |
| 微信接通后单边黑屏 | 模拟器显示「微信下行首帧已解码」表示收到手机画面。上行发送成功表示本地 SDK 接受了帧。手机仍无画面时，需按房间号查媒体桥收帧和转发 |

## 设备数据目录

| 运行方式 | 默认数据目录 |
|---|---|
| 从源码运行 | 仓库内的 `device-sim-py/` |
| Windows 桌面包 | `%LOCALAPPDATA%\XiaoTai-Sim` |
| macOS 桌面包 | `~/Library/Application Support/XiaoTai-Sim` |

凭证默认保存在该目录下的 `device_creds.json`，可用 `--creds-file` 指定其他位置。接收的媒体默认写入 `received/<device_id>/`。

模拟器在设备凭证同目录的 `voip_rooms.sqlite3` 记录已见的微信房间，重启后仍能拒绝迟到来电。每个不同的服务地址、设备、微信应用和房间组合保留一条记录，重复投递不会增加行数。微信通话正常挂断或访客通话撤销后，模拟器在对应房间的等待和媒体均已结束时提交确认。收到服务端重发的撤销通知时，会重新尝试确认。协议见[微信 VoIP 取消和挂断](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-voip.md#对方取消挂断)。

## 二次开发

- `device_sim_main.py` 运行设备后台。`desktop_ui.py` 将后台消息和操作接入 `desktop_qml/` 的 Qt Quick 界面。`device_rtc_runtime.py` 集成设备业务，`tirtc_runtime.py` 管理 SDK 生命周期，`session_arbiter.py` 和 `session_coordinator.py` 管理会话切换。
- 修改 Python 代码后，在本目录运行 `python -m unittest discover -p 'test_*.py'`。硬件外设与线上通话需另做实机验证。
- 设备协议、字段含义与错误码以服务端文档为准。[HTTP / MQTT API](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/api-reference.md) · [设备接入](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-integration.md) · [会话模型](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-session-model.md) · [会话仲裁](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-session-arbiter.md)
- 各场景的接入说明见服务端文档。[H5 实时查看](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-h5-live.md) · [AI 对讲](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-ai.md) · [微信 VoIP](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-voip.md) · [设备互呼](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-call.md) · [多人对讲](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-room.md)

### 打包桌面程序

在目标系统上使用原生 64 位 Python 打包。最低版本为 3.11，下文使用与 GitHub Actions 一致的 3.12。从完整的仓库根目录执行命令，保留仓库内的 `sdk/`、`assets/` 和 `licenses/`。首次构建需要联网下载 Python 依赖和对应平台的构建依赖。

`requirements-desktop-build.txt` 安装模拟器的 Python 依赖和 PyInstaller。本地与 GitHub Actions 使用同一份清单。

#### Windows x64

在 PowerShell 安装 Git 和 x64 版 Python 3.12。已安装时可跳过对应命令。

```powershell
winget install -e --id Git.Git
winget install -e --id Python.Python.3.12 --architecture x64
```

重新打开 PowerShell，在仓库根目录安装 Python 依赖并打包。

```powershell
py -3.12 -m venv .venv-desktop-build
if ($LASTEXITCODE -ne 0) { throw "Could not create the Python 3.12 build environment." }
.\.venv-desktop-build\Scripts\python.exe -m pip install -r device-sim-py/requirements-desktop-build.txt
if ($LASTEXITCODE -eq 0) { .\.venv-desktop-build\Scripts\python.exe scripts/package-desktop.py }
```

脚本使用 Windows 自带的 `tar.exe` 解包，并自动下载、核验和缓存 MSYS2 的 SpeexDSP 预编译库。已用 vcpkg 安装 `speexdsp:x64-windows` 时，可设置 `$env:VCPKG_ROOT` 指向 vcpkg 根目录，脚本会优先使用该版本。Opus 随 Python 依赖安装。 [MSYS2 SpeexDSP 包](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-speexdsp)

#### macOS（Apple 芯片）

1. 在原生 arm64 终端运行 `uname -m`，确认输出为 `arm64`。
2. 运行 `xcode-select -p`。如果提示未安装开发工具，执行 `xcode-select --install` 并完成系统安装。打包 FFmpeg 会用到其中的 Git、Clang 和 Make。
3. 安装 Apple 芯片版 Homebrew，并按安装程序提示把 `brew` 加入 `PATH`。默认安装位置为 `/opt/homebrew`。 [Homebrew 官方安装指南](https://docs.brew.sh/Installation)
4. 在仓库根目录安装 Python、音频库和打包依赖，再运行脚本。

```bash
brew install python@3.12 speexdsp opus &&
  "$(brew --prefix python@3.12)/bin/python3.12" -m venv .venv-macos-build &&
  ./.venv-macos-build/bin/python -m pip install -r device-sim-py/requirements-desktop-build.txt &&
  ./.venv-macos-build/bin/python scripts/package-desktop.py
```

脚本从 GitHub 获取并编译随包分发的 FFmpeg 8.0.2。归档和签名检查使用系统自带的 `ditto` 和 `codesign`。

检查解压后的成品用 `python scripts/package-desktop.py --verify-macos-app "/路径/XiaoTai-Sim.app"`。该命令校验签名、相机和麦克风 entitlement、局域网及音视频权限说明，以及 FFmpeg 的相机权限。macOS 仍会向用户请求授权。

| 打包报错 | 排查 |
|---|---|
| 找不到 `brew`，或终端调用的是 Intel 版 Homebrew | 运行 `command -v brew` 和 `brew --prefix` 检查当前 Homebrew。使用默认安装路径时，可运行 `eval "$(/opt/homebrew/bin/brew shellenv)"` 更新当前终端的环境。 |
| 提示安装 SpeexDSP 或 Opus | 运行 `brew list --versions speexdsp opus` 查看已安装的公式，再运行 `brew install speexdsp opus` 补齐。 |
| 提示缺少动态库或许可证 | 检查错误列出的目录，以及 `brew --prefix speexdsp` 或 `brew --prefix opus` 的输出。确认使用 Apple 芯片版 Homebrew 后，可用 `brew reinstall speexdsp` 或 `brew reinstall opus` 修复对应安装。 |

#### 打包产物

脚本通过包内启动检查后，把 ZIP 和 SHA-256 校验文件写入 `dist/`。可在打包命令后加 `--output-dir <目录>` 更改输出位置。ZIP 根目录的 `VERSION.txt` 记录模拟器版本、目标平台和源码提交。打开方式见[下载并运行桌面版](../README.md#下载并运行桌面版)。

也可以在 GitHub Actions 手动运行 **Desktop packages**，一次构建两个平台。发布时选择 `main`，填写与模拟器版本一致的 `release_tag`，并可填写 `release_notes`。GitHub Actions 校验两个平台的包和校验值后发布 Release。macOS 包同时附上 FFmpeg 源码和构建说明。[打包工作流](../.github/workflows/desktop-packages.yaml) · [正式发布包](https://github.com/tangeai/xiaotai-sim/releases)

Release 发布后，**Sync desktop release to OSS** 校验最新 Release 的两个 ZIP，并在 OSS 上覆盖同名对象，供网站继续使用原下载链接。配置保存在仅允许 `main` 部署的 GitHub Environment `desktop-oss` 中。使用 `OSS_BUCKET`、`OSS_REGION` 和 `OSS_PREFIX` 指定目标，通过 Secrets `OSS_ACCESS_KEY_ID` 和 `OSS_ACCESS_KEY_SECRET` 提供可覆盖这两个公开对象的 RAM 凭证。需要重新同步时，在 `main` 手动运行该工作流。[OSS 同步工作流](../.github/workflows/sync-desktop-oss.yaml)
