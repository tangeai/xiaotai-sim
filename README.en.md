# XiaoTai Python Device Simulator

[中文](README.md) · [English](README.en.md)

Run a XiaoTai device on your computer. Use the desktop window to control the device, then link it to your account to watch and listen live in a browser. The repository includes the TiRTC SDK and sample media. No development board is required.

[Open the XiaoTai devices page](https://xiaotai.chat/devices) · [Python simulator guide (Chinese)](device-sim-py/README.md) · [Linux C reference implementation (Chinese)](device-sim-c/README.md)

The simulated device screen on the left shows a code while waiting to pair and the other person's video during a video call. Use the controls on the right to make calls, adjust the volume, send device commands, and view logs.

![XiaoTai simulator in English, with a WeChat video call on the left and device controls and logs on the right](device-sim-py/images/desktop-preview-en.webp)

## Download and run the desktop app

Download the ZIP for your platform from [GitHub Releases](https://github.com/tangeai/xiaotai-sim/releases/latest), extract the entire archive, and open the app.

| Platform | Download | Open |
|---|---|---|
| Windows x64 | `XiaoTai-Sim-Windows-x64.zip` | Double-click `XiaoTai-Sim.exe` |
| macOS (Apple silicon) | `XiaoTai-Sim-macOS-arm64.zip` | Double-click `XiaoTai-Sim.app` in Finder |

Once the app opens, [link the device and view live video](#link-the-device-and-view-live-video). If your system blocks the app, see [first-launch troubleshooting](#what-to-do-if-your-system-blocks-the-app).

## Quick start

Running from source requires Python 3.10–3.14. Use the commands for your platform in the directory where you want to clone the repository.

[Build Windows and macOS desktop ZIPs](device-sim-py/README.md#打包桌面程序) · [Optional media dependencies](device-sim-py/README.md#可选媒体依赖) · [Build the Linux C reference implementation](device-sim-c/README.md#编译与测试) (Chinese)

### Windows x64 (PowerShell)

```powershell
winget install -e --id Python.Python.3.14 --architecture x64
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
brew install python@3.14 git ffmpeg opus
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim/device-sim-py
"$(brew --prefix python@3.14)/bin/python3.14" -m venv .venv-macos
./.venv-macos/bin/python -m pip install -r requirements.txt &&
  ./.venv-macos/bin/python device_sim_main.py
```

### Ubuntu x64 / Windows Subsystem for Linux (WSL)

**Terminal / headless SSH (recommended)**

No X11, XCB, or OpenGL libraries are needed (`ffmpeg` is optional for converting received media to WAV/MP4 and transcoding audio for recognition; `libopus0` is optional for Ogg/Opus compression in the AI voice recorder):

```bash
sudo apt update
sudo apt install -y git python3 python3-venv
sudo apt install -y ffmpeg libopus0   # Optional media dependencies
git clone https://github.com/tangeai/xiaotai-sim.git --depth 1
cd xiaotai-sim/device-sim-py
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt &&
  ./.venv/bin/python device_sim_main.py --headless
```

**Desktop Qt window / Lua apps**

To open the desktop Qt window or build and run Lua apps from source, install the Qt system libraries and `build-essential`, then start without `--headless`:

```bash
sudo apt install -y build-essential libgl1 libegl1 libxkbcommon-x11-0 \
  libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0 libxcb-xkb1
./.venv/bin/python device_sim_main.py
```

Windows and macOS use your computer's camera, microphone, and speakers by default. Grant camera and microphone access on first launch. To use the sample media, append `--file-media` to the launch command.

Ubuntu and WSL use sample media files only (local camera and microphone flags such as `--with-mic` and `--with-camera` are not supported). The simulator opens a Qt window when a graphical display and Qt system libraries are available; even without `--headless`, it automatically falls back to terminal mode if the display is unavailable or Qt system libraries are missing.

## Link the device and view live video

1. Read the six-digit pairing code from the simulator window or terminal log.
2. Sign in with your email address, select **添加设备** (Add device), and enter the code. [Open the XiaoTai devices page](https://xiaotai.chat/devices)
3. When the simulator shows **Online**, open the device from the list in your browser. Up to four viewers can connect at once.

The simulator saves its credentials locally and uses them to reconnect after a restart. The desktop window refreshes an expired pairing code automatically. In terminal mode, restart after the pairing timeout.

## What to do if your system blocks the app

If you see one of the first-launch warnings below, get the ZIP and its matching `.sha256` file from the [same official release](https://github.com/tangeai/xiaotai-sim/releases), then follow the steps for your platform to verify and open the app.

### Windows shows “Windows protected your PC”

1. Open PowerShell in the directory containing the ZIP and run `Get-FileHash .\XiaoTai-Sim-Windows-x64.zip -Algorithm SHA256`. Check that the reported `Hash` matches the value in the `.sha256` file.
2. Open the extracted `XiaoTai-Sim.exe`. If Microsoft Defender SmartScreen warns that the app is unrecognized, choose **More info → Run anyway**. [Microsoft SmartScreen documentation](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation)

### macOS says it can’t verify “XiaoTai-Sim”

1. Put the ZIP and its checksum file in the same directory. From that directory, run `shasum -a 256 -c XiaoTai-Sim-macOS-arm64.zip.sha256` in Terminal and check for `OK`.
2. In Finder, double-click the extracted `XiaoTai-Sim.app` and dismiss the warning.
3. Go to **Apple menu → System Settings → Privacy & Security**. Scroll down to **Security** and click **Open Anyway** next to `XiaoTai-Sim`.
4. Authenticate if prompted, then choose **Open Anyway** or **Open** in the confirmation dialog.

![macOS Privacy & Security settings in English, showing the Open Anyway button next to XiaoTai-Sim](device-sim-py/images/macos-open-anyway-en.webp)

If **Open Anyway** is missing, double-click the app again to trigger the warning, then return to System Settings. [Apple Support instructions](https://support.apple.com/en-us/102445)

## More ways to use the simulator

When the device is online and idle, click its screen to start an AI conversation. Enter `help` in the **Device command** field or in the terminal to list the commands. For WeChat calls, device-to-device calls, and group talkback, see the [scenario guide (Chinese)](device-sim-py/README.md#按验证场景使用).

## License

The source code is available under the [MIT License](LICENSE). Licensing details for the TiRTC SDK and other components are in the [third-party notices](THIRD_PARTY_NOTICES.md).
