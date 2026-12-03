# 探鸽小钛 · Python 设备模拟器

[中文](README.md) · [English](README.en.md)

用电脑模拟一台小钛设备。启动后可在桌面窗口操作设备，绑定后可在浏览器查看实时音视频。仓库自带 TiRTC SDK 和测试素材，无需开发板。

[打开小钛设备页](https://xiaotai.chat/devices) · [Python 模拟器指南](device-sim-py/README.md)

![小钛设备模拟器桌面窗口，左侧显示微信通话画面，右侧是设备控制](device-sim-py/images/desktop-wechat-call.png)

## 快速开始

从准备存放仓库的目录执行对应平台的命令。

### Windows x64（PowerShell）

```powershell
winget install -e --id Python.Python.3.14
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
brew install python@3.14
brew install git ffmpeg opus
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim/device-sim-py
"$(brew --prefix python@3.14)/bin/python3.14" -m venv .venv-macos
./.venv-macos/bin/python -m pip install -r requirements.txt &&
  ./.venv-macos/bin/python device_sim_main.py
```

### Ubuntu x64 / WSL

```bash
sudo apt update
sudo apt install -y git python3 python3-venv libgl1 libegl1 libxkbcommon-x11-0 \
  libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0 libxcb-xkb1
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim/device-sim-py
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt &&
  ./.venv/bin/python device_sim_main.py
```

Windows 和 macOS 默认使用本机外设。首次启动请允许访问相机和麦克风。想用测试素材时，在启动命令末尾加 `--file-media`。

Ubuntu 和 WSL 默认使用模拟音视频。图形显示可用时会打开 Qt 窗口，否则在终端运行。也可以加 `--headless` 直接从终端启动。

## 绑定设备并查看实时画面

1. 从模拟器窗口或终端日志读取六位绑定码。
2. 用邮箱登录小钛设备页，点击「添加设备」并输入绑定码。[打开小钛设备页](https://xiaotai.chat/devices)
3. 模拟器显示「在线」后，在浏览器的设备列表中打开该设备。最多支持 4 个观看连接。

绑定凭证会保存在本地，重启后可直接上线。桌面窗口会在绑定码过期后自动获取新码。终端模式超时后可重新启动。

## 更多用法

点击设备屏幕可开始 AI 对话。在窗口的「设备命令」或终端中输入 `help` 可查看全部命令。微信通话、设备互呼和多人对讲的配置见[场景指南](device-sim-py/README.md#按验证场景使用)。

## 许可

源码采用 [MIT License](LICENSE)。TiRTC SDK 和其他第三方组件的许可见[第三方声明](THIRD_PARTY_NOTICES.md)。
