# Third-party notices

本仓库源代码采用根目录 `LICENSE` 所述的 MIT License。依赖项和预编译第三方组件继续受各自许可证及服务条款约束。

`sdk/` 中的 TiRTC 头文件、静态库和动态库用于设备接入示例。MIT License 不自动授予这些第三方二进制的商标、专利、再分发或商业服务权限。发布产品或重新分发 SDK 前，请根据取得 SDK 的渠道确认适用的 TiRTC 许可和服务条款。

Python 依赖及版本约束见 `device-sim-py/requirements*.txt`。发行方应在发布流程中生成依赖许可证清单，并按对应许可证保留必要声明。

桌面包在 `licenses/speexdsp/` 内附带 SpeexDSP 的 BSD-3-Clause 许可。[SpeexDSP](https://www.speex.org/)

AI 对讲使用 LiveKit Python SDK 的 WebRTC 音频处理接口。桌面包在 `licenses/livekit/` 内附带 LiveKit 的 Apache 2.0 许可，以及 wheel 提供的 WebRTC 和原生依赖许可声明。[LiveKit Python SDK](https://github.com/livekit/python-sdks) · [WebRTC 许可](https://webrtc.googlesource.com/src/+/refs/heads/main/LICENSE)

macOS 桌面包在 `licenses/opus/` 内附带 libopus 的许可。[Opus COPYING](https://github.com/xiph/opus/blob/main/COPYING)

桌面模拟器复用 xiaotai 的呼入和呼出铃声，许可见 `licenses/xiaotai/MIT.txt`。[铃声来源](https://github.com/tangeai/xiaotai/tree/e17e7b40077f3652443e2add40a419ab44951642/product/assets/audio/rings)

桌面窗口依赖 PySide6、Shiboken 和 Qt Quick Controls。桌面包在 `licenses/qt/` 内附带 LGPL 3.0 和 GPL 3.0 许可文本。[Qt for Python 许可](https://doc.qt.io/qtforpython-6/licenses.html) · [Qt 源码](https://code.qt.io/cgit/qt/) · [PySide6 和 Shiboken 源码](https://code.qt.io/cgit/pyside/pyside-setup.git/)
