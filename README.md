# 探鸽小钛 · Python 设备模拟器

图形显示可用时，启动 Python 模拟器会打开小钛设备的桌面窗口。可以在窗口内查看绑定码、发起 AI 对话、接听来电和查看设备消息。绑定后，在浏览器打开小钛设备页即可查看实时画面、收听声音。仓库自带 TiRTC SDK 和测试音视频，无需开发板。

[打开小钛设备页](https://xiaotai.chat/devices) · [观看模拟器操作演示](https://github.com/user-attachments/assets/80ee6d4c-35dc-4425-813f-476e63ab1b40) · [Python 模拟器指南](device-sim-py/README.md)

![小钛设备模拟器桌面窗口](device-sim-py/images/desktop-ui.png)

## 启动模拟器

准备 CPython 3.10–3.14，进入 `device-sim-py/`，在已激活的虚拟环境中安装依赖并启动。Windows x64 和 Apple Silicon Mac 默认使用本机摄像头、麦克风和扬声器。首次启动时请允许系统访问相机和麦克风。[各平台安装步骤](device-sim-py/README.md#快速开始)

```bash
python -m pip install -r requirements.txt
python device_sim_main.py
```

在 Ubuntu x86_64 或 WSL 中，同一条命令默认使用仓库里的模拟音视频文件。图形显示可用时会打开桌面窗口。没有图形显示时，模拟器在终端运行。在 Windows 或 macOS 上可加 `--file-media` 使用测试素材。

```bash
python device_sim_main.py --file-media
```

## 绑定设备并查看实时画面

1. 保持模拟器运行，找到设备屏幕上的六位绑定码。绑定码过期时，重启模拟器获取新码。
2. 在窗口点击「打开设备页」，用邮箱登录，再点击「添加设备」并输入绑定码。模拟器会保存凭证，供下次启动使用。
3. 在设备列表打开刚绑定的设备，确认浏览器能播放所选来源的视频和音频。
4. 多人同时查看时，每位有设备查看权限的用户用自己的浏览器打开同一台设备即可。一台模拟器最多支持 4 个观看连接，摄像头和文件模式均可使用。任一观看端退出后，其他人可以继续观看，空出的名额可供新观看端加入。

在终端运行时，从日志读取六位绑定码，在宿主机浏览器打开小钛设备页完成绑定。[小钛设备页](https://xiaotai.chat/devices)

## 更多用法

- 在设备窗口点屏幕可开始 AI 对话。收到来电时，使用旁边的「接听」或「拒接」按钮。
- 体验 AI 语音对话、微信 VoIP、设备互呼或多人对讲，请按[场景指南](device-sim-py/README.md#按验证场景使用)准备账号或通话对象。在窗口的「设备命令」中输入 `help` 可以查看命令。

## 许可

源码采用 [MIT License](LICENSE)。TiRTC SDK 和其他第三方组件的许可见[第三方声明](THIRD_PARTY_NOTICES.md)。
