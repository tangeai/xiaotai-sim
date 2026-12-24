#!/usr/bin/env python3
"""
device_sim_main.py — 模拟 RTC 设备完整生命周期

阶段一（验证码流程）：report_device → connect_temp_mqtt → 获取 device_id + device_key
阶段二：get_mqtt_token → 启动进程级 TiRTC runtime → connect_mqtt_blocking

快速入门见 quickstart.py（已绑定设备最简流程）

实时推流是基础状态；VoIP、AI 或设备通话建立时临时抢占，结束后自动恢复。
"""

import argparse
import importlib
import json
import math
import os
import base64
import signal
import sys
import threading
import time
from pathlib import Path

from app_paths import user_data_dir, xiaotai_source_root
from sdk_version import DEFAULT_SDK_VERSION
from desktop_events import WORKER_ENV, emit
from endpoint_settings import load_endpoint

DEFAULT_AUDIO_FILENAME = "audio.g711a"
EXPERIENCE_PLATFORM_URL = "https://xiaotai.chat"
MIN_PYTHON_VERSION = (3, 10)
MAX_PYTHON_VERSION = (3, 14)
COMMAND_THREAD_JOIN_TIMEOUT_SEC = 5.0


def _is_supported_python(version_info=None):
    """Return whether the interpreter is in the simulator's supported range."""
    version = tuple(
        (sys.version_info if version_info is None else version_info)[:2]
    )
    return MIN_PYTHON_VERSION <= version <= MAX_PYTHON_VERSION


if not _is_supported_python():
    sys.exit(
        f"[device] 当前 Python {sys.version.split()[0]} 不受支持；"
        "请使用 Python 3.10–3.14。"
    )

if __name__ == "__main__" and "--probe-qt-platform" in sys.argv[1:]:
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except Exception:
        pass
    from PySide6.QtGui import QGuiApplication
    _probe_app = QGuiApplication(["probe"])
    _probe_app.quit()
    sys.exit(0)

if (__name__ == "__main__" and len(sys.argv) > 1
        and sys.argv[1].split("=", 1)[0] == "--lua-script"):
    parser = argparse.ArgumentParser(description="用 xiaotai 脚本宿主运行 Lua 应用")
    parser.add_argument("--lua-script", required=True, type=Path, metavar="FILE",
                        help="Lua 源文件或 xiaotai Lua 应用包")
    parser.add_argument("--xiaotai-root", type=Path,
                        default=xiaotai_source_root(),
                        help="xiaotai 源码位置，默认与 xiaotai-sim 同级")
    parser.add_argument("--local-visit", action="store_true", help="打开房主和访客两台本地模拟设备")
    parser.add_argument("--checkpoint-render", type=Path, metavar="FILE",
                        help="检查点应用的渲染入口，--lua-script 指向业务入口")
    preview_args = parser.parse_args()
    try:
        from lua_preview import launch
    except (ImportError, OSError) as exc:
        parser.error(f"请安装 requirements.txt 中的预览依赖：{exc}")
    sys.exit(launch(preview_args.lua_script, preview_args.xiaotai_root,
                    preview_args.local_visit, preview_args.checkpoint_render))

def _try_launch_desktop(argv):
    """Launch desktop UI unless unavailable; on Linux fall back cleanly to CLI."""
    from desktop_i18n import desktop_language, translator

    tr = translator(desktop_language())
    try:
        from desktop_ui import DesktopUnavailable, launch
    except (ImportError, OSError):
        desktop_error = tr("缺少 Qt 图形组件，请安装 requirements.txt 中的依赖。")
    else:
        try:
            sys.exit(launch(argv))
        except (DesktopUnavailable, RuntimeError) as exc:
            desktop_error = str(exc)
    if not sys.platform.startswith("linux"):
        sys.exit(desktop_error)
    print(
        f"[device] {tr('{reason}使用终端和模拟音视频文件继续运行。', reason=desktop_error)}",
        file=sys.stderr,
        flush=True,
    )


# Start the window before native SDK and media imports. Worker startup errors
# (including a missing binary) are then visible inside the window.
if (__name__ == "__main__" and os.environ.get(WORKER_ENV) != "1"
        and not {"-h", "--help", "--headless", "--list-audio-devices",
                 "--list-cameras", "--probe-devices-json",
                 "--probe-qt-platform", "--package-smoke-test"}.intersection(sys.argv[1:])):
    _try_launch_desktop(sys.argv[1:])

if getattr(sys, "frozen", False):
    if sys.platform == "darwin":
        ffmpeg_dir = str(Path(sys._MEIPASS) / "bin")
        os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
    if os.environ.get(WORKER_ENV) == "1":
        import faulthandler
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        faulthandler.enable()

if __name__ == "__main__" and "--probe-devices-json" in sys.argv[1:]:
    from media_devices import probe_devices_payload
    print(json.dumps(probe_devices_payload(), ensure_ascii=True), flush=True)
    sys.exit(0)

# ── 依赖检查 ──────────────────────────────────────────────────────────────────
def _find_missing_deps(requirements):
    missing = []
    for mod, pip_name in requirements:
        try:
            importlib.import_module(mod)
        except (ImportError, OSError):
            missing.append((mod, pip_name))
    return missing


