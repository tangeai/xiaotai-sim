# Python 桌面设备模拟器

用桌面窗口操作一台模拟的小钛设备。Windows 和 macOS 可使用电脑摄像头、麦克风和扬声器。Ubuntu 和 WSL 使用测试音视频文件。

模拟器启动时读取系统显示语言。中文系统显示简体中文，其他语言显示英文。更改系统语言后，关闭窗口并重新启动模拟器。

首次绑定或平台解绑后，左侧设备屏幕显示六位验证码和有效期。在小钛设备页选择「添加设备」并输入验证码。验证码过期后自动刷新，设备重新上线后返回首页。

[首次安装与绑定](../README.md#快速开始) · [媒体配置](#媒体配置) · [场景操作](#按验证场景使用) · [故障排查](#故障排查)

## 媒体配置

以下命令在 `device-sim-py/` 目录用已安装依赖的虚拟环境执行。完整参数见 `python device_sim_main.py --help`。

### 电脑外设

Windows x64 和 Apple Silicon Mac 默认启用摄像头、麦克风和扬声器。请给启动模拟器的应用授予相机和麦克风权限。Windows 使用 OpenCV 采集视频，macOS 需要路径中可用的 FFmpeg，由它通过 AVFoundation 采集。声卡使用 `sounddevice`。

```text
python device_sim_main.py --list-audio-devices
python device_sim_main.py --mic-device 1 --speaker-device 3 --camera-index 0
```

设备编号以本机列表为准，摄像头编号默认是 `0`。`--with-mic` 或 `--with-camera` 可单独开启一类外设，另一类继续使用文件。通用硬件音频的上下行必须采用同一 A-law 格式，支持 `alaw_8khz` 和 `alaw_16khz`。

Windows 和 macOS 的电脑外设模式可以用 SpeexDSP 做声学回声消除（AEC）。桌面包内置该库。从源码运行时，Apple 芯片 Mac 执行 `brew install speexdsp`，Windows 使用 vcpkg 安装 `speexdsp:x64-windows` 后，将 `XIAOTAI_SPEEXDSP_LIBRARY` 设为 `libspeexdsp.dll` 的完整路径。音频会话中看到「SpeexDSP AEC 已启用」表示加载成功。

| 摄像头使用场景 | 上行视频 |
|---|---|
| H5 实时查看、设备互呼 | H.264 Annex-B，1280×720，15 fps，编码目标 2 Mbit/s |
| 微信 VoIP | 默认 H.264 Annex-B Baseline，可切换为 MJPEG，320×240、15 fps，H.264 编码目标 200 kbit/s |

微信视频通话默认用 H.264 上行，与通用上行素材的编码无关。在右侧媒体设置的「微信上行编码」选择 MJPEG 或切回 H.264，再点「保存并重启」。桌面客户端会记住选择。来电、通话或对讲期间，先结束当前会话再保存。H.264 上行使用 320×240、单切片 Baseline 编码，文件素材从完整画面重新编码。选择 MJPEG 时，其他编码的素材也会实时转码。终端模式可用 `--voip-up-video-format h264` 或 `--voip-up-video-format mjpeg`。

### 文件模式

Linux 默认进入文件模式。Windows 和 macOS 加 `--file-media` 切换。窗口中可用「选择音频」「选择视频」更换素材并重启。也可以在启动时指定文件和编码。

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

音频格式及采样率的完整参数见 `--help`。通用下行音频还用于微信 VoIP 能力上报，支持 A-law、AMR、Opus。需要额外素材时，安装 FFmpeg 和 espeak-ng，再从仓库根目录执行 `bash scripts/gen_assets.sh`。

### 微信画面方向

| 环境变量 | 默认值 | 用途 |
|---|---:|---|
| `VOIP_CAMERA_ROTATION` | `270` | 微信端呈现设备上行画面时的顺时针角度，随能力上报，适用于双方发起的通话 |
| `VOIP_PREVIEW_ROTATION` | `90` | 模拟器窗口呈现手机画面时的顺时针角度 |
| `VOIP_UPLINK_PIXEL_ROTATION` | `0` | 摄像头画面在编码前的顺时针旋转角度，例如用于校正不同安装方向。使用此项校正时可将上报角度设为 `0`，避免重复旋转 |
| `VOIP_ASPECT_RATIO` | 4:3 | 上报画面宽高比，可用大于 0 的数字覆盖 |
| `VOIP_OBJECT_FIT` | `contain` | 微信端按原比例完整显示，`fill` 可填满显示区域 |
| `VOIP_DOWN_VIDEO_ROTATION` | `0` | 微信下行编码方向。`0` 省略该字段，`1` 请求正向画面，`2` 保留旋转画面 |

角度项支持 `0/90/180/270`。修改环境变量后重启模拟器，确认能力上报成功，再刷新手机小程序的设备列表并重新拨号。实时查看的显示方向通过独立的 `STREAM_CAMERA_ROTATION` 调整。下行分辨率和屏幕参数见[微信 VoIP 媒体能力](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-voip.md#1-上报媒体能力)。

### AI 对讲音频

AI 对讲默认上行是 8 kHz、单声道 G.711 A-law，下行是 16 kHz、单声道 Opus。未指定 AI 上行格式时沿用通用上行格式。用 `--ai-up-audio-format` 和 `--ai-down-audio-format` 分别调整。支持 8/16 kHz 的 A-law、PCM 和 AMR，以及 16 kHz Opus。文件模式更换上行格式时，用 `--ai-up-audio-file` 指定匹配素材。

电脑外设模式使用 AMR 或 Opus 时需要相应的原生库。Windows 和 macOS 桌面包内置 Opus。Windows 从源码运行时由 Python 依赖安装 Opus，Apple 芯片 Mac 执行 `brew install opus`。使用其他安装目录时，设置 `AI_CODEC_LIBRARY_DIR` 指向动态库所在目录。

## 按验证场景使用

窗口显示「在线」后开始操作。「设备命令」和无图形环境的终端共用同一组命令。输入 `help` 后，在「设备日志」查看完整命令列表。

命令名称以固件串口命令文档为准。可以直接输入应用命令，也可以使用 BK7258 的 `ap_cmd <应用命令>` 写法。输入 `wifi-change` 等仅固件实现的命令时，模拟器会提示不支持。使用 `restart` 或窗口的「重新启动」按钮重启模拟设备。[固件串口命令](https://github.com/tangeai/xiaotai/blob/main/docs/development/SERIAL_COMMANDS.md)

使用 `ep-set <地址>` 保存服务发现地址并重启模拟设备。关闭并重新打开客户端后，仍使用已保存的地址。用 `ep-show` 查询覆盖项，或用 `ep-reset` 清除覆盖项并重启，恢复启动参数 `--endpoint`、环境变量 `SERVICES_BASE_URL` 或内置默认值。桌面窗口离线时也可输入这三个命令。终端模式若因地址错误无法启动，可删除设备数据目录内的 `service_endpoint.txt` 后重新启动。

联调时用 `tirtc-set <device_id> <device_secret> [client_id]` 保存凭证并重启，用 `tirtc-clear` 清除本机凭证并重新进入绑定。模拟设备的 MAC 默认为 `AA:BB:CC:DD:EE:FF`，可通过 `--mac` 或 `DEVICE_MAC` 设置。省略 `client_id` 时，模拟器使用该 MAC 作为 TiRTC 客户端 ID。

使用 `log-level` 查看当前日志级别，或用 `log-level app <0..4>` 和 `log-level tirtc <0..17>` 分别调整业务模块和 TiRTC SDK 的日志级别。调整在本次运行期间有效。

桌面窗口始终显示「设备日志」。点击「打开完整日志」可查看本次打开客户端以来的日志，包括后台进程多次重启前后的输出。日志保存在设备数据目录的 `logs/` 下。

| 场景 | 操作 |
|---|---|
| H5 实时查看 | 在浏览器设备列表打开本机。最多 4 个观看连接，各自订阅音视频 |
| AI 语音对讲 | 点击设备屏幕或「AI 对话」。左侧屏幕底部显示当前的用户或 AI 字幕，最多两行。也可用 `ai-start` 和 `ai-stop` |
| 微信 VoIP | 打开「呼叫微信」，选择已授权联系人，再点「语音呼叫」或「视频呼叫」。列表为空时，用微信扫码登录小程序，选择这台设备并授权呼叫。也可用 `wechat-call "联系人名称"` |
| 设备互呼 | 在「呼叫设备」选择联系人，或输入 `device-call "联系人名称"` |
| 呼入和呼出 | 左侧屏幕显示待接听画面，并通过本机扬声器播放 xiaotai 对应铃声。来电可点「接听」或「拒接」，呼出等待时可点「取消呼叫」。接通后可用 `call-hangup` |
| 多人对讲 | 在「多人对讲」创建房间，记下页面显示的六位房间号供其他设备加入。设备已有房间时，先点「退出房间」。加入后按住「按住说话」发言，或用 `room-status` 查询状态 |

AI、微信 VoIP、设备互呼和多人对讲占用同一套会话资源。前台业务开始后会暂停实时查看，恢复空闲后可从浏览器继续查看。

### AI 音频识别

先在设备页为该设备开启 AI 识别并选择已发布的识别类型，再运行以下设备命令。

```text
recognize config
recognize "sample.wav"
recognize pcm 16000 1 "sample.pcm"
recognize status <任务号>
recognize audio <任务号>
```

WAV 按文件头识别，裸 PCM 默认按 S16LE、16 kHz、单声道上传，具体时长和大小以设备配置为准。Windows 外设模式可用 `recognize record` 录制约十秒。重复上传会创建新任务。下载的识别语音保存在 `received/<device_id>/recognition/`，可用 `--down-media-dir` 更改接收目录。[设备音频识别](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-recognition.md)

## 故障排查

| 现象 | 检查 |
|---|---|
| macOS 提示无法验证桌面包的开发者 | 见[首次打开 macOS 桌面包](#首次打开-macos-桌面包) |
| Qt 界面组件缺失 | 在启动模拟器的虚拟环境执行 `python -m pip install -r requirements.txt` |
| `No module named pip3` | 使用目标虚拟环境的 Python 执行 `python -m pip install -r requirements.txt` |
| macOS 无法打开摄像头 | 检查相机权限、`--camera-index` 和 `ffmpeg -version`。退出其他正在使用相机的应用后再启动 |
| Ubuntu 或 WSL 提示无法加载 `xcb` | 安装[快速开始](../README.md#ubuntu-x64--wsl)列出的系统库。仅使用终端时加 `--headless` |
| WSL 没有窗口 | 图形显示不可用时从终端操作。启用 WSLg 或配置图形显示后重启可打开窗口 |
| 设备离线或浏览器未出画面 | 确认模拟器显示「在线」且未占用其他会话。打开「设备日志」，按同一连接的 `hconn` 查看视频订阅和首个关键帧发送记录 |
| 微信端画面方向与配置不符 | 核对启动日志里的 `voip.camera_rotation`，刷新手机小程序的设备列表，再发起新通话 |
| 微信接通后单边黑屏 | 模拟器显示「微信下行首帧已解码」表示收到手机画面。上行发送成功表示本地 SDK 接受了帧。手机仍无画面时，需按房间号查媒体桥收帧和转发 |

## 二次开发

- 设备凭证默认保存在 `device-sim-py/device_creds.json`，也可用 `--creds-file` 指定。接收媒体默认写入 `received/<device_id>/`。
- `device_sim_main.py` 运行设备后台。`desktop_ui.py` 将后台消息和操作接入 `desktop_qml/` 的 Qt Quick 界面。`device_rtc_runtime.py` 集成设备业务，`tirtc_runtime.py` 管理 SDK 生命周期，`session_arbiter.py` 和 `session_coordinator.py` 管理会话切换。
- 修改 Python 代码后，在本目录运行 `python -m unittest discover -p 'test_*.py'`。硬件外设与线上通话需另做实机验证。
- 设备协议、字段含义与错误码以服务端文档为准。[HTTP / MQTT API](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/api-reference.md) · [设备接入](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-integration.md) · [会话模型](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-session-model.md) · [会话仲裁](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-session-arbiter.md)
- 各场景的接入说明见服务端文档。[H5 实时查看](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-h5-live.md) · [AI 对讲](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-ai.md) · [微信 VoIP](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-voip.md) · [设备互呼](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-call.md) · [多人对讲](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-room.md)

### 打包桌面程序

在目标系统上用原生 Python 3.12 打包。从仓库根目录运行对应命令。

**Windows x64（PowerShell）**。先安装 x64 版 Python 3.12。脚本会下载、核验并缓存 MSYS2 的 SpeexDSP 预编译库。如果本机已通过 vcpkg 安装 `speexdsp:x64-windows`，脚本优先使用它，可通过 `VCPKG_ROOT` 指定 vcpkg 目录。[MSYS2 SpeexDSP 包](https://packages.msys2.org/packages/mingw-w64-ucrt-x86_64-speexdsp)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r device-sim-py/requirements-audio.txt pyinstaller==6.17.0
.\.venv\Scripts\python.exe scripts/package-desktop.py
```

**macOS（Apple 芯片）**。先安装 Homebrew 和 Xcode Command Line Tools，后者可用 `xcode-select --install` 安装。脚本会获取并编译随包分发的 FFmpeg。

```bash
brew install python@3.12 speexdsp opus
python3.12 -m venv .venv-macos-build
./.venv-macos-build/bin/python -m pip install -r device-sim-py/requirements-audio.txt pyinstaller==6.17.0 &&
  ./.venv-macos-build/bin/python scripts/package-desktop.py
```

脚本通过包内启动检查后，把 ZIP 和 SHA-256 校验文件写入 `dist/`。完整解压 ZIP 后，Windows 打开 `XiaoTai-Sim.exe` 并保留同目录的配套文件，macOS 打开 `XiaoTai-Sim.app`。

也可以在 GitHub Actions 手动运行 **Desktop packages**，一次构建两个平台。发布时选择 `main`，填写与模拟器版本一致的 `release_tag`，并可填写 `release_notes`。GitHub Actions 校验两个平台的包和校验值后发布 Release。macOS 包同时附上 FFmpeg 源码和构建说明。[打包工作流](../.github/workflows/desktop-packages.yaml) · [正式发布包](https://github.com/tangeai/xiaotai-sim/releases)

#### 首次打开 macOS 桌面包

如果 macOS 提示无法验证开发者或无法检查 App，先确认 ZIP 来自本仓库的 Release。将 ZIP 和同名的 `.sha256` 文件放在同一目录，在该目录运行 `shasum -a 256 -c XiaoTai-Sim-macOS-arm64.zip.sha256`。显示 `OK` 后，可按以下步骤单独允许这个 App 运行。

1. 解压 ZIP，在访达中双击 `XiaoTai-Sim.app`。出现拦截提示后关闭提示。
2. 打开 **苹果菜单 → 系统设置 → 隐私与安全性**（部分版本显示「隐私与安全」）。向下滚动到「安全性」，在该 App 的提示旁点 **仍要打开**。
3. 按系统提示验证身份，再点 **打开**。以后可直接双击启动。

如果没看到「仍要打开」，先再次双击 App 触发提示，然后回到设置查看。[Apple 官方图文指引](https://support.apple.com/zh-cn/102445)
