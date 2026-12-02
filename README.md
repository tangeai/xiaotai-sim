# 探鸽小钛 · 设备模拟器

把电脑当作一台小钛音视频设备：在终端启动模拟器，用六位验证码绑定设备，就能在浏览器里看到它发送的测试画面、听到声音。仓库自带测试素材和 TiRTC SDK。首次体验只需要一台电脑和一个可接收邮件的邮箱。

[打开小钛设备页](https://xiaotai.chat/devices) · [观看模拟器操作演示](https://github.com/user-attachments/assets/80ee6d4c-35dc-4425-813f-476e63ab1b40) · [Python 模拟器指南](device-sim-py/README.md) · [Linux C 开发指南](device-sim-c/README.md)

![Windows 上的小钛模拟器与实时音视频体验](device-sim-py/images/win-stream.jpg)

## 第一次体验：从终端到浏览器

以下命令适用于 Ubuntu x86_64，使用 CPython **3.10–3.14**。Windows 10/11 x64 和 Apple Silicon Mac 的启动命令见 [Python 模拟器指南](device-sim-py/README.md)。

```bash
sudo apt update
sudo apt install -y git python3 python3-venv
git clone https://github.com/tangeai/xiaotai-sim.git
cd xiaotai-sim/device-sim-py
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python device_sim_main.py
```

1. 保持模拟器运行，找到终端显示的六位绑定码。绑定码过期时，重启模拟器获取新码。
2. 用邮箱登录[小钛设备页](https://xiaotai.chat/devices)，点击“添加设备”，输入绑定码。模拟器会保存凭证，供下次启动使用。
3. 在设备列表打开刚绑定的设备，确认浏览器能播放测试视频和音频。默认媒体来自仓库文件。要在 Windows 上传摄像头画面、使用麦克风和扬声器，按 [Windows 外设说明](device-sim-py/README.md)启动。

## 接下来可以做什么

| 目标 | 从哪里开始 |
|---|---|
| 在电脑上体验 AI 语音对话、微信 VoIP、设备互呼或多人对讲 | [Python 模拟器的验证场景](device-sim-py/README.md#按验证场景使用)列出各场景的前置条件和终端操作。 |
| 把音视频接入自己的 Linux 设备 | 先用 [Linux C 参考实现](device-sim-c/README.md)编译并发送文件媒体，再通过 `DeviceAdapterV1` 接入摄像头、麦克风、扬声器和设备身份存储。[设备移植指南](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-porting.md)列出了真机验收项目。 |
| 在开发板上体验小钛 | 按实物型号到 [xiaotai 固件仓库](https://github.com/tangeai/xiaotai)选择板卡和烧录指南。想先看实机效果，可[观看小钛开发板演示](https://www.bilibili.com/video/BV1JpsP63EhY/)。 |
| 自建设备服务或实现自己的协议客户端 | [xiaotai-server 部署指南](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/deployment.md)说明如何部署服务。[设备上线指南](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-integration.md)和 [HTTP API](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/api-reference.md)定义绑定、鉴权和信令契约。 |

## 开发与验证

默认音视频和 CA 证书在 [assets/](assets/)，素材工具在 [scripts/](scripts/)。平台库与头文件在 [sdk/](sdk/)，调用 TiRTC 时以对应平台和版本的头文件为准。

| 实现 | 本地检查 |
|---|---|
| Python | 在 `device-sim-py/` 使用安装依赖的 Python 执行 `python -m unittest discover -p 'test_*.py'`。 |
| Linux C | 在 `device-sim-c/` 执行 `make WERROR=1 test`。修改适配接口时，再执行 `make WERROR=1 framework adapter-template-check`。 |

## 许可

源码采用 [MIT License](LICENSE)。TiRTC SDK 和其他第三方组件的许可见[第三方声明](THIRD_PARTY_NOTICES.md)。