_REQUIRED_DEPS = [
    ("paho.mqtt.client", "paho-mqtt"),
    ("requests", "requests"),
]
if sys.version_info[:2] >= (3, 13):
    # audioop was removed from the standard library in 3.13. audioop-lts
    # installs a compatible module under the original "audioop" import name.
    _REQUIRED_DEPS.append(("audioop", "audioop-lts"))

_MISSING_DEPS = _find_missing_deps(_REQUIRED_DEPS)
if _MISSING_DEPS:
    print("\033[1;33m[warn] 缺少依赖:\033[0m")
    for _mod, _pip in _MISSING_DEPS:
        print(f"  pip install {_pip}")
    print("")
    _all = " ".join(p for _, p in _MISSING_DEPS)
    print(f"  一键安装: pip install {_all}")
    sys.exit(1)


# ── SDK 版本（必须在 import rtc_* 之前设定：tirtc_sdk 加载动态库时读它）────────
def _early_sdk_version(argv):
    """argparse 之前从 argv 取 --sdk-version，因为 rtc 模块 import 时就要加载库。"""
    it = iter(argv)
    for a in it:
        if a == "--sdk-version":
            try:
                return next(it)
            except StopIteration:
                return None
        if a.startswith("--sdk-version="):
            return a.split("=", 1)[1]
    return None

os.environ["TIRTC_SDK_VERSION"] = (
    _early_sdk_version(sys.argv) or os.getenv("TIRTC_SDK_VERSION") or DEFAULT_SDK_VERSION
)

_OPTIONAL_HW_AUDIO_DEPS = [
    ("numpy", "numpy"),
    ("sounddevice", "sounddevice"),
    ("soxr", "soxr"),
]

_OPTIONAL_CAMERA_DEPS = [
    ("cv2", "opencv-python"),
    ("av", "av"),
]

import device_flow
from camera_video_source import (
    camera_source_uri,
    is_camera_source,
    stream_camera_profile,
    validate_camera_source,
)
from media_formats import (
    AUDIO_FORMATS,
    AUDIO_FORMAT_CHOICES,
    VIDEO_FORMAT_CHOICES,
    normalize_audio_format,
    AI_AUDIO_FORMAT_CHOICES,
    DEFAULT_AI_DOWN_AUDIO_FORMAT,
    ai_audio_descriptor,
    validate_with_mic_audio_formats,
)
from device_credentials import load_saved_identity
from device_credentials import save_creds as _save_creds
from device_credentials import credentials_are_paired
from device_flow import (
    fetch_services,
    report_device, get_mqtt_token,
    connect_temp_mqtt, connect_mqtt_blocking, set_log_level,
    BindingTimeout, DeviceResetError,
)
_rtc_stream_available = False
try:
    import rtc_stream as _rtc_stream
    _rtc_stream_available = True
except (ImportError, OSError, SystemExit):
    pass

_rtc_voip_available = False
try:
    import rtc_voip as _rtc_voip
    _rtc_voip_available = True
except (ImportError, OSError, SystemExit):
    pass

_rtc_call_available = False
try:
    import rtc_call as _rtc_call
    _rtc_call_available = True
except (ImportError, OSError, SystemExit):
    pass

_rtc_ai_available = False
try:
    import rtc_ai as _rtc_ai
    _rtc_ai_available = True
except (ImportError, OSError, SystemExit):
    pass


def _terminal_link(url: str, label: str = "") -> str:
    if not url:
        return ""
    text = label or url
    return f"\033]8;;{url}\033\\{text}\033]8;;\033\\"


def _print_bind_guide(homepage_url: str = "") -> None:
    homepage_url = homepage_url or EXPERIENCE_PLATFORM_URL
    print(f"\033[1;36m[device]\033[0m  注册/登录入口: \033[1;96;4m{_terminal_link(homepage_url, homepage_url)}\033[0m")
    print(f"\033[1;36m[device]\033[0m  操作指引      : 打开首页完成注册/登录后，进入设备绑定并输入上方验证码")


def _fetch_binding_audio(server, code, token):
    """Fetch this Report's 8 kHz mono PCM without exposing its temporary JWT."""
    import requests
    from audio_device import selected_speaker_key
    try:
        with requests.get(f"{server.rstrip('/')}/v1/device/tts", params={"code": code},
                          headers={"Authorization": f"Bearer {token}"}, stream=True,
                          allow_redirects=False, timeout=(3, 6)) as response:
            if response.status_code != 200:
                raise ValueError(f"语音服务返回 HTTP {response.status_code}")
            if response.headers.get("Content-Type", "").split(";")[0].strip() != "audio/pcm":
                raise ValueError("语音服务未返回 PCM 音频")
            pcm = bytearray()
            for chunk in response.iter_content(16384):
                pcm.extend(chunk)
                if len(pcm) > 512000:
                    raise ValueError("验证码音频过长")
            if not pcm or len(pcm) % 2:
                raise ValueError("验证码音频不完整")
        emit(binding_audio=base64.b64encode(pcm).decode("ascii"), code=code,
             speaker=selected_speaker_key())
    except requests.RequestException:
        emit(binding_error="无法连接语音服务，可直接输入屏幕上的验证码。", code=code)
    except (ValueError, RuntimeError, OSError) as exc:
        emit(binding_error=str(exc), code=code)


def _binding_expiry(temp_token):
    # The server-issued exp controls display and refresh only. MQTT verifies the token.
    try:
        payload = temp_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        expiry = claims["exp"]
        if type(expiry) is int and 0 < expiry < 2**53:
            return expiry
    except (IndexError, KeyError, TypeError, ValueError):
        pass
    return None


