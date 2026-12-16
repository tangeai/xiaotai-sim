import os
import sys
from importlib.metadata import distribution
from pathlib import Path

from PyInstaller.utils.hooks import collect_dynamic_libs, copy_metadata

root = Path(SPECPATH).resolve().parent
source = root / "device-sim-py"
name = "XiaoTai-Sim"
is_windows = sys.platform == "win32"
signing_identity = None if is_windows else os.environ.get("XIAOTAI_CODESIGN_IDENTITY")
entitlements = None if is_windows else str(root / "scripts" / "desktop-macos-entitlements.plist")
app_icon = str(root / "assets" / "app-icon.png")
platform_dir = "windows-x86_64" if is_windows else "macos-arm64"
sys.path.insert(0, str(source))
from sdk_version import DEFAULT_SDK_VERSION
from sim_version import DEVICE_SIM_VERSION

sdk_lib = Path(platform_dir) / DEFAULT_SDK_VERSION / "lib"
libraries = ("libTiRTC.dll", "webrtc.dll") if is_windows else ("libTiRTC.dylib", "libtgrtc.dylib")
binaries = [(str(root / "sdk" / sdk_lib / library), sdk_lib.as_posix()) for library in libraries]
binaries.append((os.environ["XIAOTAI_PACKAGE_SPEEXDSP"], "aec"))
binaries.append((os.environ["XIAOTAI_PACKAGE_LUA_HOST"], "lua"))
binaries += collect_dynamic_libs("livekit.rtc")
datas = [(str(root / "assets" / asset), "assets")
         for asset in ("audio.g711a", "video.h264", "ai.pcm", "ca-certificates.crt", "wx_xiaotai.png")]
datas.append((app_icon, "assets"))
datas.append((os.environ["XIAOTAI_PACKAGE_LUA_AQUARIUM_BUSINESS"], "lua"))
datas.append((os.environ["XIAOTAI_PACKAGE_LUA_AQUARIUM_SPK1"], "lua"))
datas += [(str(root / filename), ".") for filename in ("LICENSE", "THIRD_PARTY_NOTICES.md")]
datas += [(str(qml), "desktop_qml") for qml in (source / "desktop_qml").glob("*.qml")]
datas += [(str(ring), "assets") for ring in (root / "assets").glob("kids_watch_*_tiny.wav")]
datas.append((str(root / "licenses" / "xiaotai" / "MIT.txt"), "licenses/xiaotai"))
datas += copy_metadata("PySide6-Essentials") + copy_metadata("shiboken6")
datas += [(str(license_file), "licenses/qt") for license_file in (root / "licenses" / "qt").glob("*.txt")]
datas.append((os.environ["XIAOTAI_PACKAGE_SPEEXDSP_LICENSE"], "licenses/speexdsp"))
livekit_licenses = distribution("livekit").locate_file("livekit/rtc/resources/LICENSE.md")
datas.append((str(livekit_licenses), "licenses/livekit"))
datas.append((str(root / "licenses" / "livekit" / "Apache-2.0.txt"), "licenses/livekit"))
if is_windows:
    opus = distribution("opuslib-next-bundled").locate_file("opuslib_next/_native/opus.dll")
    binaries.append((str(opus), "opuslib_next/_native"))
    datas += copy_metadata("opuslib-next-bundled")
else:
    binaries.append((os.environ["XIAOTAI_PACKAGE_OPUS"], "codecs"))
    datas.append((os.environ["XIAOTAI_PACKAGE_OPUS_LICENSE"], "licenses/opus"))
    ffmpeg = Path(os.environ["XIAOTAI_PACKAGE_FFMPEG"])
    binaries.append((str(ffmpeg), "bin"))
    datas.append((str(ffmpeg.parent / "COPYING.LGPLv2.1"), "licenses/ffmpeg"))

a = Analysis(
    [str(source / "device_sim_main.py")],
    pathex=[str(source)],
    binaries=binaries,
    datas=datas,
    # PyAV loads Pillow at runtime when converting the received frame to a preview image.
    hiddenimports=["av", "av.video.reformatter", "PIL.Image", "sounddevice", "soxr", "livekit.rtc.resources"],
    # ziglang is only needed at build time / Windows source-mode compilation, never in the frozen bundle.
    excludes=["ziglang"],
)
pyz = PYZ(a.pure)
gui = EXE(pyz, a.scripts, [], exclude_binaries=True, name=name, console=False, upx=False,
          icon=app_icon if is_windows else None, codesign_identity=signing_identity,
          entitlements_file=entitlements)
if is_windows:
    # The wheels register their own DLL search paths. Keep their copies and
    # drop the identical root entries discovered by dependency analysis.
    # Keep OpenCV's video I/O plugins available to automatic camera selection.
    wheel_dlls = {
        (Path(dest).name.casefold(), Path(src).resolve())
        for dest, src, _ in a.binaries
        if Path(dest).parent.name in {"av.libs", "numpy.libs"} and Path(dest).suffix.lower() == ".dll"
    }
    a.binaries = [
        (dest, src, kind)
        for dest, src, kind in a.binaries
        if not (Path(dest).parent == Path(".")
                and (Path(dest).name.casefold(), Path(src).resolve()) in wheel_dlls)
    ]
    # The worker needs real standard streams even when the desktop launcher has no console.
    worker = EXE(pyz, a.scripts, [], exclude_binaries=True, name=name + "-Worker", console=True, upx=False)
    collect = COLLECT(gui, worker, a.binaries, a.datas, upx=False, name=name)
else:
    collect = COLLECT(gui, a.binaries, a.datas, upx=False, name=name)
    app = BUNDLE(
        collect, name=name + ".app", icon=app_icon,
        bundle_identifier="ai.tange.xiaotai-sim",
        version=DEVICE_SIM_VERSION,
        info_plist={
            "NSCameraUsageDescription": "小钛设备模拟器使用相机发送实时视频。",
            "NSMicrophoneUsageDescription": "小钛设备模拟器使用麦克风采集设备音频。",
            "NSLocalNetworkUsageDescription": "小钛设备模拟器通过局域网连接设备服务并传输实时音视频。",
        },
    )
