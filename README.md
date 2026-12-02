# xiaotai-sim

探鸽小钛的设备端示例：不用开发板，在电脑上模拟一台 TiRTC 音视频设备，接入 [xiaotai-server](https://github.com/tangeai/xiaotai-server) 或官方体验平台 [xiaotai.chat](https://xiaotai.chat)。

| 目录 | 内容 | 适用场景 |
|---|---|---|
| [`device-sim-py/`](device-sim-py/README.md) | Python 设备模拟器，支持 Windows x64、Ubuntu x64、macOS Apple 芯片 | 没有硬件时体验实时音视频、AI 对讲、微信 VoIP、设备互呼和多人对讲 |
| [`device-sim-c/`](device-sim-c/README.md) | Linux C 参考实现，带 `DeviceAdapterV1` 产品适配层 | 在 Linux 设备上验证协议流程，作为二次开发起点 |
| `sdk/` | 各平台 TiRTC C SDK 头文件和库 | 两个示例的运行依赖，许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) |
| `assets/` | 默认测试音视频素材和 CA 证书 | 模拟器默认媒体源 |
| `scripts/` | 素材生成和环境准备脚本 | 制作自定义测试素材 |

> [!NOTE]
> Linux C 参考实现用于展示协议和接入流程，不等于量产固件。量产缺口见 [device-sim-c/README.md](device-sim-c/README.md)；ESP32 开发板固件见 [xiaotai](https://github.com/tangeai/xiaotai)。

## 快速开始

```bash
git clone https://github.com/tangeai/xiaotai-sim.git
cd xiaotai-sim/device-sim-py
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python device_sim_main.py
```

终端显示六位验证码后，在 [xiaotai.chat](https://xiaotai.chat) 登录并输入验证码绑定设备，即可在浏览器里查看测试画面。Windows、macOS 和故障排查见 [Python 模拟器指南](device-sim-py/README.md)。

## 与服务端的关系

| 事实来源 | 位置 |
|---|---|
| 设备 HTTP / MQTT 协议、字段和错误码 | [xiaotai-server API Reference](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/api-reference.md) |
| 设备接入流程与各业务信令 | [xiaotai-server 设备接入指南](https://github.com/tangeai/xiaotai-server/blob/main/thing-connect/device-integration.md) 及同目录 `device-*.md` |
| TiRTC SDK 接口 | `sdk/<平台>/<版本>/include/tirtc/` 头文件 |

- `main` 分支跟随 xiaotai-server `main` 分支的设备协议。部署固定版本的服务端时，使用发布时间相近的本仓库提交。
- 服务端协议变化时，在本仓库同步更新两个示例及测试。

## 测试

| 范围 | 命令 |
|---|---|
| Python 模拟器 | 在 `device-sim-py/` 执行 `python -m unittest discover -p 'test_*.py'` |
| Linux C 参考实现 | 在 `device-sim-c/` 执行 `make WERROR=1 test`；适配接口变化再执行 `make WERROR=1 framework adapter-template-check` |

## 许可

源码使用 [MIT License](LICENSE)。`sdk/` 中的 TiRTC 二进制另行授权，见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
