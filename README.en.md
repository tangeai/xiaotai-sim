# XiaoTai Python Device Simulator

[中文](README.md) · [English](README.en.md)

Run a XiaoTai device on your computer. Use the desktop window to control the device, then link it to your account to watch and listen live in a browser. The repository includes the TiRTC SDK and sample media. No development board is required.

[Open the XiaoTai devices page](https://xiaotai.chat/devices) · [Python simulator guide (Chinese)](device-sim-py/README.md)

![XiaoTai desktop simulator showing a WeChat video call on the left and device controls on the right](device-sim-py/images/desktop-wechat-call.png)

## Quick start

Run the commands for your platform from the directory where you want to clone the repository.

### Windows x64 (PowerShell)

```powershell
winget install -e --id Python.Python.3.14
winget install -e --id Git.Git
```

After installation, reopen PowerShell and run the following commands.

```powershell
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim\device-sim-py
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if ($LASTEXITCODE -eq 0) { .\.venv\Scripts\python.exe device_sim_main.py }
```

### macOS (Apple silicon)

Install Homebrew first, then run the following commands. [Install Homebrew](https://brew.sh/)

```bash
brew install python@3.14
brew install git ffmpeg opus
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim/device-sim-py
"$(brew --prefix python@3.14)/bin/python3.14" -m venv .venv-macos
./.venv-macos/bin/python -m pip install -r requirements.txt &&
  ./.venv-macos/bin/python device_sim_main.py
```

### Ubuntu x64 / Windows Subsystem for Linux (WSL)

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

Windows and macOS use your computer's camera, microphone, and speakers by default. Grant camera and microphone access on first launch. To use the sample media, append `--file-media` to the launch command.

Ubuntu and WSL use sample media by default. The simulator opens a Qt window if a graphical display is available and runs in the terminal otherwise. Pass `--headless` to start in the terminal.

## Link the device and view live video

1. Read the six-digit pairing code from the simulator window or terminal log.
2. Sign in with your email address, select **添加设备** (Add device), and enter the code. [Open the XiaoTai devices page](https://xiaotai.chat/devices)
3. When the simulator shows **在线** (Online), open the device from the list in your browser. Up to four viewers can connect at once.

The simulator saves its credentials locally and uses them to reconnect after a restart. The desktop window refreshes an expired pairing code automatically. In terminal mode, restart after the pairing timeout.

## More ways to use the simulator

Click the device screen to start an AI conversation. Enter `help` in the **设备命令** (Device command) field or in the terminal to list the commands. For WeChat calls, device-to-device calls, and group talkback, see the [scenario guide (Chinese)](device-sim-py/README.md#按验证场景使用).

## License

The source code is available under the [MIT License](LICENSE). Licensing details for the TiRTC SDK and other components are in the [third-party notices](THIRD_PARTY_NOTICES.md).