def _bind_via_scan(args, server: str, broker_host: str, broker_port: int, broker_tls: bool,
                   device_id: str = "", device_key: str = "", homepage_url: str = ""):
    """阶段一：report → 展示验证码 → 临时 MQTT 等待绑定，返回 (device_id, device_key)。

    当 args.device_key 存在时（预烧设备解绑后重绑），使用签名 Report（情况1）；
    否则使用普通 Report（情况2）。
    """
    print(f"\n\033[1m{'─'*50}\033[0m\n 阶段一：未绑定上线 — 获取验证码并等待绑定\n\033[1m{'─'*50}\033[0m")
    # Credentials may have come from --creds-file rather than argparse.  In
    # that case args.device_id/device_key are still empty, so use the current
    # runtime credentials passed by the reset/rebind path.
    report_device_id = device_id or args.device_id
    report_device_key = device_key or args.device_key
    desktop = os.environ.get(WORKER_ENV) == "1"
    emit(binding_state="fetching")
    while True:
        try:
            result = _wait_for_binding(args, server, broker_host, broker_port, broker_tls,
                                       report_device_id, report_device_key, homepage_url, desktop)
            break
        except BindingTimeout:
            if not desktop:
                raise
            emit(binding_state="refreshing")
            time.sleep(1)
    emit(binding_state="complete")
    if result:
        return result["device_id"], result["device_key"]
    return report_device_id, report_device_key


