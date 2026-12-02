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
import os
import base64
import signal
import sys
import threading
from pathlib import Path

from app_paths import user_data_dir
from sdk_version import DEFAULT_SDK_VERSION
from desktop_events import WORKER_ENV, emit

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

# Start the window before native SDK and media imports. Worker startup errors
# (including a missing binary) are then visible inside the window.
if (__name__ == "__main__" and os.environ.get(WORKER_ENV) != "1"
        and not {"-h", "--help", "--list-audio-devices", "--package-smoke-test"}.intersection(sys.argv[1:])):
    from desktop_ui import DesktopUnavailable, launch
    try:
        sys.exit(launch(sys.argv[1:]))
    except DesktopUnavailable as exc:
        if not sys.platform.startswith("linux"):
            sys.exit(str(exc))
        print(f"[device] {exc} 使用终端和模拟音视频文件继续运行。", file=sys.stderr, flush=True)

if getattr(sys, "frozen", False):
    if sys.platform == "darwin":
        ffmpeg_dir = str(Path(sys._MEIPASS) / "bin")
        os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
    if os.environ.get(WORKER_ENV) == "1":
        import faulthandler
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        faulthandler.enable()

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
    validate_camera_source,
)
from media_formats import (
    AUDIO_FORMATS,
    AUDIO_FORMAT_CHOICES,
    VIDEO_FORMAT_CHOICES,
    normalize_audio_format,
    AI_AUDIO_FORMAT_CHOICES,
    ai_audio_descriptor,
    validate_with_mic_audio_formats,
)
from device_credentials import load_saved_creds as _load_saved_creds
from device_credentials import save_creds as _save_creds
from device_credentials import credentials_are_paired
from device_flow import (
    fetch_services,
    report_device, get_mqtt_token,
    connect_temp_mqtt, connect_mqtt_blocking, set_log_level,
    DeviceResetError,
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
    from audio_device import select_speaker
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
             speaker=select_speaker())
    except requests.RequestException:
        emit(binding_error="无法连接语音服务，可直接输入屏幕上的验证码。", code=code)
    except (ValueError, RuntimeError, OSError) as exc:
        emit(binding_error=str(exc), code=code)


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
    report_data = report_device(server, args.mac, report_device_id, report_device_key)
    code          = report_data["code"]
    emit(binding=str(code))
    temp_token    = report_data["temp_token"]
    temp_client_id = report_data.get("temp_client_id")
    if not temp_client_id:
        print("服务端未返回 temp_client_id，请升级 device-server", file=sys.stderr)
        sys.exit(1)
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
    try:
        result = connect_temp_mqtt(
            broker_host=broker_host,
            broker_port=broker_port,
            temp_client_id=temp_client_id,
            temp_token=temp_token,
            timeout_sec=args.timeout,
            use_tls=broker_tls,
            existing_credentials=(report_device_id, report_device_key),
            persist_credentials=lambda did, key: _save_creds(did, key, args.creds_file),
        )
    finally:
        emit(binding="")
    # bind_ok means we already have credentials (pre-burned path);
    # auth_grant means we got new credentials (scan-code path).
    if result:
        device_id  = result["device_id"]
        device_key = result["device_key"]
    else:
        device_id = report_device_id
        device_key = report_device_key
    print()
    print(f"\033[0;32m[device]\033[0m ══════════════════════════════════════")
    print(f"\033[0;32m[device]\033[0m  绑定完成！本地持久化存储（Flash）：")
    print(f"\033[0;32m[device]\033[0m    device_id  = {device_id}")
    print(f"\033[0;32m[device]\033[0m    device_key = <hidden>")
    print(f"\033[0;32m[device]\033[0m    (来源: {'预烧凭证' if not result else 'auth_grant 下发'})")
    print(f"\033[0;32m[device]\033[0m ══════════════════════════════════════")
    return device_id, device_key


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
                        help="等待绑定超时秒数（默认 190）")
    parser.add_argument("--file-media", action="store_true",
                        help="使用模拟音视频文件（Linux 默认；Windows 和 macOS 默认使用外设）")
    parser.add_argument("--with-mic", action="store_true", dest="with_mic",
                        help="使用本机麦克风/扬声器；上下行必须使用相同的 "
                             "alaw_8khz 或 alaw_16khz")
    parser.add_argument("--list-audio-devices", action="store_true",
                        help="列出音频设备编号与名称后退出，不连接服务端")
    parser.add_argument("--mic-device", type=int, default=None,
                        help="--with-mic 使用的麦克风编号，系统默认输入设备")
    parser.add_argument("--speaker-device", type=int, default=None,
                        help="--with-mic 使用的扬声器编号，系统默认输出设备")
    parser.add_argument("--with-camera", action="store_true", dest="with_camera",
                        help="使用 PC 摄像头替代上行视频文件，输出 "
                             "15fps，实时查看和设备互呼 1280x720 H.264，微信通话 320x240 MJPEG")
    parser.add_argument("--camera-index", default=0, type=int,
                        help="--with-camera 使用的摄像头编号（默认 0）")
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
    media.add_argument("--down-video-format", default=os.getenv("DOWN_VIDEO_FORMAT", "h264"),
                       choices=VIDEO_FORMAT_CHOICES,
                       help="下行视频格式（默认 h264）")
    media.add_argument("--down-media-dir", default=os.getenv("DOWN_MEDIA_DIR",
                       str(user_data_dir() / "received")),
                       help=f"下行音视频保存目录（默认 {user_data_dir() / 'received'}）")
    ai_audio = parser.add_argument_group("AI 对讲音频参数（独立于其他业务）")
    ai_audio.add_argument("--ai-up-audio-format", default=os.getenv("AI_UP_AUDIO_FORMAT") or None,
                          type=normalize_audio_format, choices=AI_AUDIO_FORMAT_CHOICES,
                          help="AI 上行格式，默认沿用 --up-audio-format")
    ai_audio.add_argument("--ai-down-audio-format", default=os.getenv("AI_DOWN_AUDIO_FORMAT") or None,
                          type=normalize_audio_format, choices=AI_AUDIO_FORMAT_CHOICES,
                          help="AI 下行格式，默认沿用 --down-audio-format")
    ai_audio.add_argument("--ai-up-audio-file", default=os.getenv("AI_UP_AUDIO_FILE", ""),
                          help="AI 上行预编码文件，默认沿用 --up-audio-file；麦克风模式忽略")
    parser.add_argument("--recognition-server", default=os.getenv("RECOGNITION_SERVER", ""),
                        help="AI识别服务根地址；默认使用发现的 recognition-srv")
    parser.add_argument("--endpoint",   default=os.getenv("SERVICES_BASE_URL", "http://ep-open.tangeopen.com"),
                        help="服务发现入口地址（GET {endpoint}/services）")
    parser.add_argument("--log-level",  default=os.getenv("LOG_LEVEL", "debug"),
                        dest="log_level", choices=["debug", "info", "warn", "error"],
                        help="日志级别（默认 debug）")
    parser.add_argument("--sdk-version", default=os.getenv("TIRTC_SDK_VERSION", DEFAULT_SDK_VERSION),
                        dest="sdk_version",
                        help=f"TiRTC SDK 版本（对应 sdk/<platform>/<version>/ 目录；默认 {DEFAULT_SDK_VERSION}，"
                             "也可用 TIRTC_SDK_VERSION 环境变量覆盖）")
    parser.add_argument("--package-smoke-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.package_smoke_test:
        import subprocess
        import tkinter
        from tirtc_sdk import TiRtcGetVersion

        for path in (_default_audio_file, _default_video_file):
            if not os.path.getsize(path):
                parser.error(f"打包素材为空：{path}")
        missing = _find_missing_deps(_OPTIONAL_HW_AUDIO_DEPS + (
            _OPTIONAL_CAMERA_DEPS if sys.platform == "win32" else [("av", "av")]
        ))
        if missing:
            parser.error(f"打包依赖缺失：{missing}")
        if getattr(sys, "frozen", False) and sys.platform == "darwin":
            devices = subprocess.check_output(
                [str(Path(sys._MEIPASS) / "bin" / "ffmpeg"), "-hide_banner", "-devices"],
                text=True,
            )
            if "avfoundation" not in devices:
                parser.error("随附的 FFmpeg 缺少 AVFoundation")
        print(f"Desktop package ready: Tk {tkinter.TkVersion}, TiRTC {TiRtcGetVersion().decode()}")
        return

    if args.list_audio_devices:
        try:
            from audio_device import print_audio_devices
            print_audio_devices()
        except Exception as exc:
            parser.error(f"无法列出音频设备：{exc}")
        return
    if sys.platform.startswith("linux"):
        args.file_media = True
    if args.file_media and is_camera_source(args.up_video_file):
        parser.error("--file-media 需要视频文件路径")
    if args.up_video_file == "audio-only":
        args.up_video_file = ""
    if args.file_media and (args.with_mic or args.with_camera or
                            args.mic_device is not None or args.speaker_device is not None):
        parser.error("--file-media 不能与外设参数同时使用")
    if not args.file_media and not args.with_mic and not args.with_camera:
        args.with_mic = args.with_camera = True
    if not args.with_mic and (args.mic_device is not None or args.speaker_device is not None):
        parser.error("选择音频设备需要启用麦克风")
    if not credentials_are_paired(args.device_id, args.device_key):
        parser.error("--device-id 和 --device-key 必须成对提供")
    if args.camera_index < 0:
        parser.error("--camera-index 不能小于 0")
    if args.with_camera and args.up_video_format != "h264":
        parser.error("--with-camera 要求 --up-video-format=h264")
    ai_up = args.ai_up_audio_format or args.up_audio_format
    ai_down = args.ai_down_audio_format or args.down_audio_format
    if (not args.with_mic and ai_up != args.up_audio_format
            and not args.ai_up_audio_file):
        parser.error("AI 上行格式与通用格式不同时，需要提供匹配的 --ai-up-audio-file")
    try:
        ai_audio_descriptor(ai_up)
        ai_audio_descriptor(ai_down)
        if args.with_mic:
            from ai_audio_codec import validate_live_codecs
            validate_live_codecs(ai_up, ai_down)
    except (ValueError, RuntimeError, OSError, AttributeError) as exc:
        parser.error(f"AI 音频配置失败：{exc}")
    if args.with_mic:
        try:
            validate_with_mic_audio_formats(
                args.up_audio_format,
                args.down_audio_format,
            )
        except ValueError as exc:
            parser.error(str(exc))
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
            from audio_device import configure_audio_devices
            configure_audio_devices(args.mic_device, args.speaker_device)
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
        try:
            validate_camera_source(args.camera_index)
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            parser.error(f"--with-camera 初始化失败: {exc}")
        args.up_video_file = camera_source_uri(args.camera_index)
    if AUDIO_FORMATS[args.down_audio_format].codec not in ("alaw", "amr", "opus"):
        parser.error("--down-audio-format 必须使用 VoIP 支持的 alaw/amr/opus 编码")

    emit(media={"audio": "麦克风" if args.with_mic else args.up_audio_file,
                "video": args.up_video_file, "speaker": args.with_mic})
    for label, path in (("上行音频", "" if args.with_mic else args.up_audio_file), ("上行视频", args.up_video_file),
                        ("AI 上行音频", "" if args.with_mic else args.ai_up_audio_file)):
        if (path and not is_camera_source(path)
                and (not os.path.isfile(path) or os.path.getsize(path) == 0)):
            parser.error(
                f"{label}素材不存在或为空: {path}。"
                "请先在 device-sim/device-sim-py 目录执行: bash ../scripts/gen_assets.sh"
            )
    try:
        os.makedirs(args.down_media_dir, exist_ok=True)
    except OSError as exc:
        parser.error(f"无法创建下行媒体目录 {args.down_media_dir}: {exc}")

    set_log_level(args.log_level)

    svc = fetch_services(base_url=args.endpoint)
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

    device_id  = args.device_id
    device_key = args.device_key

    # ── 阶段一（验证码流程，仅在没有预存 ID+KEY 时执行）──────────────────────
    if not (device_id and device_key):
        device_id, device_key = _load_saved_creds(args.creds_file)
    if not (device_id and device_key):
        device_id, device_key = _bind_via_scan(
            args, _server, _broker_host, _broker_port, _broker_tls,
            device_id=device_id, device_key=device_key, homepage_url=_homepage_url,
        )
    else:
        print(f"\033[0;32m[device]\033[0m 使用预存凭证 device_id={device_id}，直接进入阶段二")
        if not _save_creds(device_id, device_key, args.creds_file):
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
            device_id=device_id, device_key=device_key, client_id=args.mac,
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
            down_video_format=args.down_video_format,
            hardware_audio=args.with_mic, file_media=args.file_media, log_level=args.log_level,
        ),
        _rtc_stream, _rtc_voip, _ai_mod, _rtc_call,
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
                    pending = runtime.arbiter.pending
                    owner = runtime.arbiter.current
                    session = (pending.value if pending else "", owner.value if owner else "")
                    if previous != session:
                        emit(session=session)
                        previous = session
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


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
