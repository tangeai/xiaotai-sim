# 探鸽小钛 · Python 设备模拟器

[中文](README.md) · [English](README.en.md)

用电脑模拟一台小钛设备。启动后可在桌面窗口操作设备，绑定后可在浏览器查看实时音视频。仓库自带 TiRTC SDK 和测试素材，无需开发板。

[打开小钛设备页](https://xiaotai.chat/devices) · [Python 模拟器指南](device-sim-py/README.md) · [Linux C 参考实现](device-sim-c/README.md)

左侧是模拟设备屏幕，等待绑定时显示绑定码，视频通话时显示对方画面。右侧可发起通话、调整音量、发送设备命令和查看日志。

![小钛设备模拟器中文界面，左侧正在进行微信视频通话，右侧是设备控制和日志](device-sim-py/images/desktop-preview-zh.webp)

## 下载并运行桌面版

在 [GitHub Releases](https://github.com/tangeai/xiaotai-sim/releases/latest) 下载对应系统的 ZIP，完整解压后打开程序。

| 系统 | 下载文件 | 启动程序 |
|---|---|---|
| Windows x64 | `XiaoTai-Sim-Windows-x64.zip` | 双击 `XiaoTai-Sim.exe` |
| macOS（Apple 芯片） | `XiaoTai-Sim-macOS-arm64.zip` | 在访达双击 `XiaoTai-Sim.app` |

启动后，[绑定设备并查看实时画面](#绑定设备并查看实时画面)。如果系统拦截程序，见[首次启动故障排查](#系统阻止打开时怎么办)。

## 快速开始

从源码运行需要 Python 3.10–3.14。在准备存放仓库的目录执行对应平台的命令。

[打包 Windows / macOS 桌面 ZIP](device-sim-py/README.md#打包桌面程序) · [可选媒体依赖](device-sim-py/README.md#可选媒体依赖) · [编译 Linux C 参考实现](device-sim-c/README.md#编译与测试)

### Windows x64（PowerShell）

```powershell
winget install -e --id Python.Python.3.14 --architecture x64
winget install -e --id Git.Git
```

安装完成后重新打开 PowerShell，再执行以下命令。

```powershell
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim\device-sim-py
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if ($LASTEXITCODE -eq 0) { .\.venv\Scripts\python.exe device_sim_main.py }
```

### macOS（Apple 芯片）

先安装 Homebrew，再执行以下命令。[Homebrew 安装](https://brew.sh/)

```bash
brew install python@3.14 git ffmpeg opus
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim/device-sim-py
"$(brew --prefix python@3.14)/bin/python3.14" -m venv .venv-macos
./.venv-macos/bin/python -m pip install -r requirements.txt &&
  ./.venv-macos/bin/python device_sim_main.py
```

### Ubuntu x64 / WSL

**纯命令行 / SSH 无界面（推荐）**

无需安装 X11 / XCB / OpenGL 图形库，只需基础工具（可选 `ffmpeg` 用于自动转 WAV/MP4 与音频识别转码，`libopus0` 用于 AI 录音笔 Ogg/Opus 压缩）：

```bash
sudo apt update
sudo apt install -y git python3 python3-venv
sudo apt install -y ffmpeg libopus0   # 可选媒体依赖
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim/device-sim-py
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt &&
  ./.venv/bin/python device_sim_main.py --headless
```

**桌面 Qt 窗口 / Lua 应用**

如需打开桌面窗口或从源码编译运行 Lua 应用，在启动前补充安装 Qt 系统库与 `build-essential`，并去掉 `--headless`：

```bash
sudo apt install -y build-essential libgl1 libegl1 libxkbcommon-x11-0 \
  libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0 libxcb-xkb1
./.venv/bin/python device_sim_main.py
```

Windows 和 macOS 默认使用本机外设。首次启动请允许访问相机和麦克风。桌面版无法打开默认相机时会保留麦克风，并改用随包视频；命令行显式指定 `--with-camera` 时会报告初始化错误。想用测试素材时，在启动命令末尾加 `--file-media`。

Ubuntu 和 WSL 仅使用模拟音视频文件模式（不支持 `--with-mic` / `--with-camera` 等本机外设参数）。图形显示和 Qt 系统库均可用时会打开 Qt 窗口；即使不加 `--headless`，图形显示不可用或缺少 Qt 系统库时也会自动回退到命令行模式。

## 绑定设备并查看实时画面

1. 从模拟器窗口或终端日志读取六位绑定码。
2. 用邮箱登录小钛设备页，点击「添加设备」并输入绑定码。[打开小钛设备页](https://xiaotai.chat/devices)
3. 模拟器显示「在线」后，在浏览器的设备列表中打开该设备。最多支持 4 个观看连接。

绑定凭证会保存在本地，重启后可直接上线。桌面窗口会在绑定码过期后自动获取新码。终端模式超时后可重新启动。

## 系统阻止打开时怎么办

遇到以下首次启动提示时，从[同一条官方 Release](https://github.com/tangeai/xiaotai-sim/releases) 获取 ZIP 和对应的 `.sha256` 文件，再按对应平台的步骤校验和打开程序。

### Windows 提示「Windows 已保护你的电脑」

1. 在 ZIP 所在目录打开 PowerShell，运行 `Get-FileHash .\XiaoTai-Sim-Windows-x64.zip -Algorithm SHA256`，确认输出的 `Hash` 与 `.sha256` 文件中的哈希值一致。
2. 打开解压后的 `XiaoTai-Sim.exe`。如果 Microsoft Defender SmartScreen 提示应用无法识别，点 **更多信息 → 仍要运行**。[Microsoft SmartScreen 说明](https://learn.microsoft.com/zh-cn/windows/apps/package-and-deploy/smartscreen-reputation)

### macOS 提示无法验证「XiaoTai-Sim」

1. 将 ZIP 和校验文件放在同一目录，在终端进入该目录，运行 `shasum -a 256 -c XiaoTai-Sim-macOS-arm64.zip.sha256`，确认结果为 `OK`。
2. 在访达双击解压后的 `XiaoTai-Sim.app`，关闭拦截提示。
3. 打开 **苹果菜单 → 系统设置 → 隐私与安全**（部分版本显示「隐私与安全性」）。向下滚动到 **安全性**，在 `XiaoTai-Sim` 旁点 **仍要打开**。
4. 按提示验证身份，在确认窗口点 **仍要打开** 或 **打开**。

![macOS 中文系统设置的隐私与安全页面，红框标出 XiaoTai-Sim 旁的「仍要打开」按钮](device-sim-py/images/macos-open-anyway-zh.webp)

如果没有看到「仍要打开」，再次双击 App 触发提示，再回到系统设置查看。[Apple 官方指引](https://support.apple.com/zh-cn/102445)

## 更多用法

设备在线且空闲时，点击设备屏幕可开始 AI 对话。在窗口的「设备命令」或终端中输入 `help` 可查看全部命令。微信通话、设备互呼和多人对讲的配置见[场景指南](device-sim-py/README.md#按验证场景使用)。

## 许可

源码采用 [MIT License](LICENSE)。TiRTC SDK 和其他第三方组件的许可见[第三方声明](THIRD_PARTY_NOTICES.md)。