def _wait_for_binding(args, server, broker_host, broker_port, broker_tls,
                      report_device_id, report_device_key, homepage_url, desktop):
    report_data = report_device(server, args.mac, report_device_id, report_device_key)
    code          = report_data["code"]
    temp_token    = report_data["temp_token"]
    temp_client_id = report_data.get("temp_client_id")
    if not temp_client_id:
        print("服务端未返回 temp_client_id，请升级 device-server", file=sys.stderr)
        sys.exit(1)
    expiry = _binding_expiry(temp_token)
    timeout = args.timeout
    if desktop and expiry is not None:
        timeout = math.ceil(expiry - time.time())
        if timeout <= 0:
            raise BindingTimeout("验证码已过期")
    emit(binding=str(code), binding_expires_at=expiry)
    print(f"\033[1;32m[device]\033[0m 验证码      : \033[1;30;103m {code} \033[0m  \033[92m← 设备 TTS 播报此 6 位数字\033[0m")
    print(f"\033[0;32m[device]\033[0m temp_token   : <hidden>")
    print(f"\033[0;32m[device]\033[0m temp_client  : {temp_client_id}")
    print()
    print(f"\033[1;96m[device]\033[0m ╔══════════════════════════════════════╗")
    print(f"\033[1;96m[device]\033[0m   请访问首页完成注册/登录")
    print(f"\033[1;96m[device]\033[0m   然后输入验证码: \033[1;30;103m {code} \033[0m")
    print(f"\033[1;96m[device]\033[0m ╚══════════════════════════════════════╝")
    if args.with_mic:
        threading.Thread(target=_fetch_binding_audio, args=(server, code, temp_token),
                         daemon=True, name="binding-audio").start()
    _print_bind_guide(homepage_url)
    print()
    result = connect_temp_mqtt(
        broker_host=broker_host,
        broker_port=broker_port,
        temp_client_id=temp_client_id,
        temp_token=temp_token,
        timeout_sec=timeout,
        use_tls=broker_tls,
        existing_credentials=(report_device_id, report_device_key),
        persist_credentials=lambda did, key: _save_creds(
            did, key, args.creds_file, client_id=getattr(args, "tirtc_client_id", ""),
            serial_override=getattr(args, "serial_identity_override", False)),
    )
    print("\033[0;32m[device]\033[0m 绑定完成，凭证已保存", flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(
        description="模拟 RTC 设备完整上线流程（未绑定→绑定→长连接）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  # 全流程（未绑定 → 等待 H5 输验证码 → 换 token → 长连接）
  python3 device_sim_main.py --mac AA:BB:CC:DD:EE:FF

  # 已绑定设备重启：直接换 token 并长连
  python3 device_sim_main.py --device-id DEV000001 --device-key key-test-000001

  # 离线预览 Lua 应用（从源码运行）
  python3 device_sim_main.py --lua-script /path/to/aquarium.lua

启动后默认实时推流；VoIP、AI 或设备通话建立时自动暂停，结束后恢复。
        """,
    )
    parser.add_argument("--mac",        default=os.getenv("DEVICE_MAC", "AA:BB:CC:DD:EE:FF"),
                        help="设备 MAC 地址")
    parser.add_argument("--device-id",  default=os.getenv("DEVICE_ID", ""),
                        dest="device_id", help="已知设备 ID（出厂内置凭证场景）")
    parser.add_argument("--device-key", default=os.getenv("DEVICE_KEY", ""),
                        dest="device_key", help="已知设备 KEY（出厂内置凭证场景）")
    parser.add_argument("--creds-file", default=os.getenv("CREDS_FILE", ""),
                        dest="creds_file", help=f"设备凭证文件路径（默认 {user_data_dir() / 'device_creds.json'}）")
    parser.add_argument("--timeout",    default=190, type=int,
                        help="终端等待绑定超时秒数（默认 190）；桌面窗口使用服务端验证码有效期")
    parser.add_argument("--file-media", action="store_true",
                        help="使用模拟音视频文件（Linux 默认；Windows 和 macOS 默认使用外设）")
    parser.add_argument("--headless", action="store_true", help="从终端运行，不打开桌面窗口")
    parser.add_argument("--with-mic", action="store_true", dest="with_mic",
                        help="使用本机麦克风/扬声器；上下行必须使用相同的 "
                             "alaw_8khz 或 alaw_16khz")
    parser.add_argument("--list-audio-devices", action="store_true",
                        help="列出音频设备编号与名称后退出，不连接服务端")
    parser.add_argument("--list-cameras", action="store_true",
                        help="列出摄像头设备编号与名称后退出，不连接服务端")
    parser.add_argument("--probe-devices-json", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--mic-device", type=int, default=None,
                        help="--with-mic 使用的麦克风编号，系统默认输入设备")
    parser.add_argument("--speaker-device", type=int, default=None,
                        help="--with-mic 使用的扬声器编号，系统默认输出设备")
    parser.add_argument("--mic-key", default="", help=argparse.SUPPRESS)
    parser.add_argument("--speaker-key", default="", help=argparse.SUPPRESS)
    parser.add_argument("--with-camera", action="store_true", dest="with_camera",
                        help="使用 PC 摄像头替代上行视频文件，实时查看和设备互呼 1280x720 30fps H.264，"
                             "微信视频上行 320x240 15fps")
    parser.add_argument("--camera-index", default=None, type=int,
                        help="--with-camera 使用的摄像头编号（默认 0）")
    parser.add_argument("--camera-key", default="", help=argparse.SUPPRESS)
    _base = getattr(sys, "_MEIPASS", None) or os.path.join(os.path.dirname(__file__), "..")
    _assets = os.path.join(_base, "assets")
    _default_audio_file = os.path.join(_assets, DEFAULT_AUDIO_FILENAME)
    _default_video_file = os.path.join(_assets, "video.h264")
    media = parser.add_argument_group("通用媒体参数")
    media.add_argument("--up-audio-format", default=os.getenv("UP_AUDIO_FORMAT", "alaw_8khz"),
                       type=normalize_audio_format, choices=AUDIO_FORMAT_CHOICES,
                       help="上行音频格式（默认 alaw_8khz）")
    media.add_argument("--down-audio-format", default=os.getenv("DOWN_AUDIO_FORMAT", "alaw_8khz"),
                       type=normalize_audio_format, choices=AUDIO_FORMAT_CHOICES,
                       help="下行音频格式（默认 alaw_8khz）")
    media.add_argument("--up-audio-file", default=os.getenv("UP_AUDIO_FILE", _default_audio_file),
                       help="上行音频文件路径（默认 ../assets/audio.g711a）")
    media.add_argument("--up-video-file", default=os.getenv("UP_VIDEO_FILE", _default_video_file),
                       help="上行视频文件路径（默认 ../assets/video.h264）；空值表示纯音频")
    media.add_argument("--up-video-format", default=os.getenv("UP_VIDEO_FORMAT", "h264"),
                       choices=VIDEO_FORMAT_CHOICES,
                       help="上行视频格式（默认 h264）")
    media.add_argument("--stream-video-size", default=os.getenv("STREAM_VIDEO_SIZE", ""),
                       help="实时流摄像头输出分辨率（如 1280x720、848x480、640x360，默认 1280x720；"
                            "也可用 STREAM_VIDEO_SIZE 环境变量覆盖）")
    media.add_argument("--voip-up-video-format", default="h264", choices=("h264", "mjpeg"),
                       help="微信视频上行编码（默认 h264）")
    media.add_argument("--down-video-format", default=os.getenv("DOWN_VIDEO_FORMAT", "h264"),
                       choices=VIDEO_FORMAT_CHOICES,
                       help="下行视频格式（默认 h264）")
    media.add_argument("--down-media-dir", default=os.getenv("DOWN_MEDIA_DIR",
                       str(user_data_dir() / "received")),
                       help=f"下行音视频保存目录（默认 {user_data_dir() / 'received'}）")
    ai_audio = parser.add_argument_group("AI 对讲音频参数（独立于其他业务）")
    ai_audio.add_argument("--ai-up-audio-format", default=os.getenv("AI_UP_AUDIO_FORMAT") or None,
                          type=normalize_audio_format, choices=AI_AUDIO_FORMAT_CHOICES,
                          help="AI 上行格式；外设模式默认优先 opus_16khz，文件模式沿用 --up-audio-format")
    ai_audio.add_argument("--ai-down-audio-format",
                          default=os.getenv("AI_DOWN_AUDIO_FORMAT") or DEFAULT_AI_DOWN_AUDIO_FORMAT,
                          type=normalize_audio_format, choices=AI_AUDIO_FORMAT_CHOICES,
                          help=f"AI 下行格式（默认 {DEFAULT_AI_DOWN_AUDIO_FORMAT}）")
    ai_audio.add_argument("--ai-up-audio-file", default=os.getenv("AI_UP_AUDIO_FILE", ""),
                          help="AI 上行预编码文件，默认沿用 --up-audio-file；麦克风模式忽略")
    parser.add_argument("--recognition-server", default=os.getenv("RECOGNITION_SERVER", ""),
                        help="AI识别服务根地址；默认使用发现的 recognition-srv")
    parser.add_argument("--endpoint",   default=os.getenv("SERVICES_BASE_URL", "http://ep-open.tangeopen.com"),
                        help="服务发现入口地址（GET {endpoint}/services）")
    parser.add_argument("--log-level",  default=os.getenv("LOG_LEVEL", "info"),
                        dest="log_level", choices=["debug", "info", "warn", "error"],
                        help="日志级别（默认 info）")
    parser.add_argument("--sdk-version", default=os.getenv("TIRTC_SDK_VERSION", DEFAULT_SDK_VERSION),
                        dest="sdk_version",
                        help=f"TiRTC SDK 版本（对应 sdk/<platform>/<version>/ 目录；默认 {DEFAULT_SDK_VERSION}，"
                             "也可用 TIRTC_SDK_VERSION 环境变量覆盖）")
    parser.add_argument("--package-smoke-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.package_smoke_test:
        import subprocess
        from PySide6.QtCore import qVersion
        from desktop_ui import smoke_test
        from tirtc_sdk import TiRtcGetVersion

        assets = (_default_audio_file, _default_video_file,
                  *(os.path.join(_assets, name) for name in
                    ("app-icon.png", "wx_xiaotai.png",
                     "kids_watch_incoming_tiny.wav", "kids_watch_outgoing_tiny.wav")))
        for path in assets:
            if not os.path.isfile(path) or not os.path.getsize(path):
                parser.error(f"打包素材不存在或为空：{path}")
        missing = _find_missing_deps(_OPTIONAL_HW_AUDIO_DEPS + (
            _OPTIONAL_CAMERA_DEPS if sys.platform == "win32" else [("av", "av")]
        ))
        if missing:
            parser.error(f"打包依赖缺失：{missing}")
        if getattr(sys, "frozen", False):
            import av
            from tempfile import TemporaryDirectory

            from ai_audio_codec import validate_live_codecs
            from desktop_video import RemoteVideo
            from rtc_aec import AcousticEchoCanceller
            from rtc_ai_aec import WebRtcAiAudio
            from voip_room_history import VoipRoomHistory

            validate_live_codecs("alaw_8khz", DEFAULT_AI_DOWN_AUDIO_FORMAT)
            with TemporaryDirectory() as directory, av.open(_default_video_file, format="h264") as media:
                room_path = Path(directory) / "voip_rooms.sqlite3"
                room = ("fixture-app", "fixture-room")
                if (not VoipRoomHistory(room_path, "smoke-test", "device").remember(room)
                        or VoipRoomHistory(room_path, "smoke-test", "device").remember(room)):
                    parser.error("桌面包无法持久保存微信房间防重记录")
                preview_path = Path(directory) / "frame.png"
                preview = RemoteVideo(preview_path, "h264", print, rotation=90)
                for packet in media.demux(video=0):
                    if packet.size:
                        preview.receive(bytes(packet))
                    if preview_path.is_file():
                        break
                else:
                    parser.error("桌面包无法将 H.264 下行视频转换成微信预览图像")
            av.CodecContext.create("libx264", "w")
            if sys.platform == "win32":
                import cv2

                if not any(cv2.videoio_registry.hasBackend(backend)
                           for backend in (cv2.CAP_DSHOW, cv2.CAP_MSMF)):
                    parser.error("随附的 OpenCV 缺少 Windows 摄像头后端")
            ai_audio = WebRtcAiAudio()
            try:
                silence = bytes(ai_audio.frame_bytes)
                if ai_audio.process_capture(silence, time.monotonic()) != silence:
                    parser.error("随附的 WebRTC AEC3 静音检查失败")
            finally:
                ai_audio.close()
            aec = AcousticEchoCanceller()
            try:
                silence = bytes(aec.frame_bytes)
                if aec.process(silence) != silence:
                    parser.error("随附的 WebRTC AEC3 通用会话静音检查失败")
            finally:
                aec.close()
        if getattr(sys, "frozen", False) and sys.platform == "darwin":
            devices = subprocess.check_output(
                [str(Path(sys._MEIPASS) / "bin" / "ffmpeg"), "-hide_banner", "-devices"],
                text=True,
            )
            if "avfoundation" not in devices:
                parser.error("随附的 FFmpeg 缺少 AVFoundation")
        smoke_test()
        print(f"Desktop package ready: Qt {qVersion()}, TiRTC {TiRtcGetVersion().decode()}")
        return

    if args.probe_devices_json:
        from media_devices import probe_devices_payload
        print(json.dumps(probe_devices_payload(), ensure_ascii=True), flush=True)
        return
    if args.list_audio_devices:
        try:
            from audio_device import print_audio_devices
            print_audio_devices()
        except Exception as exc:
            parser.error(f"无法列出音频设备：{exc}")
        return
    if args.list_cameras:
        try:
            from media_devices import print_cameras
            print_cameras()
        except Exception as exc:
            parser.error(f"无法列出摄像头设备：{exc}")
        return
    has_peripheral_args = bool(
        args.with_mic
        or args.with_camera
        or args.mic_device is not None
        or args.speaker_device is not None
        or args.camera_index is not None
        or args.mic_key
        or args.speaker_key
        or args.camera_key
    )
    if args.file_media and is_camera_source(args.up_video_file):
        parser.error("--file-media 需要视频文件路径")
    if args.file_media and has_peripheral_args:
        parser.error("--file-media 不能与外设参数同时使用")
    if sys.platform.startswith("linux"):
        if has_peripheral_args or is_camera_source(args.up_video_file):
            parser.error(
                "Linux 暂不支持本机麦克风/摄像头外设采集，仅支持模拟音视频文件模式，请移除外设参数后重试"
            )
        args.file_media = True
    if args.up_video_file == "audio-only":
        args.up_video_file = ""
    use_default_peripherals = not (args.file_media or args.with_mic or args.with_camera)
    if use_default_peripherals:
        args.with_mic = args.with_camera = True
    if not args.with_mic and (args.mic_device is not None or args.speaker_device is not None):
        parser.error("选择音频设备需要启用麦克风")
    if not credentials_are_paired(args.device_id, args.device_key):
        parser.error("--device-id 和 --device-key 必须成对提供")
    if args.camera_index is not None and args.camera_index < 0:
        parser.error("--camera-index 不能小于 0")
    if args.with_camera and args.up_video_format != "h264":
        parser.error("--with-camera 要求 --up-video-format=h264")
    try:
        stream_profile = stream_camera_profile(args.stream_video_size)
    except ValueError as exc:
        parser.error(str(exc))
    from ai_audio_codec import resolve_default_ai_up_audio_format
    ai_up = resolve_default_ai_up_audio_format(
        with_mic=args.with_mic,
        explicit_format=args.ai_up_audio_format,
        up_audio_format=args.up_audio_format,
    )
    ai_down = args.ai_down_audio_format
    if (not args.with_mic and ai_up != args.up_audio_format
            and not args.ai_up_audio_file):
        parser.error("AI 上行格式与通用格式不同时，需要提供匹配的 --ai-up-audio-file")
    try:
        ai_audio_descriptor(ai_up)
        ai_audio_descriptor(ai_down)
    except ValueError as exc:
        parser.error(f"AI 音频配置失败：{exc}")
    if args.with_mic:
        try:
            validate_with_mic_audio_formats(
                args.up_audio_format,
                args.down_audio_format,
            )
        except ValueError as exc:
            parser.error(str(exc))
    active_mic_name = ""
    active_speaker_name = ""
    active_camera_name = ""
    if args.with_mic:
        missing_hw_audio_deps = _find_missing_deps(_OPTIONAL_HW_AUDIO_DEPS)
        if missing_hw_audio_deps:
            missing = " ".join(
                pip_name for _, pip_name in missing_hw_audio_deps
            )
            parser.error(
                "--with-mic 缺少硬件音频依赖，请先执行: "
                "python -m pip install -r requirements-audio.txt "
                f"（缺少: {missing}）"
            )
        try:
            from ai_audio_codec import validate_live_codecs
            validate_live_codecs(ai_up, ai_down)
        except (ValueError, RuntimeError, OSError, AttributeError) as exc:
            parser.error(f"AI 音频配置失败：{exc}")
        try:
            from audio_device import (
                configure_audio_devices,
                selected_device_names,
                set_selected_audio_metadata,
            )
            from media_devices import list_audio_devices, resolve_saved_device

            enumerated_audio = list_audio_devices()
            mic_index = args.mic_device
            speaker_index = args.speaker_device
            resolved_mic_name = ""
            resolved_spk_name = ""
            resolved_spk_key = None

            if mic_index is not None:
                matched_mic = next((d for d in enumerated_audio.mics if d.index == mic_index), None)
                resolved_mic_name = matched_mic.display_name if matched_mic is not None else ""
            else:
                mic_res = resolve_saved_device(
                    args.mic_key, enumerated_audio.mics, kind_label="麦克风",
                    log=lambda msg: print(msg, flush=True),
                )
                if not mic_res.used_default and mic_res.device is not None:
                    mic_index = mic_res.device.index
                if mic_res.device is not None:
                    resolved_mic_name = mic_res.device.display_name

            if speaker_index is not None:
                matched_spk = next((d for d in enumerated_audio.speakers if d.index == speaker_index), None)
                if matched_spk is not None:
                    resolved_spk_name = matched_spk.display_name
                    resolved_spk_key = matched_spk.key
            else:
                spk_res = resolve_saved_device(
                    args.speaker_key, enumerated_audio.speakers, kind_label="扬声器",
                    log=lambda msg: print(msg, flush=True),
                )
                if not spk_res.used_default and spk_res.device is not None:
                    speaker_index = spk_res.device.index
                    resolved_spk_key = spk_res.device.key
                if spk_res.device is not None:
                    resolved_spk_name = spk_res.device.display_name

            configure_audio_devices(mic_index, speaker_index)
            set_selected_audio_metadata(
                mic_name=resolved_mic_name,
                speaker_name=resolved_spk_name,
                speaker_key=resolved_spk_key,
            )
            active_mic_name, active_speaker_name = selected_device_names()
        except Exception as exc:
            parser.error(f"音频设备配置失败：{exc}")
        try:
            import rtc_ai_hw as _rtc_ai_hw
        except (ImportError, OSError, SystemExit) as exc:
            parser.error(
                "--with-mic 无法加载硬件音频模块；请确认已执行 "
                "python -m pip install -r requirements-audio.txt："
                f"{exc}"
            )
    if args.with_camera:
        camera_deps = _OPTIONAL_CAMERA_DEPS if sys.platform == "win32" else [("av", "av")]
        missing_camera_deps = _find_missing_deps(camera_deps)
        if missing_camera_deps:
            missing = " ".join(
                pip_name for _, pip_name in missing_camera_deps
            )
            parser.error(
                "--with-camera 缺少摄像头依赖，请先执行: "
                "python -m pip install -r requirements-camera.txt "
                f"（缺少: {missing}）"
            )
        from media_devices import list_cameras, resolve_saved_device

        enumerated_cameras = list_cameras()
        if args.camera_index is not None:
            resolved_camera_index = args.camera_index
            matched_cam = next((c for c in enumerated_cameras if c.index == resolved_camera_index), None)
            active_camera_name = matched_cam.display_name if matched_cam is not None else ""
        else:
            cam_res = resolve_saved_device(
                args.camera_key, enumerated_cameras, kind_label="摄像头",
                log=lambda msg: print(msg, flush=True),
            )
            resolved_camera_index = cam_res.device.index if cam_res.device is not None else 0
            active_camera_name = cam_res.device.display_name if cam_res.device is not None else ""
        try:
            if args.stream_video_size.strip():
                validate_camera_source(resolved_camera_index, profile=stream_profile)
            else:
                validate_camera_source(resolved_camera_index)
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            if not (sys.platform in ("darwin", "win32") and use_default_peripherals
                    and os.environ.get(WORKER_ENV) == "1"
                    and not is_camera_source(args.up_video_file)):
                parser.error(f"--with-camera 初始化失败: {exc}")
            args.with_camera = False
            active_camera_name = ""
            fallback = "使用视频素材" if args.up_video_file else "以纯音频继续"
            print(f"[device] 摄像头初始化失败：{exc}。{fallback}，麦克风保持启用。",
                  file=sys.stderr, flush=True)
        else:
            args.up_video_file = camera_source_uri(resolved_camera_index)
    if AUDIO_FORMATS[args.down_audio_format].codec not in ("alaw", "amr", "opus"):
        parser.error("--down-audio-format 必须使用 VoIP 支持的 alaw/amr/opus 编码")

    emit(media={"audio": None if args.with_mic else args.up_audio_file,
                "video": args.up_video_file, "speaker": args.with_mic,
                "voip_up_video_format": args.voip_up_video_format,
                "mic_name": active_mic_name,
                "speaker_name": active_speaker_name,
                "camera_name": active_camera_name})
    if os.environ.get(WORKER_ENV) == "1" and args.with_mic:
        from audio_device import selected_speaker_key
        emit(ringtone_speaker=selected_speaker_key())
    for label, path in (("上行音频", "" if args.with_mic else args.up_audio_file), ("上行视频", args.up_video_file),
                        ("AI 上行音频", "" if args.with_mic else args.ai_up_audio_file)):
        if (path and not is_camera_source(path)
                and (not os.path.isfile(path) or os.path.getsize(path) == 0)):
            parser.error(
                f"{label}素材不存在或为空: {path}。"
                "请先在 xiaotai-sim/device-sim-py 目录执行: bash ../scripts/gen_assets.sh"
            )
    try:
        os.makedirs(args.down_media_dir, exist_ok=True)
    except OSError as exc:
        parser.error(f"无法创建下行媒体目录 {args.down_media_dir}: {exc}")

    set_log_level(args.log_level)

    try:
        saved_endpoint = load_endpoint()
    except (OSError, ValueError):
        saved_endpoint = ""
        print("[device] 无法读取服务发现地址覆盖项，使用启动配置。", flush=True)
    svc = fetch_services(base_url=saved_endpoint or args.endpoint)
    _server         = svc["device_server"]
    _homepage_url   = EXPERIENCE_PLATFORM_URL
    _broker_host    = svc["mqtt_host"]
    _broker_port    = svc["mqtt_port"]
    _broker_tls     = svc["mqtt_tls"]
    _voip_server    = svc["voip_server"]
    _ai_server      = svc["ai_server"]
    _call_server    = svc["call_server"]
    _tirtc_endpoint = os.getenv("TIRTC_ENDPOINT") or svc["tirtc_endpoint"]
    print(f"[device] TiRTC endpoint: {_tirtc_endpoint}")

    if _rtc_voip_available:
        _rtc_voip.set_log_level(args.log_level)
    if _rtc_stream_available:
        _rtc_stream.set_log_level(args.log_level)
    if _rtc_call_available:
        _rtc_call.set_log_level(args.log_level)

    if not all((_rtc_stream_available, _rtc_voip_available,
                _rtc_ai_available, _rtc_call_available)):
        print("\033[0;31m[device]\033[0m TiRTC Stream/VoIP/AI/Call 模块加载不完整，退出",
              file=sys.stderr, flush=True)
        sys.exit(1)
    print(f"\n\033[1m{'─'*50}\033[0m\n 模拟 RTC 设备上线流程\n\033[1m{'─'*50}\033[0m")

    device_id, device_key = args.device_id, args.device_key
    saved_id, saved_key, args.tirtc_client_id, args.serial_identity_override = load_saved_identity(args.creds_file)

    # ── 阶段一（验证码流程，仅在没有预存 ID+KEY 时执行）──────────────────────
    if args.serial_identity_override or not (device_id and device_key):
        device_id, device_key = saved_id, saved_key
    if not (device_id and device_key):
        device_id, device_key = _bind_via_scan(
            args, _server, _broker_host, _broker_port, _broker_tls,
            device_id=device_id, device_key=device_key, homepage_url=_homepage_url,
        )
    else:
        print(f"\033[0;32m[device]\033[0m 使用预存凭证 device_id={device_id}，直接进入阶段二")
        if not _save_creds(device_id, device_key, args.creds_file,
                           client_id=args.tirtc_client_id, serial_override=args.serial_identity_override):
            raise RuntimeError("无法保存设备凭证")

    # ── 阶段二：换取 mqtt_token ────────────────────────────────────────────
    print(f"\n\033[1m{'─'*50}\033[0m\n 阶段二：已绑定上线\n\033[1m{'─'*50}\033[0m")
    try:
        mqtt_token = get_mqtt_token(_server, device_id, device_key, args.mac)
    except DeviceResetError as e:
        # 设备被解绑（6006）：user_id=0。上报 device_id 获取验证码，
        # 用户在 H5 扫码后，服务端直接绑这台设备（不分配新 ID），
        # 通过 MQTT auth_grant 下发原凭证。
        print(f"\033[1;33m[device]\033[0m {e}")
        print(f"\033[1;33m[device]\033[0m 重新进入验证码绑定流程（保留原 device_id={device_id}）")
        device_id, device_key = _bind_via_scan(
            args, _server, _broker_host, _broker_port, _broker_tls,
            device_id=device_id, device_key=device_key, homepage_url=_homepage_url,
        )
        mqtt_token = get_mqtt_token(_server, device_id, device_key, args.mac)

    # 主干：创建统一 RTC 运行时并启动实时流。通话切换由运行时内部协调。
    from device_rtc_runtime import DeviceRtcRuntime, RuntimeConfig
    _ai_mod = _rtc_ai_hw if args.with_mic else _rtc_ai
    import rtc_ai_session as _rtc_ai_session_mod
    _rtc_ai_session_mod.rtc_ai = _ai_mod
    runtime = DeviceRtcRuntime(
        RuntimeConfig(
            device_id=device_id, device_key=device_key, client_id=args.tirtc_client_id or args.mac,
            mqtt_token=mqtt_token, tirtc_endpoint=_tirtc_endpoint, device_server=_server,
            voip_server=_voip_server, ai_server=_ai_server, call_server=_call_server,
            recognition_server=args.recognition_server or svc.get("recognition_server", ""),
            up_audio_file=args.up_audio_file, up_video_file=args.up_video_file,
            down_media_dir=args.down_media_dir,
            ai_up_audio_format=ai_up, ai_down_audio_format=ai_down,
            ai_up_audio_file=args.ai_up_audio_file,
            up_audio_format=args.up_audio_format,
            down_audio_format=args.down_audio_format,
            up_video_format=args.up_video_format,
            voip_up_video_format=args.voip_up_video_format,
            down_video_format=args.down_video_format,
            stream_video_size=args.stream_video_size,
            hardware_audio=args.with_mic, file_media=args.file_media, log_level=args.log_level,
        ),
        _rtc_stream, _rtc_voip, _ai_mod, _rtc_call, creds_file=args.creds_file,
    )

    stop_event = threading.Event()

    def handle_sigint(sig, frame):
        del sig, frame
        print()
        stop_event.set()

    signal.signal(signal.SIGINT, handle_sigint)

    command_thread = None
    try:
        runtime.start()
        if os.environ.get(WORKER_ENV) == "1":
            def report_session():
                previous = None
                while not stop_event.is_set():
                    owner, pending, _ = runtime.arbiter.status()
                    session = (pending.value if pending else "", owner.value if owner else "")
                    phase, name = "", ""
                    call_role, call_connected = "", False
                    ai_state = 0
                    kind = pending or owner
                    if kind and kind.value in ("call", "voip"):
                        call = runtime.call if kind.value == "call" else runtime.voip
                        phase, name = call.desktop_call_status(bool(pending))
                    if owner and owner.value == "call":
                        call_role, call_connected = runtime.call.desktop_lua_call_info()
                    elif owner and owner.value == "ai":
                        raw_ai = _ai_mod.get_state()
                        ai_state = 2 if raw_ai == "IN_CALL" else 1 if raw_ai == "CONNECTING" else 0
                    snapshot = (session, phase, name, call_role, call_connected, ai_state)
                    if previous != snapshot:
                        emit(session=session, ringing=phase, caller_name=name,
                             call_role=call_role, call_connected=call_connected, ai_state=ai_state)
                        previous = snapshot
                    stop_event.wait(0.2)
            threading.Thread(target=report_session, daemon=True, name="desktop-status").start()
        command_thread = threading.Thread(
            target=runtime.run_cmd_loop,
            args=(stop_event,),
            daemon=True,
            name="cmd-loop",
        )
        command_thread.start()
        connect_mqtt_blocking(
            _broker_host, _broker_port, device_id, mqtt_token,
            runtime.message_handler,
            stop_event,
            use_tls=_broker_tls,
        )
    finally:
        stop_event.set()
        if (command_thread is not None
                and command_thread is not threading.current_thread()):
            command_thread.join(timeout=COMMAND_THREAD_JOIN_TIMEOUT_SEC)
            if command_thread.is_alive():
                print(
                    "[device] 终端命令仍在结束中，继续关闭 RTC 运行时",
                    flush=True,
                )
        runtime.shutdown()

    if runtime.terminal.restart_requested and os.environ.get(WORKER_ENV) != "1":
        argv = sys.argv if getattr(sys, "frozen", False) else sys.orig_argv
        os.execv(sys.executable, [sys.executable, *argv[1:]])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
