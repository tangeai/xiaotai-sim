# 探鸽小钛 · Python 设备模拟器

图形显示可用时，启动 Python 模拟器会打开小钛设备的桌面窗口。可以在窗口内查看绑定码、发起 AI 对话、接听来电和查看设备消息。绑定后，在浏览器打开小钛设备页即可查看实时画面、收听声音。仓库自带 TiRTC SDK 和测试音视频，无需开发板。

[打开小钛设备页](https://xiaotai.chat/devices) · [观看模拟器操作演示](https://github.com/user-attachments/assets/80ee6d4c-35dc-4425-813f-476e63ab1b40) · [Python 模拟器指南](device-sim-py/README.md)

![小钛设备模拟器桌面窗口](device-sim-py/images/desktop-ui.png)

## 快速开始

选一个平台，从准备存放仓库的目录运行对应命令。仓库已包含 TiRTC SDK 和示例音视频。

### Windows（PowerShell）

```powershell
winget install -e --id Python.Python.3.14
winget install -e --id Git.Git
```

安装完成后重新打开 PowerShell，从准备存放项目的目录执行：

```powershell
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim\device-sim-py
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if ($LASTEXITCODE -eq 0) { .\.venv\Scripts\python.exe device_sim_main.py }
```

### Ubuntu / WSL

```bash
sudo apt update
sudo apt install -y git python3 python3-venv python3-tk
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim/device-sim-py
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt &&
  ./.venv/bin/python device_sim_main.py
```

### macOS（Apple 芯片）

先安装 Homebrew。以下命令安装 Python 3.14、窗口所需的 Tk 和摄像头所需的 FFmpeg。[Homebrew 安装](https://brew.sh/)

```bash
brew install python@3.14
brew install python-tk@3.14 git ffmpeg
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim/device-sim-py
"$(brew --prefix python@3.14)/bin/python3.14" -m venv .venv-macos
./.venv-macos/bin/python -c 'import sys, tkinter; print(sys.executable, sys.version.split()[0], tkinter.TkVersion)'
./.venv-macos/bin/python -m pip install -r requirements.txt &&
  ./.venv-macos/bin/python device_sim_main.py
```

Windows 和 macOS 默认使用本机摄像头、麦克风和扬声器。首次启动时请允许相机和麦克风权限。想用测试素材时，在启动命令末尾加上 `--file-media`。

Ubuntu 和 WSL 默认使用模拟音视频。图形显示可用时会打开窗口，否则在终端运行。

## 绑定设备并查看实时画面

1. 保持模拟器运行，找到设备屏幕上的六位绑定码。绑定码过期时，重启模拟器获取新码。
2. 在窗口点击「打开设备页」，用邮箱登录，再点击「添加设备」并输入绑定码。模拟器会保存凭证，供下次启动使用。
3. 在设备列表打开刚绑定的设备，确认浏览器能播放所选来源的视频和音频。

有查看权限的用户可同时打开同一设备，最多 4 个观看连接。

在终端运行时，从日志读取六位绑定码，在宿主机浏览器打开小钛设备页完成绑定。[小钛设备页](https://xiaotai.chat/devices)

## 更多用法

- 在设备窗口点屏幕可开始 AI 对话。收到来电时，使用旁边的「接听」或「拒接」按钮。
- 体验 AI 语音对话、微信 VoIP、设备互呼或多人对讲，请按[场景指南](device-sim-py/README.md#按验证场景使用)准备账号或通话对象。在窗口的「设备命令」中输入 `help` 可以查看命令。

## 许可

源码采用 [MIT License](LICENSE)。TiRTC SDK 和其他第三方组件的许可见[第三方声明](THIRD_PARTY_NOTICES.md)。
